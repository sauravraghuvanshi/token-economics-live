import json
from uuid import uuid4

from app.dataset import COMBINED_LEVER, COMBINED_MODE, DIRECT_ROUTING_MODE, WORKLOAD_VERSION
from app.presenter import benchmark_keys, evidence, lever_benchmark, representative, run_benchmark
from app.pricing import PriceBook
from app.recordings import Recordings
from app.runs import TABS
from app.settings import Settings

SIGNATURES = dict.fromkeys((*TABS, COMBINED_LEVER), "current")


def measurement(number, change="-20", *, reads=None, source="live", **summary):
    return {
        "run_id": f"run-{number}", "lever": "prompt_caching", "mode": "default", "count": 10,
        "workload_version": WORKLOAD_VERSION, "first_input_reads": [False, True] if reads is None else reads,
        "prices_verified": True, "source": source, "results_source": source, "earlier_policy": False,
        "summary": {"complete": True, "signal": {"quality_holds": True, "keep": float(change) < 0}, "baseline_stop_requested": False,
                    "prompt_cache_activity": False, "cpa_change_pct": change, **summary},
    }


def test_representative_uses_an_observed_median_run_and_does_not_mix_cache_states():
    newest, cold, middle, old = (measurement(4, "-49"), measurement(3, "-90", reads=[False, False]),
                                  measurement(2, "-27"), measurement(1, "-13"))
    selected = representative([newest, cold, middle, old])
    assert selected["result"] == middle and selected["samples"] == 3
    assert selected["median_change_pct"] == "-27"

    miss = measurement(0, "-60", signal={"quality_holds": False})
    assert representative([newest, middle, miss])["result"] is None
    unpriced = {**middle, "prices_verified": False}
    assert representative([newest, unpriced])["result"] is None


def test_best_strategy_uses_matched_unit_cost_and_does_not_promote_quality_loss():
    def invoice(number, mode, change, **summary):
        return {**measurement(number, change, **summary), "lever": "retry_killswitch", "mode": mode, "count": 6}

    guardrails = invoice(5, "guardrails", "-22")
    tight = invoice(3, "tight", "-30")
    miss = invoice(4, "no_retries", "-75", signal={"quality_holds": False, "keep": False})
    cold = {**invoice(2, "tight", "-80"), "first_input_reads": [False, False]}
    selected = lever_benchmark("retry_killswitch", "guardrails", 6, [guardrails, miss, tight, cold], [])
    assert selected["best"] and selected["mode"] == "tight" and selected["result"] == tight
    assert selected["samples"] == 1


def test_tied_strategies_and_saved_runs_are_current_outcomes_not_best():
    first = measurement(2, "-10")
    second = {**measurement(1, "-10"), "mode": "other"}
    smaller = {**measurement(3, "-90"), "count": 5}
    tied = lever_benchmark("prompt_caching", "default", 10, [smaller, first, second], [])
    assert not tied["best"] and tied["result"] == first and tied["reason"] == "Two strategies tied."
    saved = {**smaller, "source": "replay"}
    previous = lever_benchmark("prompt_caching", "default", 10, [], [saved])
    assert not previous["best"] and previous["result"] == saved and previous["count"] == 5


def test_routing_baselines_are_not_ranked_against_each_other():
    guided = {**measurement(2, "-8"), "lever": "model_routing", "mode": "foundry_router"}
    shared = {**measurement(1, "-80"), "lever": "model_routing", "mode": "decision_router"}
    selected = lever_benchmark("model_routing", "foundry_router", 10, [guided, shared], [])
    assert selected["best"] and selected["result"] == guided


def test_live_routing_prefers_direct_dispatch_without_relabeling_guided_history(tmp_path):
    store = Recordings(Settings(foundry_mode="live", data_dir=tmp_path))
    guided = {**measurement(1, "-40", reads=[False, False]), "lever": "model_routing", "mode": "foundry_router",
              "benchmark": "current", "started_at": "2026-12-07T10:00:00Z"}
    store.add_demo_run(guided)
    live = evidence(store, TABS, SIGNATURES, 16)
    assert (live["benchmarks"][1]["mode"], live["benchmarks"][1]["result"]) == (DIRECT_ROUTING_MODE, None)
    assert live["history"] == [guided]

    offline = Recordings(Settings(replay_only=True, data_dir=tmp_path))
    saved = evidence(offline, TABS, SIGNATURES, 16)["benchmarks"][1]
    assert saved["mode"] == "foundry_router" and saved["result"]["source"] == "replay"

    direct = {**guided, **measurement(2, "-20", reads=[False, False]), "lever": "model_routing",
              "mode": DIRECT_ROUTING_MODE, "started_at": "2026-12-07T11:00:00Z"}
    store.add_demo_run(direct)
    live = evidence(store, TABS, SIGNATURES, 16)
    assert live["benchmarks"][1]["result"] == direct and live["benchmarks"][1]["samples"] == 1
    assert live["history"] == [direct, guided]


