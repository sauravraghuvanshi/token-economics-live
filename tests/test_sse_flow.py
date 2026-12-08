import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents import catalog
from app.dataset import COMBINED_LEVER, COMBINED_MODE, DIRECT_ROUTING_MODE, WORKLOAD_VERSION
from app.fake import FakeClient
from app.guards import SpendLimit, SpendWindow
from app.kpis import kpis
from app.main import create_app
from app.pricing import usd
from app.settings import Settings
from app.status import StatusProbe

MODES = [
    ("prompt_caching", "default"),
    ("model_routing", DIRECT_ROUTING_MODE),
    ("model_routing", "foundry_router"),
    ("model_routing", "decision_router"),
    ("model_routing", "small_all"),
    ("response_cache", "fact_guarded"),
    ("response_cache", "naive"),
    ("retry_killswitch", "guardrails"),
    ("retry_killswitch", "no_retries"),
    ("retry_killswitch", "tight"),
]


def decode(text):
    events = []
    for frame in text.strip().split("\n\n"):
        if frame.startswith(":"):
            continue
        _, name, data = frame.splitlines()
        events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


@pytest.fixture
def api(tmp_path):
    settings = Settings(foundry_mode="fake", data_dir=tmp_path, demo_access_code="fixture-code",
                        tight_kill_switch_usd=Decimal("0.00020"), support_small_deployment="gpt-6-luna")
    with TestClient(create_app(settings)) as client:
        yield client


def start(api, lever, mode, count):
    body = {"lever": lever, "mode": mode, "count": count}
    response = api.post("/api/runs", json=body, headers={"X-Demo-Code": "fixture-code"})
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def get_events(api, run_id):
    response = api.get(f"/api/runs/{run_id}/events")
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    return decode(response.text)


def by_lane(events, lane):
    return [result for name, result in events if name == "lane_result" and result["lane"] == lane]


def test_published_pilot_is_gated_and_does_not_replace_baseline_evidence(api):
    headers = {"X-Demo-Code": "fixture-code"}
    body = {"lever": "model_routing", "mode": DIRECT_ROUTING_MODE, "count": 5, "published_effort": True}
    assert api.post("/api/runs", json=body).status_code == 401
    assert api.post("/api/runs", json={**body, "mode": "small_all"}, headers=headers).status_code == 422
    normal = start(api, "model_routing", DIRECT_ROUTING_MODE, 5)
    assert get_events(api, normal)[-1][1]["saved_replay"]
    board = api.get("/api/scoreboard").json()
    archive = api.app.state.demo.recordings.read("model_routing", DIRECT_ROUTING_MODE)
    pilot = api.post("/api/runs", json=body, headers=headers).json()["run_id"]
    events = get_events(api, pilot)
    assert events[-1][1]["summary"]["answer_profile"] == "published_effort" and not events[-1][1]["saved_replay"]
    assert [(r["calls"][-1]["published_reasoning_effort"], r["calls"][-1]["reasoning_effort"]) for r in by_lane(events, "candidate")] == [
        ("none", "none"), ("none", "none"), ("low", "low"), ("none", "none"), ("low", "low")]
    assert all("published_reasoning_effort" not in r["calls"][-1] for r in by_lane(events, "control"))
    assert api.app.state.demo.recordings.read("model_routing", DIRECT_ROUTING_MODE) == archive
    assert api.get("/api/scoreboard").json() == board
    evidence = api.get("/api/demo").json()
    assert evidence["history"][0]["run_id"] == pilot and evidence["benchmarks"][1]["result"]["run_id"] == normal


