import json
import random
from decimal import Decimal

import httpx
import pytest

from app.dataset import load_dataset
from app.pricing import PriceBook
from app.settings import FRONTIER_MODEL, ROOT
from scripts.luna_latency import TEST_AGENT, Bench, BenchError, build_lanes, paired, prompt, sign_test

PROJECT = "https://example.services.ai.azure.com/api/projects/demo"
MODELS = {"tokecon-luna56-test": ("gpt-5.6-luna", "2026-07-09"), "tokecon-luna": ("gpt-6-luna", "2026-09-22"),
          FRONTIER_MODEL: (FRONTIER_MODEL, "2026-09-29")}


class FakeClock:
    def __init__(self):
        self.now = 0

    def __call__(self) -> int:
        self.now += 250_000_000  # Every clock read advances 250 ms.
        return self.now


def bench_for(respond, *, models=MODELS, waits=None):
    lanes = build_lanes(FRONTIER_MODEL, "tokecon-luna", "tokecon-luna56-test", TEST_AGENT)
    specs = {lane.spec.name: lane.spec for lane in lanes}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and "/agents/" in path:
            spec = specs[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"name": spec.name, "state": "enabled", "versions": {"latest": {
                "version": "1", "status": "active", "definition": spec.definition()}}})
        if request.method == "GET" and "/deployments/" in path:
            alias = path.rsplit("/", 1)[1]
            name, version = models[alias]
            return httpx.Response(200, json={"type": "ModelDeployment", "name": alias, "modelPublisher": "OpenAI",
                                             "sku": {"name": "GlobalStandard"}, "modelName": name,
                                             "modelVersion": version})
        return respond(request, specs)

    bench = Bench(httpx.Client(transport=httpx.MockTransport(handler)), PROJECT, lambda: "token",
                  PriceBook.load(ROOT / "config" / "pricing.json"), lanes, max_usd=Decimal("1"),
                  sleep=(waits.append if waits is not None else lambda _: None), clock=FakeClock())
    return bench


def answer(request: httpx.Request, specs, *, effort="none") -> httpx.Response:
    body = json.loads(request.content)
    reference = body["agent_reference"]
    spec = specs[reference["name"]]
    family, version = MODELS[spec.deployment]
    return httpx.Response(200, json={
        "id": "resp_1", "status": "completed", "agent_reference": reference, "model": f"{family}-{version}",
        "reasoning": {"effort": effort if spec.reasoning_effort else "medium"},
        "usage": {"input_tokens": 900, "output_tokens": 80, "output_tokens_details": {"reasoning_tokens": 0}},
        "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": json.dumps(
            {"answer": "See policy.", "policy_ids": [], "needs_escalation": False})}]}]})


def test_preflight_refuses_wrong_model_behind_the_test_alias_before_any_inference():
    posts = []

    def respond(request, specs):
        posts.append(request)
        return httpx.Response(500)

    bench = bench_for(respond, models={**MODELS, "tokecon-luna56-test": ("gpt-6-luna", "2026-09-22")})
    with pytest.raises(BenchError, match="serves gpt-6-luna-2026-09-22, not gpt-5.6-luna-2026-07-09"):
        bench.preflight()
    assert posts == []


def test_throttle_wait_is_counted_but_not_timed():
    data = load_dataset()
    row = next(item for item in data.requests["model_routing"] if item.tier == "small")
    attempts, waits = [], []

    def respond(request, specs):
        attempts.append(request)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        return answer(request, specs)

    bench = bench_for(respond, waits=waits)
    bench.preflight()
    record = bench.call(bench.lanes[0], row, prompt(data.policies, row, "stamp", "ticket"), phase="timed", round=1)
    body = json.loads(attempts[0].content)
    assert body["agent_reference"]["name"] == TEST_AGENT and body["store"] is False
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert waits == [7.0]
    assert (record["throttles"], record["retries"], record["latency_ms"]) == (1, 0, 250)
    assert record["verified_model"] == "gpt-5.6-luna-2026-07-09" and bench.spent > 0


def test_unconfirmed_reasoning_effort_stops_the_run():
    data = load_dataset()
    row = next(item for item in data.requests["model_routing"] if item.tier == "small")
    bench = bench_for(lambda request, specs: answer(request, specs, effort="low"))
    bench.preflight()
    with pytest.raises(BenchError, match="did not confirm the published reasoning effort 'none'"):
        bench.call(bench.lanes[0], row, prompt(data.policies, row, "stamp", "ticket"))


def test_run_pairs_every_lane_on_the_same_question_and_round():
    data = load_dataset()
    questions = [item for item in data.requests["model_routing"] if item.tier == "small"]
    bench = bench_for(answer)
    bench.preflight()
    bench.run(questions, data.policies, 2, random.Random(1), warmup=True, echo=lambda _: None)
    timed = [call for call in bench.calls if call["phase"] == "timed"]
    assert len(timed) == 2 * len(questions) * 3 and len(bench.calls) == len(timed) + 3
    result = paired(bench.calls, "gpt-5.6-luna", "gpt-6-luna")
    assert result is not None and result["pairs"] == 2 * len(questions)


def test_paired_deltas_and_sign_test():
    calls = [{"phase": "timed", "round": 1, "question": "q1", "lane": "a", "latency_ms": 100},
             {"phase": "timed", "round": 1, "question": "q1", "lane": "b", "latency_ms": 150},
             {"phase": "timed", "round": 1, "question": "q2", "lane": "a", "latency_ms": 200},
             {"phase": "timed", "round": 1, "question": "q2", "lane": "b", "latency_ms": 200},
             {"phase": "timed", "round": 1, "question": "q3", "lane": "a", "latency_ms": 90},
             {"phase": "warmup", "round": 0, "question": "q3", "lane": "b", "latency_ms": 10}]
    result = paired(calls, "a", "b")
    assert result is not None
    assert (result["pairs"], result["first_faster"], result["ties"], result["median_delta_ms"]) == (2, 1, 1, -25.0)
    assert sign_test(10, 0) == pytest.approx(2 / 1024)
    assert sign_test(5, 5) == 1.0 and sign_test(0, 0) == 1.0