def test_history_preserves_prior_completed_runs_and_deduplicates(tmp_path):
    store = Recordings(Settings(data_dir=tmp_path))
    fake = measurement(1, source="fake")
    other_size = {**measurement(2), "count": 5}
    store.add_demo_run(fake)
    store.add_demo_run(other_size)
    for i in range(3, 10):
        store.add_demo_run(measurement(i))
    store.add_demo_run(measurement(9))
    assert store.demo_history() == [*(measurement(i) for i in range(9, 2, -1)), other_size, fake]
    assert store.scoreboard() == []


def test_live_history_does_not_promote_playback_or_synthetic_rows(tmp_path):
    store = Recordings(Settings(foundry_mode="live", data_dir=tmp_path))
    base = {"started_at": "2026-12-07T10:00:00Z", "benchmark": "current"}
    measured = {**measurement(1), **base, "lever": "retry_killswitch", "mode": "guardrails", "count": 6}
    replay = {**measurement(2), **base, "source": "replay"}
    fake = {**measurement(3, source="fake"), **base}
    previous = {**measurement(4), **base, "benchmark": "previous"}
    for row in (previous, measured, replay, fake):
        store.add_demo_run(row)

    for lever, mode, count in (("response_cache", "naive", 10), ("retry_killswitch", "tight", 6),
                               (COMBINED_LEVER, COMBINED_MODE, 16)):
        store.save({**measurement(5), **base, "schema": 1, "lever": lever, "mode": mode, "count": count,
                    "events": [{"event": "run_started", "data": {"run_id": f"saved-{lever}"}},
                               {"event": "run_completed"}]})
        assert store.read(lever, mode)["source"] == "live"

    live = evidence(store, TABS, SIGNATURES, 16)
    assert live["history"] == [measured, previous]
    assert [row["result"] for row in live["benchmarks"]] == [None, None, None, measured]
    assert live["combined_recording_available"] and live["combined_result"]["source"] == "replay"
    assert store.demo_history() == [fake, replay, measured, previous]

    offline = Recordings(Settings(replay_only=True, data_dir=tmp_path))
    recorded = evidence(offline, TABS, SIGNATURES, 16)["history"]
    assert {row["mode"] for row in recorded if row["lever"] == "response_cache"} >= {"naive"}
    assert any(row["mode"] == "tight" for row in recorded)
    assert all(row["source"] == "replay" and row["results_source"] == "live" for row in recorded)


def test_history_excludes_only_the_configured_id_without_editing_evidence(tmp_path, monkeypatch):
    excluded_id, neighbor_id = str(uuid4()), str(uuid4())
    store = Recordings(Settings(foundry_mode="live", data_dir=tmp_path))
    base = {"started_at": "2026-12-07T10:00:00Z", "benchmark": "current"}
    neighbor = {**measurement(1), **base, "run_id": neighbor_id}
    excluded = {**measurement(2), **base, "run_id": excluded_id}
    store.add_demo_run(neighbor)
    store.add_demo_run(excluded)
    before = evidence(store, TABS, SIGNATURES, 16)

    monkeypatch.setenv("DEMO_HIDDEN_HISTORY_RUN_IDS", json.dumps([excluded_id]))
    filtered = Recordings(Settings(foundry_mode="live", data_dir=tmp_path))
    assert evidence(filtered, TABS, SIGNATURES, 16) == {**before, "history": [neighbor]}
    assert filtered.demo_history() == [excluded, neighbor]


def test_history_shows_five_newest_visible_rows_per_lever_without_capping_headlines(tmp_path, monkeypatch):
    rows = []
    for lever, modes in (("prompt_caching", ("default",)), ("model_routing", (DIRECT_ROUTING_MODE, "foundry_router"))):
        rows.extend({**measurement(n), "run_id": str(uuid4()), "lever": lever, "mode": modes[n % len(modes)],
                     "started_at": f"2026-12-07T10:0{n}:00Z", "count": 5 if n else 10, "benchmark": "current"}
                    for n in range(7))
    monkeypatch.setenv("DEMO_HIDDEN_HISTORY_RUN_IDS", json.dumps([rows[6]["run_id"]]))
    store = Recordings(Settings(foundry_mode="live", data_dir=tmp_path))
    for row in reversed(rows):
        store.add_demo_run(row)

    result = evidence(store, TABS, SIGNATURES, 16)
    for lever, expected in (("prompt_caching", rows[1:6]), ("model_routing", rows[9:14])):
        assert [r for r in result["history"] if r["lever"] == lever] == list(reversed(expected))
    assert [r["result"] for r in result["benchmarks"][:2]] == [rows[0], rows[7]]
    assert store.demo_history() == rows


