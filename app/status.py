"""Foundry probe snapshot. Anonymous polling never incurs inference spend."""

import asyncio
import json
import time
from typing import Any

from pydantic import ValidationError

from .agents import AgentSpec
from .foundry import CallContext, LiveClient, ModelError
from .grading import parse_answer
from .guards import SpendLimit
from .levers.model_routing import confirm_router_selection, router_controls
from .levers.retry_killswitch import EXTRACTOR, REVIEW_SCHEMA, Extraction
from .prompts import ANSWER_SCHEMA, EXTRACT_SCHEMA
from .runs import Demo
from .settings import FRONTIER_MODEL, SUPPORT_SMALL_MODEL


class StatusProbe:
    def __init__(self, demo: Demo, problem: str | None):
        self.demo = demo
        self.problem = problem
        self.checked = -1e9
        self.deployments: dict[str, str] = {}
        self.agents: dict[str, str] = {}
        self.detail = problem or "Checking Foundry deployments."
        self.task: asyncio.Task[None] | None = None

    def in_flight(self) -> asyncio.Task[None] | None:
        return self.task if self.task is not None and not self.task.done() else None

    def refresh(self) -> None:
        if self.problem or self.demo.settings.source != "live" or self.demo.busy:
            return
        if self.in_flight() or time.monotonic() - self.checked < 60:
            return
        self.task = asyncio.create_task(self.check())

    async def check(self) -> None:
        cfg = self.demo.settings
        luna = cfg.support_small_model == SUPPORT_SMALL_MODEL

        async def probe(role: str, name: str) -> tuple[str, str, str]:
            ctx = CallContext("status", "probe", role, "status")
            calls = self.demo.session(ctx)
            kind = role if role in {"decision", "embedding", "router"} else "chat"
            body: dict[str, Any]
            agent_context = None
            expected = {"small": cfg.support_small_model, "frontier": FRONTIER_MODEL}.get(role)
            target = name
            if not name and role == "decision":
                name, target, kind = "Decision fallback", cfg.active_small_deployment, "chat"
                expected = cfg.support_small_model
                body = {"messages": [{"role": "user", "content": 'Return {"accepted":"yes"}.'}],
                        "response_format": REVIEW_SCHEMA, "max_completion_tokens": 40}
            elif kind == "decision":
                body = {"state": "OK", "questions": {"ready": {"type": "noul",
                                                               "instructions": "Does the state say OK?"}}}
            elif kind == "embedding":
                body = {"input": ["ok"]}
            elif (luna and role in {"small", "router"}) or (
                role == "frontier" and cfg.prompt_cache_reasoning_effort == "low"
            ):
                lever, mode, lane = {
                    "small": ("model_routing", "small_all", "candidate"),
                    "router": ("model_routing", "foundry_router", "candidate"),
                    "frontier": ("prompt_caching", "default", "control"),
                }[role]
                agent_context = CallContext(lever, mode, lane, ctx.request_id)
                body = {"messages": [{"role": "user", "content": 'Return "OK", no policy IDs and decision "inform".'}],
                        "response_format": ANSWER_SCHEMA}
                if role == "router":
                    body["extra_body"] = router_controls(cfg, "cost")
                elif role == "small" and cfg.prompt_cache_mode == "explicit":
                    body["extra_body"] = {"prompt_cache_options": {"mode": "explicit"}}
            else:
                body = {"messages": [{"role": "user", "content": "Reply OK."}], "max_completion_tokens": 16}
            try:
                reply = await calls.invoke(kind, target, body, context=agent_context, expected_model=expected)
                self.demo.missing.update(m for c in calls.calls for m in c.get("missing_prices", []))
                if role == "router" and agent_context is not None:
                    confirm_router_selection(cfg, reply, "cost")
                if agent_context is not None and parse_answer(reply.result) is None:
                    raise ModelError("The Foundry agent did not complete its readiness response.")
                if name == "Decision fallback" and json.loads(str(reply.result)) != {"accepted": "yes"}:
                    raise ModelError("The invoice fallback reviewer did not complete its readiness response.")
                calls.report(None)
                return (name, "ok", "")
            except (ModelError, SpendLimit, json.JSONDecodeError) as error:
                calls.report(None)
                return (name, "error", str(error))

        async def verify(client: LiveClient, key: str, spec: AgentSpec) -> tuple[str, str, str]:
            calls = self.demo.session(CallContext("status", "probe", key, "status"))
            try:
                await client.agent_version(spec)
                if luna and key in {"invoice-baseline", "invoice-lever"}:
                    invoice = self.demo.data.invoices[0]
                    lane = "control" if key == "invoice-baseline" else "candidate"
                    reply = await calls.invoke("chat", spec.deployment, {
                        "messages": [{"role": "system", "content": EXTRACTOR},
                                     {"role": "user", "content": invoice.ocr_text}],
                        "response_format": EXTRACT_SCHEMA, "max_completion_tokens": spec.max_output_tokens,
                    }, context=CallContext("retry_killswitch", "guardrails", lane, invoice.id, attempt=1),
                        expected_model=SUPPORT_SMALL_MODEL)
                    self.demo.missing.update(m for c in calls.calls for m in c.get("missing_prices", []))
                    value = Extraction.model_validate_json(str(reply.result))
                    if (value.currency, value.total) != (invoice.expected.currency, invoice.expected.total):
                        raise ModelError("Invoice readiness extraction did not match the clean invoice.")
                return (spec.name, "ok", "")
            except ValidationError:
                return (spec.name, "error", "The invoice agent returned an invalid extraction.")
            except (ModelError, SpendLimit) as error:
                return (spec.name, "error", str(error))
            finally:
                calls.report(None)

        model = self.demo.client
        deployment_checks = [probe(role, name) for role, name in cfg.deployments.items()]
        agent_checks = [verify(model, key, spec) for key, spec in model.agents.items()] if isinstance(model, LiveClient) else []
        results = await asyncio.gather(*deployment_checks, *agent_checks)
        self.checked = time.monotonic()
        self.deployments = {name: status for name, status, _ in results[:len(deployment_checks)]}
        self.agents = {name: status for name, status, _ in results[len(deployment_checks):]}
        self.detail = next((f"{name}: {detail}" for name, status, detail in results if status == "error"),
                           "Model deployments and Foundry agents are ready.")

    @property
    def foundry_ok(self) -> bool:
        return bool(self.deployments) and all(v == "ok" for v in (*self.deployments.values(), *self.agents.values()))

    @property
    def live_ready(self) -> bool:
        cfg = self.demo.settings
        return (cfg.source == "live" and not self.problem and self.foundry_ok
                and len(self.deployments) == len(cfg.deployments) and len(self.agents) == 6
                and self.demo.prices_verified and not self.demo.missing)

    def payload(self) -> dict[str, Any]:
        mode = self.demo.settings.source
        detail = self.detail
        if mode == "fake":
            detail = "Synthetic data and fixture prices. No Azure calls."
        elif mode == "replay-only":
            detail = "Offline playback. No Azure calls."
        return {
            "mode": mode, "foundry": "ok" if self.foundry_ok else "error", "detail": detail,
            "deployments": self.deployments,
            "agents": self.agents,
            "prices_verified": self.demo.prices_verified, "verified_on": self.demo.prices.verified_on,
            "missing_prices": sorted(self.demo.missing),
        }
