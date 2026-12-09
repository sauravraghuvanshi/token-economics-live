"""Paired answer-call latency: isolated GPT-5.6-Luna agent vs the live GPT-6-Luna agent and Sol baseline.

Every lane receives the byte-identical Responses body the live direct-routing published-effort path sends
for a routine question. Pre-flight reads agent definitions and deployment metadata without inference.
"""

import argparse
import math
import os
import random
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from statistics import mean, median
from typing import Any
from uuid import uuid4

import httpx
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential, get_bearer_token_provider

from app.agents import AgentSpec, active_version, budget_catalog, catalog
from app.dataset import Request, load_dataset
from app.foundry import (
    ModelError,
    agent_reply,
    deployment_identity,
    response_error,
    response_input,
    retry_delay,
)
from app.grading import grade
from app.guards import save_json
from app.pricing import PriceBook, usd
from app.prompts import estimate, support_prompt
from app.settings import FRONTIER_MODEL, LUNA_VERSIONS, ROOT, Settings, model_family, valid_project_endpoint
from app.usage import Usage

PROJECT = "https://ai-tokecon-q7yxpkuusfxba.services.ai.azure.com/api/projects/token-economics-live"
SCOPE = "https://ai.azure.com/.default"
TEST_AGENT = "tokecon-routing-luna56-none"
TEST_DESCRIPTION = "Token Economics Live | Isolated GPT-5.6-Luna direct latency test."
ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
CAPABILITIES = ("tools", "tool_resources", "structured_inputs", "skills", "toolboxes", "harness")
TIMING_HEADERS = ("openai-processing-ms", "x-envoy-upstream-service-time")
MAX_ATTEMPTS = 6
MAX_WAIT_S = 60.0
PAIRS = (("gpt-5.6-luna", "gpt-6-luna"), ("gpt-5.6-luna", "gpt-6.1-sol"), ("gpt-6-luna", "gpt-6.1-sol"))


class BenchError(RuntimeError):
    """A configuration, identity or transport problem that invalidates further timing."""


@dataclass(frozen=True)
class Lane:
    key: str
    spec: AgentSpec
    family: str
    effort: str | None


def isolated(**values: Any) -> Settings:
    # Ignore any local .env so the lane definitions match what was published, not the developer's overrides.
    return Settings(**{"_env_file": None, **values})


def build_lanes(frontier: str, luna6: str, luna56: str, agent: str, *, baseline: bool = True) -> list[Lane]:
    six = isolated(small_model_family="gpt-6-luna", support_small_deployment=luna6, frontier_deployment=frontier)
    fifty_six = isolated(small_model_family="gpt-5.6-luna", support_small_deployment=luna56,
                         frontier_deployment=frontier)
    lanes = [
        # Same definition the deploy-luna56-test.ps1 script published; active_version refuses any drift.
        Lane("gpt-5.6-luna", replace(budget_catalog(fifty_six)["support-lever-luna"], name=agent,
                                     description=TEST_DESCRIPTION), "gpt-5.6-luna", "none"),
        Lane("gpt-6-luna", budget_catalog(six)["support-lever-luna"], "gpt-6-luna", "none"),
    ]
    if baseline:
        lanes.append(Lane("gpt-6.1-sol", catalog(six)["support-baseline"], FRONTIER_MODEL, None))
    return lanes


def prompt(policies: str, row: Request, stamp: str, ticket: str) -> list[dict[str, Any]]:
    return support_prompt(policies, row.text, stamp, ticket, policies_first=False, explicit=False, key="")[0]


