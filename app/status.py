"""Foundry probe snapshot. Anonymous polling never incurs inference spend."""

import asyncio
import json
import time
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from .agents import AgentSpec, catalog, lane_keys
from .dataset import COMBINED_LEVER, COMBINED_MODE, DIRECT_ROUTING_MODE
from .foundry import CallContext, LiveClient, ModelError
from .grading import grade, parse_answer
from .guards import SpendLimit
from .levers.model_routing import ANSWER_GUIDES, confirm_router_selection, route, router_controls
from .levers.retry_killswitch import EXTRACTOR, REVIEW_SCHEMA, Extraction
from .prompts import ANSWER_SCHEMA, EXTRACT_SCHEMA
from .runs import TABS, Demo, now
from .settings import FRONTIER_MODEL, LUNA_MODELS, model_family


class StatusProbe:
    def __init__(self, demo: Demo, problem: str | None):
        self.demo = demo
        self.problem = problem
        self.checked = -1e9
        self.deployments: dict[str, str] = {}
        self.agents: dict[str, str] = {}
        self.small_receipt: dict[str, str] | None = None
        self.small_probe_timing_ms: dict[str, int] | None = None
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
        receipt: dict[str, str] | None = None
        timing: dict[str, int] | None = None

        async def small_probe(name: str) -> tuple[str, str, str]:
            nonlocal receipt, timing
            request = self.demo.data.requests["model_routing"][0]
            mode = DIRECT_ROUTING_MODE if cfg.decision_deployment else "small_all"
            calls = self.demo.session(CallContext("model_routing", mode, "candidate", request.id))
            try:
                reply, detail = await route(calls, cfg, self.demo.data.policies, request.text, now(), str(uuid4()))
                if (detail["tier"] != "small" or model_family(reply.effective_model) != cfg.support_small_model
                        or reply.agent != "tokecon-support-lever-luna" or not reply.agent_version
                        or not reply.response_id or grade(str(reply.result), request.expect)):
                    raise ModelError("The routine request was not answered correctly by the selected Luna agent.")
                receipt = {"model": reply.effective_model, "agent": reply.agent, "agent_version": reply.agent_version,
                           "mode": mode, "case": request.id, "checked_at": now()}
                if reply.deployment_model is not None:
                    receipt.update(reported_model=reply.model, model_source="foundry_project_deployment")
                if detail.get("answer_profile"):
                    receipt["answer_profile"] = detail["answer_profile"]
                if detail.get("answer_guide"):
                    receipt["answer_guide"] = detail["answer_guide"]
                if reply.reasoning_effort:
                    receipt["reasoning_effort"] = reply.reasoning_effort
                if reply.verbosity:
                    receipt["verbosity"] = reply.verbosity
                timing = {stage: sum(c["latency_ms"] for c in calls.calls if c["kind"] == kind)
                          for stage, kind in (("decision", "decision"), ("answer", "chat"))}
                timing["total"] = timing["decision"] + timing["answer"]
                return (name, "ok", "")
            except (ModelError, SpendLimit) as error:
                return (name, "error", f"Luna not verified: {error}")
            finally:
                self.demo.missing.update(m for c in calls.calls for m in c.get("missing_prices", []))
                calls.report(None, context=CallContext("status", "probe", "small", "status"))

        async def probe(role: str, name: str) -> tuple[str, str, str]:
            ctx = CallContext("status", "probe", role, "status")
            calls = self.demo.session(ctx)
            kind = role if role in {"decision", "embedding", "router"} else "chat"
            body: dict[str, Any]
            agent_context = None
            expected = {"router": cfg.support_small_model, "frontier": FRONTIER_MODEL}.get(role)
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
            elif role == "router" or (role == "frontier" and cfg.prompt_cache_reasoning_effort == "low"):
                lever, mode, lane = {
                    "router": ("model_routing", "foundry_router", "candidate"),
                    "frontier": ("prompt_caching", "default", "control"),
                }[role]
                agent_context = CallContext(lever, mode, lane, ctx.request_id)
                body = {"messages": [{"role": "user", "content": 'Return "OK", no policy IDs and decision "inform".'}],
                        "response_format": ANSWER_SCHEMA}
                if role == "router":
                    body["extra_body"] = router_controls(cfg, "cost")
                    if cfg.routing_answer_profile == "adaptive":
                        body["messages"].append({"role": "user", "content": ANSWER_GUIDES["small"]})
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
                if key in {"invoice-baseline", "invoice-lever"}:
                    invoice = self.demo.data.invoices[0]
                    lane = "control" if key == "invoice-baseline" else "candidate"
                    reply = await calls.invoke("chat", spec.deployment, {
                        "messages": [{"role": "system", "content": EXTRACTOR},
                                     {"role": "user", "content": invoice.ocr_text}],
                        "response_format": EXTRACT_SCHEMA, "max_completion_tokens": spec.max_output_tokens,
                    }, context=CallContext("retry_killswitch", "guardrails", lane, invoice.id, attempt=1),
                        expected_model=cfg.support_small_model)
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
        deployment_checks = [small_probe(name) if role == "small" else probe(role, name)
                             for role, name in cfg.deployments.items()]
        agent_checks = [verify(model, key, spec) for key, spec in model.agents.items()] if isinstance(model, LiveClient) else []
        results = await asyncio.gather(*deployment_checks, *agent_checks)
        self.checked = time.monotonic()
        self.small_receipt = receipt
        self.small_probe_timing_ms = timing
        self.deployments = {name: status for name, status, _ in results[:len(deployment_checks)]}
        self.agents = {name: status for name, status, _ in results[len(deployment_checks):]}
        if receipt and all(status == "ok" for _, status, _ in results):
            self.demo.model_mismatches.clear()
        self.detail = next((f"{name}: {detail}" for name, status, detail in results if status == "error"),
                           "Model deployments and Foundry agents are ready.")

    @property
    def foundry_ok(self) -> bool:
        return (bool(self.deployments) and not self.demo.model_mismatches
                and all(v == "ok" for v in (*self.deployments.values(), *self.agents.values())))

    @property
    def live_ready(self) -> bool:
        cfg = self.demo.settings
        return (cfg.source == "live" and not self.problem and self.foundry_ok
                and self.small_receipt is not None and model_family(self.small_receipt["model"]) == cfg.support_small_model
                and len(self.deployments) == len(cfg.deployments) and len(self.agents) == 6
                and self.demo.prices_verified and not self.demo.missing)

    def mode_ready(self, lever: str, mode: str) -> bool:
        cfg = self.demo.settings
        if self.problem or cfg.source != "live" or not self.demo.prices_verified or self.demo.missing:
            return False
        names = {key for lane in lane_keys(lever, mode).values() for key in lane}
        if lever == COMBINED_LEVER:
            names.update(("invoice-baseline", "invoice-lever"))
        specs = catalog(cfg)
        deployments = {specs[key].deployment for key in names}
        if cfg.frontier_deployment in deployments and FRONTIER_MODEL in self.demo.model_mismatches:
            return False
        if lever in {"model_routing", "retry_killswitch", COMBINED_LEVER}:
            if (cfg.support_small_model in self.demo.model_mismatches or not self.small_receipt
                    or model_family(self.small_receipt["model"]) != cfg.support_small_model):
                return False
            if mode != "small_all":
                if not cfg.decision_deployment and lever != "retry_killswitch":
                    return False
                deployments.add(cfg.decision_deployment or "Decision fallback")
        if lever == "response_cache" and mode == "naive":
            deployments.add(cfg.embedding_deployment)
        return (all(self.deployments.get(name) == "ok" for name in deployments)
                and all(self.agents.get(specs[key].name) == "ok" for key in names))

    def payload(self) -> dict[str, Any]:
        mode = self.demo.settings.source
        detail = next(iter(self.demo.model_mismatches.values()), self.detail)
        if mode == "fake":
            detail = "Synthetic data and fixture prices. No Azure calls."
        elif mode == "replay-only":
            detail = "Offline playback. No Azure calls."
        modes = {key: tuple(tab["modes"]) for key, tab in TABS.items()}
        modes[COMBINED_LEVER] = (COMBINED_MODE,)
        return {
            "mode": mode, "foundry": "ok" if self.foundry_ok else "error", "detail": detail,
            "ready_modes": {key: [m for m in options if self.mode_ready(key, m)] for key, options in modes.items()},
            "allowed_small_models": LUNA_MODELS, "small_model_receipt": self.small_receipt,
            "small_model_probe_timing_ms": self.small_probe_timing_ms,
            "deployments": self.deployments,
            "agents": self.agents,
            "prices_verified": self.demo.prices_verified, "verified_on": self.demo.prices.verified_on,
            "missing_prices": sorted(self.demo.missing),
        }