@pytest.mark.parametrize(("lever", "mode"), MODES)
def test_two_completed_runs_of_every_mode_and_replay(api, lever, mode):
    count = 6 if lever == "retry_killswitch" else 10
    previous = None
    for _ in range(2):
        run_id = start(api, lever, mode, count)
        events = get_events(api, run_id)
        assert events[0][0] == "run_started" and events[0][1]["source"] == "fake"
        assert events[-1][0] == "run_completed" and events[-1][1]["saved_replay"]
        assert [name for name, _ in events[1:-1] if name not in {"attempt_started", "attempt_checked"}] == [
            "request_started", "request_started", "lane_result", "lane_result", "kpis",
        ] * count
        for lane in ("control", "candidate"):
            results = by_lane(events, lane)
            assert [r["idx"] for r in results] == list(range(1, count + 1))
            summary = events[-1][1]["summary"][lane]
            assert summary["accepted"] == sum(r["pass"] for r in results)
            assert Decimal(summary["cost_usd"]) == sum(Decimal(r["totals"]["cost_usd"]) for r in results)
            assert all(r["status"] == "ok" for r in results)
            for row in results:
                assert Decimal(row["totals"]["cost_usd"]) == sum(Decimal(c["cost_usd"]) for c in row["calls"])
        key_results = [((row["request_id"], row["lane"]), (row["pass"], row["totals"]))
                       for name, row in events if name == "lane_result"]
        stable = dict(key_results)
        if previous is not None:
            assert previous == stable
        previous = stable

    replay = api.post(f"/api/replays/{lever}/{mode}?speed=2")
    assert replay.status_code == 202
    recorded = get_events(api, replay.json()["run_id"])
    assert recorded[0][1]["source"] == "replay" and recorded[0][1]["recording_source"] == "fake"
    assert recorded[-1][1]["summary"] == events[-1][1]["summary"]
    board = api.get("/api/scoreboard").json()["runs"]
    assert board[0]["mode"] == mode and board[0]["source"] == "replay"

    candidate = by_lane(events, "candidate")
    control = by_lane(events, "control")
    if lever == "prompt_caching":
        assert candidate[0]["totals"]["tokens"]["cache_write"] > 0
        assert all(r["totals"]["tokens"]["cached"] > 0 for r in candidate[1:])
        assert not any(r["totals"]["tokens"]["cached"] for r in control)
    elif mode == "foundry_router":
        assert all(row["lever_detail"]["routing_fee_usd"] for row in candidate)
        assert {call["response_model"] for row in candidate for call in row["calls"] if call["kind"] == "router"} == {
            "gpt-6-luna", "gpt-6.1-sol",
        }
    elif mode in {"decision_router", DIRECT_ROUTING_MODE}:
        assert candidate[2]["lever_detail"]["tier"] == "frontier"
        assert candidate[0]["lever_detail"]["tier"] == "small"
        assert candidate[0]["lever_detail"]["answer_model"] == "gpt-6-luna"
        assert len(candidate[0]["calls"][0]["sent"]["state"]) < 150
        if mode == DIRECT_ROUTING_MODE:
            assert all(row["pass"] and [call["kind"] for call in row["calls"]] == ["decision", "chat"]
                       for row in candidate)
            assert all(len(row["calls"]) == 1 for row in control)
            for lane in ("control", "candidate"):
                tokens = events[-1][1]["summary"][lane]["tokens"]
                assert tokens["cached"] == tokens["cache_write"] == 0
    elif mode == "small_all":
        assert control[2]["pass"] and not candidate[2]["pass"] and not candidate[4]["pass"]
        assert {row["lever_detail"]["answer_model"] for row in candidate} == {"gpt-6-luna"}
    elif mode == "fact_guarded":
        assert all(row["pass"] for row in candidate)
        assert [row["request_id"] for row in candidate if not row["calls"]] == ["rc-02", "rc-05", "rc-08", "rc-09"]
        assert candidate[-1]["lever_detail"]["cache_action"] == "bypass"
        totals = events[-1][1]["summary"]
        assert totals["control"]["tokens"]["cached"] == totals["candidate"]["tokens"]["cached"] == 0
        assert totals["control"]["tokens"]["cache_write"] == totals["candidate"]["tokens"]["cache_write"] == 0
        assert Decimal(totals["candidate"]["cost_usd"]) < Decimal(totals["control"]["cost_usd"])
    elif mode == "naive":
        assert {row["request_id"] for row in candidate if row["lever_detail"].get("wrong_hit")} >= {"rc-03", "rc-06"}
        assert all(row["calls"][0]["kind"] == "embedding" for row in candidate)
    else:
        assert {call["response_model"] for row in control + candidate for call in row["calls"]
                if call["kind"] == "chat"} == {"gpt-6-luna"}
        assert len(control[2]["lever_detail"]["attempts"]) == 6
        assert control[2]["lever_detail"]["outcome"] == "safety ceiling"
        assert len(control[1]["lever_detail"]["attempts"]) == 2 and control[1]["pass"]
        assert candidate[2]["lever_detail"]["outcome"] == "handoff"
        if mode == "guardrails":
            for index, currency in ((2, "USD"), (5, "EUR")):
                row = candidate[index]
                detail = row["lever_detail"]
                assert [a["number"] for a in detail["attempts"]] == [1, 2, 3]
                assert any(a["repeated"] for a in detail["attempts"][1:])
                assert detail["stop"] == "retry limit" and detail["outcome"] == "handoff" and not row["pass"]
                assert detail["errors"] == [f"FX_RATE_UNAVAILABLE:{currency}"] and detail["output"]["currency"] == currency
                assert len(control[index]["lever_detail"]["attempts"]) == 6
                assert [(name, data["number"], data["limit"]) for name, data in events if name.startswith("attempt_")
                        and data["lane"] == "candidate" and data["request_id"] == row["request_id"]] == [
                    (event, attempt, 3) for attempt in (1, 2, 3) for event in ("attempt_started", "attempt_checked")
                ]
            assert candidate[1]["pass"] and candidate[4]["pass"]
            extracts = [call["sent"]["messages"][1]["content"] for call in candidate[4]["calls"]
                        if call["kind"] == "chat"]
            assert "Validator diagnostics" not in extracts[0]
            assert "quantity 1 times unit price 6000 equals 6000.00, not the extracted amount 9000." in extracts[1]
            review, = [call for call in candidate[4]["calls"] if call["kind"] == "decision"]
            assert "notes" not in review["sent"]["state"]["extraction"]
            reconciliation = review["sent"]["state"]["validator_arithmetic"]
            assert [Decimal(amount) for amount in reconciliation["line_amounts_from_qty_times_unit_price"]] == [
                Decimal("42000"), Decimal("6000"),
            ]
            assert Decimal(reconciliation["total_from_subtotal_plus_tax"]) == Decimal("56640")
        else:
            assert len(candidate[2]["lever_detail"]["attempts"]) == 1
            assert not candidate[1]["pass"]


