"""Synthetic receipt and transport checks for the operator CLI; never production evidence."""

import json
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from app.foundry import response_input
from app.kpis import kpis
from app.pricing import PriceBook
from app.prompts import support_prompt
from app.usage import Usage
from scripts import smoke_test as smoke


def synthetic_stream(mode, family, profile):
    pricing = json.loads((Path(__file__).parent / "fixtures" / "pricing.json").read_text())
    pricing["verified_on"], pricing["router"]["verified"] = "2026-01-01", True
    prices = PriceBook.model_validate(pricing)
    run_id = "fixture-run"
    started = {"run_id": run_id, "started_at": "fixture time", "lever": "model_routing", "mode": mode,
               "count": 5, "source": "live", "prices_verified": True, "workload_version": smoke.WORKLOAD_VERSION}
    stream = [("run_started", started)]

    def call(kind, model, ms, sent, **fields):
        raw = {"input_tokens": 25, "output_tokens": 7, "input_tokens_details": {"cache_write_tokens": int(kind == "router")}}
        usage = Usage.normalise(kind, raw)
        bill = prices.bill(kind, model, usage)
        return {"kind": kind, "deployment": model, "response_model": model, "raw_usage": raw, "usage": usage.json(),
                "cost_usd": str(bill.cost), "calculation": bill.lines, "latency_ms": ms, "sent": sent, **fields}

    for i, case in enumerate(smoke.ROUTING_CASES, 1):
        messages, _ = support_prompt(smoke.DATA.policies, case.text, started["started_at"], f"{run_id[:8]}-{case.id}",
                                     policies_first=False, explicit=False, key="")
        stream.extend([("request_started", {"run_id": run_id})] * 2)
        for lane in ("control", "candidate"):
            small = lane == "candidate" and case.tier == "small"
            model = f"{family}-{smoke.LUNA_VERSIONS[family]}" if small else "gpt-6.1-sol"
            kind = "router" if mode == "foundry_router" and lane == "candidate" else "chat"
            answer = call(kind, model, 5 if small else 12, {"input": response_input(messages)}, foundry_agent=lane,
                          foundry_agent_version="fixture", foundry_response_id=f"fixture-{lane}-{i}")
            detail = {"tier": "small" if small else "frontier", "answer_model": model}
            calls = [answer]
            if lane == "candidate":
                decision = call("decision", "microsoft-decision-1.1", 1, {"state": case.text})
                calls.insert(0, decision)
                guide = detail["tier"]
                answer.update(reasoning_effort="medium", verbosity="medium")
                if profile == "adaptive":
                    answer["sent"]["input"] += response_input([{"role": "user", "content": smoke.ANSWER_GUIDES[guide]}])
                    detail["answer_guide"] = guide
                if profile == "published_effort":
                    name, effort = smoke.ROUTING_BUDGETS[smoke.budget_key(mode, small)]
                    answer.update(foundry_agent=name, reasoning_effort=effort, published_reasoning_effort=effort)
                detail.update(answer_profile=profile, classification_cost_usd=decision["cost_usd"])
                if kind == "router":
                    answer["routing_mode"] = detail["router_mode"] = "cost" if small else "quality"
                    detail["routing_fee_usd"] = answer["calculation"][-1]["cost_usd"]
                elif small:
                    answer.update(deployment="test-luna", response_model="test-luna", deployment_model=model)
            tokens = {k: sum(c["usage"][k] for c in calls) for k in Usage().json()}
            totals = {"cost_usd": str(sum(Decimal(c["cost_usd"]) for c in calls)), "tokens": tokens,
                      "latency_ms": sum(c["latency_ms"] for c in calls)}
            stream.append(("lane_result", {"run_id": run_id, "request_id": case.id, "idx": i, "lane": lane,
                                           "calls": calls, "pass": True, "status": "ok", "miss_reasons": [],
                                           "totals": totals, "lever_detail": detail}))
        stream.append(("kpis", {"run_id": run_id}))
    rows = [r for event, r in stream if event == "lane_result"]
    summary = kpis(rows, lever="model_routing", mode=mode, baseline_stop_requested=False)
    summary["answer_profile"] = profile
    stream.append(("run_completed", {"run_id": run_id, "summary": summary}))
    return stream, {"pricing": pricing, "deployments": {"small": "test-luna"}, "support_small_model": family,
                    "routing_answer_profile": "adaptive" if profile == "adaptive" else "model_only"}


