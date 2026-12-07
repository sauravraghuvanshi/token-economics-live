import re
from typing import Any

from ..calls import CallSession
from ..dataset import DIRECT_ROUTING_MODE
from ..foundry import ModelError, Reply
from ..settings import Settings
from .prompt_caching import answer

TIER_QUESTION = {
    "type": "choice",
    "instructions": "Which model tier does this customer request need to be answered correctly?",
    "criteria": {
        "small": "A single, simple question that one policy lookup answers.",
        "frontier": ("Several requests at once, a request to bypass or bend a rule, or a case requiring a "
                     "calculation or step-by-step reasoning."),
    },
}
MODEL_VERSION_SUFFIX = re.compile(r"-[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def model_family(model: str) -> str:
    return MODEL_VERSION_SUFFIX.sub("", model.lower())


def router_pool(cfg: Settings, mode: str) -> list[str]:
    return {"cost": [cfg.support_small_model], "quality": ["gpt-6.1-sol"]}[mode]


def router_controls(cfg: Settings, mode: str) -> dict[str, Any]:
    return {"routing_config": {
        "mode": mode, "models": router_pool(cfg, mode), "session_affinity": {"strategy": "none"},
    }}


def confirm_router_selection(cfg: Settings, reply: Reply, mode: str) -> None:
    if (reply.routing_mode or "").lower() != mode or model_family(reply.model) not in router_pool(cfg, mode):
        raise ModelError(f"Foundry did not confirm the {mode} routing pool. "
                         "Check the router deployment subset and preview support on the published agent.")


def confirm_support_small(cfg: Settings, reply: Reply) -> None:
    if model_family(reply.model) != cfg.support_small_model:
        raise ModelError(f"Expected {cfg.support_small_model} but Foundry reported {reply.model}. "
                         "Check the configured small support deployment.")


def probability(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ModelError("Decision model returned an invalid probability.")
    return float(value)


async def classify(calls: CallSession, cfg: Settings, text: str) -> tuple[bool, dict[str, Any]]:
    if not cfg.decision_deployment:
        raise ModelError("Configure a Decision deployment for this mode.")
    judgment = await calls.invoke("decision", cfg.decision_deployment,
                                  {"state": text, "questions": {"tier": TIER_QUESTION}})
    try:
        tier = judgment.result["tier"]["choice"]
        confidence = probability(judgment.result["tier"]["probabilities"][tier])
    except (KeyError, TypeError):
        raise ModelError("Decision model did not return a routable choice.") from None
    if tier not in {"small", "frontier"}:
        raise ModelError("Decision model returned an unknown tier.")
    return tier == "small" and confidence >= cfg.decision_confidence_min, {
        "decision_tier": tier, "confidence": confidence,
        "classified_tokens": calls.calls[-1]["usage"]["prompt"],
        "classification_cost_usd": calls.calls[-1]["cost_usd"],
    }


async def route(calls: CallSession, cfg: Settings, policies: str, text: str, timestamp: str,
                ticket: str, *, cache_key: str | None = None) -> tuple[Reply, dict[str, Any]]:
    lane, mode = calls.context.lane, calls.context.mode
    detail: dict[str, Any] = {"tier": "frontier"}
    deployment, kind = cfg.frontier_deployment, "chat"
    router_mode = None
    if lane == "candidate":
        if mode == "small_all":
            deployment, detail["tier"] = cfg.support_deployment, "small"
        else:
            small, decision = await classify(calls, cfg, text)
            detail.update(decision)
            if mode == "foundry_router":
                deployment, kind = cfg.router_deployment, "router"
                router_mode = "cost" if small else "quality"
            elif small:
                deployment, detail["tier"] = cfg.support_deployment, "small"
    fresh_input = mode in {DIRECT_ROUTING_MODE, "foundry_router"}
    explicit_supported = kind == "chat" and (
        cfg.support_small_deployment is not None if detail["tier"] == "small" else fresh_input or cache_key is not None
    )
    reply = await answer(calls, cfg, policies, text, timestamp, ticket, deployment=deployment,
                         kind=kind, policies_first=not fresh_input, cache_prompt=not fresh_input,
                         explicit_supported=explicit_supported,
                         additional=router_controls(cfg, router_mode) if router_mode else None, cache_key=cache_key)
    detail["answer_model"] = reply.model
    if router_mode:
        confirm_router_selection(cfg, reply, router_mode)
        detail.update(router_mode=reply.routing_mode, eligible_models=router_pool(cfg, router_mode),
                      tier="small" if router_mode == "cost" else "frontier")
        for line in calls.calls[-1]["calculation"]:
            if line["label"] == "router fee (all input)":
                detail["routing_fee_usd"] = line["cost_usd"]
    elif detail["tier"] == "small":
        confirm_support_small(cfg, reply)
    return reply, detail