def request_body(spec: AgentSpec, version: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
    # Identical to LiveClient.invoke_agent for a direct-routing answer: explicit mode without a breakpoint
    # disables implicit prompt caching, so repeated policy text cannot favour whichever lane runs second.
    return {"agent_reference": {"type": "agent_reference", "name": spec.name, "version": version},
            "input": response_input(messages), "store": False,
            "prompt_cache_options": {"mode": "explicit"}}


def percentile(values: list[int], share: float) -> int:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def sign_test(wins: int, losses: int) -> float:
    """Two-sided exact sign test; ties are excluded by the caller."""
    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n
    return min(1.0, 2 * tail)


def paired(calls: list[dict[str, Any]], first: str, second: str) -> dict[str, Any] | None:
    timings: dict[tuple[int, str], dict[str, int]] = {}
    for call in calls:
        if call.get("phase") == "timed" and call.get("latency_ms") is not None:
            timings.setdefault((call["round"], call["question"]), {})[call["lane"]] = call["latency_ms"]
    deltas = [row[first] - row[second] for row in timings.values() if first in row and second in row]
    if not deltas:
        return None
    faster, slower = sum(d < 0 for d in deltas), sum(d > 0 for d in deltas)
    return {"first": first, "second": second, "pairs": len(deltas), "first_faster": faster,
            "first_slower": slower, "ties": len(deltas) - faster - slower,
            "median_delta_ms": median(deltas), "mean_delta_ms": round(mean(deltas), 1),
            "sign_test_p": float(f"{sign_test(faster, slower):.3g}")}


def lane_summary(calls: list[dict[str, Any]], lane: str) -> dict[str, Any] | None:
    rows = [call for call in calls if call.get("phase") == "timed" and call["lane"] == lane
            and call.get("latency_ms") is not None]
    if not rows:
        return None
    latency = [row["latency_ms"] for row in rows]
    accepted = [row for row in rows if row["accepted"]]
    cost = sum((Decimal(row["cost_usd"]) for row in rows), Decimal(0))
    return {"calls": len(rows), "accepted": len(accepted), "median_ms": median(latency),
            "p90_ms": percentile(latency, 0.9), "mean_ms": round(mean(latency), 1),
            "median_output_tokens": median(row["usage"]["completion"] for row in rows),
            "cost_usd": usd(cost), "usd_per_accepted": usd(cost / len(accepted)) if accepted else None,
            "throttles": sum(row["throttles"] for row in rows),
            "cached_token_calls": sum(row["usage"]["cached"] > 0 for row in rows),
            "server_median_ms": median(server) if (server := [row["server_ms"] for row in rows
                                                               if row.get("server_ms") is not None]) else None}


class Bench:
    def __init__(self, http: httpx.Client, project: str, token: Callable[[], str], prices: PriceBook,
                 lanes: list[Lane], *, max_usd: Decimal, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], int] = time.perf_counter_ns):
        self.http, self.project, self.token, self.prices = http, project.rstrip("/"), token, prices
        self.lanes, self.max_usd, self.sleep, self.clock = lanes, max_usd, sleep, clock
        self.versions: dict[str, str] = {}
        self.identities: dict[str, str] = {}
        self.spent = Decimal(0)
        self.calls: list[dict[str, Any]] = []

    def get(self, path: str) -> dict[str, Any]:
        try:
            response = self.http.get(f"{self.project}/{path}", params={"api-version": "v1"},
                                     headers={"Authorization": f"Bearer {self.token()}", "Cache-Control": "no-cache"})
        except httpx.RequestError:
            raise BenchError(f"Could not reach Foundry to read {path}.") from None
        if response.status_code != 200:
            raise BenchError(f"Reading {path}: {response_error(response.status_code)}")
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise BenchError(f"Foundry returned invalid metadata for {path}.")
        return data

    def preflight(self) -> dict[str, Any]:
        """Verify each agent's active definition and its deployment's dated model, without inference."""
        report = {}
        for lane in self.lanes:
            spec = lane.spec
            if not ALIAS.fullmatch(spec.name) or not ALIAS.fullmatch(spec.deployment):
                raise BenchError(f"Invalid agent or deployment name for {lane.key}.")
            payload = self.get(f"agents/{spec.name}")
            try:
                version = active_version(payload, spec)
            except ValueError as exc:
                raise BenchError(str(exc)) from None
            definition = payload["versions"]["latest"]["definition"]
            if extra := [key for key in CAPABILITIES if definition.get(key)]:
                raise BenchError(f"{spec.name} has extra capabilities that would change latency: {', '.join(extra)}.")
            try:
                identity = deployment_identity(spec.deployment, self.get(f"deployments/{spec.deployment}"))
            except ModelError as exc:
                raise BenchError(str(exc)) from None
            expected = LUNA_VERSIONS.get(lane.family)
            if model_family(identity) != lane.family or (expected and identity != f"{lane.family}-{expected}"):
                raise BenchError(f"Deployment '{spec.deployment}' serves {identity}, not {lane.family}"
                                 + (f"-{expected}." if expected else "."))
            if self.versions.get(spec.name, version) != version or self.identities.get(lane.key, identity) != identity:
                raise BenchError(f"{spec.name} or its deployment changed during the benchmark.")
            self.versions[spec.name], self.identities[lane.key] = version, identity
            report[lane.key] = {"agent": spec.name, "agent_version": version, "deployment": spec.deployment,
                                "model": identity, "reasoning_effort": lane.effort or "model default",
                                "max_output_tokens": spec.max_output_tokens}
        return report

    def worst_case(self, lane: Lane, messages: list[dict[str, Any]]) -> Decimal:
        rate = self.prices.match(lane.family, self.prices.chat_models)
        if rate is None or rate.input is None or rate.output is None:
            raise BenchError(f"config/pricing.json has no input and output price for {lane.family}.")
        tokens = sum(estimate(msg["content"]) + 8 for msg in messages) + 32
        return (Decimal(tokens) * rate.input + Decimal(lane.spec.max_output_tokens) * rate.output) / 1_000_000

    def post(self, body: dict[str, Any]) -> tuple[httpx.Response, int, int, int]:
        """Return the successful response, its timed POST in ms, throttles and other retries."""
        throttles = retries = 0
        for attempt in range(MAX_ATTEMPTS):
            headers = {"Authorization": f"Bearer {self.token()}"}  # Token refresh is outside the timer.
            start = self.clock()
            try:
                response = self.http.post(f"{self.project}/openai/v1/responses", json=body, headers=headers)
                response.read()
            except httpx.RequestError:
                if attempt == MAX_ATTEMPTS - 1:
                    raise BenchError("Foundry connection failed repeatedly.") from None
                retries += 1
                self.sleep(min(0.5 * 2**attempt, MAX_WAIT_S))
                continue
            elapsed = (self.clock() - start) // 1_000_000
            status = response.status_code
            if status == 200:
                return response, elapsed, throttles, retries
            if (status == 429 or status >= 500) and attempt < MAX_ATTEMPTS - 1:
                throttles += status == 429
                retries += status != 429
                self.sleep(min(retry_delay(response.headers, attempt), MAX_WAIT_S))
                continue
            raise BenchError(response_error(status, response))
        raise AssertionError("Retry loop exhausted.")

    def call(self, lane: Lane, row: Request, messages: list[dict[str, Any]], **meta: Any) -> dict[str, Any]:
        if self.spent + self.worst_case(lane, messages) > self.max_usd:
            raise BenchError(f"Stopping before the next call: it could exceed --max-usd {self.max_usd}.")
        spec, version = lane.spec, self.versions[lane.spec.name]
        body = request_body(spec, version, messages)
        response, elapsed, throttles, retries = self.post(body)
        record: dict[str, Any] = {**meta, "lane": lane.key, "question": row.id, "agent": spec.name,
                                  "agent_version": version, "latency_ms": elapsed, "throttles": throttles,
                                  "retries": retries, "x_request_id": response.headers.get("x-request-id")}
        server = [response.headers.get(name) for name in TIMING_HEADERS]
        if server[0] and server[0].isdecimal():
            record["server_ms"] = int(server[0])
        elif server[1] and server[1].isdecimal():
            record["server_ms"] = int(server[1])
        try:
            reply = agent_reply(response.json(), spec, version, record["x_request_id"], body)
            usage = Usage.normalise("chat", reply.usage)
        except (ModelError, ValueError, KeyError, TypeError) as exc:
            raise BenchError(f"{lane.key}: {exc}") from None
        model = self.identities[lane.key] if reply.model == spec.deployment else reply.model.lower()
        expected = LUNA_VERSIONS.get(lane.family)
        dated = re.search(r"-(\d{4}-\d{2}-\d{2})$", model)
        if model_family(model) != lane.family or (expected and dated and dated.group(1) != expected):
            raise BenchError(f"{lane.key}: Foundry reported {reply.model}, not {lane.family}.")
        bill = self.prices.bill("chat", self.identities[lane.key], usage)
        if bill.cost is None:
            raise BenchError(f"{lane.key}: missing price for {', '.join(bill.missing)}.")
        self.spent += bill.cost
        if lane.effort is not None and (reply.reasoning_effort != lane.effort
                                        or (lane.effort == "none" and usage.reasoning > 0)):
            raise BenchError(f"{lane.key}: Foundry did not confirm the published reasoning effort '{lane.effort}'.")
        failures = grade(reply.result, row.expect)
        record.update(response_id=reply.response_id, response_model=reply.model, verified_model=self.identities[lane.key],
                      reasoning_effort=reply.reasoning_effort, usage=usage.json(), cost_usd=usd(bill.cost),
                      accepted=not failures, failures=failures, output=reply.result)
        self.calls.append(record)
        return record

    def run(self, questions: list[Request], policies: str, rounds: int, rng: random.Random, *,
            warmup: bool, echo: Callable[[str], None] = print) -> None:
        if warmup:
            messages = prompt(policies, questions[0], datetime.now(UTC).isoformat(), f"warmup-{uuid4().hex[:8]}")
            for lane in self.lanes:
                self.call(lane, questions[0], messages, phase="warmup", round=0, position=0)
            echo("Warm-up: one untimed call per lane (TLS and agent resolution).")
        for number in range(1, rounds + 1):
            order = questions[:]
            rng.shuffle(order)
            stamp, token = datetime.now(UTC).isoformat(), uuid4().hex[:8]
            for position, row in enumerate(order, 1):
                messages = prompt(policies, row, stamp, f"{token}-{row.id}")
                lanes = self.lanes[:]
                rng.shuffle(lanes)
                parts = []
                for slot, lane in enumerate(lanes, 1):
                    record = self.call(lane, row, messages, phase="timed", round=number, position=position, slot=slot)
                    parts.append(f"{lane.key} {record['latency_ms']} ms {'ok' if record['accepted'] else 'FAIL'}"
                                 + (f" ({record['throttles']} throttled)" if record["throttles"] else ""))
                echo(f"round {number} {row.id} | " + " | ".join(parts))


