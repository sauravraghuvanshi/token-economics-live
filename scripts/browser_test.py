"""Verify the presenter in Chromium at projector and mobile sizes."""

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Browser, Cookie, Locator, Page, Request, Response, expect, sync_playwright

from app.dataset import DIRECT_ROUTING_MODE
from app.guards import save_json
from app.presenter import BENCHMARK_MODES
from app.settings import LUNA_MODELS, model_family

MODE_USE_CHECKS = {
    "default": "still generates each answer",
    DIRECT_ROUTING_MODE: "without a second router",
    "foundry_router": "router fee and any cache writes",
    "decision_router": "reusable policy prefix",
    "small_all": "no classifier or escalation",
    "fact_guarded": "Only matching facts reuse an answer",
    "naive": "wrong hit",
    "guardrails": "one attempt plus up to two retries",
    "no_retries": "one attempt, with no retries",
    "tight": "last paid attempt can cross the cap",
}


def verify_mode_help(page: Page, mode: str) -> None:
    expect(page.locator("#mode")).to_have_attribute("aria-describedby", "mode-help")
    help_text = page.locator("#mode-help")
    expect(help_text).to_be_visible()
    expect(help_text).to_contain_text("When to use")
    expect(help_text).to_contain_text(MODE_USE_CHECKS[mode])


def sign_in(browser: Browser, base_url: str) -> list[Cookie]:
    context = browser.new_context(base_url=base_url)
    try:
        for path in ("/api/config", "/api/scoreboard", "/api/demo"):
            result = context.request.get(path, max_redirects=0)
            if result.status not in (302, 401):
                raise AssertionError(f"Anonymous {path} returned {result.status}, expected a sign-in challenge.")

        def account_picker(request: Request) -> bool:
            target = urlsplit(request.url)
            return (request.is_navigation_request() and target.scheme == "https"
                    and target.hostname == "login.microsoftonline.com"
                    and parse_qs(target.query).get("prompt") == ["select_account"])

        page = context.new_page()
        print("Complete Microsoft sign-in in the browser. The session won't be saved to disk.", flush=True)
        with page.expect_request(account_picker):
            page.goto("/.auth/login/aad?post_login_redirect_uri=%2F", wait_until="domcontentloaded")
        expect(page.get_by_role("button", name="Demo mode")).to_be_enabled(timeout=180_000)
        cookies = context.cookies(base_url)
        if not any(cookie["name"] == "AppServiceAuthSession" for cookie in cookies):
            raise AssertionError("Microsoft sign-in did not establish an App Service session.")
        return cookies
    finally:
        context.close()


def select_experiment(page: Page, title: str, mode: str) -> None:
    page.get_by_role("navigation", name="Demo levers").get_by_role("button", name=title, exact=True).click()
    page.locator("#mode").select_option(mode)
    verify_mode_help(page, mode)


def open_mode(page: Page, title: str, mode: str) -> None:
    select_experiment(page, title, mode)
    brief = page.get_by_role("region", name="Experiment setup")
    for label in ("Without the lever", "With the lever", "What to look for"):
        expect(brief.get_by_role("heading", name=re.compile(label))).to_be_visible()
    expect(brief.locator(".brief-part > p")).to_have_count(3)


def verify_layout(page: Page) -> None:
    if page.evaluate("document.documentElement.scrollWidth > window.innerWidth"):
        raise AssertionError("The page scrolls horizontally.")
    if re.search(r"[\u0900-\u097f]", page.locator("body").inner_text()):
        raise AssertionError("The English presenter contains Devanagari text.")