def test_combined_stream_records_five_matched_runs_and_replays_without_calls(api, monkeypatch):
    endpoint = f"/api/replays/{COMBINED_LEVER}/{COMBINED_MODE}"
    headers = {"X-Demo-Code": "fixture-code"}
    config = api.get("/api/config").json()
    initial = api.get("/api/demo").json()
    assert set(config["tabs"]) == {lever for lever, _ in MODES}
    assert set((row["lever"], row["mode"]) for row in initial["benchmarks"]) == {
        ("prompt_caching", "default"), ("model_routing", DIRECT_ROUTING_MODE),
        ("response_cache", "fact_guarded"), ("retry_killswitch", "guardrails"),
    }
    assert initial["combined_result"] is None and not initial["combined"]["recording_available"]
    assert api.post(endpoint).status_code == 404
    expected_ids = [*(f"rc-{i:02}" for i in range(1, 10)), "mr-03", *(f"inv-{i:02}" for i in range(1, 7))]
    assert [row["id"] for row in initial["combined"]["requests"]] == expected_ids
    body = {"lever": COMBINED_LEVER, "mode": COMBINED_MODE, "count": len(expected_ids)}
    assert api.post("/api/runs", json=body).status_code == 401
    assert api.post("/api/runs", json={**body, "count": 15}, headers=headers).status_code == 422
    get_events(api, start(api, "prompt_caching", "default", 10))
    board = api.get("/api/scoreboard").json()
    run_ids = []
    for _ in range(5):
        run_ids.append(start(api, COMBINED_LEVER, COMBINED_MODE, len(expected_ids)))
        assert api.post("/api/runs", json=body, headers=headers).status_code == 409
        events = get_events(api, run_ids[-1])
        assert events[-1][0] == "run_completed" and events[-1][1]["saved_replay"]
        summary = events[-1][1]["summary"]
        for lane in ("control", "candidate"):
            results = by_lane(events, lane)
            assert [r["request_id"] for r in results] == expected_ids
            assert all(r["status"] == "ok" for r in results)
            assert {c["response_model"] for r in results if r["request_id"].startswith("inv-")
                    for c in r["calls"] if c["kind"] == "chat"} == {"gpt-6-luna"}
            costs = sum(Decimal(c["cost_usd"]) for r in results for c in r["calls"])
            accepted = sum(r["pass"] for r in results)
            assert summary[lane]["cost_usd"] == usd(costs)
            assert summary[lane]["cpa_usd"] == usd(costs / accepted)
            assert summary["cohorts"]["support"][lane]["accepted"] == 10
            assert summary["cohorts"]["invoices"][lane]["accepted"] == 4
        baseline = {r["request_id"]: r for r in by_lane(events, "control")}
        optimized = {r["request_id"]: r for r in by_lane(events, "candidate")}
        assert [key for key, row in optimized.items() if not row["calls"]] == ["rc-02", "rc-05", "rc-08", "rc-09"]
        for key in ("rc-01", "mr-03"):
            assert [c["kind"] for c in optimized[key]["calls"]] == ["decision", "chat"]
            assert [c["kind"] for c in baseline[key]["calls"]] == ["chat"]
        assert optimized["rc-01"]["calls"][1]["response_model"] == "gpt-6-luna"
        assert optimized["rc-01"]["totals"]["tokens"]["cache_write"] > 0
        assert optimized["mr-03"]["calls"][1]["response_model"] == "gpt-6.1-sol"
        assert optimized["mr-03"]["totals"]["tokens"]["cached"] == 0
        assert summary["cohorts"]["support"]["candidate"]["tokens"]["cached"] > 0
        assert summary["cohorts"]["support"]["control"]["tokens"]["cached"] == 0
        assert summary["cohorts"]["invoices"]["candidate"]["handoffs"] == 2
        for key, currency in (("inv-03", "USD"), ("inv-06", "EUR")):
            row = optimized[key]
            assert row["lever_detail"]["outcome"] == "handoff" and not row["pass"]
            assert row["lever_detail"]["errors"] == [f"FX_RATE_UNAVAILABLE:{currency}"]
            assert [a["number"] for a in row["lever_detail"]["attempts"]] == [1, 2, 3]
            assert len(baseline[key]["lever_detail"]["attempts"]) == 6
        assert summary["signal"] == {"quality_holds": True, "keep": True}

    before = api.get("/api/demo").json()
    assert before["combined_result"]["run_id"] == run_ids[-1]
    assert before["combined"]["recording_available"]
    assert [r["run_id"] for r in before["history"] if r["lever"] == COMBINED_LEVER] == run_ids[::-1]
    assert before["benchmarks"][0]["result"]["source"] == "fake"

    async def forbidden(*args, **kwargs):
        raise AssertionError("Replay made a model call")

    monkeypatch.setattr(FakeClient, "invoke", forbidden)
    replay = api.post(f"{endpoint}?speed=2")
    assert replay.status_code == 202
    played = get_events(api, replay.json()["run_id"])
    assert played[0][1]["source"] == "replay" and played[0][1]["recording_source"] == "fake"
    assert played[-1][1]["summary"] == summary
    assert [{k: v for k, v in row.items() if k != "run_id"} for row in by_lane(played, "candidate")] == [
        {k: v for k, v in row.items() if k != "run_id"} for row in by_lane(events, "candidate")
    ]
    assert api.get("/api/demo").json() == before
    assert api.get("/api/scoreboard").json() == board

    changed = [
        {**row, "pass": row["request_id"] == "inv-03"}
        if row["lane"] == "candidate" and row["request_id"] in {"rc-01", "inv-03"} else row
        for lane in ("control", "candidate") for row in by_lane(events, lane)
    ]
    result = kpis(changed, lever=COMBINED_LEVER, mode=COMBINED_MODE, baseline_stop_requested=False)
    assert result["control"]["accepted"] == result["candidate"]["accepted"]
    assert Decimal(result["cpa_change_pct"]) < 0
    assert result["signal"] == {"quality_holds": False, "keep": False}


