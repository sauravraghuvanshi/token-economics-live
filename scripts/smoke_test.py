"""Verify an actual deployed SSE stream, measured costs, and repeated demo outcomes."""

import argparse
import getpass
import json
import os
import re
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from statistics import median

import httpx

from app.agents import ROUTING_BUDGETS, budget_key, catalog, lane_keys
from app.dataset import DIRECT_ROUTING_MODE, WORKLOAD_VERSION, load_dataset
from app.foundry import response_input
from app.guards import save_json
from app.levers.model_routing import ANSWER_GUIDES
from app.pricing import PriceBook
from app.prompts import support_prompt
from app.settings import (
    FRONTIER_MODEL,
    LUNA_MODELS,
    LUNA_VERSIONS,
    SUPPORT_SMALL_MODEL,
    Settings,
    model_family,
)
from app.usage import Usage

MODEL_KINDS = {"chat", "router", "embedding", "decision"}
DATA = load_dataset()
INVOICES = {row.id: row.expected for row in DATA.invoices}
DEVANAGARI = re.compile(r"[\u0900-\u097f]")
ATTEMPT_EVENTS = {"attempt_started", "attempt_checked"}
ROUTING_MODES = (DIRECT_ROUTING_MODE, "foundry_router")
ROUTING_CASES = DATA.requests["model_routing"][:5]


class RoutingInterrupted(RuntimeError):
    def __init__(self, message, rows):
        super().__init__(message)
        self.rows = rows


def events(client, run_id):
    with client.stream("GET", f"/api/runs/{run_id}/events") as response:
        response.raise_for_status()
        if not response.headers["content-type"].startswith("text/event-stream"):
            raise RuntimeError("The events endpoint did not return SSE.")
        name = ""
        for line in response.iter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                yield name, json.loads(line[6:])


def start_run(client, lever, mode, count, *, published_effort=False):
    start = client.post("/api/runs", json={"lever": lever, "mode": mode, "count": count,
                                          **({"published_effort": True} if published_effort else {})})
    start.raise_for_status()
    return start.json()["run_id"]


