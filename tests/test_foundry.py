import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from app.agents import budget_catalog, catalog
from app.calls import CallSession
from app.dataset import COMBINED_LEVER, COMBINED_MODE, DIRECT_ROUTING_MODE, load_dataset
from app.fake import FIXTURES, FakeClient
from app.foundry import CallContext, LiveClient, ModelError, response_error
from app.guards import SpendWindow
from app.levers.model_routing import ANSWER_GUIDES, route
from app.levers.prompt_caching import answer
from app.levers.response_cache import ResponseCache
from app.pricing import PriceBook
from app.prompts import ANSWER_SCHEMA, EXTRACT_SCHEMA
from app.runs import Demo, Run
from app.settings import Settings
from app.status import StatusProbe


@asynccontextmanager
async def mock_foundry(settings, respond):
    async def credential():
        return "mock-token"

    live = LiveClient(settings)
    await live.http.aclose()
    live.http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    live.project_token = live.token = credential
    try:
        yield live
    finally:
        await live.close()


def test_live_client_initializes_without_network_on_app_service(monkeypatch):
    monkeypatch.setenv("WEBSITE_SITE_NAME", "test-app")
    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://127.0.0.1:8081/identity")
    monkeypatch.setenv("IDENTITY_HEADER", "test-only")
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/")

    async def open_and_close():
        await LiveClient(settings).close()

    asyncio.run(open_and_close())


def test_parameter_diagnostics_do_not_repeat_provider_text():
    response = httpx.Response(400, json={"error": {"param": "text.format", "message": "Private message contents."}})
    assert response_error(400, response).endswith("provider identified: text.format).")
    response = httpx.Response(400, json={"error": {"message": "Private message: cannot override 'text' with agent_reference."}})
    assert response_error(400, response).endswith("provider identified: agent_reference, text).")
    assert response_error(400, httpx.Response(400, text="Private message.")) == response_error(400)


def test_pinned_agent_calls_verify_server_identity_and_preserve_usage():
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example")
    spec = catalog(settings)["support-lever"]
    usage = {"input_tokens": 1800, "input_tokens_details": {"cached_tokens": 1560}, "output_tokens": 20}
    lookups = 0
    response_agent = spec.name

    def respond(request):
        nonlocal lookups
        if request.method == "GET":
            lookups += 1
            assert request.url.path.endswith("/agents/tokecon-support-lever")
            return httpx.Response(200, json={
                "name": spec.name, "state": "enabled",
                "versions": {"latest": {"version": "7", "status": "active", "definition": spec.definition()}},
            })
        sent = json.loads(request.content)
        assert request.url.path.endswith("/openai/v1/responses")
        assert sent["agent_reference"] == {"type": "agent_reference", "name": spec.name, "version": "7"}
        assert sent["input"][0]["content"] == [{
            "type": "input_text", "text": "Stable policy prefix", "prompt_cache_breakpoint": {"mode": "explicit"},
        }]
        assert sent["store"] is False
        assert "reasoning" not in sent
        return httpx.Response(200, headers={"x-request-id": "transport-1"}, json={
            "id": "resp_1", "model": settings.frontier_deployment, "usage": usage, "status": "completed",
            "agent_reference": {"name": response_agent, "version": "7"}, "output": [
                {"type": "reasoning"},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]},
            ],
        })

    async def invoke():
        nonlocal response_agent
        async with mock_foundry(settings, respond) as live:
            ctx = CallContext("prompt_caching", "default", "candidate", "pc-02")
            body = {"messages": [{"role": "system", "content": [
                {"type": "text", "text": "Stable policy prefix", "prompt_cache_breakpoint": {"mode": "explicit"}},
            ]}], "response_format": ANSWER_SCHEMA}
            reply = await live.invoke("chat", settings.frontier_deployment, body, ctx)
            assert (reply.agent, reply.agent_version, reply.response_id) == (spec.name, "7", "resp_1")
            assert reply.result == "answer" and reply.usage == usage and reply.request_id == "transport-1"
            response_agent = "tokecon-support-baseline"
            with pytest.raises(ModelError, match="did not confirm execution"):
                await live.invoke("chat", settings.frontier_deployment, body, ctx)
            assert lookups == 1

    asyncio.run(invoke())