def test_access_single_active_resume_and_follow_up(api, monkeypatch):
    assert api.get("/healthz").text == "ok"
    assert api.get("/api/status").json()["mode"] == "fake"
    assert api.get("/readyz").status_code == 503
    body = {"lever": "response_cache", "mode": "fact_guarded", "count": 5}
    assert api.post("/api/runs", json=body).status_code == 401
    assert api.post("/api/cache/clear").status_code == 401
    assert api.post("/api/cache/ask", json={"question": "When?", "mode": "fact_guarded"}).status_code == 401
    gate = asyncio.Event()
    model = api.app.state.demo.client
    invoke = model.invoke

    async def hold(kind, deployment, payload, context):
        await gate.wait()
        return await invoke(kind, deployment, payload, context)

    monkeypatch.setattr(model, "invoke", hold)
    active = start(api, **body)
    try:
        second = api.post("/api/runs", json=body, headers={"X-Demo-Code": "fixture-code"})
        assert second.status_code == 409
        assert api.post(f"/api/runs/{active}/stop-baseline", headers={"X-Demo-Code": "fixture-code"}).status_code == 409
    finally:
        api.portal.call(gate.set)
    first = get_events(api, active)
    second = api.get(f"/api/runs/{active}/events", headers={"Last-Event-ID": "4"})
    assert decode(second.text) == first[4:]
    ask = api.post("/api/cache/ask", json={
        "question": "Could you clarify when an approved card refund will arrive?", "mode": "fact_guarded",
    }, headers={"X-Demo-Code": "fixture-code"}).json()
    assert ask["cache_action"] == "hit" and ask["cost_usd"] == "0" and not ask["graded"]
    assert api.post("/api/cache/clear", headers={"X-Demo-Code": "fixture-code"}).json()["cleared"]