def test_low_reasoning_restarts_only_the_prompt_caching_benchmark(tmp_path):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, prompt_cache_reasoning_effort="low")
    store = Recordings(cfg)
    prices = PriceBook.load(cfg.pricing_path)
    signatures = benchmark_keys(cfg, prices)
    old = benchmark_keys(cfg.model_copy(update={"prompt_cache_reasoning_effort": "default"}), prices)
    base = {"started_at": "2026-12-07T10:00:00Z", "benchmark": old["prompt_caching"]}
    old_cache = {**measurement(1), **base}
    new_cache = {**measurement(2), **base, "started_at": "2026-12-07T10:01:00Z",
                 "benchmark": signatures["prompt_caching"]}
    routing = {**measurement(3), **base, "lever": "model_routing", "mode": DIRECT_ROUTING_MODE,
               "benchmark": run_benchmark(old, "model_routing", DIRECT_ROUTING_MODE)}
    for row in (old_cache, new_cache, routing):
        store.add_demo_run(row)

    updated = evidence(store, TABS, signatures, 16)
    assert updated["history"] == [new_cache, routing, old_cache]
    prompt, route, *_ = updated["benchmarks"]
    assert (prompt["result"], prompt["samples"]) == (new_cache, 1)
    assert (route["result"], route["samples"]) == (routing, 1)


def test_luna_cutover_preserves_history_and_nonrouting_headlines(tmp_path):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path, support_small_deployment="gpt-6-luna")
    store = Recordings(cfg)
    prices = PriceBook.load(cfg.pricing_path)
    signatures = benchmark_keys(cfg, prices)
    previous = signatures["response_cache"]  # Pre-cutover runs shared this key across all levers.
    alternative = benchmark_keys(Settings(support_small_deployment="gpt-5.6-luna"), prices)
    assert all(signatures[k] == alternative[k] for k in ("prompt_caching", "response_cache"))
    assert all(signatures[k] not in {alternative[k], previous} for k in ("model_routing", "retry_killswitch", COMBINED_LEVER))
    base = {"started_at": "2026-12-07T10:00:00Z", "benchmark": previous}
    prompt = {**measurement(1), **base}
    mini = {**measurement(2), **base, "lever": "model_routing", "mode": DIRECT_ROUTING_MODE}
    for row in (prompt, mini):
        store.add_demo_run(row)
    combined = {**measurement(3), "schema": 1, "lever": COMBINED_LEVER, "mode": COMBINED_MODE,
                "count": 16, "started_at": base["started_at"],
                "events": [{"event": "run_started", "data": {"run_id": "mini-combined"}},
                           {"event": "run_completed"}]}
    store.save(combined)

    before_run = evidence(store, TABS, signatures, 16)
    assert before_run["history"] == [mini, prompt]
    assert [row["result"] for row in before_run["benchmarks"][:2]] == [prompt, None]
    assert before_run["combined_result"] is None and before_run["combined_recording_available"]
    assert store.read(COMBINED_LEVER, COMBINED_MODE) == combined

    luna = {**mini, "run_id": "luna", "started_at": "2026-12-07T10:01:00Z",
            "benchmark": run_benchmark(signatures, "model_routing", DIRECT_ROUTING_MODE)}
    store.add_demo_run(luna)
    rerun = evidence(store, TABS, signatures, 16)
    routed = rerun["benchmarks"][1]
    assert (routed["result"], routed["samples"]) == (luna, 1)
    assert rerun["history"] == [luna, mini, prompt]


def test_adaptive_routing_preserves_old_measurements_without_ranking_them_as_new(tmp_path):
    cfg = Settings(foundry_mode="live", data_dir=tmp_path)
    prices = PriceBook.load(cfg.pricing_path)
    old = benchmark_keys(cfg.model_copy(update={"routing_answer_profile": "model_only"}), prices)
    new = benchmark_keys(cfg.model_copy(update={"routing_answer_profile": "adaptive"}), prices)
    for mode in (DIRECT_ROUTING_MODE, "foundry_router"):
        assert run_benchmark(old, "model_routing", mode) != run_benchmark(new, "model_routing", mode)
    for mode in ("decision_router", "small_all"):
        assert run_benchmark(old, "model_routing", mode) == run_benchmark(new, "model_routing", mode)
    assert old[COMBINED_LEVER] == new[COMBINED_LEVER]
    store = Recordings(cfg)
    prior = {**measurement(1), "lever": "model_routing", "mode": DIRECT_ROUTING_MODE,
             "started_at": "2026-12-08T10:00:00Z", "benchmark": old["model_routing"]}
    store.add_demo_run(prior)
    after = evidence(store, TABS, new, 16)
    assert after["history"] == [prior] and after["benchmarks"][1]["result"] is None