def summarize(bench: Bench) -> dict[str, Any]:
    keys = [lane.key for lane in bench.lanes]
    lanes = {key: summary for key in keys if (summary := lane_summary(bench.calls, key))}
    comparisons = [result for first, second in PAIRS if first in keys and second in keys
                   if (result := paired(bench.calls, first, second))]
    return {"lanes": lanes, "comparisons": comparisons}


def report(summary: dict[str, Any], echo: Callable[[str], None] = print) -> None:
    echo(f"{'lane':<14}{'accepted':>10}{'median ms':>11}{'p90 ms':>9}{'mean ms':>10}"
         f"{'out tok':>9}{'USD/accepted':>15}{'throttles':>11}")
    for key, row in summary["lanes"].items():
        per = row["usd_per_accepted"]
        echo(f"{key:<14}{row['accepted']:>5}/{row['calls']:<4}{row['median_ms']:>11}{row['p90_ms']:>9}"
             f"{row['mean_ms']:>10}{row['median_output_tokens']:>9}"
             f"{(Decimal(per).quantize(Decimal('0.000001')) if per else 'n/a')!s:>15}{row['throttles']:>11}")
    echo("Paired by round and question (negative delta = first lane faster):")
    for row in summary["comparisons"]:
        echo(f"  {row['first']} vs {row['second']}: faster {row['first_faster']} / slower {row['first_slower']}"
             f" / tie {row['ties']} of {row['pairs']} | median delta {row['median_delta_ms']} ms"
             f" | mean delta {row['mean_delta_ms']} ms | sign test p={row['sign_test_p']:.2g}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project-endpoint", default=PROJECT)
    parser.add_argument("--tenant", default=os.environ.get("AZURE_TENANT_ID", ""))
    parser.add_argument("--rounds", type=int, default=5, help="Rounds over the six routine questions (1-20).")
    parser.add_argument("--seed", type=int, help="Shuffle seed; recorded in the evidence file.")
    parser.add_argument("--max-usd", type=Decimal, default=Decimal("1.00"), help="Hard spend cap for this run.")
    parser.add_argument("--output", type=Path, default=Path(".data") / "luna56-latency.json")
    parser.add_argument("--frontier-deployment", default=FRONTIER_MODEL)
    parser.add_argument("--luna6-deployment", default="tokecon-luna")
    parser.add_argument("--luna56-deployment", default="tokecon-luna56-test")
    parser.add_argument("--agent", default=TEST_AGENT, help="Isolated GPT-5.6-Luna agent name.")
    parser.add_argument("--no-baseline", action="store_true", help="Skip the GPT-6.1 Sol baseline lane.")
    parser.add_argument("--no-warmup", action="store_true")
    parser.add_argument("--verify-only", action="store_true", help="Pre-flight checks only; no inference.")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 20:
        parser.error("--rounds must be between 1 and 20.")
    if not args.max_usd.is_finite() or args.max_usd <= 0:
        parser.error("--max-usd must be a positive amount.")
    if not valid_project_endpoint(args.project_endpoint):
        parser.error("Use an HTTPS Foundry project endpoint under services.ai.azure.com.")
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**31)
    data = load_dataset()
    questions = [row for row in data.requests["model_routing"] if row.tier == "small"]
    lanes = build_lanes(args.frontier_deployment, args.luna6_deployment, args.luna56_deployment, args.agent,
                        baseline=not args.no_baseline)
    prices = PriceBook.load(ROOT / "config" / "pricing.json")
    credential = AzureCliCredential(tenant_id=args.tenant or "")
    try:
        with httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=False) as http:
            bench = Bench(http, args.project_endpoint, get_bearer_token_provider(credential, SCOPE), prices, lanes,
                          max_usd=args.max_usd)
            return execute(bench, args, data.policies, questions, seed)
    finally:
        credential.close()