@pytest.mark.parametrize(("deployment", "family"), [(None, "gpt-6-luna"), ("gpt-5.6-luna", "gpt-5.6-luna")])
def test_public_readiness_uses_only_the_cached_live_verdict(tmp_path, monkeypatch, deployment, family):
    probes = []
    monkeypatch.setattr(StatusProbe, "refresh", lambda probe: probes.append(probe))
    settings = Settings(foundry_mode="live", data_dir=tmp_path, demo_access_code="fixture-code",
                        small_deployment="gpt-4.1-mini", support_small_deployment=deployment,
                        foundry_endpoint="https://fixture.services.ai.azure.com",
                        foundry_project_endpoint="https://fixture.services.ai.azure.com/api/projects/demo",
                        azure_openai_base_url="https://fixture.openai.azure.com/openai/v1/")
    app = create_app(settings, client=FakeClient(settings))
    with TestClient(app) as client:
        probe, = probes
        assert client.get("/readyz").status_code == 503
        probe.deployments = dict.fromkeys(settings.deployments.values(), "ok")
        assert client.get("/readyz").status_code == 503
        probe.agents = dict.fromkeys((agent.name for agent in catalog(settings).values()), "ok")
        assert client.get("/readyz").status_code == 503
        receipt = {"model": family, "mode": DIRECT_ROUTING_MODE, "case": "mr-01", "agent": "tokecon-support-lever-luna",
                   "agent_version": "7", "checked_at": "2026-12-08T03:04:05Z"}
        probe.small_receipt = {**receipt, "model": "gpt-4.1-mini-2025-04-14"}
        assert client.get("/readyz").status_code == 503
        probe.small_receipt = receipt
        response = client.get("/readyz")
        assert response.status_code == 200
        assert response.json() == {"mode": "live", "workload_version": WORKLOAD_VERSION,
                                   "support_small_model": family, "invoice_model": family, "small_model_receipt": receipt}

        agent = next(iter(probe.agents))
        probe.agents[agent] = "error"
        assert client.get("/readyz").status_code == 503
        probe.agents[agent] = "ok"
        probe.demo.missing.add("missing-fixture-meter")
        assert client.get("/readyz").json() == {"detail": "Live deployment is not ready."}
        assert probes == [probe]