def validate_run(client, lever, mode, count, source, check_stories, safety_checks, agents=None, safety_ceiling=6,
                 *, support_small_model=SUPPORT_SMALL_MODEL, routing_config=None, run_id=None, routing_profile=None):
    begin = time.monotonic()
    run_id = run_id or start_run(client, lever, mode, count)
    stream = list(events(client, run_id))
    if (routing_config is not None and stream and stream[-1][0] == "run_error" and stream[-1][1].get("fatal")
            and all(b.get("run_id") == run_id for _, b in stream)):
        receipts = [{"request_id": b["request_id"], "lane": b["lane"], "status": b["status"], "pass": b["pass"],
                     "calls": [{k: c.get(k) for k in ("kind", "foundry_agent", "foundry_response_id", "response_model",
                                                      "published_reasoning_effort", "reasoning_effort", "cost_usd",
                                                      "raw_usage", "latency_ms", "error")} for c in b["calls"]]}
                    for event, b in stream if event == "lane_result"]
        raise RoutingInterrupted(stream[-1][1]["message"], receipts)
    if not stream or stream[0][0] != "run_started" or stream[-1][0] != "run_completed":
        raise RuntimeError("Foundry lane event stream did not complete.")
    if stream[0][1]["source"] != source:
        raise RuntimeError(f"Expected {source} data but received {stream[0][1]['source']}.")
    summary = stream[-1][1]["summary"]
    rows = [r for event, r in stream if event == "lane_result"]
    failures: list[str] = []
    if stream[0][1].get("workload_version") != WORKLOAD_VERSION:
        failures.append("The hosted workload is not the expected version.")
    if DEVANAGARI.search(json.dumps(stream, ensure_ascii=False)):
        failures.append("The English demo stream contained Devanagari text.")
    expected_events = ["request_started", "request_started", "lane_result", "lane_result", "kpis"] * count
    if [name for name, _ in stream[1:-1] if name not in ATTEMPT_EVENTS | {"run_error"}] != expected_events:
        failures.append("The stream lost or reordered request, lane, or KPI events.")
    failures.extend(body["message"] for name, body in stream if name == "run_error")
    response_ids = set()
    attempts: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for event, row in stream:
        if event in ATTEMPT_EVENTS:
            attempts.setdefault((row["request_id"], row["lane"]), []).append((event, row["number"]))
        if event != "lane_result":
            continue
        if row["status"] != "ok":
            failures.append(f"{row['request_id']} {row['lane']}: {'; '.join(row['miss_reasons'])}")
        elif any(not call.get("raw_usage") for call in row["calls"]
                 if call["kind"] in MODEL_KINDS):
            failures.append(f"{row['request_id']} {row['lane']}: missing usage.")
        elif row["totals"]["cost_usd"] is None or any(c["cost_usd"] is None for c in row["calls"]):
            failures.append(f"{row['request_id']} {row['lane']}: missing cost.")
        elif Decimal(row["totals"]["cost_usd"]) != sum(Decimal(c["cost_usd"]) for c in row["calls"]):
            failures.append(f"{row['request_id']} {row['lane']}: row cost does not match calls.")
        elif any(value != sum(c["usage"][key] for c in row["calls"]) for key, value in row["totals"]["tokens"].items()):
            failures.append(f"{row['request_id']} {row['lane']}: row tokens do not match call usage.")
        if lever == "retry_killswitch" and any(
            model_family(call.get("deployment_model") or call.get("response_model") or "") != support_small_model for call in row["calls"]
            if call["kind"] == "chat"
        ):
            failures.append(f"{row['request_id']} {row['lane']}: invoice receipt did not confirm {support_small_model}.")
        if source == "live":
            for call in row["calls"]:
                if call["kind"] not in {"chat", "router"}:
                    continue
                agent = call.get("foundry_agent")
                version = call.get("foundry_agent_version")
                response_id = call.get("foundry_response_id")
                if (agent not in (agents or {}).get(row["lane"], []) or not version
                        or not response_id or response_id in response_ids):
                    failures.append(f"{row['request_id']} {row['lane']}: unverified Foundry agent execution.")
                response_ids.add(response_id)
        if lever == "retry_killswitch":
            chain = row["lever_detail"].get("attempts", [])
            expected_progress = [(name, step["number"]) for step in chain
                                 for name in ("attempt_started", "attempt_checked")]
            if not chain or attempts.pop((row["request_id"], row["lane"]), []) != expected_progress:
                failures.append(f"{row['request_id']} {row['lane']}: missing or out-of-order attempt progress.")
        if lever == "retry_killswitch" and row["pass"]:
            expected = INVOICES[row["request_id"]]
            output = row["lever_detail"].get("output") or {}
            if (output.get("currency") != expected.currency or output.get("total") != expected.total
                    or output.get("gstin") != expected.gstin):
                failures.append(f"{row['request_id']} {row['lane']}: accepted invoice contains incorrect fields.")
    for lane in ("control", "candidate"):
        results = [r for r in rows if r["lane"] == lane]
        if [r["idx"] for r in results] != list(range(1, count + 1)):
            failures.append(f"{lane} lost or reordered a lane event.")
        else:
            final = summary[lane]
            if final["accepted"] != sum(r["pass"] for r in results):
                failures.append(f"{lane} accepted count does not match the row grades.")
            if final["calls"] != sum(c["kind"] in MODEL_KINDS for r in results for c in r["calls"]):
                failures.append(f"{lane} paid call count does not match rows.")
            if any(value != sum(r["totals"]["tokens"][key] for r in results)
                   for key, value in final["tokens"].items()):
                failures.append(f"{lane} total tokens do not match rows.")
            if summary["complete"] and all(r["totals"]["cost_usd"] is not None for r in results):
                if Decimal(final["cost_usd"]) != sum(Decimal(r["totals"]["cost_usd"]) for r in results):
                    failures.append(f"{lane} total does not match rows.")
    if not summary["complete"] or summary.get("baseline_stop_requested") or attempts:
        failures.append("The run has incomplete totals, an unexpected stop, or late attempt events.")
    signal = {
        f"{r['request_id']}/{r['lane']}": {
            "accepted": r["pass"], "buckets": r["totals"]["tokens"], "model": [
                c.get("response_model") for c in r["calls"] if c.get("response_model")],
            "agents": [c["foundry_agent"] for c in r["calls"] if c.get("foundry_agent")],
            "agent_versions": [c["foundry_agent_version"] for c in r["calls"] if c.get("foundry_agent_version")],
            "response_ids": [c["foundry_response_id"] for c in r["calls"] if c.get("foundry_response_id")],
            "generation_calls": sum(c["kind"] in {"chat", "router"} for c in r["calls"]),
            "cache_action": r["lever_detail"].get("cache_action"), "wrong_hit": r["lever_detail"].get("wrong_hit"),
            "tier": r["lever_detail"].get("tier"), "similarity": r["lever_detail"].get("similarity"),
            "routing_fee_usd": r["lever_detail"].get("routing_fee_usd"),
            "router_mode": r["lever_detail"].get("router_mode"),
            "answer_model": r["lever_detail"].get("answer_model"),
            "classification_cost_usd": r["lever_detail"].get("classification_cost_usd"),
            "stop": r["lever_detail"].get("stop"), "attempts": len(r["lever_detail"].get("attempts", [])),
            "repeated_attempts": sum(a["repeated"] for a in r["lever_detail"].get("attempts", [])),
            "arithmetic_reconciliations": [a["arithmetic_reconciliation"]
                                           for a in r["lever_detail"].get("attempts", [])
                                           if "arithmetic_reconciliation" in a],
            "subtotals_from_ocr": [a["subtotal_from_ocr"] for a in r["lever_detail"].get("attempts", [])
                                   if "subtotal_from_ocr" in a],
            "cost_usd": r["totals"]["cost_usd"], "miss_reasons": r["miss_reasons"],
        } for r in rows
    }

    def see(key, condition, explanation):
        if key in signal and not condition(signal[key]):
            failures.append(explanation)

    if check_stories:
        control, candidate_summary = summary["control"], summary["candidate"]
        candidate = [r for r in rows if r["lane"] == "candidate"]
        if (lever == "response_cache" or mode == DIRECT_ROUTING_MODE) and summary["prompt_cache_activity"]:
            failures.append("Prompt-cache reads or writes contaminated the isolated comparison.")
        if mode == "foundry_router" and (control["tokens"]["cached"] or control["tokens"]["cache_write"]
                                         or candidate_summary["tokens"]["cached"]):
            failures.append("Prompt-cache reuse or a baseline write contaminated the guided routing comparison.")
        if lever == "response_cache":
            if control["model_calls"] != count or control["cache_hits"] or candidate_summary["model_calls"] >= count:
                failures.append("Only the candidate should skip generation on cache hits.")
            if summary["complete"] and Decimal(candidate_summary["cost_usd"]) >= Decimal(control["cost_usd"]):
                failures.append("The answer cache did not lower measured total inference cost.")
            if any(r["lever_detail"].get("cache_action") == "hit"
                   and any(c["kind"] in {"chat", "router"} for c in r["calls"]) for r in candidate):
                failures.append("A saved answer still triggered generation.")
        if lever != "retry_killswitch" and control["accepted"] != count:
            failures.append("The support baseline did not accept every request.")
        if lever == "model_routing":
            for row in rows:
                tier = row["lever_detail"].get("tier")
                model = row["lever_detail"].get("answer_model", "")
                expected_family = {"small": support_small_model, "frontier": "gpt-6.1-sol"}.get(tier)
                if expected_family is None or model_family(model) != expected_family:
                    failures.append(f"{row['request_id']} {row['lane']}: expected {expected_family}, got {model!r}.")
        if mode in {"default", "foundry_router", "decision_router", DIRECT_ROUTING_MODE, "fact_guarded"}:
            if candidate_summary["accepted"] != count:
                failures.append("The recommended support path did not accept every request.")
            if (routing_config is None and source == "live" and (count == 10 or mode in {"foundry_router", DIRECT_ROUTING_MODE})
                    and summary["complete"]
                    and candidate_summary["cpa_usd"] is not None and control["cpa_usd"] is not None
                    and Decimal(candidate_summary["cpa_usd"]) >= Decimal(control["cpa_usd"])):
                failures.append("The recommended support path did not lower cost per accepted request.")
        if lever == "prompt_caching":
            if summary["candidate"]["tokens"]["cached"] <= summary["control"]["tokens"]["cached"]:
                failures.append("Candidate did not read more cached tokens than the control.")
        elif mode == "foundry_router":
            for r in candidate:
                detail, calls = r["lever_detail"], r["calls"]
                if ([c["kind"] for c in calls] != ["decision", "router"]
                        or not detail.get("routing_fee_usd") or not detail.get("classification_cost_usd")
                        or calls[1].get("routing_mode") != detail.get("router_mode")
                        or not calls[1].get("response_model") or calls[1]["response_model"] != detail.get("answer_model")):
                    failures.append(f"{r['request_id']}: expected a billed classifier and confirmed routed answer.")
            if {r["lever_detail"].get("router_mode") for r in candidate} != {"cost", "quality"}:
                failures.append("The answer workload did not use both routing pools.")
        elif mode in {"decision_router", DIRECT_ROUTING_MODE}:
            for key in ("mr-03/candidate", "mr-05/candidate", "mr-07/candidate", "mr-09/candidate"):
                see(key, lambda r: r["tier"] == "frontier", f"Decision router did not escalate {key}.")
            if not any(r["tier"] == "small" for k, r in signal.items() if k.endswith("/candidate")):
                failures.append("The decision router did not send any request to the small model.")
            if mode == DIRECT_ROUTING_MODE and any(
                [c["kind"] for c in row["calls"]] != (["decision", "chat"] if row["lane"] == "candidate" else ["chat"])
                or row["lever_detail"].get("routing_fee_usd") is not None for row in rows
            ):
                failures.append("Expected direct answer calls with one Decision call only in the candidate lane.")
        elif mode == "small_all":
            if any(r["lever_detail"].get("tier") != "small" for r in candidate):
                failures.append("Small-only mode used a different tier.")
            if (summary["complete"] and Decimal(candidate_summary["cost_usd"]) >= Decimal(control["cost_usd"])):
                failures.append("Small-only mode did not lower total inference cost.")
        elif mode == "fact_guarded":
            for key in ("rc-02/candidate", "rc-05/candidate", "rc-08/candidate", "rc-09/candidate"):
                see(key, lambda r: r["cache_action"] == "hit" and r["accepted"] and not r["generation_calls"],
                    f"Expected a correct hit with no generation: {key}")
            for key in ("rc-03/candidate", "rc-06/candidate"):
                see(key, lambda r: r["cache_action"] == "store" and r["accepted"], f"Expected a correct miss: {key}")
            see("rc-10/candidate", lambda r: r["cache_action"] == "bypass", "Multi-intent request did not bypass.")
        elif mode == "naive":
            for key in ("rc-03/candidate", "rc-06/candidate"):
                see(key, lambda r: r["wrong_hit"], f"Expected a wrong similarity hit: {key}")
            if candidate_summary["accepted"] != count - (1 if count < 6 else 2):
                failures.append("Naive similarity should miss only the changed-fact samples in this batch.")
        elif lever == "retry_killswitch":
            stop, attempts_at_stop = {"guardrails": ("retry limit", 3), "no_retries": ("no retries", 1),
                                      "tight": ("kill switch", 1)}[mode]
            for request_id in ("inv-03", "inv-06"):
                see(f"{request_id}/control", lambda r: r["stop"] == "safety ceiling" and r["attempts"] == safety_ceiling,
                    f"{request_id} control did not reach the safety ceiling.")
                see(f"{request_id}/candidate", lambda r: r["stop"] == stop and not r["accepted"]
                    and r["attempts"] == attempts_at_stop,
                    f"{request_id} candidate did not hand off after {attempts_at_stop} attempt(s) with {mode}.")
            for request_id in ("inv-01", "inv-04"):
                for lane in ("control", "candidate"):
                    see(f"{request_id}/{lane}", lambda r: r["accepted"] and r["attempts"] == 1,
                        f"{request_id} should be accepted on the first attempt in {lane}.")
            for request_id in ("inv-02", "inv-05"):
                see(f"{request_id}/control", lambda r: r["accepted"] and r["attempts"] == 2,
                    f"{request_id} did not recover on the first retry in the baseline.")
                see(f"{request_id}/candidate", lambda r: r["accepted"] == (mode == "guardrails")
                    and r["attempts"] == (2 if mode == "guardrails" else 1),
                    f"{request_id} did not demonstrate the retry trade-off.")
    elapsed = time.monotonic() - begin
    if safety_checks and count == 10 and source == "live" and elapsed >= 90:
        failures.append("Ten-request run exceeded the 90-second dry-run target.")
    if routing_config is not None:
        failures.extend(routing_receipts(stream, rows, summary, signal, run_id, mode, routing_config,
                                        routing_profile or routing_config["routing_answer_profile"]))
    return {"workload_version": stream[0][1].get("workload_version"), "source": source,
            "lever": lever, "mode": mode, "run_id": run_id, "count": count, "summary": summary,
            "elapsed_seconds": round(elapsed, 2), "signals": signal, "failures": failures,
            **({"prices_verified": stream[0][1].get("prices_verified") is True} if routing_config is not None else {})}