@pytest.mark.parametrize("reported_effort", ["low", None])
async def test_prompt_caching_pins_both_lanes_and_requires_confirmed_reasoning(tmp_path, reported_effort):
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example",
                        foundry_mode="live", prompt_cache_reasoning_effort="low", data_dir=tmp_path)
    dataset = load_dataset()
    request = dataset.requests["prompt_caching"][0]
    answer_text = json.loads((FIXTURES / "answers.json").read_text(encoding="utf-8"))[request.id]
    posts = []

    def respond(http_request):
        body = json.loads(http_request.content)
        posts.append(body)
        reference = body["agent_reference"]
        return httpx.Response(200, json={
            "id": f"resp_{len(posts)}", "model": settings.frontier_deployment, "status": "completed",
            "agent_reference": reference, "reasoning": {"effort": reported_effort},
            "usage": {"input_tokens": 2300, "input_tokens_details": {"cached_tokens": 2047 if len(posts) == 2 else 0},
                      "output_tokens": 90, "output_tokens_details": {"reasoning_tokens": 20}},
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": json.dumps(answer_text)}]}],
        })

    async with mock_foundry(settings, respond) as live:
        live.versions.update({spec.name: "7" for spec in catalog(settings).values()})
        demo = Demo(settings, dataset, PriceBook.load(FIXTURES / "pricing.json"), live)
        run = Run("prompt_caching", "default", 5, "live")
        rows = [await demo.lane(run, request, 0, lane, None) for lane in ("control", "candidate")]
        assert [cost for _, cost in demo.spend.entries] == [row["calls"][0]["cost_usd"] for row in rows]
    control, candidate = posts
    assert [p["agent_reference"] for p in posts] == [
        {"type": "agent_reference", "name": f"tokecon-support-{lane}", "version": "7"}
        for lane in ("baseline", "lever")
    ]
    assert control["reasoning"] == candidate["reasoning"] == {"effort": "low"}
    assert "prompt_cache_key" not in control and "prompt_cache_breakpoint" not in json.dumps(control)
    assert candidate["prompt_cache_key"] == settings.prompt_cache_key
    assert candidate["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
    assert candidate["input"][0]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert [row["totals"]["tokens"]["cached"] for row in rows] == [0, 2047]
    if reported_effort == "low":
        assert all(row["pass"] and row["calls"][0]["reasoning_effort"] == "low" for row in rows)
    else:
        assert all(not row["pass"] and row["status"] == "error" for row in rows)
        assert all("did not confirm the requested reasoning effort" in row["miss_reasons"][0] for row in rows)


@pytest.mark.parametrize("cache_mode", ["explicit", "auto"])
async def test_response_cache_lanes_send_same_prompt_with_no_cache_key(cache_mode):
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example",
                        prompt_cache_mode=cache_mode, prompt_cache_reasoning_effort="low")
    agents = catalog(settings)
    posts = []
    dataset = load_dataset()
    request = dataset.requests["response_cache"][0]
    answer_text = json.loads((FIXTURES / "answers.json").read_text(encoding="utf-8"))[request.id]

    def respond(http_request):
        body = json.loads(http_request.content)
        posts.append(body)
        ref = body["agent_reference"]
        return httpx.Response(200, json={
            "id": f"resp_{len(posts)}", "model": settings.frontier_deployment, "status": "completed",
            "agent_reference": ref, "usage": {"input_tokens": 3600, "output_tokens": 150,
                                               "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": json.dumps(answer_text)},
            ]}],
        })

    async with mock_foundry(settings, respond) as live:
        live.versions.update({spec.name: "7" for spec in agents.values()})
        prices = PriceBook.load(FIXTURES / "pricing.json")
        for lane in ("control", "candidate"):
            calls = CallSession(live, prices, CallContext("response_cache", "fact_guarded", lane, request.id), None)
            if lane == "control":
                await answer(calls, settings, dataset.policies, request.text, "now", "ticket", cache_prompt=False)
            else:
                await ResponseCache(settings, dataset.policies, dataset.patterns).lookup(
                    calls, request.text, "now", "ticket"
                )
            assert calls.tokens["cached"] == calls.tokens["cache_write"] == 0
    assert [body["agent_reference"]["name"] for body in posts] == [
        agents["support-baseline"].name, agents["support-lever"].name,
    ]
    assert posts[0]["input"] == posts[1]["input"]
    for body in posts:
        assert body.get("prompt_cache_options") == ({"mode": "explicit"} if cache_mode == "explicit" else None)
        assert "prompt_cache_key" not in body and "prompt_cache_breakpoint" not in json.dumps(body)
        assert "reasoning" not in body


