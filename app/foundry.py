"""Foundry v1 clients and retry policy. Requests and transport failures never log credentials."""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
import openai
from azure.core.exceptions import AzureError
from azure.identity.aio import (
    AzureCliCredential,
    DefaultAzureCredential,
    ManagedIdentityCredential,
    get_bearer_token_provider,
)
from openai import AsyncOpenAI

from .agents import AgentSpec, active_version, budget_catalog, catalog, lane_keys
from .settings import Settings, valid_project_endpoint


@dataclass(frozen=True)
class CallContext:
    lever: str
    mode: str
    lane: str
    request_id: str
    index: int = 0
    attempt: int = 0
    published_effort: bool = False


@dataclass(frozen=True)
class Reply:
    model: str
    result: Any
    usage: dict[str, Any]
    request_id: str | None = None
    fixture_latency_ms: int | None = None
    agent: str | None = None
    agent_version: str | None = None
    response_id: str | None = None
    sent: dict[str, Any] | None = None
    routing_mode: str | None = None
    reasoning_effort: str | None = None
    deployment_model: str | None = None
    verbosity: str | None = None

    @property
    def effective_model(self) -> str:
        return self.deployment_model or self.model


class ModelClient(Protocol):
    async def invoke(self, kind: str, deployment: str, body: dict[str, Any], ctx: CallContext) -> Reply: ...
    async def close(self) -> None: ...


class ModelError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, attempts: int = 0):
        super().__init__(message)
        self.status = status
        self.retries = attempts


class ModelMismatch(ModelError):
    def __init__(self, expected: str, actual: str, detail: str = ""):
        super().__init__(f"Expected {expected} but Foundry reported {actual}. "
                         + (detail or "Check the deployed model and agent."))
        self.expected = expected


def retry_delay(headers: httpx.Headers, attempt: int) -> float:
    for key in ("retry-after-ms", "x-ms-retry-after-ms", "retry-after"):
        value = headers.get(key)
        if value is None:
            continue
        try:
            seconds = float(value) / (1000 if key.endswith("-ms") else 1)
            if 0 <= seconds < float("inf"):
                return seconds
        except ValueError:
            if key == "retry-after":
                try:
                    return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    pass
    return 0.5 * 2**attempt


def response_error(status: int, response: httpx.Response | None = None) -> str:
    if status == 400 and response is not None:
        # Provider messages can contain prompt content. Expose only recognized API field names.
        try:
            data = response.json()
        except ValueError:
            data = None
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            fields = ("agent_reference", "reasoning_effort", "reasoning.effort", "reasoning", "effort", "text.verbosity",
                      "verbosity", "text.format", "text", "response_format", "json_schema", "prompt_cache_options", "routing_config")
            named = [field for field in fields if error.get("param") == field]
            if not named and isinstance(message := error.get("message"), str):
                words = set(re.findall(r"\b\w+(?:\.\w+)*", message.casefold()))
                named = [field for field in fields if field in words]
            if named:
                return f"Foundry rejected a request parameter (HTTP 400; provider identified: {', '.join(named)})."
    return {
        400: "Foundry rejected a request parameter or the requested model capability.",
        401: "Foundry did not accept the Entra credentials.",
        403: "Foundry denied access. Check the managed identity role and resource networking.",
        404: "Foundry could not find the agent, deployment, or API endpoint.",
        429: "Foundry rate limit reached. Make another attempt when quota is available.",
    }.get(status, f"Foundry returned HTTP {status}.")


async def with_retry(send: Callable[[], Awaitable[Reply]]) -> tuple[Reply, int]:
    for attempt in range(3):
        try:
            async with asyncio.timeout(60):
                return await send(), attempt
        except (openai.APIStatusError, httpx.HTTPStatusError) as exc:
            status = exc.response.status_code
            if attempt < 2 and (status == 429 or 500 <= status < 600):
                await asyncio.sleep(retry_delay(exc.response.headers, attempt))
                continue
            raise ModelError(response_error(status, exc.response), status, attempt) from None
        except (TimeoutError, openai.APIConnectionError, httpx.RequestError, AzureError):
            raise ModelError("Foundry connection or Entra authentication failed.", attempts=attempt) from None
    raise AssertionError("Retry loop exhausted.")


