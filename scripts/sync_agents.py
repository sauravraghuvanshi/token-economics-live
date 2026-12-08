"""Read back or publish the demo's base agents or its isolated routing pilot agents."""

import argparse
import os

import httpx
from azure.identity import AzureCliCredential

from app.agents import active_version, budget_catalog, catalog
from app.settings import Settings, valid_project_endpoint


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-endpoint", default=os.environ.get("FOUNDRY_PROJECT_ENDPOINT", ""))
    parser.add_argument("--tenant-id", default=os.environ.get("AZURE_TENANT_ID"))
    parser.add_argument("--agent", help="Verify or publish only this exact Foundry agent name.")
    parser.add_argument("--routing-budgets", action="store_true", help="Stage only the three isolated routing candidates.")
    parser.add_argument("--small-deployment", help="Exact current Luna deployment alias for the routing pilot.")
    parser.add_argument("--apply", action="store_true", help="Publish when a definition does not match.")
    opts = parser.parse_args()
    if not valid_project_endpoint(opts.project_endpoint):
        parser.error("Use an HTTPS Foundry project endpoint under services.ai.azure.com.")
    if opts.small_deployment and not opts.routing_budgets:
        parser.error("--small-deployment is for --routing-budgets.")
    cfg = Settings(foundry_project_endpoint=opts.project_endpoint)
    if opts.small_deployment:
        cfg = cfg.model_copy(update={"support_small_deployment": opts.small_deployment})
        if cfg.active_small_deployment != opts.small_deployment:
            parser.error("Use the existing approved Luna deployment, not a retired model.")
    definitions = budget_catalog(cfg) if opts.routing_budgets else catalog(cfg)
    targets = [spec for spec in definitions.values() if opts.agent is None or spec.name == opts.agent]
    if not targets:
        parser.error(f"Unknown demo agent: {opts.agent}")
    credential = AzureCliCredential(tenant_id=opts.tenant_id or "")
    token = credential.get_token("https://ai.azure.com/.default")
    with httpx.Client(base_url=opts.project_endpoint.rstrip("/") + "/", timeout=45,
                      headers={"Authorization": f"Bearer {token.token}"}, follow_redirects=False) as client:
        if opts.routing_budgets:
            # Never stage a pilot against a guessed model alias or change a working agent to match it.
            base = catalog(cfg)
            for key, target in definitions.items():
                if target not in targets:
                    continue
                source = base[key]
                check = client.get(f"agents/{source.name}", params={"api-version": "v1"})
                check.raise_for_status()
                active_version(check.json(), source)
        for spec in targets:
            response = client.get(f"agents/{spec.name}", params={"api-version": "v1"})
            if response.status_code != 404:
                response.raise_for_status()
            try:
                version = active_version(response.json() if response.status_code == 200 else {}, spec)
            except ValueError as exc:
                if not opts.apply:
                    raise SystemExit(str(exc)) from None
                if response.status_code == 200:
                    print(f"{spec.name}: publishing an updated definition.", flush=True)
                exists = response.status_code == 200
                path = f"agents/{spec.name}/versions" if exists else "agents"
                definition = {"description": spec.description, "definition": spec.definition()}
                response = client.post(path, params={"api-version": "v1"},
                                       json=definition if exists else {"name": spec.name, **definition})
                if response.is_error:
                    problem = response.json().get("error", {}).get("message", response.reason_phrase)
                    raise SystemExit(f"{spec.name}: HTTP {response.status_code} {problem}")
                response = client.get(f"agents/{spec.name}", params={"api-version": "v1"})
                response.raise_for_status()
                version = active_version(response.json(), spec)
            print(f"{spec.name} v{version} | {spec.deployment}", flush=True)


if __name__ == "__main__":
    main()
