"""Run registry and ordered two-lane orchestration."""

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from .calls import CallSession
from .dataset import COMBINED_LEVER, DIRECT_ROUTING_MODE, WORKLOAD_VERSION, Dataset, Invoice, Request
from .foundry import CallContext, ModelClient, ModelError, ModelMismatch
from .grading import grade, parse_answer
from .guards import SpendLimit, SpendWindow
from .kpis import kpis
from .levers.model_routing import PROFILE_ROUTING_MODES, route
from .levers.prompt_caching import answer
from .levers.response_cache import ResponseCache
from .levers.retry_killswitch import document
from .presenter import benchmark_keys, first_input_reads, run_benchmark
from .pricing import PriceBook, usd
from .recordings import Recordings
from .settings import Settings
from .telemetry import completed

LOG = logging.getLogger("tokecon")

TABS: dict[str, dict[str, Any]] = {
    "prompt_caching": {
        "title": "Prompt caching", "subtitle": "Same content, same tokens. Only the order changes.",
        "modes": {"default": "Policies first"},
    },
    "model_routing": {
        "title": "Model routing", "subtitle": "Send routine work to a cheaper model; keep hard cases on the frontier.",
        "modes": {DIRECT_ROUTING_MODE: "Decision router · direct dispatch",
                  "foundry_router": "Foundry Model Router · guided pools", "decision_router": "Decision router (pre-RAG)",
                  "small_all": "Small model for all · trap"},
    },
    "response_cache": {
        "title": "Response caching", "subtitle": "A hit skips the whole model call, but only when the key is exact.",
        "modes": {"fact_guarded": "Fact-guarded cache", "naive": "Naive similarity · trap"},
    },
    "retry_killswitch": {
        "title": "Attempts & kill switch", "subtitle": "Give fixable errors another attempt without letting failures loop.",
        "modes": {"guardrails": "Three-attempt guardrail", "no_retries": "Single attempt",
                  "tight": "Tight kill switch"},
    },
}


def now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class Run:
    lever: str
    mode: str
    count: int
    source: str
    id: str = field(default_factory=lambda: str(uuid4()))
    started_at: str = field(default_factory=now)
    events: list[dict[str, Any]] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] | None = None
    done: bool = False
    model_error: str | None = None
    baseline_stop_requested: bool = False
    recorded_at: str | None = None
    recording_source: str | None = None
    published_effort: bool = False
    started_clock: float = field(default_factory=time.monotonic)
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    def emit(self, event: str, data: dict[str, Any]) -> None:
        payload = {**data, "run_id": self.id}
        self.events.append({
            "event": event, "at_ms": round((time.monotonic() - self.started_clock) * 1000), "data": payload,
        })
        self.wake.set()
        self.wake = asyncio.Event()

    def finish(self) -> None:
        self.done = True
        self.wake.set()

    def snapshot(self) -> dict[str, Any]:
        return {"run_id": self.id, "lever": self.lever, "mode": self.mode, "count": self.count,
                "source": self.source, "started_at": self.started_at, "summary": self.summary,
                "done": self.done, "results": self.results, "error": self.model_error, "recorded_at": self.recorded_at,
                "recording_source": self.recording_source, "baseline_stop_requested": self.baseline_stop_requested}