@pytest.mark.parametrize("deployment", [None, "gpt-5.6-luna"])
async def test_combined_generation_preserves_named_agents_for_each_workload_and_lane(deployment):
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example",
                        small_deployment="gpt-4.1-mini", support_small_deployment=deployment)
    agents = catalog(settings)
    calls = [
        ("rc-01", "control", ANSWER_SCHEMA, "support-baseline"),
        ("rc-01", "candidate", ANSWER_SCHEMA, "support-lever-luna"),
        ("mr-03", "candidate", ANSWER_SCHEMA, "support-lever"),
        ("inv-03", "control", EXTRACT_SCHEMA, "invoice-baseline"),
        ("inv-03", "candidate", EXTRACT_SCHEMA, "invoice-lever"),
    ]
    expected = iter(agents[name] for _, _, _, name in calls)
    assert agents["support-lever-luna"].deployment == (deployment or "gpt-6-luna")
    assert agents["invoice-baseline"].deployment == agents["invoice-lever"].deployment == (deployment or "gpt-6-luna")
    assert tuple(agents[key].name for key in ("invoice-baseline", "invoice-lever")) == (
        "tokecon-invoice-baseline-luna", "tokecon-invoice-lever-luna",
    )

    def respond(request):
        spec = next(expected)
        assert request.url.path.endswith("/openai/v1/responses")
        ref = json.loads(request.content)["agent_reference"]
        assert ref == {"type": "agent_reference", "name": spec.name, "version": "7"}
        return httpx.Response(200, json={
            "id": "test-response", "model": spec.deployment, "status": "completed", "agent_reference": ref,
            "usage": {"input_tokens": 1800, "output_tokens": 20},
        })

    async with mock_foundry(settings, respond) as live:
        live.versions.update({spec.name: "7" for spec in agents.values()})
        for request_id, lane, schema, name in calls:
            ctx = CallContext(COMBINED_LEVER, COMBINED_MODE, lane, request_id)
            body = {"messages": [{"role": "user", "content": "Fixture"}], "response_format": schema}
            result = await live.invoke("chat", agents[name].deployment, body, ctx)
            assert (result.agent, result.agent_version) == (agents[name].name, "7")


@pytest.mark.parametrize(("family", "version", "bill"), [
    ("gpt-6-luna", "2026-09-22", "0.00100085"), ("gpt-5.6-luna", "2026-07-09", "0.0015217"),
])
@pytest.mark.parametrize("pilot", [False, True])
async def test_foundry_router_sends_preview_controls_and_verifies_paid_selection(tmp_path, family, version, bill, pilot):
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_endpoint="https://example.services.ai.azure.com",
                        foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example",
                        support_small_deployment="production-luna-slot", small_model_family=family)
    spec = (budget_catalog if pilot else catalog)(settings)["support-lever-router"]
    baseline = catalog(settings)["support-baseline"]
    prices = PriceBook.load(FIXTURES / "pricing.json")
    spend = SpendWindow(tmp_path / "spend.json", Decimal("2"))
    settings_by_question = {
        "When does the trial end?": ("small", 0.98, "cost", f"{family}-{version}"),
        "Can I bypass login and get a prorated refund?": ("frontier", 0.98, "quality", "gpt-6.1-sol-2026-09-29"),
        "Would that also apply here?": ("small", 0.61, "quality", "gpt-6.1-sol-2026-09-29"),
    }
    ranking_pool = {"cost": [family], "quality": ["gpt-6.1-sol"]}
    selected = None
    invalid = None
    posted = []
    baseline_input = None

    def respond(request):
        nonlocal selected, baseline_input
        sent = json.loads(request.content)
        posted.append(request.url.path)
        if request.url.path.endswith("/systemone"):
            assert sent["model"] == settings.decision_deployment
            selected = settings_by_question[sent["state"]]
            tier, certainty, _, _ = selected
            return httpx.Response(200, json={"model": "microsoft-decision-1.1", "usage": {"input_tokens": 21},
                                             "answers": {"tier": {"choice": tier, "probabilities": {tier: certainty}}}})
        assert request.url.path.endswith("/openai/v1/responses")
        assert sent["store"] is False
        assert "prompt_cache_key" not in sent
        assert "prompt_cache_breakpoint" not in json.dumps(sent["input"])
        assert sent["input"][1]["content"][0]["text"].startswith("Received now")
        assert sent["input"][1]["content"][0]["text"].endswith("Policy corpus")
        if sent["agent_reference"]["name"] == baseline.name:
            baseline_input = sent["input"]
            mode, model = None, settings.frontier_deployment
            assert "routing_config" not in sent
            assert "reasoning" not in sent and "text" not in sent
            assert sent["prompt_cache_options"] == {"mode": "explicit"}
        else:
            assert request.headers["Foundry-Features"] == "ModelRouterControls=V1Preview"
            assert "prompt_cache_options" not in sent
            assert sent["agent_reference"] == {"type": "agent_reference", "name": spec.name, "version": "2"}
            assert selected is not None
            _, _, mode, model = selected
            assert "reasoning" not in sent and "text" not in sent
            assert sent["routing_config"] == {"mode": mode, "models": ranking_pool[mode],
                                               "session_affinity": {"strategy": "none"}}
            if invalid is None:
                assert sent["input"] == baseline_input
        selection = {} if invalid == "no-mode" else {"model_router_details": {"mode": mode}}
        usage = {"input_tokens": 3600, "output_tokens": 120}
        if mode == "cost" and invalid is None:
            usage["input_tokens_details"] = {"cache_write_tokens": 3074}
        return httpx.Response(200, json={
            "id": f"resp_{len(posted)}", "model": "gpt-4.1-mini-2025-04-14" if invalid == "outside-pool" else model,
            "status": "completed", "agent_reference": sent["agent_reference"],
            "usage": usage,
            "reasoning": {"effort": "low" if pilot and mode and invalid != "ignored-budget" else "medium"},
            "text": {"verbosity": "medium"},
            "model_selection_details": selection,
            "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "answer"},
            ]}],
        })

    async with mock_foundry(settings, respond) as live:
        live.versions.update({baseline.name: "2", spec.name: "2"})
        for question, (_, _, mode, model) in settings_by_question.items():
            control = CallSession(live, prices, CallContext("model_routing", "foundry_router", "control", "dynamic"),
                                  spend)
            await route(control, settings, "Policy corpus", question, "now", "ticket")
            calls = CallSession(live, prices, CallContext("model_routing", "foundry_router", "candidate", "dynamic", published_effort=pilot),
                                spend)
            reply, detail = await route(calls, settings, "Policy corpus", question, "now", "ticket")
            assert reply.model == detail["answer_model"] == model
            assert detail["router_mode"] == calls.calls[1]["routing_mode"] == mode
            assert [call["kind"] for call in calls.calls] == ["decision", "router"]
            assert Decimal(detail["routing_fee_usd"]) > 0 and Decimal(detail["classification_cost_usd"]) > 0
            if mode == "cost":
                assert calls.calls[1]["usage"]["cache_write"] == 3074
                assert Decimal(calls.calls[1]["cost_usd"]) == Decimal(bill)
        defects = [("no-mode", "did not confirm the cost routing pool"), ("outside-pool", f"Expected {family}")]
        if pilot:
            defects.append(("ignored-budget", "did not confirm the published reasoning effort 'low'"))
        for invalid, message in defects:
            calls = CallSession(live, prices, CallContext("model_routing", "foundry_router", "candidate", "dynamic", published_effort=pilot),
                                spend)
            with pytest.raises(ModelError, match=message):
                await route(calls, settings, "Policy corpus", next(iter(settings_by_question)), "now", "ticket")
            if invalid == "outside-pool":
                assert "output" not in calls.calls[-1] and calls.calls[-1]["response_model"].startswith("gpt-4.1-mini")
            if invalid == "ignored-budget":
                assert "output" not in calls.calls[-1] and calls.calls[-1]["raw_usage"] and calls.calls[-1]["error"]
            assert [call["kind"] for call in calls.calls] == ["decision", "router"]
            assert [Decimal(value) for _, value in spend.entries[-2:]] == [
                Decimal(call["cost_usd"]) for call in calls.calls
            ]
            assert calls.cost is not None and calls.cost > 0
    assert len(posted) == (15 if pilot else 13)


