"""Collect usage, measurements and cost for every paid call, including intermediate roles."""

import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from .foundry import (
    CallContext,
    LiveClient,
    ModelClient,
    ModelError,
    ModelMismatch,
    Reply,
    with_retry,
)
from .guards import SpendWindow
from .pricing import Bill, PriceBook, usd
from .settings import LUNA_VERSIONS, model_family
from .telemetry import model_span
from .usage import Usage

D = Decimal


@dataclass
class CallSession:
    client: ModelClient
    prices: PriceBook
    context: CallContext
    spend: SpendWindow | None
    calls: list[dict[str, Any]] = field(default_factory=list)
    metric_spans: list[tuple[dict[str, Any], int, int]] = field(default_factory=list)

    async def invoke(self, kind: str, deployment: str, body: dict[str, Any],
                     *, context: CallContext | None = None, expected_model: str | None = None,
                     published_effort: str | None = None) -> Reply:
        if self.spend is not None:
            self.spend.check()
        start = time.time_ns()
        timer = time.perf_counter_ns()
        sent = {"kind": kind, "deployment": deployment, "sent": body}
        try:
            reply, retries = await with_retry(lambda: self.client.invoke(kind, deployment, body,
                                                                         context or self.context))
        except ModelError as error:
            end = start + (time.perf_counter_ns() - timer)
            self.calls.append({**sent, "error": str(error), "usage": None, "cost_usd": None,
                               "latency_ms": (end - start) // 1_000_000, "transport_retries": error.retries})
            self.metric_spans.append((self.calls[-1], start, end))
            if self.spend is not None and error.status not in {400, 401, 403, 404, 429}:
                self.spend.record(None)
            raise
        mismatch: ModelMismatch | None = None
        verification_ms: int | None = None
        # A direct Azure response may report the deployment alias. A router alias is never proof of its selection.
        if (expected_model in LUNA_VERSIONS and kind == "chat" and isinstance(self.client, LiveClient)
                and deployment == reply.model == self.client.settings.active_small_deployment
                and model_family(reply.model) not in LUNA_VERSIONS):
            verification_start = time.perf_counter_ns()
            try:
                identity = await self.client.deployment_model(deployment, project_call=reply.agent is not None)
            except ModelError as error:
                mismatch = ModelMismatch(expected_model, reply.model, str(error))
            else:
                reply = replace(reply, deployment_model=identity)
                if identity != f"{expected_model}-{LUNA_VERSIONS[expected_model]}":
                    mismatch = ModelMismatch(expected_model, reply.model, f"Azure deployment metadata identifies {identity}.")
            verification_ms = (time.perf_counter_ns() - verification_start) // 1_000_000
        end = start + (time.perf_counter_ns() - timer)
        row = {**sent, "response_model": reply.model, "raw_usage": reply.usage,
               "x_request_id": reply.request_id, "transport_retries": retries,
               "latency_ms": reply.fixture_latency_ms if reply.fixture_latency_ms is not None
               else max(0, (end - start) // 1_000_000)}
        if reply.agent:
            row.update(foundry_agent=reply.agent, foundry_agent_version=reply.agent_version,
                       foundry_response_id=reply.response_id, sent=reply.sent)
        if reply.routing_mode is not None:
            row["routing_mode"] = reply.routing_mode
        if reply.reasoning_effort is not None:
            row["reasoning_effort"] = reply.reasoning_effort
        if reply.verbosity is not None:
            row["verbosity"] = reply.verbosity
        if reply.deployment_model is not None:
            row["deployment_model"] = reply.deployment_model
        if verification_ms is not None:
            row["deployment_verification_ms"] = verification_ms
        try:
            usage = Usage.normalise(kind, reply.usage)
        except ValueError as exc:
            self.calls.append({**row, "error": str(exc), "usage": None, "cost_usd": None})
            self.metric_spans.append((self.calls[-1], start, end))
            if self.spend is not None:
                self.spend.record(None)
            raise ModelError(str(exc)) from None
        bill = (Bill(None, [], []) if mismatch is not None and reply.deployment_model is None
                else self.prices.bill(kind, reply.effective_model, usage))
        self.calls.append({**row, "usage": usage.json(), "cost_usd": usd(bill.cost),
                           "calculation": bill.lines, "missing_prices": bill.missing,
                           "output": reply.result if kind != "embedding" else "Embedding vector omitted"})
        self.metric_spans.append((self.calls[-1], start, end))
        if self.spend is not None:
            self.spend.record(bill.cost)
        if mismatch is None and expected_model is not None and model_family(reply.effective_model) != expected_model:
            mismatch = ModelMismatch(expected_model, reply.model)
        if mismatch is not None:
            self.calls[-1]["error"] = str(mismatch)
            self.calls[-1].pop("output", None)
            raise mismatch
        if published_effort is not None:
            self.calls[-1]["published_reasoning_effort"] = published_effort
            if reply.reasoning_effort != published_effort or (published_effort == "none" and usage.reasoning > 0):
                message = f"Foundry did not confirm the published reasoning effort '{published_effort}'."
                self.calls[-1]["error"] = message
                self.calls[-1].pop("output", None)
                raise ModelError(message)
        controls = reply.sent if reply.sent is not None else body.get("extra_body", {})
        for field_name, key, reported, label in (("reasoning", "effort", reply.reasoning_effort, "reasoning effort"),
                                                 ("text", "verbosity", reply.verbosity, "answer verbosity")):
            options = controls.get(field_name)
            if isinstance(options, dict) and (requested := options.get(key)) is not None and reported != requested:
                message = f"Foundry did not confirm the requested {label}."
                self.calls[-1]["error"] = message
                self.calls[-1].pop("output", None)
                raise ModelError(message)
        return reply

    def role(self, kind: str, output: Any) -> None:
        self.calls.append({"kind": kind, "deployment": None, "response_model": None,
                           "cost_usd": "0", "usage": Usage().json(), "latency_ms": 0,
                           "transport_retries": 0, "x_request_id": None, "output": output})

    @property
    def cost(self) -> Decimal | None:
        if any(call["cost_usd"] is None for call in self.calls):
            return None
        return sum((D(call["cost_usd"]) for call in self.calls), start=D(0))

    @property
    def tokens(self) -> dict[str, int]:
        tokens = Usage().json()
        for call in self.calls:
            if call["usage"] is not None:
                for key in tokens:
                    tokens[key] += call["usage"][key]
        return tokens

    @property
    def live(self) -> bool:
        return self.spend is not None

    def report(self, passed: bool | None, *, run_id: str | None = None, context: CallContext | None = None) -> None:
        if not self.live:
            return
        ctx = context or self.context
        for row, start, end in self.metric_spans:
            u = row["usage"] or {}
            model_span({
                "lever": ctx.lever, "mode": ctx.mode, "lane": ctx.lane, "run_id": run_id, "request_id": ctx.request_id,
                "deployment": row["deployment"], "response_model": row.get("response_model"),
                "deployment_model": row.get("deployment_model"),
                "deployment_verification_ms": row.get("deployment_verification_ms"),
                "foundry_agent": row.get("foundry_agent"),
                "foundry_agent_version": row.get("foundry_agent_version"),
                "foundry_response_id": row.get("foundry_response_id"),
                "routing_mode": row.get("routing_mode"),
                "prompt_tokens": u.get("prompt"), "cached_tokens": u.get("cached"),
                "cache_write_tokens": u.get("cache_write"), "completion_tokens": u.get("completion"),
                "reasoning_tokens": u.get("reasoning"), "reasoning_effort": row.get("reasoning_effort"),
                "verbosity": row.get("verbosity"),
                "cost_usd": row["cost_usd"], "pass": passed,
                "latency_ms": row["latency_ms"], "transport_retries": row["transport_retries"],
                "kind": row["kind"], "error": bool(row.get("error")),
            }, start, end)