def response_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for msg in messages:
        content = msg["content"]
        parts = [{"text": content}] if isinstance(content, str) else content
        result.append({"type": "message", "role": msg["role"],
                       "content": [{**part, "type": "input_text"} for part in parts]})
    return result


def deployment_identity(alias: str, data: dict[str, Any]) -> str:
    """Return the dated model behind a project deployment alias, or refuse unverifiable metadata."""
    name, version, sku = data.get("modelName"), data.get("modelVersion"), data.get("sku")
    if (data.get("type") != "ModelDeployment" or data.get("name") != alias
            or str(data.get("modelPublisher")).casefold() != "openai"
            or not isinstance(sku, dict) or sku.get("name") != "GlobalStandard"
            or not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
            or not isinstance(version, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version)):
        raise ModelError(f"Foundry did not confirm the alias, publisher, model version and GlobalStandard SKU for '{alias}'.")
    return f"{name.lower()}-{version}"


def agent_reply(data: dict[str, Any], spec: AgentSpec, version: str,
                request_id: str | None, sent: dict[str, Any]) -> Reply:
    reference = data.get("agent_reference") or {}
    response_id = data.get("id")
    usage, model = data.get("usage"), data.get("model")
    if (reference.get("name") != spec.name or reference.get("version") != version
            or not isinstance(response_id, str) or not response_id):
        raise ModelError("Foundry did not confirm execution by the selected agent version.")
    if not isinstance(model, str) or not model or not isinstance(usage, dict):
        raise ModelError("The Foundry agent response is missing model or usage details.")
    messages = [part["text"] for item in (data.get("output") or [])
                if item.get("type") == "message" and item.get("role") == "assistant"
                for part in item["content"] if part.get("type") == "output_text"]
    text = "".join(messages) if data.get("status") == "completed" else ""
    selection = data.get("model_selection_details")
    router = selection.get("model_router_details") if isinstance(selection, dict) else None
    mode = router.get("mode") if isinstance(router, dict) else None
    reasoning = data.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    text_options = data.get("text")
    verbosity = text_options.get("verbosity") if isinstance(text_options, dict) else None
    return Reply(model, text, usage, request_id, agent=spec.name, agent_version=version,
                 response_id=response_id, sent=sent, routing_mode=mode.lower() if isinstance(mode, str) else None,
                 reasoning_effort=effort if isinstance(effort, str) else None,
                 verbosity=verbosity if isinstance(verbosity, str) else None)


class LiveClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.credential: ManagedIdentityCredential | AzureCliCredential | DefaultAzureCredential
        if os.getenv("WEBSITE_SITE_NAME"):
            self.credential = ManagedIdentityCredential()
        elif settings.azure_tenant_id:
            self.credential = AzureCliCredential(tenant_id=settings.azure_tenant_id)
        else:
            self.credential = DefaultAzureCredential()
        self.token = get_bearer_token_provider(self.credential, settings.azure_token_scope)
        self.project_token = get_bearer_token_provider(self.credential, "https://ai.azure.com/.default")
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30)
        self.http = httpx.AsyncClient(timeout=60, follow_redirects=False, limits=limits)
        self.openai_http = httpx.AsyncClient(timeout=60, follow_redirects=False)
        self.openai = AsyncOpenAI(
            base_url=settings.azure_openai_base_url, api_key=self.token, max_retries=0,
            timeout=60, http_client=self.openai_http,
        )
        self.project = settings.foundry_project_endpoint.rstrip("/")
        self.agents = catalog(settings)
        self.budget_agents = budget_catalog(settings)
        self.versions: dict[str, str] = {}

    async def deployment_model(self, alias: str, *, project_call: bool) -> str:
        if not valid_project_endpoint(self.project) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", alias):
            raise ModelError("Invalid project endpoint or deployment alias for model verification.")
        if not project_call:
            host = urlsplit(self.project).hostname or ""
            account = host.removesuffix(".services.ai.azure.com")
            if urlsplit(self.settings.azure_openai_base_url).hostname not in {host, f"{account}.openai.azure.com"}:
                raise ModelError("The inference endpoint and the project deployment are on different accounts.")
        try:
            token = await self.project_token()
            response = await self.http.get(
                f"{self.project}/deployments/{alias}", params={"api-version": "v1"},
                headers={"Authorization": f"Bearer {token}", "Cache-Control": "no-cache"}, timeout=10,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"Deployment metadata for '{alias}' returned HTTP {exc.response.status_code}.") from None
        except (httpx.RequestError, AzureError, ValueError):
            raise ModelError(f"Could not read Foundry deployment metadata for '{alias}'.") from None
        if not isinstance(data, dict):
            raise ModelError(f"Foundry returned invalid deployment metadata for '{alias}'.")
        if not project_call and data.get("connectionName") and data["connectionName"] != account:
            raise ModelError("Cannot verify a direct account response against a deployment from another connection.")
        return deployment_identity(alias, data)

    async def agent_version(self, spec: AgentSpec) -> str:
        if spec.name in self.versions:
            return self.versions[spec.name]
        try:
            token = await self.project_token()
            response = await self.http.get(
                f"{self.project}/agents/{spec.name}", params={"api-version": "v1"},
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
            version = active_version(response.json(), spec)
        except httpx.HTTPStatusError as exc:
            raise ModelError(response_error(exc.response.status_code), exc.response.status_code) from None
        except (httpx.RequestError, AzureError):
            raise ModelError("Foundry agent lookup or Entra authentication failed.") from None
        except ValueError:
            raise ModelError(f"Publish the expected active definition of {spec.name}.") from None
        return self.versions.setdefault(spec.name, version)

    async def invoke_agent(self, spec: AgentSpec, body: dict[str, Any]) -> Reply:
        version = await self.agent_version(spec)
        sent = {
            "agent_reference": {"type": "agent_reference", "name": spec.name, "version": version},
            "input": response_input(body["messages"]),
            "store": False,
            **body.get("extra_body", {}),
        }
        token = await self.project_token()
        headers = {"Authorization": f"Bearer {token}"}
        if "routing_config" in sent:
            headers["Foundry-Features"] = "ModelRouterControls=V1Preview"
        response = await self.http.post(
            f"{self.project}/openai/v1/responses", json=sent, headers=headers,
        )
        response.raise_for_status()
        return agent_reply(response.json(), spec, version, response.headers.get("x-request-id"), sent)

    async def invoke(self, kind: str, deployment: str, body: dict[str, Any], ctx: CallContext) -> Reply:
        if kind in {"chat", "router"}:
            schema = body.get("response_format", {}).get("json_schema", {}).get("name")
            if ctx.lane in {"control", "candidate"} and schema != "invoice_review":
                lever = "retry_killswitch" if schema == "invoice" else ctx.lever
                keys = lane_keys(lever, ctx.mode)[ctx.lane]
                specs = self.budget_agents if ctx.published_effort else self.agents
                matching = [specs[key] for key in keys if key in specs and specs[key].deployment == deployment]
                if len(matching) != 1 or matching[0].schema != body.get("response_format"):
                    raise ModelError("There is no matching Foundry agent for this lane and model.")
                if ctx.lever == "prompt_caching" and self.settings.prompt_cache_reasoning_effort == "low":
                    body = {**body, "extra_body": {**body.get("extra_body", {}), "reasoning": {"effort": "low"}}}
                return await self.invoke_agent(matching[0], body)
            # Health probes and the optional reviewer are not benchmark generation lanes.
            completion = await self.openai.chat.completions.create(model=deployment, **body)
            value = (completion.choices[0].message.content or "") if completion.choices else ""
            return Reply(completion.model, value, completion.usage.model_dump() if completion.usage else {},
                         completion._request_id)
        if kind == "embedding":
            embedding = await self.openai.embeddings.create(model=deployment, **body)
            return Reply(embedding.model, embedding.data[0].embedding if embedding.data else None,
                         embedding.usage.model_dump() if embedding.usage else {}, embedding._request_id)
        if kind == "decision":
            token = await self.token()
            response = await self.http.post(
                f"{self.settings.foundry_endpoint.rstrip('/')}/providers/microsoft/v1/systemone",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": deployment, **body},
            )
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise ModelError("Decision endpoint returned an invalid response.")
            model, usage = result.get("model"), result.get("usage")
            return Reply(model if isinstance(model, str) else "", result.get("answers"),
                         usage if isinstance(usage, dict) else {}, response.headers.get("x-request-id"))
        raise ValueError(f"Unknown Foundry call kind: {kind}")

    async def close(self) -> None:
        await self.openai.close()
        await self.http.aclose()
        await self.credential.close()