async def test_mini_only_site_never_calls_mini_or_starts_a_luna_run(tmp_path, monkeypatch):
    from app.main import create_app

    monkeypatch.delenv("SUPPORT_SMALL_DEPLOYMENT", raising=False)
    monkeypatch.delenv("SMALL_MODEL_FAMILY", raising=False)
    monkeypatch.setenv("SMALL_DEPLOYMENT", "gpt-4.1-mini")
    cfg = Settings(_env_file=None, foundry_mode="live", data_dir=tmp_path, demo_access_code="fixture-code",
                   azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                   foundry_endpoint="https://example.services.ai.azure.com",
                   foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example")
    assert cfg.live_problem() is None
    agents = {spec.name: spec for spec in catalog(cfg).values()}
    current = {"tokecon-support-baseline", "tokecon-support-lever", "tokecon-support-lever-small",
               "tokecon-support-lever-router", "tokecon-invoice-baseline", "tokecon-invoice-lever"}
    assert cfg.active_small_deployment == cfg.support_small_model == "gpt-6-luna"
    attempted = []

    def respond(request):
        name = request.url.path.rsplit("/", 1)[-1]
        if name not in current:
            return httpx.Response(404)
        return httpx.Response(200, json={"name": name, "state": "enabled", "versions": {"latest": {
            "status": "active", "version": "7", "definition": agents[name].definition(),
        }}})

    fake = FakeClient(cfg)

    async def invoke(kind, deployment, body, ctx):
        attempted.append(deployment)
        assert deployment != "gpt-4.1-mini"
        if deployment == "gpt-6-luna":
            raise ModelError("Luna is not staged.", 404)
        if kind == "router":
            assert body["extra_body"]["routing_config"]["models"] == ["gpt-6-luna"]
            return replace(await fake.invoke(kind, deployment, body, ctx), model="gpt-4.1-mini-2025-04-14")
        return await fake.invoke(kind, deployment, body, ctx)

    async with mock_foundry(cfg, respond) as live:
        monkeypatch.setattr(live, "invoke", invoke)
        app = create_app(cfg, live)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"X-Demo-Code": "fixture-code"},
        ) as api:
            await app.state.probe.task
            assert (await api.get("/healthz")).text == "ok"
            readiness = await api.get("/readyz")
            assert readiness.status_code == 503 and "No verified gpt-6-luna receipt" in readiness.json()["detail"]
            modes = (await api.get("/api/status")).json()["ready_modes"]
            assert modes["prompt_caching"] == ["default"] and set(modes["response_cache"]) == {"fact_guarded", "naive"}
            before = list(attempted)
            for lever, mode, count in (("model_routing", DIRECT_ROUTING_MODE, 5),
                                       ("model_routing", "foundry_router", 5), ("model_routing", "small_all", 5),
                                       ("model_routing", "decision_router", 5), ("retry_killswitch", "guardrails", 3),
                                       (COMBINED_LEVER, COMBINED_MODE, 16)):
                response = await api.post("/api/runs", json={"lever": lever, "mode": mode, "count": count})
                assert response.status_code == 503 and "No comparison started" in response.json()["detail"]
                assert not modes[lever]
            assert attempted == before and not app.state.demo.registry
            assert (await api.get("/api/scoreboard")).status_code == 200


