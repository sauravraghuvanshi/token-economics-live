from typing import Any

from ..calls import CallSession
from ..foundry import Reply
from ..prompts import ANSWER_SCHEMA, support_prompt
from ..settings import FRONTIER_MODEL, Settings


async def answer(
    calls: CallSession, settings: Settings, policies: str, question: str, timestamp: str, ticket: str,
    *, deployment: str | None = None, kind: str = "chat", policies_first: bool = True,
    explicit_supported: bool = True, cache_prompt: bool = True,
    additional: dict[str, Any] | None = None, cache_key: str | None = None, router_model: str | None = None,
    answer_guide: str | None = None, published_effort: str | None = None,
) -> Reply:
    explicit = explicit_supported and settings.prompt_cache_mode == "explicit"
    messages, extra = support_prompt(
        policies, question, timestamp, ticket, policies_first=policies_first and (cache_prompt or explicit),
        explicit=explicit and cache_prompt, key=cache_key or settings.prompt_cache_key,
    )
    if not cache_prompt and explicit:
        # An explicit policy without a breakpoint disables implicit reads and writes.
        extra = {"prompt_cache_options": {"mode": "explicit"}}
    if additional:
        extra.update(additional)
    if answer_guide:
        messages.append({"role": "user", "content": answer_guide})
    body = {"messages": messages, "response_format": ANSWER_SCHEMA, "max_completion_tokens": 600}
    if extra:
        body["extra_body"] = extra
    target = deployment or settings.frontier_deployment
    expected = settings.support_small_model if target == settings.active_small_deployment else FRONTIER_MODEL
    return await calls.invoke(kind, target, body, expected_model=expected if kind == "chat" else router_model,
                              published_effort=published_effort)