def routing_receipts(stream, rows, summary, signals, run_id, mode, config, profile):
    """Verify the actual five paired call chains, not the labels chosen by the router or the UI."""
    failures = []
    started = stream[0][1]
    if summary.get("answer_profile") != profile:
        failures.append("The run summary did not confirm the requested answer profile.")
    if (started.get("source"), started.get("lever"), started.get("mode"), started.get("count"),
        started.get("prices_verified")) != ("live", "model_routing", mode, len(ROUTING_CASES), True):
        failures.append("Missing live, price-verified receipt for the requested routing workload.")
    if any(body.get("run_id") != run_id for _, body in stream):
        failures.append("SSE events do not belong to the submitted run.")
    if summary["prompt_cache_activity"] or summary.get("baseline_stopped") or summary["signal"]["quality_holds"] is not True:
        failures.append("The run reported cache contamination, a stopped baseline, or unconfirmed quality.")
    prices = PriceBook.model_validate(config["pricing"])
    if prices.verified_on is None or not prices.router.verified:
        failures.append("The site has not verified the configured list prices.")
    for lane in ("control", "candidate"):
        results = [r for r in rows if r["lane"] == lane]
        totals = summary[lane]
        if [r["request_id"] for r in results] != [q.id for q in ROUTING_CASES] or totals["done"] != len(ROUTING_CASES):
            failures.append(f"{lane}: did not receive exactly the five scheduled questions in order.")
            continue
        if (totals["cache_hits"] or totals["tokens"]["cached"]
                or (lane == "control" or mode == DIRECT_ROUTING_MODE) and totals["tokens"]["cache_write"]):
            failures.append(f"{lane}: input-cache reuse or an unexpected write.")
        times = [r["totals"]["latency_ms"] for r in results]
        if totals["avg_latency_ms"] != round(sum(times) / len(times)) or not all(times):
            failures.append(f"{lane}: average latency does not reconcile to the measured question times.")
        if (not totals["accepted"] or totals["cpa_usd"] is None or totals["cost_usd"] is None
                or Decimal(totals["cpa_usd"]) != Decimal(totals["cost_usd"]) / totals["accepted"]
                or Decimal(totals["cpa_usd"]) <= 0):
            failures.append(f"{lane}: cost per accepted answer is missing or does not reconcile.")
        models: Counter[str] = Counter()
        for case, row in zip(ROUTING_CASES, results, strict=True):
            key = f"{case.id}/{lane}"
            calls, detail = row["calls"], row["lever_detail"]
            kinds = ["chat"] if lane == "control" else ["decision", "router" if mode == "foundry_router" else "chat"]
            if [c["kind"] for c in calls] != kinds:
                failures.append(f"{key}: incomplete classifier/answer call chain.")
                continue
            answer = calls[-1]
            signals[key]["call_ms"] = [c.get("latency_ms") for c in calls]
            if (any(type(c.get("latency_ms")) is not int or c["latency_ms"] < 0 for c in calls)
                    or sum(c["latency_ms"] for c in calls) != row["totals"]["latency_ms"]):
                failures.append(f"{key}: question latency differs from its full call chain.")
            for call in calls:
                if not call.get("raw_usage") or call.get("cost_usd") is None:
                    continue  # validate_run already marked the missing usage/price.
                usage = Usage.normalise(call["kind"], call["raw_usage"])
                effective = call.get("deployment_model") or call.get("response_model") or ""
                bill = prices.bill(call["kind"], effective, usage)
                if usage.json() != call["usage"] or bill.cost != Decimal(call["cost_usd"]) or call.get("missing_prices"):
                    failures.append(f"{key}: raw usage or list price does not reconcile for {call['kind']}.")
            tier = "frontier" if lane == "control" else case.tier
            family = config["support_small_model"] if tier == "small" else FRONTIER_MODEL
            reported, metadata = answer.get("response_model"), answer.get("deployment_model")
            model = metadata or reported or ""
            if (not reported or detail.get("tier") != tier or detail.get("answer_model") != model
                    or model_family(model) != family or (metadata is not None and not (
                        answer["kind"] == "chat" and family in LUNA_MODELS and reported == answer["deployment"]
                        and reported == config["deployments"]["small"] and metadata == f"{family}-{LUNA_VERSIONS[family]}"))):
                failures.append(f"{key}: answer receipt does not confirm the expected {family}.")
            models[model] += 1
            sent = answer.get("sent") or {}
            messages, _ = support_prompt(DATA.policies, case.text, started["started_at"], f"{run_id[:8]}-{case.id}",
                                         policies_first=False, explicit=False, key="")
            if lane == "candidate" and profile == "adaptive":
                messages.append({"role": "user", "content": ANSWER_GUIDES[tier]})
            if sent.get("input") != response_input(messages):
                failures.append(f"{key}: incorrect full policy/question prompt or tier-specific answer guide.")
            signals[key].update(confirmed_model=model, answer_profile=detail.get("answer_profile"),
                                answer_guide=detail.get("answer_guide"), returned_effort=answer.get("reasoning_effort"),
                                published_effort=answer.get("published_reasoning_effort"),
                                alias_verification_ms=answer.get("deployment_verification_ms"),
                                returned_verbosity=answer.get("verbosity"))
            if "reasoning" in sent or "text" in sent:
                failures.append(f"{key}: the request overrode the published agent's generation settings.")
            if lane == "candidate":
                if detail.get("answer_profile") != profile or detail.get("answer_guide") != (tier if profile == "adaptive" else None):
                    failures.append(f"{key}: incorrect routing profile or answer guide for the actual tier.")
                if profile == "published_effort":
                    name, effort = ROUTING_BUDGETS[budget_key(mode, tier == "small")]
                    if (answer.get("foundry_agent") != name or answer.get("reasoning_effort") != effort
                            or answer.get("published_reasoning_effort") != effort
                            or effort == "none" and answer["usage"]["reasoning"]):
                        failures.append(f"{key}: missing confirmation of the published {effort} reasoning budget on {name}.")
                if (calls[0].get("sent", {}).get("state") != case.text
                        or detail.get("classification_cost_usd") != calls[0]["cost_usd"]):
                    failures.append(f"{key}: expected one priced classification of the original question.")
                if answer["kind"] == "router":
                    fee = next((p["cost_usd"] for p in answer.get("calculation", [])
                                if p["label"] == "router fee (all input)"), None)
                    if (not fee or fee != detail.get("routing_fee_usd")
                            or answer.get("routing_mode") != ("cost" if tier == "small" else "quality")):
                        failures.append(f"{key}: expected the selected pool and its billed router fee.")
        if models != totals["model_mix"]:
            failures.append(f"{lane}: displayed answer-model mix differs from the receipts.")
    return failures