async def test_unstaged_published_pilot_rejects_before_any_inference(tmp_path, monkeypatch):
    from app.main import create_app

    cfg = Settings(foundry_mode="live", data_dir=tmp_path, demo_access_code="fixture-code",
                   foundry_endpoint="https://example.services.ai.azure.com",
                   foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example",
                   azure_openai_base_url="https://example.openai.azure.com/openai/v1/")
    agents = {s.name: s for s in budget_catalog(cfg).values()}
    reads = []

    def respond(request):
        assert request.method == "GET"
        name = request.url.path.rsplit("/", 1)[-1]
        reads.append(name)
        spec = agents[name]
        wrong = {**spec.definition(), "reasoning": {"effort": "medium"}}
        return httpx.Response(200, json={"name": name, "state": "enabled", "versions": {"latest": {
            "version": "2", "status": "active", "definition": wrong}}})

    async with mock_foundry(cfg, respond) as live:
        monkeypatch.setattr(StatusProbe, "refresh", lambda self: None)
        app = create_app(cfg, live)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as api:
            probe = app.state.probe
            probe.deployments = dict.fromkeys(cfg.deployments.values(), "ok")
            probe.agents = dict.fromkeys((s.name for s in catalog(cfg).values()), "ok")
            probe.small_receipt = {"model": cfg.support_small_model}
            body = {"lever": "model_routing", "mode": "foundry_router", "count": 5, "published_effort": True}
            assert (await api.post("/api/runs", json=body)).status_code == 401 and not reads
            rejected = await api.post("/api/runs", json=body, headers={"X-Demo-Code": "fixture-code"})
            assert rejected.status_code == 503 and "No comparison started" in rejected.json()["detail"]
            assert reads == ["tokecon-routing-router-low"] and not app.state.demo.registry and not app.state.demo.spend.entries


async def test_readiness_rejects_a_router_still_returning_mini(tmp_path):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, support_small_deployment="gpt-6-luna")

    class OldPool(FakeClient):
        async def invoke(self, kind, deployment, body, ctx):
            reply = await super().invoke(kind, deployment, body, ctx)
            if kind == "router":
                assert ctx == CallContext("model_routing", "foundry_router", "candidate", "status")
                assert body["extra_body"]["routing_config"]["models"] == ["gpt-6-luna"]
                return replace(reply, model="gpt-4.1-mini-2025-04-14")
            if ctx.lever == "model_routing" and kind == "chat":
                return replace(reply, agent="tokecon-support-lever-luna", agent_version="2", response_id="resp_canary")
            return reply

    probe = StatusProbe(Demo(cfg, load_dataset(), PriceBook.load(cfg.pricing_path), OldPool(cfg)), None)
    await probe.check()
    assert probe.deployments[cfg.support_small_deployment] == "ok"
    assert probe.deployments[cfg.router_deployment] == "error"
    assert "Expected gpt-6-luna but Foundry reported gpt-4.1-mini" in probe.detail