def test_live_batch_stops_and_blocks_further_runs_if_the_luna_alias_starts_returning_mini(tmp_path, monkeypatch):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, demo_access_code="fixture-code",
                   support_small_deployment="small-prod", small_model_family="gpt-5.6-luna",
                   foundry_endpoint="https://fixture.services.ai.azure.com",
                   foundry_project_endpoint="https://fixture.services.ai.azure.com/api/projects/demo",
                   azure_openai_base_url="https://fixture.openai.azure.com/openai/v1/")

    class Misrouted(FakeClient):
        async def invoke(self, kind, deployment, body, ctx):
            reply = await super().invoke(kind, deployment, body, ctx)
            if deployment == "small-prod":
                return replace(reply, model="gpt-4.1-mini-2025-04-14")
            return reply

    monkeypatch.setattr(StatusProbe, "refresh", lambda probe: None)
    app = create_app(cfg, Misrouted(cfg))
    with TestClient(app) as client:
        probe = app.state.probe
        probe.deployments = dict.fromkeys(cfg.deployments.values(), "ok")
        probe.agents = dict.fromkeys((agent.name for agent in catalog(cfg).values()), "ok")
        probe.small_receipt = {"model": "gpt-5.6-luna-2026-07-09"}
        run_id = start(client, "model_routing", DIRECT_ROUTING_MODE, 5)
        events = get_events(client, run_id)
        assert events[-1][0] == "run_error" and events[-1][1]["fatal"]
        rows = [r for event, r in events if event == "lane_result"]
        assert {r["request_id"] for r in rows} == {"mr-01"}
        wrong, = [c for r in rows if r["lane"] == "candidate" for c in r["calls"] if c["kind"] == "chat"]
        assert wrong["response_model"].startswith("gpt-4.1-mini") and "output" not in wrong and wrong["raw_usage"]
        assert Decimal(wrong["cost_usd"]) > 0 and client.get("/api/scoreboard").json()["runs"] == []
        assert client.get("/readyz").status_code == 503
        assert client.post("/api/runs", json={"lever": "model_routing", "mode": DIRECT_ROUTING_MODE, "count": 5},
                           headers={"X-Demo-Code": "fixture-code"}).status_code == 503


async def test_live_comparisons_do_not_overlap_readiness_inference(tmp_path):
    settings = Settings(foundry_mode="live", data_dir=tmp_path, demo_access_code="fixture-code",
                        foundry_endpoint="https://fixture.services.ai.azure.com",
                        foundry_project_endpoint="https://fixture.services.ai.azure.com/api/projects/demo",
                        azure_openai_base_url="https://fixture.openai.azure.com/openai/v1/")
    checking = asyncio.Event()
    release = asyncio.Event()

    class HeldProbe(FakeClient):
        async def invoke(self, kind, deployment, body, ctx):
            if ctx.request_id == "status" or ctx.lever == "model_routing":
                checking.set()
                await release.wait()
            else:
                assert app.state.probe.in_flight() is None, "A measured call overlapped readiness inference."
            return await super().invoke(kind, deployment, body, ctx)

    app = create_app(settings, client=HeldProbe(settings))
    headers = {"X-Demo-Code": "fixture-code"}
    body = {"lever": "prompt_caching", "mode": "default", "count": 5}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as api:
        await asyncio.wait_for(checking.wait(), timeout=5)
        response = await api.post("/api/runs", json=body)
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        assert (await api.post("/api/runs", json=body)).status_code == 409
        snapshot = (await api.get(f"/api/runs/{run_id}")).json()
        assert not snapshot["done"] and not snapshot["results"]

        release.set()
        events = decode((await api.get(f"/api/runs/{run_id}/events")).text)
        name, completed = events[-1]
        assert name == "run_completed" and completed["summary"]["complete"]
        assert completed["summary"]["candidate"]["accepted"] == 5


