"""Foundry probe snapshot. Anonymous polling never incurs inference spend."""

import asyncio
import time
from typing import Any

from .agents import AgentSpec
from .foundry import CallContext, LiveClient, ModelError
from .grading import parse_answer
from .guards import SpendLimit
from .levers.model_routing import confirm_router_selection, confirm_support_small, router_controls
from .prompts import ANSWER_SCHEMA
from .runs import Demo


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

        async def probe(role: str, name: str) -> tuple[str, str, str]:
            if not name and role == "decision":
                return ("Decision fallback", "ok", "")
            ctx = CallContext("status", "probe", role, "status")
            calls = self.demo.session(ctx)
            kind = role if role in {"decision", "embedding", "router"} else "chat"
            body: dict[str, Any]
            agent_context = None
            if kind == "decision":
                body = {"state": "OK", "questions": {"ready": {"type": "noul",
                                                               "instructions": "Does the state say OK?"}}}
            elif kind == "embedding":
                body = {"input": ["ok"]}
            elif role == "support_small" or (role == "router" and cfg.support_small_deployment is not None) or (
                role == "frontier" and cfg.prompt_cache_reasoning_effort == "low"
            ):
                lever, mode, lane = {
                    "support_small": ("model_routing", "small_all", "candidate"),
                    "router": ("model_routing", "foundry_router", "candidate"),
                    "frontier": ("prompt_caching", "default", "control"),
                }[role]
                agent_context = CallContext(lever, mode, lane, ctx.request_id)
                body = {"messages": [{"role": "user", "content": 'Return "OK", no policy IDs and decision "inform".'}],
                        "response_format": ANSWER_SCHEMA}
                if role == "router":
                    body["extra_body"] = router_controls(cfg, "cost")
                elif role == "support_small" and cfg.prompt_cache_mode == "explicit":
                    body["extra_body"] = {"prompt_cache_options": {"mode": "explicit"}}
            else:
                body = {"messages": [{"role": "user", "content": "Reply OK."}], "max_completion_tokens": 16}
            try:
                reply = await calls.invoke(kind, name, body, context=agent_context)
                self.demo.missing.update(m for c in calls.calls for m in c.get("missing_prices", []))
                if role == "router" and agent_context is not None:
                    confirm_router_selection(cfg, reply, "cost")
                elif role == "support_small":
                    confirm_support_small(cfg, reply)
                if agent_context is not None and parse_answer(reply.result) is None:
                    raise ModelError("The Foundry agent did not complete its readiness response.")
                calls.report(None)
                return (name, "ok", "")
            except (ModelError, SpendLimit) as error:
                calls.report(None)
                return (name, "error", str(error))

        async def verify(client: LiveClient, spec: AgentSpec) -> tuple[str, str, str]:
            try:
                await client.agent_version(spec)
                return (spec.name, "ok", "")
            except ModelError as error:
                return (spec.name, "error", str(error))

        model = self.demo.client
        deployment_checks = [probe(role, name) for role, name in cfg.deployments.items()]
        agent_checks = [verify(model, spec) for spec in model.agents.values()] if isinstance(model, LiveClient) else []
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