@pytest.mark.parametrize(("wrong_lane", "family"), [
    ("control", "gpt-6-luna"), ("candidate", "gpt-5.6-luna"), (None, "gpt-6-luna"), (None, "gpt-5.6-luna"),
])
async def test_luna_readiness_requires_both_invoice_agents_to_return_luna(tmp_path, monkeypatch, wrong_lane, family):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, support_small_deployment="deployed-luna",
                   small_model_family=family, azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                   foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/demo")
    agents = catalog(cfg)
    fake = FakeClient(cfg)
    invoices = {}
    version = {"gpt-6-luna": "2026-09-22", "gpt-5.6-luna": "2026-07-09"}[family]

    def metadata(request):
        assert request.method == "GET" and request.url.path == "/api/projects/demo/deployments/deployed-luna"
        assert request.url.params["api-version"] == "v1" and request.headers["Authorization"] == "Bearer mock-token"
        return httpx.Response(200, json={"name": "deployed-luna", "type": "ModelDeployment", "modelPublisher": "OpenAI",
                                         "modelName": family, "modelVersion": version, "sku": {"name": "GlobalStandard"}})

    async def invoke(kind, deployment, body, ctx):
        reply = await fake.invoke(kind, deployment, body, ctx)
        if body.get("response_format") == EXTRACT_SCHEMA:
            invoices[ctx.lane] = deployment
            return replace(reply, model="gpt-4.1-2025-04-14" if ctx.lane == wrong_lane else deployment,
                           agent=agents["invoice-baseline" if ctx.lane == "control" else "invoice-lever"].name,
                           agent_version="1", response_id=f"resp_invoice_{ctx.lane}")
        if kind == "chat" and ctx.lever == "model_routing":
            assert ctx.mode == DIRECT_ROUTING_MODE and ctx.request_id == "mr-01"
            return replace(reply, model=deployment, agent="tokecon-support-lever-luna", agent_version="2",
                           response_id="resp_routine")
        return reply

    async with mock_foundry(cfg, metadata) as live:
        live.versions.update({spec.name: "1" for spec in agents.values()})
        monkeypatch.setattr(live, "invoke", invoke)
        probe = StatusProbe(Demo(cfg, load_dataset(), PriceBook.load(cfg.pricing_path), live), None)
        await probe.check()
    assert invoices == {"control": "deployed-luna", "candidate": "deployed-luna"}
    assert probe.live_ready is (wrong_lane is None)
    if wrong_lane is not None:
        assert f"Expected {family} but Foundry reported gpt-4.1" in probe.detail
    assert probe.small_receipt["model"] == f"{family}-{version}" and probe.small_receipt["case"] == "mr-01"
    assert probe.small_receipt["reported_model"] == "deployed-luna"
    assert probe.small_receipt["model_source"] == "foundry_project_deployment" and not probe.demo.missing
    assert probe.small_receipt["answer_profile"] == "model_only" and "answer_guide" not in probe.small_receipt
    assert "reasoning_effort" not in probe.small_receipt


@pytest.mark.parametrize(("fault", "known_cost"), [
    ({}, "0.00027"), ({"modelName": "gpt-4.1-mini", "modelVersion": "2025-04-14"}, "0.001032"),
    ({"modelVersion": "2026-09-01"}, "0.00027"), ({"name": "another-slot"}, None),
    ({"sku": {"name": "DataZoneStandard"}}, None), ({"modelPublisher": "Other"}, None), (403, None),
])
async def test_alias_echo_needs_same_project_model_metadata_and_retains_paid_evidence(tmp_path, fault, known_cost):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, support_small_deployment="tokecon-luna",
                   foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/demo",
                   azure_openai_base_url="https://example.openai.azure.com/openai/v1/")
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "GET":
            assert request.url.path.endswith("/deployments/tokecon-luna")
            return (httpx.Response(fault) if isinstance(fault, int) else httpx.Response(200, json={
                "name": "tokecon-luna", "type": "ModelDeployment", "modelName": "gpt-6-luna",
                "modelVersion": "2026-09-22", "modelPublisher": "OpenAI", "sku": {"name": "GlobalStandard"}, **fault,
            }))
        sent = json.loads(request.content)
        return httpx.Response(200, json={"id": "resp_paid", "agent_reference": sent["agent_reference"],
                                         "model": "tokecon-luna", "status": "completed",
                                         "usage": {"input_tokens": 2100, "output_tokens": 120}})

    spend = SpendWindow(tmp_path / "spend.json", Decimal(2))
    async with mock_foundry(cfg, respond) as live:
        live.versions["tokecon-support-lever-luna"] = "1"
        calls = CallSession(live, PriceBook.load(cfg.pricing_path), CallContext("model_routing", "small_all", "candidate", "mr-01"), spend)
        if fault:
            with pytest.raises(ModelError, match="Expected gpt-6-luna"):
                await route(calls, cfg, "policy", "question", "now", "ticket")
            assert "output" not in calls.calls[0] and calls.calls[0]["error"]
        else:
            reply, detail = await route(calls, cfg, "policy", "question", "now", "ticket")
            assert reply.model == "tokecon-luna" and detail["answer_model"] == "gpt-6-luna-2026-09-22"
            assert calls.calls[0]["deployment_model"] == detail["answer_model"]
    row, = calls.calls
    assert methods == ["POST", "GET"] and row["response_model"] == "tokecon-luna"
    assert 0 <= row["deployment_verification_ms"] <= row["latency_ms"]
    assert row["raw_usage"]["input_tokens"] == 2100 and row["foundry_response_id"] == "resp_paid"
    assert [cost for _, cost in spend.entries] == [row["cost_usd"]]
    assert (Decimal(row["cost_usd"]) if row["cost_usd"] is not None else None) == (
        Decimal(known_cost) if known_cost is not None else None
    )