@pytest.mark.parametrize("mode", smoke.ROUTING_MODES)
@pytest.mark.parametrize("family", smoke.LUNA_MODELS)
@pytest.mark.parametrize("profile", ["adaptive", "model_only", "published_effort"])
def test_validate_paired_receipts(monkeypatch, mode, family, profile):
    stream, config = synthetic_stream(mode, family, profile)
    monkeypatch.setattr(smoke, "events", lambda client, run_id: iter(stream))

    def measure():
        return smoke.validate_run(None, "model_routing", mode, 5, "live", True, True,
                                  {"control": ["control"], "candidate": ["candidate", *(v[0] for v in smoke.ROUTING_BUDGETS.values())]},
                                  support_small_model=family, routing_config=config, routing_profile=profile,
                                  run_id=stream[0][1]["run_id"])

    good = measure()
    assert not good["failures"]
    assert smoke.routing_comparison(good)["latency"] == "candidate"
    first = next(r for event, r in stream if event == "lane_result" and r["lane"] == "candidate" and r["idx"] == 1)
    answer = first["calls"][-1]
    stream[0][1]["prices_verified"] = False
    first["lever_detail"]["answer_profile"] = "unexpected"
    answer["reasoning_effort"] = "medium"
    answer["sent"]["reasoning"] = {"effort": "none"}
    answer["sent"]["input"] = []
    answer["response_model"] = "unverified-alias"
    answer["raw_usage"]["input_tokens_details"] = {"cached_tokens": 5}
    first["totals"]["latency_ms"] -= first["calls"][0]["latency_ms"]
    first["pass"] = False
    stream[-1][1]["summary"]["candidate"]["accepted"] = 4
    bad = measure()
    assert smoke.routing_comparison(bad) is None
    issues = "\n".join(bad["failures"])
    if profile == "published_effort":
        assert "missing confirmation of the published" in issues
    for expected in ("price-verified", "incorrect routing profile", "overrode", "full policy/question", f"expected {family}",
                     "raw usage", "full call chain", "did not accept every request", "cost per accepted"):
        assert expected in issues


