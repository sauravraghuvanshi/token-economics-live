"""Comparable measurements for Demo Mode, separate from the Scoreboard."""

import hashlib
import json
from collections import Counter
from decimal import Decimal
from statistics import median
from typing import Any

from .dataset import COMBINED_LEVER, COMBINED_MODE, DIRECT_ROUTING_MODE, WORKLOAD_VERSION
from .levers.model_routing import PROFILE_ROUTING_MODES
from .pricing import PriceBook
from .prompts import ROLE_INSTRUCTIONS
from .recordings import Recordings
from .settings import LEGACY_SMALL_MODEL, LUNA_MODELS, MAX_DOCUMENT_RETRIES, Settings

BENCHMARK_MODES = {
    "prompt_caching": "default",
    "model_routing": DIRECT_ROUTING_MODE,
    "response_cache": "fact_guarded",
    "retry_killswitch": "guardrails",
}
HISTORY_LIMIT_PER_LEVER = 5


def benchmark_keys(cfg: Settings, prices: PriceBook) -> dict[str, str]:
    deployments = cfg.deployments
    price_data = prices.model_dump(mode="json")
    price_data["chat_models"] = [entry for entry in price_data["chat_models"]
                                 if entry["key"] not in LUNA_MODELS or entry["key"] == cfg.support_small_model]
    # Keep historical signatures for unchanged levers, including earlier support-only Luna routing.
    legacy = {**deployments, "small": LEGACY_SMALL_MODEL}
    basis = {
        "version": WORKLOAD_VERSION,
        "deployments": legacy,
        "prices": {**price_data, "chat_models": [entry for entry in price_data["chat_models"]
                                                if entry["key"] not in LUNA_MODELS]},
        "support_instructions": ROLE_INSTRUCTIONS,
        "prompt_cache_mode": cfg.prompt_cache_mode, "prompt_cache_key": cfg.prompt_cache_key,
        "decision_min": cfg.decision_confidence_min, "ceiling": cfg.safety_ceiling,
        "attempt_cap": MAX_DOCUMENT_RETRIES + 1, "token_budget": cfg.doc_token_budget,
        "tight_cap": str(cfg.tight_kill_switch_usd), "similarity_min": cfg.naive_similarity_threshold,
    }
    common = hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()
    old_routing = {**legacy, "support_small": cfg.active_small_deployment}
    routing = hashlib.sha256(json.dumps({**basis, "deployments": old_routing, "prices": price_data},
                                        sort_keys=True).encode()).hexdigest()
    invoices = hashlib.sha256(json.dumps({**basis, "deployments": deployments, "prices": price_data,
                                          "invoice_model": cfg.support_small_model}, sort_keys=True).encode()).hexdigest()
    return {
        **dict.fromkeys(BENCHMARK_MODES, common),
        "prompt_caching": f"{common}:reasoning-low" if cfg.prompt_cache_reasoning_effort == "low" else common,
        "model_routing": routing, "retry_killswitch": invoices, COMBINED_LEVER: invoices,
        **({f"model_routing/{mode}": f"{routing}:concise-tier-guides-v1" for mode in PROFILE_ROUTING_MODES}
           if cfg.routing_answer_profile == "adaptive" else {}),
    }


def run_benchmark(signatures: dict[str, str], lever: str, mode: str) -> str:
    return signatures.get(f"{lever}/{mode}", signatures[lever])


def first_input_reads(results: list[dict[str, Any]]) -> list[bool]:
    return [
        next((bool(call["usage"]["cached"]) for row in results if row["lane"] == lane for call in row["calls"]
              if call["kind"] in {"chat", "router"} and call.get("usage")), False)
        for lane in ("control", "candidate")
    ]


def saved_result(recording: dict[str, Any]) -> dict[str, Any]:
    started = recording["events"][0]["data"]
    attempts = (item["data"]["limit"] for item in recording["events"]
                if item["event"] == "attempt_started" and item["data"]["lane"] == "candidate")
    return {
        "run_id": started["run_id"], "lever": recording["lever"], "mode": recording["mode"],
        "count": recording["count"], "summary": recording["summary"],
        "source": "replay", "results_source": recording["source"], "started_at": recording["started_at"],
        "prices_verified": started.get("prices_verified") is True,
        "earlier_policy": max(attempts, default=0) > MAX_DOCUMENT_RETRIES + 1,
        **({"benchmark": recording["benchmark"]} if "benchmark" in recording else {}),
    }