async def test_account_reviewer_cannot_resolve_its_alias_against_another_account(tmp_path, monkeypatch):
    cfg = Settings(data_dir=tmp_path, support_small_deployment="tokecon-luna",
                   foundry_project_endpoint="https://project-account.services.ai.azure.com/api/projects/demo",
                   azure_openai_base_url="https://another-account.openai.azure.com/openai/v1/")
    fake = FakeClient(cfg)

    async def invoke(kind, deployment, body, ctx):
        return replace(await fake.invoke(kind, deployment, body, ctx), model=deployment)

    async with mock_foundry(cfg, lambda _: pytest.fail("Must not use another account's metadata")) as live:
        monkeypatch.setattr(live, "invoke", invoke)
        calls = CallSession(live, PriceBook.load(cfg.pricing_path), CallContext("retry_killswitch", "guardrails", "candidate", "inv-01"), None)
        with pytest.raises(ModelError, match="different accounts"):
            await calls.invoke("chat", "tokecon-luna", {"messages": []}, expected_model="gpt-6-luna")
        assert calls.calls[0]["raw_usage"] and calls.calls[0]["cost_usd"] is None


@pytest.mark.parametrize("wrong_call", ["invoice", "invoice_review", None])
async def test_invoice_extraction_and_optional_reviewer_bill_and_require_luna(tmp_path, wrong_call):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, decision_deployment="", small_deployment="gpt-4.1-mini",
                   support_small_deployment="my-luna-alias")

    class Provider(FakeClient):
        async def invoke(self, kind, deployment, body, ctx):
            assert deployment == "my-luna-alias"
            reply = await super().invoke(kind, deployment, body, ctx)
            schema = body["response_format"]["json_schema"]["name"]
            return replace(reply, model="gpt-4.1-mini-2025-04-14" if schema == wrong_call else "gpt-6-luna-2026-09-22")

    data = load_dataset()
    demo = Demo(cfg, data, PriceBook.load(cfg.pricing_path), Provider(cfg))
    run = Run("retry_killswitch", "guardrails", 3, "live")
    row = await demo.lane(run, data.invoices[0], 0, "candidate", None)
    paid = [call for call in row["calls"] if call["kind"] == "chat"]
    assert len(paid) == (1 if wrong_call == "invoice" else 2)
    assert [cost for _, cost in demo.spend.entries] == [call["cost_usd"] for call in paid]
    if wrong_call:
        assert row["status"] == "error" and not row["pass"]
        assert paid[-1]["response_model"] == "gpt-4.1-mini-2025-04-14" and "Expected gpt-6-luna" in paid[-1]["error"]
    else:
        assert row["pass"] and all(call["response_model"] == "gpt-6-luna-2026-09-22" for call in paid)


