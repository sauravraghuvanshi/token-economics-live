"""Aggregate exact row costs. Incomplete runs never report a percentage or CPA."""

from decimal import Decimal
from typing import Any

from .dataset import COMBINED_LEVER, DIRECT_ROUTING_MODE
from .pricing import percentage, usd
from .usage import Usage

D = Decimal


def lane_kpis(rows: list[dict[str, Any]]) -> dict[str, Any]:
    tokens = Usage().json()
    call_count, accepted, wasted, latency, hits = 0, 0, 0, 0, 0
    priced = True
    total = D(0)
    tiers: dict[str, int] = {}
    models: dict[str, int] = {}
    for row in rows:
        value = row["totals"]["cost_usd"]
        if value is None:
            priced = False
        else:
            total += D(value)
        accepted += int(row["pass"])
        latency += row["totals"]["latency_ms"]
        call_count += sum(call["kind"] in {"chat", "router", "embedding", "decision"} for call in row["calls"])
        detail = row["lever_detail"]
        wasted += detail.get("wasted_tokens", 0)
        hits += int(detail.get("cache_action") == "hit")
        if tier := detail.get("tier"):
            tiers[tier] = tiers.get(tier, 0) + 1
        if model := detail.get("answer_model"):
            models[model] = models.get(model, 0) + 1
        for key in tokens:
            tokens[key] += row["totals"]["tokens"][key]
    cpa = total / accepted if priced and accepted else None
    return {
        "done": len(rows), "accepted": accepted, "cost_usd": usd(total) if priced else None,
        "priced_subtotal_usd": usd(total), "cpa_usd": usd(cpa), "complete": priced, "calls": call_count,
        "tokens": tokens, "cached_share_pct": percentage(tokens["cached"], tokens["prompt"]),
        "wasted_token_share_pct": percentage(wasted, tokens["prompt"] + tokens["completion"]),
        "model_calls": sum(call["kind"] in {"chat", "router"} for row in rows for call in row["calls"]),
        "cache_hits": hits, "route_mix": tiers, "model_mix": models,
        "avg_latency_ms": round(latency / len(rows)) if rows else None,
    }


def kpis(results: list[dict[str, Any]], *, lever: str, mode: str, baseline_stop_requested: bool) -> dict[str, Any]:
    control, candidate = [lane_kpis([r for r in results if r["lane"] == lane])
                          for lane in ("control", "candidate")]
    complete = control["complete"] and candidate["complete"]
    baseline_stopped = any(row["lever_detail"].get("manual_stop") for row in results)
    prompt_cache_activity = False
    cohorts: dict[str, dict[str, dict[str, Any]]] = {}
    if lever == "response_cache" or (lever, mode) == ("model_routing", DIRECT_ROUTING_MODE):
        prompt_cache_activity = any(lane["tokens"][key] for lane in (control, candidate)
                                    for key in ("cached", "cache_write"))
    elif (lever, mode) == ("model_routing", "foundry_router"):
        # The candidate pays all reported router writes; only reuse or a baseline write invalidates the run.
        prompt_cache_activity = bool(control["tokens"]["cached"] or control["tokens"]["cache_write"]
                                     or candidate["tokens"]["cached"])
    elif lever == COMBINED_LEVER:
        for cohort in ("support", "invoices"):
            group = cohorts[cohort] = {}
            for lane in ("control", "candidate"):
                rows = [r for r in results if r["cohort"] == cohort and r["lane"] == lane]
                group[lane] = lane_kpis(rows)
                if cohort == "invoices":
                    group[lane]["handoffs"] = sum(row["lever_detail"].get("outcome") == "handoff" for row in rows)
        tokens = cohorts["support"]["control"]["tokens"]
        prompt_cache_activity = bool(tokens["cached"] or tokens["cache_write"])
    savings, change, quality = None, None, None
    if not baseline_stop_requested and not prompt_cache_activity and control["done"] == candidate["done"] > 0:
        quality = (all(group["candidate"]["accepted"] >= group["control"]["accepted"]
                       for group in cohorts.values()) if cohorts else candidate["accepted"] >= control["accepted"])
        if complete:
            a, b = D(control["cost_usd"]), D(candidate["cost_usd"])
            savings = percentage(a - b, a)
            if control["cpa_usd"] is not None and candidate["cpa_usd"] is not None:
                ac, bc = D(control["cpa_usd"]), D(candidate["cpa_usd"])
                change = percentage(bc - ac, ac)
    return {
        "control": control, "candidate": candidate, "savings_pct": savings, "cpa_change_pct": change,
        "complete": complete, "baseline_stopped": baseline_stopped, "baseline_stop_requested": baseline_stop_requested,
        "prompt_cache_activity": prompt_cache_activity,
        "signal": {"quality_holds": quality, "keep": quality and D(change) < 0 if change is not None else None},
        **({"cohorts": cohorts} if cohorts else {}),
    }