def presenter_session(client):
    """Use the ordinary viewer gate if challenged; never persist or print a browser session."""
    origin = str(client.base_url).rstrip("/")
    check = client.get("/api/config")
    if check.is_redirect or check.status_code == 401:
        from playwright.sync_api import sync_playwright

        from scripts.browser_test import sign_in

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge" if os.name == "nt" else None, headless=False)
            try:
                for cookie in sign_in(browser, origin):
                    client.cookies.set(cookie["name"], cookie["value"], domain=client.base_url.host, path=cookie["path"])
            finally:
                browser.close()
    else:
        check.raise_for_status()
    client.headers.update({"Origin": origin, "Referer": origin + "/"})


def routing_comparison(result):
    if result["source"] != "live" or result["prices_verified"] is not True or result["failures"]:
        return None
    c, a = result["summary"]["control"], result["summary"]["candidate"]
    ms = a["avg_latency_ms"] - c["avg_latency_ms"]
    usd = Decimal(a["cpa_usd"]) - Decimal(c["cpa_usd"])

    def winner(delta):
        return "candidate" if delta < 0 else "baseline" if delta > 0 else "tie"

    return {"latency": winner(ms), "usd_per_accepted": winner(usd), "delta_ms": ms, "delta_cpa_usd": str(usd)}


