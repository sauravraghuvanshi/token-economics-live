from typing import Any

from ..agents import ROUTING_BUDGETS, budget_key
from ..calls import CallSession
from ..dataset import DIRECT_ROUTING_MODE
from ..foundry import ModelError, Reply
from ..settings import FRONTIER_MODEL, Settings, model_family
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
PROFILE_ROUTING_MODES = (DIRECT_ROUTING_MODE, "foundry_router")


ANSWER_GUIDES = {
    "small": "Give the shortest complete answer, usually one cited sentence. Include the required fact, condition and next step. No introduction or recap.",
    "frontier": "Give one short cited sentence per requested action. For calculations, show the essential arithmetic and result once. Keep all required conditions, refusals and next steps; omit any recap.",
}


def router_pool(cfg: Settings, mode: str) -> list[str]:
    return {"cost": [cfg.support_small_model], "quality": [FRONTIER_MODEL]}[mode]


def router_controls(cfg: Settings, mode: str) -> dict[str, Any]:
    return {"routing_config": {
        "mode": mode, "models": router_pool(cfg, mode), "session_affinity": {"strategy": "none"},
    }}


def confirm_router_selection(cfg: Settings, reply: Reply, mode: str) -> None:
    if (reply.routing_mode or "").lower() != mode or model_family(reply.model) not in router_pool(cfg, mode):
        raise ModelError(f"Foundry did not confirm the {mode} routing pool. "
                         "Check the router deployment subset and preview support on the published agent.")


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
            deployment, detail["tier"] = cfg.active_small_deployment, "small"
        else:
            small, decision = await classify(calls, cfg, text)
            detail.update(decision)
            if mode == "foundry_router":
                deployment, kind = cfg.router_deployment, "router"
                router_mode = "cost" if small else "quality"
            elif small:
                deployment, detail["tier"] = cfg.active_small_deployment, "small"
    fresh_input = mode in PROFILE_ROUTING_MODES
    controls = router_controls(cfg, router_mode) if router_mode else {}
    guide = effort = None
    if lane == "candidate" and fresh_input:
        detail["answer_profile"] = "published_effort" if calls.context.published_effort else cfg.routing_answer_profile
        if calls.context.published_effort:
            effort = ROUTING_BUDGETS[budget_key(mode, router_mode == "cost" or detail["tier"] == "small")][1]
        elif cfg.routing_answer_profile == "adaptive":
            detail["answer_guide"] = "small" if router_mode == "cost" or detail["tier"] == "small" else "frontier"
            guide = ANSWER_GUIDES[detail["answer_guide"]]
    explicit_supported = kind == "chat" and (detail["tier"] == "small" or fresh_input or cache_key is not None)
    reply = await answer(calls, cfg, policies, text, timestamp, ticket, deployment=deployment,
                         kind=kind, policies_first=not fresh_input, cache_prompt=not fresh_input,
                         explicit_supported=explicit_supported,
                         router_model=router_pool(cfg, router_mode)[0] if router_mode else None,
                         additional=controls, cache_key=cache_key, answer_guide=guide, published_effort=effort)
    detail["answer_model"] = reply.effective_model
    if router_mode:
        confirm_router_selection(cfg, reply, router_mode)
        detail.update(router_mode=reply.routing_mode, eligible_models=router_pool(cfg, router_mode),
                      tier="small" if router_mode == "cost" else "frontier")
        for line in calls.calls[-1]["calculation"]:
            if line["label"] == "router fee (all input)":
                detail["routing_fee_usd"] = line["cost_usd"]
    return reply, detail