def test_budget_stop_reports_and_resumes_all_pairs_without_replacing_losses(monkeypatch, tmp_path, capsys):
    posted = []
    budget = 1
    direct, guided = smoke.ROUTING_MODES
    config = {"mode": "live", "support_small_model": "gpt-6-luna", "routing_answer_profile": "adaptive",
              "workload_version": "test", "tabs": {"model_routing": {"min": 5, "max": 10, "modes": [direct, guided],
                                                                     "agents": {direct: {}, guided: {}}}}}
    output = tmp_path / "synthetic-transport.json"

    def respond(request):
        if request.url.path == "/static/build.json":
            return httpx.Response(200, json={"commit": "synthetic-test-build"})
        assert request.method == "POST" and request.url.path == "/api/runs"
        if len(posted) >= budget:
            return httpx.Response(429)
        posted.append(json.loads(request.content))
        return httpx.Response(202, json={"run_id": f"test-run-{len(posted)}"})

    def measure(*args, run_id, **kwargs):
        latency, cpa = [(9, "0.01"), (11, "0.01"), (10, "0.03"), (8, "0.02")][len(posted) - 1]
        base = {"avg_latency_ms": 10, "cpa_usd": "0.02", "accepted": 5, "model_mix": {"fixture": 5}}
        return {"source": "live", "run_id": run_id, "prices_verified": True, "failures": [],
                "summary": {"control": base, "candidate": {**base, "avg_latency_ms": latency, "cpa_usd": cpa}}}

    monkeypatch.setattr(smoke, "validate_run", measure)
    with httpx.Client(base_url="https://fixture.invalid", transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(SystemExit):
            smoke.routing_suite(http, config, 2, output)
        partial = json.loads(output.read_text())
        assert "HTTP 429" in partial["stopped"]
        assert partial["summary"][direct]["candidate_wins_both"] == 1
        assert partial["summary"][guided]["started"] == 0
        assert "1/2 completed" in capsys.readouterr().out
        budget = 4
        with pytest.raises(SystemExit):
            smoke.routing_suite(http, config, 2, output)
    final = json.loads(output.read_text())
    assert [r["run_id"] for r in final["runs"]] == [f"test-run-{n}" for n in range(1, 5)]
    assert [(r["round"], r["mode"]) for r in final["runs"]] == [(1, direct), (1, guided), (2, guided), (2, direct)]
    assert all(r["lever"] == "model_routing" and r["count"] == 5 for r in posted)
    assert final["summary"][guided]["latency"] == {"candidate": 0, "baseline": 1, "tie": 1}
    assert final["summary"][guided]["usd_per_accepted"] == {"candidate": 1, "baseline": 1, "tie": 0}
    assert final["summary"][direct]["usd_per_accepted"]["tie"] == 1
    assert final["summary"][guided]["candidate_wins_both"] == 0


def test_presenter_command_uses_viewer_cookie_and_code_only_after_readiness(monkeypatch, tmp_path, capsys):
    from playwright import sync_api

    from scripts import browser_test

    site = "https://fixture.azurewebsites.net"
    code = "unit-test-code"
    settings = smoke.Settings()
    agents = {a.name: "ok" for a in smoke.catalog(settings).values()}
    config = {"workload_version": smoke.WORKLOAD_VERSION, "deployments": settings.deployments,
              "support_small_model": "gpt-6-luna", "invoice_model": "gpt-6-luna"}

    def respond(request):
        assert str(request.url).startswith(site + "/")
        if not request.headers.get("cookie"):
            assert request.url.path == "/api/config" and "X-Demo-Code" not in request.headers
            return httpx.Response(302, headers={"Location": "/.auth/login/aad"})
        assert request.headers["cookie"] == "AppServiceAuthSession=unit-test-session"
        if request.method == "POST":
            assert request.headers["X-Demo-Code"] == code
            assert request.headers["origin"] == site and request.headers["referer"] == site + "/"
            return httpx.Response(202, json={"run_id": "test-authenticated-run"})
        assert "X-Demo-Code" not in request.headers
        if request.url.path == "/healthz":
            return httpx.Response(200, text="ok")
        if request.url.path == "/api/config":
            return httpx.Response(200, json=config)
        assert request.url.path == "/api/status"
        return httpx.Response(200, json={"mode": "live", "foundry": "ok", "prices_verified": True,
                                         "deployments": dict.fromkeys(settings.deployments.values(), "ok"),
                                         "agents": agents, "missing_prices": [], "small_model_receipt": {"model": "gpt-6-luna"}})

    original = httpx.Client
    sign_in = Mock(return_value=[{"name": "AppServiceAuthSession", "value": "unit-test-session", "path": "/"}])
    monkeypatch.setattr(browser_test, "sign_in", sign_in)
    monkeypatch.setattr(sync_api, "sync_playwright", lambda: nullcontext(Mock()))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setenv("DEMO_ACCESS_CODE", code)
    monkeypatch.setattr(smoke.sys, "argv", ["smoke_test", "--base-url", site, "--routing-latency", "--rounds", "10",
                                            "--output", str(tmp_path / "synthetic.json")])

    def suite(client, config, rounds, output, *, published_effort):
        assert not published_effort
        assert rounds == 10 and smoke.start_run(client, "model_routing", "direct_router", 5) == "test-authenticated-run"

    monkeypatch.setattr(smoke, "routing_suite", suite)
    smoke.main()
    assert sign_in.call_count == 1 and sign_in.call_args.args[1] == site
    assert code not in capsys.readouterr().out


def test_staging_verifies_sources_and_never_writes_base_agents(monkeypatch):
    from scripts import sync_agents

    cfg = smoke.Settings(support_small_deployment="existing-luna")
    sources = {spec.name: spec.definition() for key, spec in smoke.catalog(cfg).items() if key in smoke.ROUTING_BUDGETS}
    definitions = dict(sources)
    writes, reads = [], []

    def respond(request):
        if request.method == "GET":
            name = request.url.path.rsplit("/", 1)[-1]
            reads.append(name)
            if name not in definitions:
                return httpx.Response(404)
            return httpx.Response(200, json={"name": name, "state": "enabled", "versions": {"latest": {
                "status": "active", "version": "1", "definition": definitions[name]}}})
        assert request.method == "POST" and request.url.path.endswith("/agents")
        payload = json.loads(request.content)
        assert set(sources).issubset(reads) and payload["name"] not in sources
        writes.append(payload["name"])
        definitions[payload["name"]] = payload["definition"]
        return httpx.Response(201)

    original = httpx.Client
    credential = Mock()
    credential.get_token.return_value.token = "fixture"
    monkeypatch.setattr(sync_agents, "AzureCliCredential", lambda **kwargs: credential)
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    args = ["sync_agents", "--routing-budgets", "--project-endpoint",
            "https://fixture.services.ai.azure.com/api/projects/test", "--small-deployment", "existing-luna"]
    monkeypatch.setattr(smoke.sys, "argv", args)
    with pytest.raises(SystemExit, match="no active version"):
        sync_agents.main()
    assert not writes
    args.append("--apply")
    sync_agents.main()
    sync_agents.main()
    assert set(writes) == {name for name, _ in smoke.ROUTING_BUDGETS.values()} and len(writes) == 3
    for key, (name, effort) in smoke.ROUTING_BUDGETS.items():
        assert definitions[name] == {**sources[smoke.catalog(cfg)[key].name], "reasoning": {"effort": effort}}


def test_interrupted_pilot_retains_charged_receipts_and_refuses_paid_resume(monkeypatch, tmp_path):
    direct, guided = smoke.ROUTING_MODES
    stream, config = synthetic_stream(direct, "gpt-6-luna", "published_effort")
    rows = [event for event in stream if event[0] == "lane_result"][:2]
    answer = rows[-1][1]["calls"][-1]
    answer["reasoning_effort"] = "medium"
    answer["error"] = "Foundry did not confirm the published reasoning effort 'none'."
    rows[-1][1].update(status="error", **{"pass": False})
    run_id = stream[0][1]["run_id"]
    fatal = ("run_error", {"run_id": run_id, "fatal": True, "message": answer["error"]})
    monkeypatch.setattr(smoke, "events", lambda client, run_id: iter([stream[0], *rows, fatal]))
    config.update(mode="live", workload_version=smoke.WORKLOAD_VERSION,
                  routing_budget_agents={m: [smoke.ROUTING_BUDGETS[k][0] for k in smoke.lane_keys("model_routing", m)["candidate"]]
                                         for m in smoke.ROUTING_MODES},
                  tabs={"model_routing": {"min": 5, "max": 10, "modes": [direct, guided], "agents": {direct: {}}}})
    submitted = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"commit": "fixture"})
        submitted.append(json.loads(request.content))
        return httpx.Response(202, json={"run_id": run_id})

    output = tmp_path / "pilot.json"
    with httpx.Client(base_url="https://fixture.invalid", transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(SystemExit):
            smoke.routing_suite(http, config, 2, output, published_effort=True)
        with pytest.raises(SystemExit, match="provider mismatch"):
            smoke.routing_suite(http, config, 2, output, published_effort=True)
    assert submitted == [{"lever": "model_routing", "mode": direct, "count": 5, "published_effort": True}]
    report = json.loads(output.read_text())
    row, = report["runs"]
    paid = row["partial_receipts"][-1]["calls"][-1]
    assert row["state"] == "incomplete" and row["run_id"] == run_id and report["summary"][direct]["verified"] == 0
    assert paid["raw_usage"] == answer["raw_usage"] and paid["cost_usd"] == answer["cost_usd"]