def test_stop_blocks_future_baseline_retries_without_replacing_evidence(tmp_path):
    settings = Settings(foundry_mode="fake", data_dir=tmp_path, demo_access_code="fixture-code")
    armed, in_flight, resume = Event(), Event(), Event()

    class GateRetry(FakeClient):
        async def invoke(self, kind, deployment, body, ctx):
            if armed.is_set() and (ctx.request_id, ctx.lane, ctx.attempt, kind) == ("inv-03", "control", 2, "chat"):
                in_flight.set()
                assert await asyncio.to_thread(resume.wait, 8), "Test did not release the second extraction."
            return await super().invoke(kind, deployment, body, ctx)

    with TestClient(create_app(settings, GateRetry(settings))) as api:
        headers = {"X-Demo-Code": "fixture-code"}
        archive = "/api/replays/retry_killswitch/guardrails/recording"
        normal_id = start(api, "retry_killswitch", "guardrails", 6)
        normal = get_events(api, normal_id)
        board = api.get("/api/scoreboard").json()
        previous = api.get(archive, headers=headers).json()
        armed.set()
        run_id = start(api, "retry_killswitch", "guardrails", 6)
        stop = f"/api/runs/{run_id}/stop-baseline"
        try:
            assert in_flight.wait(5), "The failed baseline did not begin its first retry."
            assert api.post(stop).status_code == 401
            assert api.post(stop, headers={"X-Demo-Code": "wrong"}).status_code == 401
            assert api.post(stop, headers=headers).json() == {"baseline_stop_requested": True}
            assert api.post(stop, headers=headers).status_code == 200
            snapshot = api.get(f"/api/runs/{run_id}").json()
            assert snapshot["baseline_stop_requested"] and not snapshot["done"]
        finally:
            resume.set()
        events = get_events(api, run_id)
        assert [name for name, _ in events].count("baseline_stop_requested") == 1
        baseline = {r["request_id"]: r for r in by_lane(events, "control")}
        interrupted = baseline["inv-03"]
        assert interrupted["lever_detail"]["stop"] == "presenter stopped retries"
        assert [call["kind"] for call in interrupted["calls"]].count("chat") == 2
        assert Decimal(interrupted["totals"]["cost_usd"]) == sum(Decimal(c["cost_usd"]) for c in interrupted["calls"])
        assert all(len(baseline[key]["lever_detail"]["attempts"]) == 1 for key in ("inv-04", "inv-05", "inv-06"))
        assert baseline["inv-04"]["pass"] and not baseline["inv-05"]["pass"]
        assert [(r["pass"], r["totals"]) for r in by_lane(events, "candidate")] == [
            (r["pass"], r["totals"]) for r in by_lane(normal, "candidate")
        ]
        completed = events[-1][1]
        assert completed["summary"]["baseline_stopped"] and completed["summary"]["complete"]
        assert completed["summary"]["savings_pct"] is None and not completed["saved_replay"]
        assert api.get("/api/scoreboard").json() == board
        assert api.get(archive, headers=headers).json() == previous
        assert api.post(stop, headers=headers).status_code == 409