class Demo:
    def __init__(self, settings: Settings, data: Dataset, prices: PriceBook, client: ModelClient | None):
        self.settings, self.data, self.prices, self.client = settings, data, prices, client
        self.spend = SpendWindow(settings.data_dir / "spend.json", settings.max_spend_per_hour_usd)
        self.cache = ResponseCache(settings, data.policies, data.patterns)
        self.recordings = Recordings(settings)
        self.registry: dict[str, Run] = {}
        self.active: asyncio.Task | None = None
        self.active_run_id: str | None = None
        self.missing: set[str] = set()
        self.model_mismatches: dict[str, str] = {}
        self.benchmarks = benchmark_keys(settings, prices)

    @property
    def busy(self) -> bool:
        return self.active is not None and not self.active.done()

    @property
    def prices_verified(self) -> bool:
        return self.settings.source != "fake" and self.prices.verified_on is not None and self.prices.router.verified

    def track(self, run: Run) -> None:
        self.registry[run.id] = run
        if len(self.registry) > 24:
            oldest = next(iter(self.registry))
            if self.registry[oldest].done:
                del self.registry[oldest]

    def workload(self, lever: str) -> Sequence[Request | Invoice]:
        if lever == COMBINED_LEVER:
            requests = self.data.requests
            return [*requests["response_cache"][:self.settings.max_request_count - 1],
                    requests["model_routing"][2], *self.data.invoices]
        return self.data.invoices if lever == "retry_killswitch" else self.data.requests[lever]

    def start(self, lever: str, mode: str, count: int, *, after_probe: asyncio.Task[None] | None = None,
              published_effort: bool = False) -> Run:
        run = Run(lever, mode, count, self.settings.source, published_effort=published_effort)
        self.track(run)
        self.active_run_id = run.id
        self.active = asyncio.create_task(self.run(run, after_probe=after_probe))
        return run

    def start_replay(self, recording: dict[str, Any], speed: int = 1) -> Run:
        run = Run(recording["lever"], recording["mode"], recording["count"], "replay",
                  recorded_at=recording["started_at"], recording_source=recording["source"])
        self.track(run)
        self.active_run_id = run.id
        self.active = asyncio.create_task(self.replay(run, recording, speed))
        return run

    async def replay(self, run: Run, recording: dict[str, Any], speed: int) -> None:
        try:
            for item in recording["events"]:
                target = item["at_ms"] / 1000 / speed
                await asyncio.sleep(max(0, target - (time.monotonic() - run.started_clock)))
                data = item["data"]
                if item["event"] == "run_started":
                    data = {**data, "source": "replay", "replay": True, "recorded_at": run.recorded_at,
                            "recording_source": run.recording_source}
                elif item["event"] == "lane_result":
                    run.results.append({**data, "run_id": run.id})
                elif item["event"] == "run_completed":
                    run.summary = data["summary"]
                    self.write_board(run)
                    data = {**data, "saved_replay": False, "replay": True}
                run.emit(item["event"], data)
        except (OSError, ValueError, KeyError, TypeError):
            LOG.error("Could not play recording for %s / %s.", run.lever, run.mode)
            run.emit("run_error", {"message": "The recording could not be played.", "fatal": True})
        finally:
            run.finish()

    def write_board(self, run: Run) -> None:
        if run.lever == COMBINED_LEVER:
            return
        try:
            self.recordings.update_scoreboard({
                "lever": run.lever, "mode": run.mode, "count": run.count, "source": run.source,
                "workload_version": WORKLOAD_VERSION,
                "results_source": run.recording_source or run.source, "started_at": run.started_at,
                "recorded_at": run.recorded_at, "summary": run.summary,
            })
        except OSError:
            LOG.error("Could not save scoreboard for run %s.", run.id)
            run.emit("run_error", {"message": "The run finished, but the scoreboard could not be saved.",
                                   "fatal": False})

    def measure(self, run: Run) -> dict[str, Any]:
        summary = kpis(run.results, lever=run.lever, mode=run.mode, baseline_stop_requested=run.baseline_stop_requested)
        if run.lever == "model_routing" and run.mode in PROFILE_ROUTING_MODES:
            summary["answer_profile"] = "published_effort" if run.published_effort else self.settings.routing_answer_profile
        return summary

    def write_demo_history(self, run: Run, summary: dict[str, Any]) -> None:
        try:
            self.recordings.add_demo_run({
                "run_id": run.id, "lever": run.lever, "mode": run.mode, "count": run.count,
                "source": run.source, "results_source": run.source, "started_at": run.started_at,
                "summary": summary, "workload_version": WORKLOAD_VERSION,
                "benchmark": (self.benchmarks["model_routing"] + ":published-effort-v1" if run.published_effort
                              else run_benchmark(self.benchmarks, run.lever, run.mode)),
                "prices_verified": self.prices_verified, "earlier_policy": False,
                "first_input_reads": first_input_reads(run.results),
            })
        except (OSError, ValueError, KeyError) as error:
            LOG.error("Could not save demo history for run %s (%s).", run.id, type(error).__name__)
            run.emit("run_error", {"message": "The run finished, but Demo history could not be saved.", "fatal": False})

    def session(self, ctx: CallContext) -> CallSession:
        if self.client is None:
            raise ModelError("The live client is not available.")
        return CallSession(self.client, self.prices, ctx, self.spend if self.settings.source == "live" else None)

    async def lane(self, run: Run, row: Request | Invoice, index: int, lane: str,
                   combined_cache: ResponseCache | None) -> dict[str, Any]:
        started = time.monotonic()
        calls = self.session(CallContext(run.lever, run.mode, lane, row.id, index,
                                         published_effort=run.published_effort and lane == "candidate"))
        detail: dict[str, Any] = {}
        reasons: list[str] = []
        preview = ""
        status = "ok"
        try:
            detail, preview, reasons = await self.process(run, row, calls, combined_cache)
        except (ModelError, SpendLimit) as error:
            status, reasons = "error", [str(error)]
            if isinstance(error, ModelMismatch):
                run.model_error = str(error)
                if run.source == "live" and not calls.context.published_effort:
                    self.model_mismatches[error.expected] = str(error)
            elif run.published_effort and isinstance(error, ModelError):
                run.model_error = str(error)
        missing = [item for call in calls.calls for item in call.get("missing_prices", [])]
        if missing:
            self.missing.update(missing)
            reasons += [f"price missing: {item}" for item in missing]
            if status == "ok":
                status = "price_missing"
        passed = not [reason for reason in reasons if not reason.startswith("price missing: ")]
        latency_ms = (round((time.monotonic() - started) * 1000)
                      if combined_cache is not None and calls.live else sum(c["latency_ms"] for c in calls.calls))
        calls.report(passed, run_id=run.id)
        return {
            "run_id": run.id, "idx": index + 1, "request_id": row.id, "lane": lane, "status": status,
            "calls": calls.calls, "totals": {"cost_usd": usd(calls.cost) if status == "ok" else None,
                                            "latency_ms": latency_ms,
                                            "tokens": calls.tokens},
            "pass": passed, "miss_reasons": reasons, "lever_detail": detail,
            "answer_preview": preview,
            **({"cohort": "invoices" if isinstance(row, Invoice) else "support"} if combined_cache is not None else {}),
        }

    async def process(self, run: Run, row: Request | Invoice,
                      calls: CallSession, combined_cache: ResponseCache | None) -> tuple[dict[str, Any], str, list[str]]:
        if isinstance(row, Invoice):
            def progress(event: str, data: dict[str, Any]) -> None:
                run.emit(event, {**data, "request_id": row.id, "lane": calls.context.lane})

            return await document(calls, self.settings, row, progress, lambda: run.baseline_stop_requested)
        ticket = f"{run.id[:8]}-{row.id}"
        detail: dict[str, Any] = {}
        if combined_cache is not None:
            if calls.context.lane == "control":
                reply = await answer(calls, self.settings, self.data.policies, row.text, run.started_at, ticket,
                                     policies_first=False, cache_prompt=False)
                text = str(reply.result)
            else:
                async def generate():
                    return await route(calls, self.settings, self.data.policies, row.text, run.started_at, ticket,
                                       cache_key=f"tokecon-combined:{run.id}")

                text, detail = await combined_cache.lookup(calls, row.text, run.started_at, ticket, generate=generate)
        elif run.lever == "model_routing":
            reply, detail = await route(calls, self.settings, self.data.policies, row.text, run.started_at, ticket)
            detail["expected_tier"] = row.tier
            text = str(reply.result)
        elif run.lever == "response_cache" and calls.context.lane == "candidate":
            text, detail = await self.cache.lookup(calls, row.text, run.started_at, ticket)
        else:
            reply = await answer(calls, self.settings, self.data.policies, row.text, run.started_at, ticket,
                                 policies_first=run.lever != "prompt_caching" or calls.context.lane == "candidate",
                                 cache_prompt=run.lever != "response_cache")
            text = str(reply.result)
        parsed = parse_answer(text)
        reasons = grade(text, row.expect)
        if detail.get("cache_action") == "hit":
            detail["wrong_hit"] = bool(reasons)
        return detail, parsed.answer if parsed else text, reasons

    async def run(self, run: Run, *, after_probe: asyncio.Task[None] | None = None) -> None:
        try:
            combined_cache = (ResponseCache(self.settings, self.data.policies, self.data.patterns)
                              if run.lever == COMBINED_LEVER else None)
            if run.lever == "response_cache":
                self.cache.clear(run.mode)
            run.emit("run_started", {"lever": run.lever, "mode": run.mode, "count": run.count,
                                     "workload_version": WORKLOAD_VERSION,
                                     "started_at": run.started_at, "source": run.source,
                                     "prices_verified": self.prices_verified})
            if after_probe is not None:
                await asyncio.shield(after_probe)
            for index, row in enumerate(self.workload(run.lever)[:run.count]):
                for lane in ("control", "candidate"):
                    run.emit("request_started", {"idx": index + 1, "request_id": row.id, "lane": lane,
                                                 "text": row.text if isinstance(row, Request) else row.title})
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(self.lane(run, row, index, lane, combined_cache)) for lane in
                             ("control", "candidate")]
                    for future in asyncio.as_completed(tasks):
                        result = await future
                        run.results.append(result)
                        run.emit("lane_result", result)
                if run.model_error:
                    if run.published_effort:
                        run.summary = self.measure(run)
                        self.write_demo_history(run, run.summary)
                    run.emit("run_error", {"message": f"{run.model_error} Stopped before the next input.", "fatal": True})
                    return
                run.emit("kpis", self.measure(run))
            run.summary = {**self.measure(run), "elapsed_ms": round((time.monotonic() - run.started_clock) * 1000)}
            comparable = not run.baseline_stop_requested and not run.summary["prompt_cache_activity"]
            saved = False
            if run.summary["complete"] and comparable and not run.published_effort:
                final_event = {"event": "run_completed", "at_ms": run.summary["elapsed_ms"],
                               "data": {"run_id": run.id, "summary": run.summary, "saved_replay": True}}
                try:
                    self.recordings.save({
                        "schema": 1, "workload_version": WORKLOAD_VERSION, "lever": run.lever,
                        "mode": run.mode, "count": run.count,
                        "benchmark": run_benchmark(self.benchmarks, run.lever, run.mode),
                        "source": run.source, "started_at": run.started_at, "summary": run.summary,
                        "events": [*run.events, final_event],
                    })
                    saved = True
                except OSError:
                    LOG.error("Could not save replay for run %s.", run.id)
                    run.emit("run_error", {"message": "The run finished, but the recording could not be saved.",
                                           "fatal": False})
            self.write_demo_history(run, run.summary)
            if comparable and not run.published_effort:
                self.write_board(run)
            if run.source == "live":
                completed({
                    "lever": run.lever, "mode": run.mode, "run_id": run.id, "count": run.count,
                    "control_cost_usd": run.summary["control"]["cost_usd"] or "incomplete",
                    "candidate_cost_usd": run.summary["candidate"]["cost_usd"] or "incomplete",
                    "control_accepted": run.summary["control"]["accepted"],
                    "candidate_accepted": run.summary["candidate"]["accepted"],
                    "elapsed_ms": run.summary["elapsed_ms"], "complete": run.summary["complete"],
                    "baseline_stopped": run.summary["baseline_stopped"],
                    "baseline_stop_requested": run.baseline_stop_requested,
                    "prompt_cache_activity": run.summary["prompt_cache_activity"],
                })
            run.emit("run_completed", {"summary": run.summary, "saved_replay": saved})
        except Exception as error:
            LOG.error("Run %s failed: %s", run.id, type(error).__name__)
            run.emit("run_error", {"message": "The run could not complete. Check the service log.", "fatal": True})
        finally:
            run.finish()