def representative(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {"result": None, "samples": 0, "reason": "No comparable full-size result yet."}
    first = samples[0]
    matched = [row for row in samples if row.get("first_input_reads") == first.get("first_input_reads")][:5]
    checks = [
        (lambda r: not r["summary"]["complete"], "Some calls or prices were missing."),
        (lambda r: r["summary"]["baseline_stop_requested"], "The baseline was stopped in this batch."),
        (lambda r: r["summary"]["prompt_cache_activity"], "Unexpected input-cache activity prevents comparison."),
        (lambda r: r["summary"]["signal"]["quality_holds"] is False, "Quality did not hold in every matched run."),
        (lambda r: r["summary"]["cpa_change_pct"] is None or (r["results_source"] == "live" and not r["prices_verified"]),
         "No verified unit-cost comparison for this batch."),
    ]
    for invalid, reason in checks:
        if any(invalid(row) for row in matched):
            return {"result": None, "samples": len(matched), "reason": reason}
    changes = [Decimal(row["summary"]["cpa_change_pct"]) for row in matched]
    middle = median(changes)
    index = min(range(len(matched)), key=lambda i: abs(changes[i] - middle))
    return {"result": matched[index], "samples": len(matched), "reason": None,
            "median_change_pct": str(middle)}


def lever_benchmark(lever: str, mode: str, count: int, current: list[dict[str, Any]],
                    archived: list[dict[str, Any]]) -> dict[str, Any]:
    matches = [r for r in current if r["lever"] == lever and not r["earlier_policy"]
               and (mode != DIRECT_ROUTING_MODE or r["mode"] == mode)]
    primary = {"lever": lever, "mode": mode, "count": count, "best": False}
    if not matches:
        saved = next((r for r in archived if (r["lever"], r["mode"]) == (lever, mode)
                      and not r["earlier_policy"]), None)
        selected = representative([saved] if saved else [])
        return {**primary, **selected, **({"count": saved["count"], "result": saved} if saved else {})}
    anchor = next((r for r in matches if r["count"] == count), matches[0])
    primary["count"] = anchor["count"]
    # Foundry routing uses fresh inputs; its baseline cannot rank against shared-prefix routing modes.
    matching = [r for r in matches if r["count"] == anchor["count"]
                and r.get("first_input_reads") == anchor.get("first_input_reads")
                and (lever != "model_routing" or (r["mode"] == "foundry_router") == (anchor["mode"] == "foundry_router"))]
    strategies = {option: representative([r for r in matching if r["mode"] == option])
                  for option in dict.fromkeys(r["mode"] for r in matching)}
    winners = sorted((Decimal(sample["median_change_pct"]), option) for option, sample in strategies.items()
                     if sample["result"] and sample["result"]["summary"]["signal"]["keep"] is True
                     and Decimal(sample["median_change_pct"]) < 0)
    if winners and (len(winners) == 1 or winners[0][0] < winners[1][0]):
        best_mode = winners[0][1]
        return {**primary, **strategies[best_mode], "mode": best_mode, "best": True}
    return {**primary, **strategies[anchor["mode"]], "mode": anchor["mode"], "result": anchor,
            "reason": "Two strategies tied." if winners else strategies[anchor["mode"]]["reason"]}


def evidence(recordings: Recordings, tabs: dict[str, dict[str, Any]], signatures: dict[str, str],
             combined_count: int) -> dict[str, Any]:
    cfg = recordings.cfg
    own_source = "fake" if cfg.source == "fake" else "live"
    history = recordings.demo_history()
    live = cfg.source == "live"
    if live:
        history = [r for r in history if r["source"] == r["results_source"] == "live"]
    current = [r for r in history if r["lever"] in signatures
               and r.get("benchmark") == run_benchmark(signatures, r["lever"], r["mode"])
               and r["source"] == own_source]
    modes = {} if live else {key: tuple(tab["modes"]) for key, tab in tabs.items()}
    modes[COMBINED_LEVER] = (COMBINED_MODE,)
    archived = [saved_result(recording) for lever, options in modes.items() for mode in options
                if (recording := recordings.read(lever, mode))]
    if not live:
        tracked = {r["run_id"] for r in history}
        history.extend(r for r in archived if r["run_id"] not in tracked)
    if cfg.replay_only:
        history = [{**r, "source": "replay"} for r in history if r["results_source"] == "live"]
        current = [{**r, "source": "replay"} for r in current]

    preferred = BENCHMARK_MODES
    if cfg.replay_only and not any(r["mode"] == DIRECT_ROUTING_MODE for r in (*current, *archived)):
        preferred = {**preferred, "model_routing": "foundry_router"}
    benchmarks = [lever_benchmark(lever, mode, 6 if lever == "retry_killswitch" else cfg.max_request_count,
                                  current, archived) for lever, mode in preferred.items()]
    history.sort(key=lambda r: r["started_at"], reverse=True)
    latest = next((r for r in [*current, *archived] if r["lever"] == COMBINED_LEVER
                   and r["count"] == combined_count and not r["earlier_policy"]
                   and (not live or (r["results_source"] == "live"
                                     and r.get("benchmark") == signatures[COMBINED_LEVER]))), None)
    recorded = any(r["lever"] == COMBINED_LEVER and r["count"] == combined_count for r in archived)
    hidden = {str(run_id) for run_id in cfg.demo_hidden_history_run_ids}
    counts: Counter[str] = Counter()
    visible = []
    for row in history:
        lever = row["lever"]
        if row["run_id"] not in hidden and counts[lever] < HISTORY_LIMIT_PER_LEVER:
            visible.append(row)
            counts[lever] += 1
    return {"benchmarks": benchmarks, "history": visible, "combined_result": latest,
            "combined_recording_available": recorded}