def describe(exc: Exception) -> str:
    if isinstance(exc, AzureError):
        return "Azure CLI could not issue a token. Run 'az login' (add --tenant <tenant-id> if needed)."
    return str(exc)


def execute(bench: Bench, args: argparse.Namespace, policies: str, questions: list[Request], seed: int) -> int:
    try:
        preflight = bench.preflight()
    except (BenchError, AzureError) as exc:
        print(f"Pre-flight failed: {describe(exc)} No inference was run.", file=sys.stderr)
        return 1
    for key, row in preflight.items():
        print(f"Verified {key}: {row['agent']} v{row['agent_version']} -> {row['deployment']}"
              f" ({row['model']}, reasoning={row['reasoning_effort']})")
    if args.verify_only:
        print("Pre-flight passed. No inference was run.")
        return 0
    stamp, ticket = "x" * 32, "x" * 16
    worst = sum((bench.worst_case(lane, prompt(policies, row, stamp, ticket))
                 for lane in bench.lanes for row in questions), Decimal(0)) * args.rounds
    if not args.no_warmup:
        worst += sum((bench.worst_case(lane, prompt(policies, questions[0], stamp, ticket)) for lane in bench.lanes),
                     Decimal(0))
    worst = worst.quantize(Decimal("0.0001"))
    if worst > args.max_usd:
        print(f"Worst-case spend {usd(worst)} USD exceeds --max-usd {args.max_usd}. Lower --rounds or raise"
              " --max-usd. No inference was run.", file=sys.stderr)
        return 2
    print(f"Seed {seed}. {args.rounds} rounds x {len(questions)} routine questions x {len(bench.lanes)} lanes,"
          f" sequential, shuffled. Worst-case spend {usd(worst)} USD (cap {args.max_usd}).")
    evidence: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(), "project_endpoint": bench.project, "seed": seed,
        "rounds": args.rounds, "max_usd": str(args.max_usd), "worst_case_usd": usd(worst),
        "questions": [row.id for row in questions], "preflight": preflight,
        "request_layout": "live direct-routing published-effort answer body: fresh input, explicit prompt-cache"
                          " mode without a breakpoint, store=false",
        "timing": "successful HTTP POST only; token acquisition and retry waits are excluded",
    }
    try:
        bench.run(questions, policies, args.rounds, random.Random(seed), warmup=not args.no_warmup)
        evidence["postflight"] = bench.preflight()
    except (BenchError, AzureError) as exc:
        evidence["error"] = describe(exc)
    except KeyboardInterrupt:
        evidence["error"] = "Interrupted by the user."
    evidence.update(finished_at=datetime.now(UTC).isoformat(), spent_usd=usd(bench.spent), calls=bench.calls,
                    summary=summarize(bench))
    save_json(args.output, evidence)
    if bench.calls:
        report(evidence["summary"])
    if "error" in evidence:
        print(f"Stopped: {evidence['error']} Partial evidence was saved.", file=sys.stderr)
    print(f"Spent {usd(bench.spent.quantize(Decimal('0.000001')))} USD. Evidence: {args.output}")
    return 1 if "error" in evidence else 0


if __name__ == "__main__":
    sys.exit(main())