def routing_summary(runs, rounds):
    by_mode = {}
    for mode in ROUTING_MODES:
        rows = [r for r in runs if r["mode"] == mode]
        verified = [r["comparison"] for r in rows if r.get("comparison")]
        by_mode[mode] = {
            "planned": rounds, "started": sum(bool(r["run_id"]) for r in rows),
            "completed": sum(r["state"] == "completed" for r in rows), "verified": len(verified),
            "candidate_wins_both": sum(v["latency"] == v["usd_per_accepted"] == "candidate" for v in verified),
            **{metric: {who: sum(v[metric] == who for v in verified) for who in ("candidate", "baseline", "tie")}
               for metric in ("latency", "usd_per_accepted")},
            "median_paired_delta_ms": median(v["delta_ms"] for v in verified) if verified else None,
            "median_paired_delta_cpa_usd": str(median(Decimal(v["delta_cpa_usd"]) for v in verified)) if verified else None,
        }
    return by_mode


def routing_suite(client, config, rounds, output, *, published_effort=False):
    count = len(ROUTING_CASES)
    tab = config["tabs"]["model_routing"]
    build = client.get("/static/build.json").raise_for_status().json().get("commit")
    default_profile = config.get("routing_answer_profile")
    profile = "published_effort" if published_effort else default_profile
    expected_names = {m: [ROUTING_BUDGETS[k][0] for k in lane_keys("model_routing", m)["candidate"]] for m in ROUTING_MODES}
    if (not build or config["mode"] != "live" or config["support_small_model"] not in LUNA_MODELS
            or default_profile not in {"model_only", "adaptive"}
            or (published_effort and config.get("routing_budget_agents") != expected_names)
            or not set(ROUTING_MODES).issubset(tab["modes"]) or not tab["min"] <= count <= tab["max"]):
        raise SystemExit("Require a compatible live build with an approved Luna, the requested profile and both routing modes.")
    identity = {"suite": "live-routing-latency-v1", "site": str(client.base_url), "commit": build, "source": "live",
                "workload_version": config["workload_version"], "support_small_model": config["support_small_model"],
                "routing_answer_profile": profile, "rounds": rounds, "count": count}
    report = json.loads(output.read_text(encoding="utf-8")) if output.exists() else {**identity, "runs": []}
    if not isinstance(report, dict) or any(report.get(k) != v for k, v in identity.items()):
        raise SystemExit("Existing report is for a different build, site, workload or plan. Use a new --output.")
    runs = report["runs"]
    slots = {(r["round"], r["mode"]): r for r in runs}
    ids = [r["run_id"] for r in runs if r["run_id"]]
    if (len(slots) != len(runs) or len(set(ids)) != len(ids)
            or any(r["mode"] not in ROUTING_MODES or not 1 <= r["round"] <= rounds or r["count"] != count for r in runs)
            or any(r.get("comparison") != routing_comparison(r) for r in runs if r["state"] == "completed")):
        raise SystemExit("Duplicate or inconsistent samples in the existing report; it was not overwritten.")
    if published_effort and any("partial_receipts" in row for row in runs):
        raise SystemExit("A published-budget run stopped on a provider mismatch. Inspect the retained receipts before spending again.")

    def save():
        report["summary"] = routing_summary(runs, rounds)
        save_json(output, report)

    report["stopped"] = None
    save()  # Check that evidence can be saved before spending.
    plan = ((i, mode) for i in range(1, rounds + 1) for mode in (ROUTING_MODES if i % 2 else ROUTING_MODES[::-1]))
    for number, mode in plan:
        row = slots.get((number, mode))
        if row is not None and row["state"] != "submitted":
            continue  # Never replace a measured, lost, or ambiguous submission.
        if row is None:
            row = {"round": number, "mode": mode, "count": count, "run_id": None, "state": "submission_unknown"}
            runs.append(row)
            save()
        try:
            if row["run_id"] is None:
                run_id = start_run(client, "model_routing", mode, count, published_effort=published_effort)
                if not run_id or run_id in ids:
                    raise RuntimeError("Missing or repeated submission ID.")
                row.update(run_id=run_id, state="submitted")
                ids.append(run_id)
                save()  # A disconnected stream can be re-read by ID without another paid POST.
            agents = tab["agents"][mode]
            if published_effort:
                agents = {**agents, "candidate": expected_names[mode]}
            result = validate_run(client, "model_routing", mode, count, "live", True, True, agents,
                                  support_small_model=config["support_small_model"], routing_config=config,
                                  run_id=row["run_id"], routing_profile=profile)
            comparison = routing_comparison(result)
            row.update(**result, state="completed", comparison=comparison)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if not row["run_id"] and (400 <= status < 500 or status == 503):
                runs.remove(row)  # Explicitly refused; this slot may be submitted in a later budget window.
            elif row["run_id"] and status == 404:
                row.update(state="incomplete", failures=["Run receipt expired; no replacement submitted."])
            report["stopped"] = f"Round {number} {mode}: HTTP {status}. No automatic retry."
            if not row["run_id"] and error.response.headers.get("content-type", "").startswith("application/json"):
                message = error.response.json().get("detail")
                if isinstance(message, str):
                    report["stopped"] += " " + message[:300]
            break
        except RoutingInterrupted as error:
            row.update(state="incomplete", failures=[str(error)], partial_receipts=error.rows)
            report["stopped"] = f"Round {number} {mode}, run {row['run_id']}: {error}"
            break
        except (httpx.RequestError, RuntimeError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            if row["run_id"] and not isinstance(error, httpx.RequestError):
                row.update(state="incomplete", failures=["Incomplete or malformed SSE receipt; not replaced."])
            report["stopped"] = f"Round {number} {mode}, run {row['run_id']}: {type(error).__name__}. No automatic retry."
            break
        save()
        c, a = result["summary"]["control"], result["summary"]["candidate"]
        win = comparison or {"latency": "unverified", "usd_per_accepted": "unverified"}
        print(f"{number} {mode} {row['run_id']} | accepted {c['accepted']}/{count} -> {a['accepted']}/{count} | "
              f"avg ms {c['avg_latency_ms']} -> {a['avg_latency_ms']} ({win['latency']}) | "
              f"USD/accepted {c['cpa_usd']} -> {a['cpa_usd']} ({win['usd_per_accepted']}) | "
              f"candidate models {a['model_mix']}", flush=True)
        for problem in result["failures"]:
            print(f"  {problem}", flush=True)
    save()
    if report["stopped"]:
        print(report["stopped"], flush=True)
    print(f"Live routing evidence: {output} (wins: candidate / baseline / tie; negative deltas favor candidate)", flush=True)
    for mode, s in report["summary"].items():
        def score(metric):
            return "/".join(str(s[metric][who]) for who in ("candidate", "baseline", "tie"))

        print(f"{mode}: {s['started']} started, {s['completed']}/{rounds} completed, {s['verified']} verified | "
              f"latency {score('latency')}, USD/accepted {score('usd_per_accepted')}, "
              f"candidate won both {s['candidate_wins_both']}/{rounds} | "
              f"median paired deltas {s['median_paired_delta_ms']} ms, {s['median_paired_delta_cpa_usd']} USD/accepted",
              flush=True)
    if report["stopped"] or any(s["candidate_wins_both"] != rounds for s in report["summary"].values()):
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--code", help="Prefer DEMO_ACCESS_CODE or the hidden prompt.")
    parser.add_argument("--rounds", default=1, type=int)
    parser.add_argument("--max-counts", action="store_true")
    parser.add_argument("--source", default="live", choices=("live", "fake"))
    parser.add_argument("--assert-stories", action="store_true")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--verify-replays", action="store_true")
    parser.add_argument("--mode", help="Run just this mode.")
    parser.add_argument("--routing-latency", action="store_true",
                        help="Measure both live routing modes at five questions per run; resume with the same --output.")
    parser.add_argument("--published-effort", action="store_true",
                        help="Use the separately staged reasoning-budget agents for this routing benchmark only.")
    parser.add_argument("--output", type=Path)
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("--rounds must be at least one.")
    if opts.published_effort and not opts.routing_latency:
        parser.error("--published-effort requires --routing-latency.")
    if opts.routing_latency:
        if (opts.source != "live" or not opts.output or opts.code is not None or opts.mode or opts.max_counts
                or opts.verify_replays or opts.fail_fast):
            parser.error("--routing-latency requires live --output; do not use --code, --mode, --max-counts, "
                         "--verify-replays or --fail-fast.")
        site = httpx.URL(opts.base_url)
        if (site.scheme != "https" or not site.host.endswith(".azurewebsites.net") or site.userinfo
                or site.query or site.fragment or site.path != "/"):
            parser.error("Use the authorized HTTPS App Service origin for --routing-latency.")
    code = opts.code or os.getenv("DEMO_ACCESS_CODE")
    if not code and opts.source == "live":
        if opts.routing_latency and not sys.stdin.isatty():
            parser.error("Set DEMO_ACCESS_CODE in the authorized local environment or use the hidden terminal prompt.")
        code = getpass.getpass("Demo access code: ")
    records = []
    with httpx.Client(base_url=opts.base_url, headers={"X-Demo-Code": code} if code and not opts.routing_latency else None,
                      timeout=httpx.Timeout(45)) as client:
        if opts.routing_latency:
            presenter_session(client)
        health = client.get("/healthz")
        health.raise_for_status()
        if health.text != "ok":
            raise SystemExit("Unexpected health response.")
        for _ in range(20):
            status = client.get("/api/status").raise_for_status().json()
            if status["mode"] == opts.source and (opts.source == "fake" or status["foundry"] == "ok"):
                break
            time.sleep(2)
        else:
            raise SystemExit(status["detail"])
        config = client.get("/api/config").raise_for_status().json()
        if config.get("workload_version") != WORKLOAD_VERSION:
            raise SystemExit("The app is not serving the expected workload release.")
        deployments = config["deployments"]
        expected = set(deployments.values())
        family = config["support_small_model"]
        if family not in LUNA_MODELS or config["invoice_model"] != family:
            raise SystemExit("Live and synthetic comparisons require the same approved Luna family for support and invoices.")
        settings = Settings(small_deployment=deployments["small"], support_small_deployment=None, small_model_family=family)
        expected_agents = {spec.name for spec in catalog(settings).values()}
        if opts.source == "live" and (
            len(expected) != len(settings.deployments) or set(status["deployments"]) != expected
            or set(status.get("agents", {})) != expected_agents
            or not status["prices_verified"] or status["missing_prices"]
        ):
            raise SystemExit("Live smoke requires all configured deployments, six active agents and verified prices.")
        if opts.routing_latency:
            receipt = status.get("small_model_receipt") or {}
            if not code:
                raise SystemExit("The presenter access code is required. No run started.")
            if status["prices_verified"] is not True or model_family(receipt.get("model") or "") != family:
                raise SystemExit("Live routing latency requires verified pricing and the configured Luna readiness receipt.")
            client.headers["X-Demo-Code"] = code
            routing_suite(client, config, opts.rounds, opts.output, published_effort=opts.published_effort)
            return
        expected_modes = {"default", "foundry_router", "decision_router", DIRECT_ROUTING_MODE, "small_all",
                          "fact_guarded", "naive", "guardrails", "no_retries", "tight"}
        configured_modes = {mode for tab in config["tabs"].values() for mode in tab["modes"]}
        if not opts.mode and opts.assert_stories and configured_modes != expected_modes:
            raise SystemExit(f"Full story verification requires all ten modes. Found {sorted(configured_modes)}.")
        for i in range(opts.rounds):
            for lever, tab in config["tabs"].items():
                for mode in tab["modes"]:
                    if opts.mode and mode != opts.mode:
                        continue
                    count = tab["max" if opts.max_counts else "default"]
                    result = validate_run(client, lever, mode, count, opts.source, opts.assert_stories, True,
                                          tab.get("agents", {}).get(mode), config["retry_attempts"]["control"],
                                          support_small_model=settings.support_small_model)
                    result["round"] = i + 1
                    if opts.verify_replays and not result["failures"]:
                        replay = client.post(f"/api/replays/{lever}/{mode}", params={"speed": 2})
                        replay.raise_for_status()
                        data = list(events(client, replay.json()["run_id"]))
                        if (data[0][1]["source"] != "replay" or data[0][1]["recording_source"] != opts.source
                                or data[-1][0] != "run_completed" or data[-1][1]["summary"] != result["summary"]):
                            result["failures"].append("Replay differed from the recorded run.")
                    records.append(result)
                    if opts.output:
                        opts.output.parent.mkdir(exist_ok=True, parents=True)
                        opts.output.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n",
                                               encoding="utf-8")
                    c, a = result["summary"]["control"], result["summary"]["candidate"]
                    print(f"{i + 1} {lever}/{mode} | {result['elapsed_seconds']}s | "
                          f"accepted {c['accepted']}/{count} -> {a['accepted']}/{count} | "
                          f"{len(result['failures'])} validation issue(s)", flush=True)
                    for problem in result["failures"]:
                        print(f"  {problem}", flush=True)
                    if opts.fail_fast and result["failures"]:
                        raise SystemExit(1)
    if not records or any(r["failures"] for r in records):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