def verify_howto(page: Page, badge: str) -> None:
    opener = page.get_by_role("button", name="How to implement")
    opener.click()
    howto = page.get_by_role("dialog", name="How to implement")
    expect(howto.locator(".diff pre")).to_have_count(2)
    expect(howto.get_by_text(badge, exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(howto).not_to_be_visible()
    expect(opener).to_be_focused()


def verify_progress(page: Page, count: int, inputs: str, timeout: int = 5_000) -> None:
    expect(page.locator("#progress")).to_have_text(f"{count}/{count} {inputs} compared · complete", timeout=timeout)
    expect(page.locator("#run-meter")).to_have_attribute("max", str(count))
    expect(page.locator("#run-meter")).to_have_attribute("value", str(count))


def submit_run(page: Page, count: int, code: str | None) -> Response:
    page.locator("#count").select_option(str(count))
    with page.expect_response(
        lambda response: urlsplit(response.url).path == "/api/runs" and response.request.method == "POST"
    ) as submitted:
        page.locator("#run").click()
        if code and not page.evaluate("sessionStorage.getItem('demo-access') !== null"):
            page.get_by_label("Access code", exact=True).fill(code)
            page.get_by_role("button", name="Continue", exact=True).click()
    current = urlsplit(page.url)
    response = submitted.value
    assert response.request.header_value("origin") == f"{current.scheme}://{current.netloc}"
    assert response.request.header_value("referer") == page.url
    return response


def start_run(page: Page, count: int, code: str | None, timeout: int = 5_000, *, inputs: str = "requests") -> None:
    response = submit_run(page, count, code)
    assert response.status == 202, f"POST /api/runs returned HTTP {response.status}."
    verify_progress(page, count, inputs, timeout)
    expect(page.locator("#kpis .metric-value")).to_have_count(4)
    expect(page.locator("#kpis").get_by_text("Cost per accepted outcome", exact=True)).to_be_visible()
    expect(page.locator("#kpis").get_by_text("Total model cost", exact=True)).to_have_count(0)
    expect(page.locator("#kpis").get_by_text("Average latency", exact=True)).to_be_visible()
    expect(page.locator("#requests .lane-head")).to_have_count(count * 2)


def lane_receipt(page: Page, request_id: str, lane: str) -> Locator:
    return page.locator(".lane").filter(
        has=page.get_by_role("button", name=f"Inspect {request_id} {lane}", exact=True)
    )


def verify_invoice_handoffs(page: Page, mode: str, count: int) -> None:
    stop, stop_label = {
        "guardrails": ("The attempt limit was reached.", "attempt limit"),
        "no_retries": ("This mode allows only one attempt.", "single-attempt rule"),
        "tight": ("The document spend cap stopped further attempts.", "spend cap"),
    }[mode]
    guardrails = mode == "guardrails"
    chain = "Attempt 1 ✕ → Attempt 2 ✕ → Attempt 3 ✕" if guardrails else "Attempt 1 ✕"
    expect(page.locator("#readout")).to_contain_text(f"stopped by the {stop_label}")
    fixtures = [("inv-03", "USD", "NWA-20931", "6,000"), ("inv-06", "EUR", "FD-2026-118", "5,000")]
    for request_id, currency, number, total in fixtures[:2 if count == 6 else 1]:
        receipt = lane_receipt(page, request_id, "candidate")
        expect(receipt.locator(".attempt-chain")).to_have_text(chain)
        expect(receipt.locator(".receipt-grade")).to_have_text("Handoff")
        expect(receipt.get_by_text("FX tool simulated", exact=False)).to_be_visible()
        handoff = receipt.get_by_role("region", name="Human handoff")
        expect(handoff).to_contain_text(stop)
        expect(handoff).to_contain_text(f"The simulated currency tool has no {currency} rate.")
        expect(handoff).to_contain_text("Last extraction (unapproved)")
        expect(handoff).to_contain_text(re.compile(fr"{number} · .+ · {currency} {total}"))
        expect(handoff).to_contain_text("Input needed")
        expect(handoff).to_contain_text(f"a verified {currency}-to-INR exchange rate for the invoice date and its source")
        baseline = lane_receipt(page, request_id, "control")
        expect(baseline.locator(".attempt-chain")).to_contain_text(re.compile(r"Attempt 6.*safety ceiling"))
        expect(baseline.get_by_role("region", name="Human handoff")).to_have_count(0)

    for lane in ("control", "candidate"):
        clean = lane_receipt(page, "inv-01", lane)
        expect(clean.locator(".attempt-chain")).to_have_text("Attempt 1 ✓ → Accepted")
        expect(clean.locator(".receipt-grade")).to_have_text("✓ Pass")
        expect(clean.get_by_role("region", name="Human handoff")).to_have_count(0)
    if mode == "no_retries":
        handoff = lane_receipt(page, "inv-02", "candidate").get_by_role("region", name="Human handoff")
        expect(handoff).to_contain_text("The invoice did not pass after 1 attempt.")
        expect(handoff).to_contain_text("Confirm the correct total and taxes from the invoice.")
    if guardrails:
        for lane in ("control", "candidate"):
            expect(lane_receipt(page, "inv-02", lane).locator(".attempt-chain")).to_have_text(
                "Attempt 1 ✕ → Attempt 2 ✓ → Accepted"
            )
        opener = page.get_by_role("button", name="Inspect inv-03 candidate", exact=True)
        opener.click()
        drawer = page.get_by_role("dialog", name="inv-03 · candidate")
        handoff = drawer.get_by_role("region", name="Human handoff")
        expect(drawer.get_by_text("Needs human review", exact=False)).to_be_visible()
        expect(handoff).to_contain_text("The invoice did not pass after 3 attempts.")
        expect(handoff).to_contain_text("a verified USD-to-INR exchange rate")
        expect(drawer.get_by_text("Extra transport attempts: 0", exact=True).first).to_be_visible()
        verify_layout(page)
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()


def verify_fake_mode(page: Page, title: str, mode: str, count: int, code: str | None, support_small_model: str) -> None:
    open_mode(page, title, mode)
    start_run(page, count, code, inputs="documents" if title == "Attempts & kill switch" else "requests")
    expect(page.locator("#status")).to_have_text("FAKE DATA")

    def candidate(request_id: str) -> Locator:
        return lane_receipt(page, request_id, "candidate")

    if mode in {DIRECT_ROUTING_MODE, "foundry_router"}:
        expect(page.locator("#readout strong")).to_have_text("Lower cost and latency")
        expect(page.locator("#readout")).to_contain_text("ms choosing a tier")
    if mode == "default":
        expect(candidate("pc-01").get_by_text(re.compile(r"\d written"))).to_be_visible()
        expect(candidate("pc-02").get_by_text(re.compile(r"\d cached"))).to_be_visible()
    elif mode == "foundry_router":
        expect(candidate("mr-01").locator(".receipt-model")).to_have_text(support_small_model)
        expect(candidate("mr-03").locator(".receipt-model")).to_have_text("gpt-6.1-sol")
        expect(candidate("mr-01").get_by_text("Routing fee", exact=False)).to_be_visible()
        expect(candidate("mr-01").get_by_text("Low-cost pool", exact=False)).to_be_visible()
        expect(candidate("mr-03").get_by_text("Quality pool", exact=False)).to_be_visible()
        expect(page.locator("#kpis").get_by_text("2 models", exact=True)).to_be_visible()
        expect(page.locator("#readout")).to_contain_text("Input-cache reads: 0 → 0; writes: 0 → 0.")
    elif mode in {"decision_router", DIRECT_ROUTING_MODE}:
        expect(candidate("mr-01").locator(".receipt-model")).to_have_text(support_small_model)
        expect(candidate("mr-03").locator(".receipt-model")).to_have_text("gpt-6.1-sol")
        expect(candidate("mr-01").get_by_text("small recommendation", exact=False)).to_be_visible()
        expect(candidate("mr-03").get_by_text("frontier recommendation", exact=False)).to_be_visible()
        if mode == DIRECT_ROUTING_MODE:
            expect(page.locator("#readout")).to_contain_text("Answers were sent directly to the selected agents.")
            expect(page.locator("#readout")).to_contain_text("Input-cache reads: 0 → 0; writes: 0 → 0.")
            expect(candidate("mr-01").get_by_text("Routing fee", exact=False)).to_have_count(0)
            profile = page.get_by_label("Answer profile")
            profile.select_option("published_effort")
            expect(page.locator("#replay")).to_be_disabled()
            expect(page.locator("#mode-help")).to_contain_text("staged agents")
            start_run(page, 5, code)
            page.get_by_role("button", name="Inspect mr-01 candidate", exact=True).click()
            expect(page.get_by_role("dialog").get_by_text("Reasoning effort in published agent:", exact=False)).to_be_visible()
            page.keyboard.press("Escape")
            profile.select_option("default")
    elif mode == "small_all":
        expect(candidate("mr-03").locator(".receipt-model")).to_have_text(support_small_model)
        expect(candidate("mr-03").get_by_text("✕ Miss", exact=True)).to_be_visible()
    elif mode == "fact_guarded":
        expect(page.locator("#readout")).to_contain_text("Input-cache reads: 0 → 0; writes: 0 → 0.")
        for request_id in ("rc-02", "rc-05", "rc-08", "rc-09"):
            expect(candidate(request_id).get_by_text("model skipped", exact=False)).to_be_visible()
        expect(candidate("rc-06").get_by_text("Model used → stored", exact=False)).to_be_visible()
        expect(candidate("rc-10").get_by_text("Bypassed:", exact=False)).to_be_visible()
        page.get_by_label("Ask a question against the cache").fill("Could you clarify when an approved card refund will arrive?")
        page.get_by_role("button", name="Ask · not graded", exact=True).click()
        expect(page.locator("#follow-up-result")).to_have_text(re.compile(r"^hit .* \$0\.00000 · not graded"))
        page.get_by_role("button", name="Clear cache", exact=True).click()
        expect(page.locator("#cache-entries")).to_have_text("Cache is empty.")
    elif mode == "naive":
        for request_id in ("rc-03", "rc-06"):
            expect(candidate(request_id).get_by_text("Wrong answer from cache", exact=False)).to_be_visible()
    else:
        verify_invoice_handoffs(page, mode, count)

    verify_howto(page, "FAKE DATA")
    verify_layout(page)


def verify_inspect(page: Page, lane: str, agent: str | None = None) -> None:
    opener = page.get_by_role("button", name=f"Inspect pc-02 {lane}", exact=True)
    opener.click()
    drawer = page.get_by_role("dialog", name=f"pc-02 · {lane}")
    expect(drawer.get_by_text("Raw usage", exact=True)).to_be_visible()
    expect(drawer.get_by_text(re.compile(r"^Call latency: \d"))).to_be_visible()
    if agent:
        expect(drawer.get_by_text(agent, exact=True)).to_be_visible()
        expect(drawer.get_by_text("Agent version:", exact=False)).to_be_visible()
        expect(drawer.get_by_text("Foundry response ID:", exact=False)).to_be_visible()
    if lane == "candidate":
        expect(drawer.get_by_text(re.compile(r"cached read.+/ 1,000,000", re.I))).to_be_visible()
    verify_layout(page)
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()


def verify_scoreboard_landing(page: Page) -> None:
    tab = page.get_by_role("button", name="Scoreboard", exact=True)
    expect(tab).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Scoreboard", exact=True)).to_be_visible()
    expect(page.locator("#bench")).to_be_hidden()
    scoreboard = page.get_by_role("region", name="Scoreboard", exact=True)
    expect(scoreboard.get_by_role("heading", name="Power-user month", exact=True)).to_be_visible()
    expect(scoreboard.get_by_label("Requests per power user per month", exact=False)).to_have_value("2000")
    expect(scoreboard.get_by_label("Seat price, USD per month", exact=False)).to_have_value("25")
    pick = scoreboard.get_by_role("combobox")
    expect(pick.locator('option[value="combined/all_levers"]')).to_have_text("All levers together")
    if pick.locator('option[value="prompt_caching/default"]').count():
        expect(pick).to_have_value("prompt_caching/default")


def verify_demo_landing(page: Page) -> None:
    switch = page.get_by_role("group", name="Viewing mode")
    expect(switch.get_by_role("button", name="Demo Mode", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(switch.get_by_role("button", name="Self-Drive Mode", exact=True)).to_have_attribute("aria-pressed", "false")
    expect(page.get_by_role("heading", name="Lever outcomes", exact=True)).to_be_visible()
    overview = page.get_by_role("region", name="Demo overview")
    expect(overview.locator(".demo-card")).to_have_count(4)
    expect(overview.locator(".demo-card[open]")).to_have_count(0)
    expect(overview.get_by_text("Expand", exact=True)).to_have_count(4)
    expect(overview.locator(":scope > details > summary")).to_have_text([
        "How outcomes are selected", "Combined comparison", "Power-user month · all levers",
    ])
    expect(overview.locator("#demo-projection")).to_be_hidden()
    expect(overview.get_by_role("button", name="Run combined comparison")).to_be_hidden()
    expect(page.locator("#scoreboard")).to_be_hidden()


def verify_scoreboard(page: Page, count: int, badge: str) -> None:
    page.get_by_role("button", name="Scoreboard", exact=True).click()
    board = page.locator("#scoreboard")
    expect(board.locator("tbody tr")).to_have_count(count)
    expect(board.locator("thead th")).to_have_text([
        "Experiment / mode", "Cost per accepted", "Unit-cost change", "Avg. latency", "Time / source",
    ])
    expect(board.locator("tbody tr").first.locator("td")).to_have_count(5)
    expect(board.get_by_text(badge, exact=True).first).to_be_visible()
    if badge == "REPLAY · FAKE recording":
        expect(board.get_by_text("Fewer outcomes passed", exact=True).first).to_be_visible()
    expect(page.get_by_role("heading", name="Power-user month")).to_be_visible()
    expect(board.get_by_text("Projection from one run, not a forecast.")).to_be_visible()
    expect(board.get_by_role("combobox").locator("option")).to_have_count(count + 1)
    expect(page.locator(".projection").get_by_role("combobox")).to_have_value("prompt_caching/default")
    verify_layout(page)


def verify_themes(page: Page) -> None:
    page.get_by_role("heading", name="Scoreboard", exact=True).click()
    page.keyboard.press("1")
    expect(page.get_by_role("heading", name="Prompt caching", exact=True)).to_be_visible()
    page.keyboard.press("d")
    expect(page.locator("#dark")).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Larger text").click()
    expect(page.locator("#large")).to_have_attribute("aria-pressed", "true")
    verify_layout(page)


def verify_live_combined(page: Page, run_id: str, plan: dict, config: dict) -> None:
    response = page.request.get(f"/api/runs/{run_id}")
    assert response.ok, f"Combined run receipt returned HTTP {response.status}."
    run = response.json()
    assert run["done"] and run["source"] == "live"
    expected_ids = [request["id"] for request in plan["requests"]]
    agents = {
        "support": config["tabs"]["model_routing"]["agents"]["decision_router"],
        "invoices": config["tabs"]["retry_killswitch"]["agents"]["guardrails"],
    }
    for lane in ("control", "candidate"):
        rows = [row for row in run["results"] if row["lane"] == lane]
        assert [row["request_id"] for row in rows] == expected_ids
        for row in rows:
            paid = [call for call in row["calls"] if call["deployment"]]
            detail = row["lever_detail"]
            if lane == "candidate" and row["cohort"] == "invoices":
                assert 1 <= len(detail["attempts"]) <= config["retry_attempts"]["candidate"]
            if lane == "candidate" and row["cohort"] == "support" and detail.get("cache_action") == "hit":
                assert not paid, f"{row['request_id']} used a model despite an answer-cache hit."
                continue
            foundry = [call for call in paid if call.get("foundry_agent")]
            assert foundry, f"{row['request_id']} {lane} has no Foundry generation receipt."
            assert all(call["foundry_agent"] in agents[row["cohort"]][lane] and call["foundry_response_id"]
                       and call["foundry_agent_version"] for call in foundry)
            assert all(call["raw_usage"] and call["cost_usd"] is not None for call in paid)

    summary = run["summary"]
    assert summary["complete"], "Some Live calls or prices were missing."
    for cohort, lanes in summary["cohorts"].items():
        passes = ", ".join(f"{lane} {row['accepted']}/{row['done']}" for lane, row in lanes.items())
        print(f"Live combined {cohort}: {passes}.", flush=True)
    control, candidate = summary["control"], summary["candidate"]
    print(f"Live combined cost per accepted outcome (USD): {control['cpa_usd']} -> {candidate['cpa_usd']}; "
          f"quality held: {summary['signal']['quality_holds']}; savings verdict: {summary['signal']['keep']}.",
          flush=True)


def verify_unpaired_progress(page: Page) -> None:
    progress = page.evaluate("""async () => {
        const { comparisonProgress } = await import('/static/components/evidence.js');
        const run = { runCount: 2, results: [
            { request_id: 'a', lane: 'candidate' }, { request_id: 'b', lane: 'control' }
        ] };
        const pending = comparisonProgress(run, 'request').text;
        const match = { request_id: 'a', lane: 'control' };
        run.results.push(match, match);
        const partial = comparisonProgress(run, 'request').text;
        return [pending, partial, comparisonProgress({ ...run, done: true }, 'request').text];
    }""")
    assert progress == [
        "0/2 requests compared · running",
        "1/2 requests compared · running",
        "1/2 requests compared · incomplete",
    ]


def verify_unavailable_luna(page: Page, config: dict) -> None:
    preview = page.context.new_page()
    try:
        preview.route("**/api/config", lambda route: route.fulfill(json={**config, "mode": "live"}))
        preview.route("**/api/status", lambda route: route.fulfill(json={
            "mode": "live", "foundry": "error", "detail": "Luna not verified.", "prices_verified": True,
            "ready_modes": {"prompt_caching": ["default"], "response_cache": ["fact_guarded", "naive"]},
        }))
        preview.goto("/")
        preview.locator("#demo-finale > summary").click()
        expect(preview.locator("#demo-run")).to_be_disabled()
        preview.get_by_role("button", name="Self-Drive Mode", exact=True).click()
        for title in ("Model routing", "Attempts & kill switch"):
            preview.get_by_role("button", name=title, exact=True).click()
            expect(preview.locator("#run")).to_be_disabled()
            expect(preview.locator("#banners")).to_contain_text("Luna not verified")
        for title in ("Prompt caching", "Response caching"):
            preview.get_by_role("button", name=title, exact=True).click()
            expect(preview.locator("#run")).to_be_enabled()
    finally:
        preview.close()


def verify_monthly_cost(projection: Locator, result: dict, volume: int, source: str) -> None:
    expect(projection.locator(".pill")).to_have_text(f"Source: {source}")
    expect(projection.locator("strong")).to_have_text([
        f"${float(result[lane]['cpa_usd']) * volume:.2f}" for lane in ("control", "candidate")
    ])


def verify_projection_safeguards(page: Page, measured: dict) -> None:
    blocked = page.evaluate("""async run => {
        const { projection } = await import('/static/components/render.js');
        const summary = run.summary, candidate = summary.candidate;
        const rows = [
            { ...run, summary: { ...summary, candidate: { ...candidate, cpa_usd: null } } },
            { ...run, summary: { ...summary, candidate: { ...candidate, done: candidate.done - 1 } } },
            { ...run, source: 'live', results_source: 'live', prices_verified: false },
            { ...run, source: 'live', results_source: 'fake' },
        ];
        return rows.map(combined => {
            const card = projection([], {}, { volume: '2000', seat: '25', pick: 'combined/all_levers' }, { combined });
            const result = card.querySelector('.projection-results');
            return [result.querySelector('p').textContent, result.querySelectorAll('strong').length];
        });
    }""", measured)
    assert all(not amount_count for _, amount_count in blocked), blocked
    for (message, _), reason in zip(blocked, ("measured cost", "full batch", "not verified", "No comparable"), strict=True):
        assert reason in message, message


def verify_demo_mode(page: Page, config: dict, code: str | None) -> None:
    live = config["mode"] == "live"
    full = page.locator("#scoreboard")
    overview = page.get_by_role("region", name="Demo overview")
    demo_mode = page.get_by_role("button", name="Demo Mode", exact=True)
    self_drive = page.get_by_role("button", name="Self-Drive Mode", exact=True)
    monthly = full.get_by_label("Requests per power user per month", exact=False)
    monthly.fill("3000")
    demo_mode.click()
    expect(demo_mode).to_have_attribute("aria-pressed", "true")
    expect(full).to_be_hidden()
    expect(overview.locator(".demo-card")).to_have_count(4)
    expect(overview.locator(".demo-card .pill.fake")).to_have_count(0 if live else 4)
    evidence = page.request.get("/api/demo")
    assert evidence.ok, f"Demo evidence returned HTTP {evidence.status}."
    data = evidence.json()
    for lever in {*config["tabs"], data["combined"]["lever"]}:
        history = [row["started_at"] for row in data["history"] if row["lever"] == lever]
        assert len(history) <= 5 and history == sorted(history, reverse=True)
    if live:
        assert all(row["source"] == row["results_source"] == "live" for row in data["history"])

    prompt = overview.locator('.demo-card[data-lever="prompt_caching"]')
    routing = overview.locator('.demo-card[data-lever="model_routing"]')
    prompt_header = prompt.locator(".demo-card-head")
    prompt_header.press("Enter")
    expect(prompt_header.get_by_text("Hide", exact=True)).to_be_visible()
    benchmark = next(item for item in data["benchmarks"] if item["lever"] == "prompt_caching")
    if benchmark["result"]:
        expect(prompt.get_by_text("Cost per accepted outcome", exact=True)).to_be_visible()
        expect(prompt.get_by_text("Average latency", exact=True)).to_be_visible()
        expect(prompt.get_by_text("Best Outcome" if benchmark["best"] else "Current outcome", exact=True)).to_be_visible()
    expect(prompt.get_by_text("Accepted", exact=True)).to_have_count(0)
    prompt.get_by_text("View History", exact=True).click()
    prior = [row for row in data["history"] if row["lever"] == "prompt_caching"]
    if prior:
        expect(prompt.locator("tbody tr")).to_have_count(len(prior))
    else:
        expect(prompt.get_by_text("No runs in this history yet.")).to_be_visible()
    verify_layout(page)
    prompt.get_by_text("View History", exact=True).click()
    routing.locator(".demo-card-head").click()
    expect(overview.locator(".demo-card[open]")).to_have_count(1)
    expect(routing.locator(".demo-card-body")).to_be_visible()
    expect(prompt.locator(".demo-card-body")).to_be_hidden()
    routing.get_by_role("button", name="Open Model routing experiment").click()
    expect(page.locator("#mode")).to_have_value(DIRECT_ROUTING_MODE)
    verify_mode_help(page, DIRECT_ROUTING_MODE)
    expect(page.locator("#brief")).to_be_hidden()
    expect(page.locator('#mode option[value="foundry_router"]')).to_have_text("Foundry Model Router · guided pools")
    page.get_by_role("button", name="Demo overview", exact=True).click()
    prompt_header.click()
    expect(routing.locator(".demo-card-body")).to_be_hidden()

    seat_economics = overview.get_by_text("Power-user month · all levers", exact=True)
    seat_economics.click()
    expect(overview.get_by_text("Illustrative, not measured")).to_be_visible()
    project = overview.locator("#demo-projection")
    volume = project.get_by_label("Requests per power user per month", exact=False)
    expect(volume).to_have_value("2000")
    expect(project.get_by_label("Seat price, USD per month", exact=False)).to_have_value("25")
    expect(project.get_by_role("combobox")).to_have_count(0)
    projection = project.locator(".projection-results")
    if not data["combined_result"]:
        expect(projection).to_contain_text("open Combined comparison and run the full support and invoice batch")
        expect(projection.locator("strong")).to_have_count(0)
    elif not live:
        verify_monthly_cost(projection, data["combined_result"]["summary"], 2000, "FAKE DATA")
    volume.fill("2500")
    seat_economics.click()

    overview.get_by_role("button", name="Open Prompt caching experiment").click()
    expect(page.locator("#run")).to_be_visible()
    expect(page.locator("#replay")).to_be_visible()
    expect(page.locator("#brief")).to_be_hidden()
    expect(page.locator("#receipt-area")).to_be_hidden()
    expect(page.get_by_role("button", name="How to implement")).to_have_count(0)
    expect(page.locator("#demo-experiment")).to_contain_text("Without the lever → With the lever")
    if not live:
        page.evaluate("""async ({ benchmark, tabs }) => {
            const { renderDemoExperiment } = await import('/static/components/demo.js');
            benchmark.result.summary.control.avg_latency_ms = 5200;
            benchmark.result.summary.candidate.avg_latency_ms = 6100;
            renderDemoExperiment({}, benchmark.count, 'prompt_caching', benchmark.mode, tabs, benchmark);
        }""", {"benchmark": benchmark, "tabs": config["tabs"]})
        outcome = page.locator("#demo-experiment")
        expect(outcome).to_contain_text("5.2 s → 6.1 s")
        expect(outcome).to_contain_text("Slower in this run. A prefix hit saves input work")
        page.locator("#count").select_option(str(config["tabs"]["prompt_caching"]["min"]))
        with page.expect_response(lambda response: urlsplit(response.url).path == "/api/runs"
                                  and response.request.method == "POST") as submitted:
            page.locator("#run").click()
        assert submitted.value.status == 202
        verify_progress(page, config["tabs"]["prompt_caching"]["min"], "requests")
        expect(page.locator("#demo-experiment").get_by_text("FAKE DATA", exact=True)).to_be_visible()
        expect(page.locator("#receipt-area")).to_be_hidden()
    count = page.locator("#count").input_value()

    history = page.locator("#experiment-history")
    history.get_by_text("View History", exact=True).click()
    if prior or not live:
        expect(history.get_by_role("region", name="Prompt caching run history")).to_be_visible()
        expect(history.get_by_text("Policies first", exact=True).first).to_be_visible()
    history.get_by_text("View History", exact=True).click()
    page.locator("#demo-details").get_by_text("Details", exact=True).click()
    expect(page.locator("#brief")).to_be_visible()
    expect(page.locator("#receipt-area")).to_be_visible()
    expect(page.get_by_role("button", name="How to implement")).to_be_visible()
    self_drive.click()
    expect(page.get_by_role("heading", name="Prompt caching", exact=True)).to_be_visible()
    expect(page.locator("#mode")).to_have_value(benchmark["mode"])
    expect(page.locator("#count")).to_have_value(count)
    expect(page.locator("#brief")).to_be_visible()
    page.get_by_role("button", name="Scoreboard", exact=True).click()
    expect(monthly).to_have_value("3000")

    pick = full.get_by_role("combobox")
    projected = full.locator(".projection-results")
    if not data["combined_result"]:
        pick.select_option(label="All levers together")
        expect(projected).to_contain_text("No comparable combined result")
        expect(projected.locator("strong")).to_have_count(0)
        projected.get_by_role("button", name="Open Combined comparison").click()
        expect(overview.locator("#demo-finale > summary")).to_be_focused()
        overview.locator("#demo-finale > summary").click()
    else:
        demo_mode.click()
    expect(prompt.locator(".demo-card-body")).to_be_visible()
    seat_economics.click()
    expect(volume).to_have_value("2500")
    overview.get_by_text("Combined comparison", exact=True).click()
    plan = data["combined"]
    expected = len(plan["requests"])
    run = overview.get_by_role("button", name="Run combined comparison")
    replay = overview.get_by_role("button", name="Replay combined comparison")
    if not plan["recording_available"]:
        expect(replay).to_be_disabled()
        expect(overview.get_by_text("No combined result yet.", exact=False)).to_be_visible()
    if live and not code:
        run.click()
        access = page.get_by_role("dialog", name="Demo access code")
        expect(access).to_be_visible()
        access.get_by_role("button", name="Cancel", exact=True).click()
        expect(access).not_to_be_visible()
        self_drive.click()
        expect(full).to_be_visible()
        return
    board = page.request.get("/api/scoreboard").json()
    with page.expect_response(lambda response: urlsplit(response.url).path == "/api/runs"
                              and response.request.method == "POST") as submitted:
        run.click()
        if code and not page.evaluate("sessionStorage.getItem('demo-access') !== null"):
            page.get_by_label("Access code", exact=True).fill(code)
            page.get_by_role("button", name="Continue", exact=True).click()
    response = submitted.value
    assert response.status == 202, f"Combined POST /api/runs returned HTTP {response.status}."
    status = overview.locator("#demo-progress")
    complete = f"{expected}/{expected} inputs compared · complete"
    timeout = 300_000 if live else 5_000
    expect(status).to_have_text(complete, timeout=timeout)
    summary = overview.locator("#demo-combined-result")
    expect(summary.locator(".pill")).to_have_text("LIVE" if live else "FAKE DATA")
    expect(summary.locator("dt")).to_have_text([
        "Cost per accepted outcome", "Average latency", "Support accepted", "Invoices accepted",
    ])
    expect(summary).to_contain_text("cached support input tokens")
    if live:
        verify_live_combined(page, response.json()["run_id"], plan, config)
    else:
        expect(summary).to_contain_text("10/10 → 10/10")
        expect(summary).to_contain_text("4/6 → 4/6")
        expect(summary).to_contain_text("2 invoices need human review")
        result = page.request.get(f"/api/runs/{response.json()['run_id']}").json()["summary"]
        expect(projection.get_by_text("Without any lever", exact=True)).to_be_visible()
        expect(projection.get_by_text("With all applicable levers", exact=True)).to_be_visible()
        verify_monthly_cost(projection, result, 2500, "FAKE DATA")
    metrics = summary.locator(".demo-measures").all_inner_texts()

    overview.get_by_text("Combined run receipts", exact=True).click()
    expect(overview.locator("#demo-receipts .lane-head")).to_have_count(expected * 2)
    opener = overview.get_by_role("button", name="Inspect inv-06 candidate", exact=True)
    opener.click()
    drawer = page.get_by_role("dialog", name="inv-06 · candidate")
    handoff = drawer.get_by_role("region", name="Human handoff")
    expect(handoff).to_contain_text("The invoice did not pass after 3 attempts.")
    expect(handoff).to_contain_text("a verified EUR-to-INR exchange rate")
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()
    verify_layout(page)

    if not live:
        self_drive.click()
        pick.select_option(label="All levers together")
        verify_monthly_cost(projected, result, 3000, "FAKE DATA")
        expect(projected).to_contain_text(f"Combined batch · {expected} inputs")
        expect(full).to_contain_text("Individual savings are not added together")
        verify_projection_safeguards(page, page.request.get("/api/demo").json()["combined_result"])
        demo_mode.click()

    replay.click()
    expect(summary.locator(".pill")).to_have_text("REPLAY · LIVE recording" if live else "REPLAY · FAKE recording",
                                                 timeout=timeout)
    expect(status).to_have_text(complete, timeout=timeout)
    assert summary.locator(".demo-measures").all_inner_texts() == metrics
    if not live:
        verify_monthly_cost(projection, result, 2500, "REPLAY · FAKE recording")
    assert page.request.get("/api/scoreboard").json() == board
    self_drive.click()
    expect(full).to_be_visible()
    if not live:
        expect(pick).to_have_value("combined/all_levers")
        verify_monthly_cost(projected, result, 3000, "REPLAY · FAKE recording")
        pick.select_option("prompt_caching/default")
        expect(projected.get_by_text("Without the lever", exact=True)).to_be_visible()


def verify_live_or_offline(page: Page, config: dict, first: bool, code: str | None, screenshots: Path | None) -> None:
    live = config["mode"] == "live"
    badge = "Foundry live" if live else "REPLAY ONLY"
    expect(page.locator("#status")).to_have_text(badge)
    for tab in config["tabs"].values():
        for mode in tab["modes"]:
            open_mode(page, tab["title"], mode)
            if mode == DIRECT_ROUTING_MODE and mode not in tab["recordings"]:
                expect(page.locator("#replay")).to_be_disabled()
            else:
                expect(page.locator("#replay")).to_be_enabled()
            if live:
                for lane in tab["agents"][mode].values():
                    for agent in lane:
                        expect(page.locator("#brief").get_by_text(agent, exact=True)).to_be_visible()
            else:
                expect(page.locator("#run")).to_be_disabled()
            verify_howto(page, badge)
            verify_layout(page)

    scoreboard_badge = "LIVE" if live else "REPLAY · LIVE recording"
    rows = page.request.get("/api/scoreboard").json()["runs"]
    expected_rows = 9 + int(any(row["mode"] == DIRECT_ROUTING_MODE for row in rows))
    verify_scoreboard(page, expected_rows, scoreboard_badge)
    if first and screenshots:
        page.screenshot(path=screenshots / "tokecon-presenter-scoreboard.png", animations="disabled")
    if first:
        open_mode(page, "Prompt caching", "default")
        page.locator("#replay").click()
        expect(page.locator("#status")).to_have_text(re.compile(r"^REPLAY · recorded .+ IST$"), timeout=15_000)
        expect(page.locator("#progress")).to_have_text(
            re.compile(r"^([1-9]\d*)/\1 requests compared · complete$"), timeout=100_000,
        )
        expect(page.locator("#access")).not_to_be_visible()
        verify_inspect(page, "candidate", "tokecon-support-lever")
        if live and code:
            start_run(page, config["tabs"]["prompt_caching"]["max"], code, timeout=100_000)
            expect(page.locator("#evidence-source")).to_have_text("LIVE")
            verify_inspect(page, "control", "tokecon-support-baseline")
            verify_inspect(page, "candidate", "tokecon-support-lever")
            if screenshots:
                page.evaluate("window.scrollTo(0, 0)")
                page.screenshot(path=screenshots / "tokecon-presenter-run.png", animations="disabled")
        elif live:
            page.locator("#run").click()
            access = page.get_by_role("dialog", name="Demo access code")
            expect(access).to_be_visible()
            access.get_by_role("button", name="Cancel", exact=True).click()
            expect(access).not_to_be_visible()
    verify_scoreboard(page, expected_rows, scoreboard_badge)


def latency_sample(page: Page, tab: dict, lever: str, mode: str, source: str,
                   code: str | None, view: str, number: int, support_small_model: str) -> dict:
    page.get_by_role("button", name=view, exact=True).click()
    select_experiment(page, tab["title"], mode)
    count = tab["max"]
    response = submit_run(page, count, code)
    if response.status == 429:
        raise SystemExit(f"{response.json()['detail']} The report can resume in the next budget window.")
    assert response.status == 202, f"{view} {lever}: POST /api/runs returned HTTP {response.status}."
    run_id = response.json()["run_id"]
    expect(page.locator("#progress")).to_have_text(re.compile(r" · (complete|incomplete|stopped)$"),
                                                   timeout=180_000 if source == "live" else 5_000)
    snapshot = page.request.get(f"/api/runs/{run_id}")
    assert snapshot.ok, f"Run {run_id} receipt returned HTTP {snapshot.status}."
    run = snapshot.json()
    assert (run["run_id"], run["source"], run["lever"], run["mode"], run["count"], run["done"]) == (
        run_id, source, lever, mode, count, True,
    )
    result: dict = {"round": number, "view": view, "run_id": run_id, "lever": lever,
                    "mode": mode, "count": count, "failures": []}
    problems = result["failures"]
    if not (summary := run["summary"]):
        problems.append("Run stopped before producing a summary.")
        return result
    if not summary["complete"] or summary["prompt_cache_activity"] or summary["baseline_stop_requested"]:
        problems.append("Run incomplete or not comparable.")
    expected = [row["id"] for row in tab["requests"][:count]]
    for lane in ("control", "candidate"):
        rows = [row for row in run["results"] if row["lane"] == lane]
        totals = summary[lane]
        result[lane] = {"avg_latency_ms": totals["avg_latency_ms"], "accepted": totals["accepted"]}
        times = [sum(call["latency_ms"] for call in row["calls"]) for row in rows]
        if ([row["request_id"] for row in rows] != expected
                or times != [row["totals"]["latency_ms"] for row in rows]
                or totals["avg_latency_ms"] != (round(sum(times) / len(times)) if times else None)):
            problems.append(f"{lane}: latency or coverage differs from its call receipts.")
        if any(row["status"] != "ok" or row["pass"] != (row["request_id"] not in {"inv-03", "inv-06"})
               for row in rows):
            problems.append(f"{lane}: an input did not produce its expected outcome.")
        if mode == DIRECT_ROUTING_MODE:
            expected_calls = ["decision", "chat"] if lane == "candidate" else ["chat"]
            if any([call["kind"] for call in row["calls"]] != expected_calls for row in rows):
                problems.append(f"{lane}: the run did not dispatch directly to the answer agent.")
            expected_models = {"small": support_small_model, "frontier": "gpt-6.1-sol"}
            if any(model_family(row["lever_detail"].get("answer_model", "")) !=
                   expected_models.get(row["lever_detail"].get("tier")) for row in rows):
                problems.append(f"{lane}: the routing receipt did not confirm the configured model for its tier.")
        if source == "live" and any(
            not call.get("raw_usage") or call["cost_usd"] is None
            or (call["kind"] in {"chat", "router"}
                and (call.get("foundry_agent") not in tab["agents"][mode][lane]
                     or not call.get("foundry_response_id") or not call.get("foundry_agent_version")))
            for row in rows for call in row["calls"] if call["deployment"]
        ):
            problems.append(f"{lane}: missing real usage, price or pinned Foundry agent execution evidence.")
    c, a = summary["control"], summary["candidate"]
    if not summary["signal"]["quality_holds"]:
        problems.append("Quality did not hold.")
    if lever == "prompt_caching" and a["tokens"]["cached"] <= c["tokens"]["cached"]:
        problems.append("The candidate did not read more cached input.")
    elif lever == "model_routing" and set(a["route_mix"]) != {"small", "frontier"}:
        problems.append("Routing did not use both model tiers.")
    elif lever == "response_cache" and (a["cache_hits"] != 4 or c["model_calls"] - a["model_calls"] != 4):
        problems.append("Fact-guarded caching did not skip the four expected answer calls.")
    elif lever == "retry_killswitch" and a["calls"] >= c["calls"]:
        problems.append("Attempt guardrails did not reduce paid calls.")
    before, after = c["avg_latency_ms"], a["avg_latency_ms"]
    if before is None or after is None or after >= before:
        problems.append("Measured candidate latency was not strictly lower.")

    if summary["complete"] and not summary["prompt_cache_activity"] and not summary["baseline_stop_requested"]:
        left, right = page.evaluate("""async values => {
            const { latency } = await import('/static/components/format.js');
            return values.map(latency);
        }""", [before, after])
        try:
            page.get_by_role("button", name="Demo Mode", exact=True).click()
            demo = page.locator("#demo-experiment .demo-measure").filter(has_text="Average latency")
            expect(demo.locator("dd")).to_contain_text(f"{left} → {right}")
            expect(page.locator("#demo-experiment .pill")).to_have_text("LIVE" if source == "live" else "FAKE DATA")
            page.get_by_role("button", name="Self-Drive Mode", exact=True).click()
            verify_progress(page, count, "documents" if lever == "retry_killswitch" else "requests")
            expect(page.locator("#requests .lane-head")).to_have_count(count * 2)
            ledger = page.locator("#kpis .metric").filter(has_text="Average latency")
            expect(ledger.locator(".metric-value span")).to_have_text([left, "→", right])
            page.get_by_role("button", name="Scoreboard", exact=True).click()
            latest = page.locator("#scoreboard tbody tr").first
            expect(latest.locator("td").first).to_contain_text(tab["title"])
            expect(latest.locator('td[data-label="Avg. latency"] .stat-pair span')).to_have_text([left, "→", right])
        except AssertionError as error:
            problems.append(f"Demo Mode or Self-Drive did not show the same run: {str(error).splitlines()[0]}")
    return result


def verify_latency_matrix(page: Page, config: dict, code: str | None, rounds: int, report: Path) -> None:
    build = page.request.get("/static/build.json") if config["mode"] == "live" else None
    if build is not None:
        assert build.ok and build.json().get("commit"), "Could not identify the running hosted release."
    identity = {"source": config["mode"], "site": page.url, "workload_version": config["workload_version"],
                "support_small_model": config["support_small_model"],
                "commit": build.json()["commit"] if build is not None else None}
    data = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {**identity, "runs": []}
    assert all(data.get(key) == value for key, value in identity.items()), "Use a new report for a different release or model."
    runs = data["runs"]
    existing = {(r["round"], r["lever"], r["view"]) for r in runs}
    assert len(existing) == len(runs) == len({r["run_id"] for r in runs}), "Duplicate latency samples."
    for number in range(1, rounds + 1):
        for lever, mode in BENCHMARK_MODES.items():
            for view in ("Demo Mode", "Self-Drive Mode"):
                if (number, lever, view) in existing:
                    continue
                row = latency_sample(page, config["tabs"][lever], lever, mode, config["mode"], code, view, number,
                                     config["support_small_model"])
                runs.append(row)
                save_json(report, data)
                c, a = (row.get(lane, {}).get("avg_latency_ms") for lane in ("control", "candidate"))
                print(f"{number} | {view} | {lever}/{mode} | {c} -> {a} ms"
                      f" | {len(row['failures'])} issue(s)", flush=True)
                for problem in row["failures"]:
                    print(f"  {problem}", flush=True)
    print(f"{config['mode']}: {len(runs)} comparisons saved to {report}.", flush=True)
    if any(row["failures"] for row in runs):
        raise SystemExit("Not every sample met the latency and quality checks. See the report for all results.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--channel", choices=("msedge", "chrome"))
    parser.add_argument("--source", choices=("fake", "live", "replay-only"), default="fake")
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--sign-in", action="store_true", help="Sign in interactively to App Service with Microsoft Entra.")
    parser.add_argument("--latency-rounds", type=int, help="Compare all four recommended levers in both browser views.")
    parser.add_argument("--latency-report", type=Path, help="Save individual samples; resume from this file if it exists.")
    args = parser.parse_args()
    code = os.getenv("DEMO_ACCESS_CODE")
    if args.latency_rounds is not None:
        if args.latency_rounds < 1 or args.latency_report is None or args.source == "replay-only":
            parser.error("Latency verification requires positive rounds, --latency-report, and fake or live mode.")
        if args.source == "live" and (not args.sign_in or not code):
            parser.error("Live latency verification requires --sign-in and DEMO_ACCESS_CODE in the local environment.")
    elif args.latency_report is not None:
        parser.error("--latency-report requires --latency-rounds.")
    base = urlsplit(args.base_url)
    if args.source == "live":
        if base.scheme != "https" or not base.hostname or not base.hostname.endswith(".azurewebsites.net"):
            parser.error("Live verification requires the authorized HTTPS App Service URL.")
        if args.screenshots:
            args.screenshots.mkdir(parents=True, exist_ok=True)
    elif base.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("Use the local Fake or replay-only application.")
    if args.sign_in and args.source != "live":
        parser.error("--sign-in is only for a hosted Live test.")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=args.channel, headless=not args.sign_in)
        cookies = sign_in(browser, args.base_url) if args.sign_in else []
        viewports = ((1366, 768),) if args.latency_rounds else ((1920, 1080), (1366, 768), (390, 844))
        for width, height in viewports:
            context = browser.new_context(viewport={"width": width, "height": height}, base_url=args.base_url)
            if cookies:
                context.add_cookies(cookies)
            errors: list[str] = []
            # Nothing for this browser workflow may be fetched from another origin.
            def restrict(route):
                url = urlsplit(route.request.url)
                if (url.scheme, url.netloc) == (base.scheme, base.netloc):
                    route.continue_()
                else:
                    errors.append("Unexpected external browser request")
                    route.abort()

            context.route("**/*", restrict)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.goto("/")
            verify_demo_landing(page)
            config = page.request.get("/api/config").json()
            assert config["mode"] == args.source
            if args.source == "live":
                readiness = page.request.get("/readyz")
                assert readiness.ok, "Luna readiness failed. No Live comparisons were started."
                ready = readiness.json()
                family = config["support_small_model"]
                assert family in LUNA_MODELS and config["invoice_model"] == family
                assert model_family(ready["small_model_receipt"]["model"]) == family
            if args.latency_rounds:
                verify_latency_matrix(page, config, code, args.latency_rounds, args.latency_report)
                assert not errors, errors
                context.close()
                continue
            page.get_by_role("button", name="Self-Drive Mode", exact=True).click()
            verify_scoreboard_landing(page)
            assert page.evaluate("""async () => {
              const faces = await Promise.all(['20px "IBM Plex Sans"', '20px "Newsreader"']
                .map(font => document.fonts.load(font)));
              return faces.every(group => group.length && group.every(face => face.status === "loaded"));
            }"""), "Both self-hosted fonts must load."
            mode_count = sum(len(tab["modes"]) for tab in config["tabs"].values())
            assert mode_count == 10, "Configure the full set of ten modes before verification."
            if args.source != "fake":
                verify_live_or_offline(page, config, width == 1920, code, args.screenshots)
                if args.source == "live":
                    verify_demo_mode(page, config, code if width == 1920 else None)
                verify_themes(page)
                assert not errors, errors
                print(f"{width}x{height}: {args.source} briefs, Scoreboard, fonts and controls passed.", flush=True)
                context.close()
                continue
            expect(page.locator("#status")).to_have_text("FAKE DATA")
            if width == 1920:
                verify_unpaired_progress(page)
                verify_unavailable_luna(page, config)
            for tab in config["tabs"].values():
                for mode in tab["modes"]:
                    verify_fake_mode(page, tab["title"], mode, tab["max"], code, config["support_small_model"])

            open_mode(page, "Attempts & kill switch", "guardrails")
            expect(page.locator("#mode option:checked")).to_have_text("Three-attempt guardrail")
            page.get_by_role("button", name="Replay last run").click()
            expect(page.locator("#status")).to_have_text(re.compile(r"^REPLAY · recorded .+ IST · FAKE DATA$"))
            verify_progress(page, 6, "documents")
            expect(page.get_by_text("Earlier attempt policy", exact=False)).to_have_count(0)
            verify_invoice_handoffs(page, "guardrails", 6)
            page.get_by_role("button", name="Prompt caching", exact=True).click()
            verify_inspect(page, "candidate")
            before = page.locator("#kpis").inner_text()
            page.locator("#count").select_option(str(config["tabs"]["prompt_caching"]["min"]))
            page.get_by_role("button", name="Replay last run").click()
            expect(page.locator("#status")).to_have_text(re.compile(r"^REPLAY · recorded .+ IST · FAKE DATA$"))
            verify_progress(page, config["tabs"]["prompt_caching"]["max"], "requests")
            assert page.locator("#kpis").inner_text() == before
            verify_scoreboard(page, mode_count, "REPLAY · FAKE recording")
            verify_demo_mode(page, config, code)
            verify_themes(page)
            page.reload()
            verify_demo_landing(page)
            assert not errors, errors
            print(f"{width}x{height}: {mode_count} Fake modes, Scoreboard and combined Demo mode passed.", flush=True)
            context.close()
        browser.close()


if __name__ == "__main__":
    main()