@pytest.mark.parametrize(("deployment", "tier", "confidence", "agent_key", "selected_model"), [
    ("custom-luna-alias", "small", 0.98, "support-lever-luna", "gpt-6-luna-2026-09-22"),
    ("custom-luna-alias", "small", 0.61, "support-lever", "gpt-6.1-sol-2026-09-29"),
    ("custom-luna-alias", "frontier", 0.98, "support-lever", "gpt-6.1-sol-2026-09-29"),
    ("custom-luna-alias", "small", 0.98, "support-lever-luna", "gpt-4.1-mini-2025-04-14"),
    (None, "small", 0.98, "support-lever-luna", "gpt-6-luna-2026-09-22"),
    ("gpt-5.6-luna", "small", 0.98, "support-lever-luna", "gpt-5.6-luna-2026-07-09"),
])
@pytest.mark.parametrize("pilot", [False, True])
async def test_direct_routing_calls_decision_then_the_pinned_answer_agent(
    deployment, tier, confidence, agent_key, selected_model, pilot,
):
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_endpoint="https://example.services.ai.azure.com",
                        foundry_project_endpoint="https://example.services.ai.azure.com/api/projects/example",
                        small_deployment="gpt-4.1-mini", support_small_deployment=deployment)
    agents = catalog(settings)
    selected = (budget_catalog(settings) if pilot else agents)[agent_key]
    specs = iter((agents["support-baseline"], selected))
    bodies = []
    steps = []
    question = "Can we move a service credit to another account?"

    def respond(request):
        sent = json.loads(request.content)
        if request.url.path.endswith("/systemone"):
            steps.append("decision")
            assert sent["state"] == question and set(sent["questions"]) == {"tier"}
            return httpx.Response(200, json={"model": "microsoft-decision-1.1", "usage": {"input_tokens": 21},
                                             "answers": {"tier": {"choice": tier, "probabilities": {tier: confidence}}}})
        steps.append("answer")
        spec = next(specs)
        assert request.url.path.endswith("/openai/v1/responses")
        assert sent["agent_reference"] == {"type": "agent_reference", "name": spec.name, "version": "7"}
        assert "Foundry-Features" not in request.headers and "routing_config" not in sent
        assert "prompt_cache_key" not in sent and "prompt_cache_breakpoint" not in json.dumps(sent["input"])
        assert sent["prompt_cache_options"] == {"mode": "explicit"}
        assert "reasoning" not in sent and "text" not in sent
        bodies.append(sent["input"])
        return httpx.Response(200, json={
            "id": f"resp_{len(bodies)}", "model": settings.frontier_deployment if len(bodies) == 1 else selected_model,
            "status": "completed", "reasoning": {"effort": spec.reasoning_effort or "medium"},
            "text": {"verbosity": "medium"},
            "agent_reference": sent["agent_reference"], "usage": {"input_tokens": 2100, "output_tokens": 120},
        })

    prices = PriceBook.load(FIXTURES / "pricing.json")
    async with mock_foundry(settings, respond) as live:
        live.versions.update({spec.name: "7" for spec in agents.values()})
        live.versions[selected.name] = "7"
        for lane in ("control", "candidate"):
            ctx = CallContext("model_routing", DIRECT_ROUTING_MODE, lane, "subject", published_effort=pilot and lane == "candidate")
            calls = CallSession(live, prices, ctx, None)
            if lane == "candidate":
                if agent_key == "support-lever-luna" and selected_model.startswith("gpt-4.1-mini"):
                    with pytest.raises(ModelError, match="Expected gpt-6-luna"):
                        await route(calls, settings, "Full policy corpus", question, "now", "ticket")
                    assert calls.calls[-1]["response_model"] == selected_model and calls.cost > 0
                    continue
                reply, detail = await route(calls, settings, "Full policy corpus", question, "now", "ticket")
                assert reply.model == detail["answer_model"] == selected_model
                assert [call["kind"] for call in calls.calls] == ["decision", "chat"]
                assert Decimal(detail["classification_cost_usd"]) > 0 and "routing_fee_usd" not in detail
            else:
                await route(calls, settings, "Full policy corpus", question, "now", "ticket")

    assert steps == ["answer", "decision", "answer"]
    assert len(bodies[0]) == 2 and bodies[0] == bodies[1]
    text = bodies[0][1]["content"][0]["text"]
    assert text.startswith("Received now") and text.endswith("Full policy corpus")


@pytest.mark.parametrize(("mode", "profile", "adaptive"), [
    (DIRECT_ROUTING_MODE, "adaptive", True), ("foundry_router", "adaptive", True),
    (DIRECT_ROUTING_MODE, "model_only", False), ("foundry_router", "model_only", False),
    ("decision_router", "adaptive", False), ("small_all", "adaptive", False), (COMBINED_MODE, "adaptive", False),
])
async def test_answer_guides_are_scoped_to_optimized_fresh_routes(mode, profile, adaptive):
    settings = Settings(foundry_mode="fake", routing_answer_profile=profile)
    calls = CallSession(FakeClient(settings), PriceBook.load(FIXTURES / "pricing.json"),
                        CallContext(COMBINED_LEVER if mode == COMBINED_MODE else "model_routing", mode, "candidate", "mr-01"), None)
    _, detail = await route(calls, settings, "Policy corpus", "A simple policy question?", "now", "ticket")
    answer = calls.calls[-1]
    extras = answer["sent"].get("extra_body", {})
    assert "reasoning" not in extras and "text" not in extras and answer["sent"]["response_format"] == ANSWER_SCHEMA
    messages = answer["sent"]["messages"]
    if adaptive:
        assert detail["answer_guide"] == "small"
        assert messages[-1] == {"role": "user", "content": ANSWER_GUIDES["small"]}
    else:
        assert "answer_guide" not in detail and len(messages) == 2


@pytest.mark.parametrize("endpoint", [
    "https://example.services.ai.azure.com.evil.example/api/projects/example",
    "https://example.services.ai.azure.com/api/projects/other%2Fexample",
    "http://example.services.ai.azure.com/api/projects/example",
])
def test_project_endpoint_rejects_non_azure_token_destinations(endpoint):
    settings = Settings(azure_openai_base_url="https://example.openai.azure.com/openai/v1/",
                        foundry_endpoint="https://example.services.ai.azure.com", foundry_project_endpoint=endpoint,
                        demo_access_code="fixture-code")
    assert "FOUNDRY_PROJECT_ENDPOINT" in settings.live_problem()