@pytest.mark.parametrize(("lever", "mode", "request_id", "lane", "meter", "comparable"), [
    ("response_cache", "fact_guarded", "rc-01", "control", "cached_tokens", False),
    ("response_cache", "fact_guarded", "rc-01", "candidate", "cache_write_tokens", False),
    ("model_routing", "foundry_router", "mr-01", "control", "cache_write_tokens", False),
    ("model_routing", "foundry_router", "mr-03", "candidate", "cached_tokens", False),
    ("model_routing", "foundry_router", "mr-01", "candidate", "cache_write_tokens", True),
    ("model_routing", DIRECT_ROUTING_MODE, "mr-01", "candidate", "cache_write_tokens", False),
    (COMBINED_LEVER, COMBINED_MODE, "rc-01", "control", "cached_tokens", False),
])
def test_input_cache_meters_control_isolated_verdict(tmp_path, lever, mode, request_id, lane, meter, comparable):
    settings = Settings(foundry_mode="fake", data_dir=tmp_path, support_small_deployment="gpt-6-luna")

    class LeakyProvider(FakeClient):
        async def invoke(self, kind, deployment, body, ctx):
            reply = await super().invoke(kind, deployment, body, ctx)
            if (ctx.request_id, ctx.lane) == (request_id, lane) and kind in {"chat", "router"}:
                return replace(reply, usage={**reply.usage, "prompt_tokens_details": {meter: 1024}})
            return reply

    with TestClient(create_app(settings, LeakyProvider(settings))) as api:
        run_id = start(api, lever, mode, 16 if lever == COMBINED_LEVER else 5)
        completed = get_events(api, run_id)[-1][1]
        summary = completed["summary"]
        bucket = "cached" if meter == "cached_tokens" else "cache_write"
        assert summary[lane]["tokens"][bucket] == 1024
        assert summary["complete"] and summary["prompt_cache_activity"] is not comparable
        assert (summary["savings_pct"] is not None) == completed["saved_replay"] == comparable
        assert len(api.get("/api/scoreboard").json()["runs"]) == int(comparable)
        if lever == COMBINED_LEVER:
            evidence = api.get("/api/demo").json()
            assert evidence["combined_result"]["summary"] == summary
            assert not evidence["combined"]["recording_available"] and summary["cpa_change_pct"] is None


def test_rolling_spend_survives_restart(tmp_path):
    spend = SpendWindow(tmp_path / "spent.json", Decimal("0.01"))
    spend.check()
    spend.record(Decimal("0.01"))
    with pytest.raises(SpendLimit, match="Hourly demo spend"):
        SpendWindow(spend.path, spend.limit).check()


def test_replay_only_plays_saved_fixture_without_initializing_models(api, tmp_path, monkeypatch):
    start_id = start(api, "prompt_caching", "default", 5)
    original = get_events(api, start_id)[-1][1]["summary"]
    response = api.get("/api/replays/prompt_caching/default/recording", headers={"X-Demo-Code": "fixture-code"})
    assert response.status_code == 200 and response.json()["source"] == "fake"
    # Keep the synthetic test recording out of the committed live replay directory.
    (tmp_path / "prompt_caching-default.json").write_text(response.text, encoding="utf-8")

    def forbidden(*args, **kwargs):
        raise AssertionError("Replay-only initialized a model client")

    monkeypatch.setattr("app.main.LiveClient", forbidden)
    monkeypatch.setattr("app.main.FakeClient", forbidden)
    with TestClient(create_app(Settings(replay_only=True, data_dir=tmp_path, replay_dir=tmp_path))) as offline:
        assert offline.get("/api/status").json()["mode"] == "replay-only"
        body = {"lever": "prompt_caching", "mode": "default", "count": 5}
        assert offline.post("/api/runs", json=body).status_code == 503
        replay = offline.post("/api/replays/prompt_caching/default?speed=2")
        assert replay.status_code == 202
        played = get_events(offline, replay.json()["run_id"])
        assert played[0][1]["source"] == "replay"
        assert played[0][1]["recording_source"] == "fake"
        assert played[-1][1]["summary"] == original
