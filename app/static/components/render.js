import { laneLabels } from "./briefs.js";
import { comparisonIssue, latencyComparison, unitCost } from "./evidence.js";
import { attemptLabel, attemptStopLabel, byId as $, comparison, el, ist, json, latency, num, pct, pill, sourceText, usd } from "./format.js";

const svg = (tag, props) => {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(props)) node.setAttribute(k, v);
  return node;
};
const tokenLabels = { uncached: "Uncached input", cache_write: "Cache write", cached: "Cached read", completion: "Output" };
function bar(tokens, max, labels = tokenLabels) {
  const root = svg("svg", { class: "token-stack", viewBox: `0 0 ${Math.max(max, 1)} 12`,
    preserveAspectRatio: "none", role: "img", "aria-label": Object.keys(labels)
      .map(key => `${labels[key]} ${num(tokens[key] || 0)} tokens`).join(", ") });
  let x = 0;
  for (const [key, label] of Object.entries(labels)) {
    const count = tokens[key] || 0;
    if (!count) continue;
    const rect = svg("rect", { x, y: 0, width: count, height: 12, class: key });
    const title = svg("title", {});
    title.textContent = `${label} · ${num(count)} tokens`;
    rect.append(title);
    root.append(rect);
    x += count;
  }
  return root;
}

export function layout(data) {
  const root = $("layout");
  root.replaceChildren();
  if (!data) return;
  const top = el("div", null, "layout-top");
  top.append(el("strong", "Same text, different order"), el("small", "Prompt layout · estimated tokens, not billing"));
  const grid = el("div", null, "prompt-grid");
  for (const [lane, sizes, labels, description] of [
    ["control", { uncached: data.system, variable: data.customer, policies: data.policies },
      { uncached: "Instructions", variable: "Question", policies: "Policies" },
      `Instructions → question (~${num(data.customer)}) → policies (~${num(data.policies)})`],
    ["candidate", { stable: data.prefix, variable: data.customer },
      { stable: "Stable prefix (instructions and policies)", variable: "Question" },
      `Stable prefix (~${num(data.prefix)}) → question (~${num(data.customer)})`],
  ]) {
    const child = el("div", null, "prompt-cell");
    const note = el("small");
    note.append(el("b", laneLabels[lane]), ` · ${description}`);
    const stack = bar(sizes, Object.values(sizes).reduce((a, b) => a + b, 0), labels);
    for (const node of stack.querySelectorAll("rect")) {
      if (node.classList.contains("stable")) node.classList.add("stable-block");
      if (node.classList.contains("policies")) node.classList.add("policy-block");
      if (node.classList.contains("variable")) node.classList.add("variable-block");
    }
    child.append(stack, note);
    grid.append(child);
  }
  const legend = el("div", null, "token-legend");
  legend.append(el("b", "Usage bars"));
  for (const [key, label] of Object.entries(tokenLabels)) {
    const item = el("span");
    const swatch = el("i", null, `swatch ${key}`);
    swatch.setAttribute("aria-hidden", "true");
    item.append(swatch, label);
    legend.append(item);
  }
  root.append(top, grid, legend);
}

export function agentNames(values) {
  return Array.isArray(values) ? [...new Set(values.filter(name => typeof name === "string" && name.trim()).map(name => name.trim()))] : [];
}

export function agentLine(label, values) {
  const names = agentNames(values);
  if (!names.length) return null;
  const section = el("div", null, "agent-list");
  section.append(el("small", label), ...names.map(name => el("code", name)));
  return section;
}

function invoiceIssue(reason) {
  const [code, field] = reason.split(":", 2);
  switch (code) {
    case "FX_RATE_UNAVAILABLE":
      return field === "USD" || field === "EUR"
        ? [`The simulated currency tool has no ${field} rate.`,
          `Provide a verified ${field}-to-INR exchange rate for the invoice date and its source.`]
        : ["The simulated currency tool could not convert the extracted currency.",
          "Confirm the currency on the original invoice."];
    case "MISSING_FIELD": {
      const label = field === "gstin" ? "GSTIN" : field?.replaceAll("_", " ") || "required invoice information";
      return [`Missing from the extraction: ${label}.`, `Provide the ${label} from the original invoice.`];
    }
    case "GSTIN_FORMAT":
      return ["The GSTIN failed the format check.", "Provide the correct GSTIN from the original invoice."];
    case "TOTAL_MISMATCH":
      return ["The invoice total did not match the arithmetic.", "Confirm the correct total and taxes from the invoice."];
    case "SUBTOTAL_MISMATCH":
      return ["The subtotal did not match the line items.", "Confirm the printed subtotal and line amounts."];
    case "LINE_MISMATCH":
      return [`Quantity × unit price did not match the line amount for item ${field}.`,
        `Confirm the quantity, unit price and line amount for item ${field}.`];
    case "UNPARSEABLE_EXTRACTION":
      return ["The extraction could not be read as structured invoice data.", "Provide a legible copy or transcription of the invoice."];
    case "REVIEWER_REJECTED":
      return ["The reviewer did not approve the extraction.", "Check the extracted fields against the original invoice and provide any corrections."];
    default:
      return [reason, "Review the original invoice and confirm any needed corrections."];
  }
}

function reasons(row, omit = []) {
  return (row.miss_reasons || []).filter(reason => !omit.includes(reason)).map(reason => {
    if (reason === "unparseable") return "The answer was not in the required format.";
    if (reason.startsWith("missing policy: ")) return reason.replace("missing policy: ", "Missing policy citation: ");
    if (reason.startsWith("required: ")) return `Required detail not found: ${reason.slice(10).replace(/^\\b(.*)\\b$/, "$1")}`;
    if (reason.startsWith("forbidden: ")) return reason.replace("forbidden: ", "Included a detail the check disallows: ");
    if (reason.startsWith("unexpected decision: ")) return reason.replace("unexpected decision: ", "Decision didn’t match the expected outcome: ");
    return attemptStopLabel(invoiceIssue(reason)[0]);
  });
}

const handoffStops = {
  "retry limit": "The attempt limit was reached.",
  "document token budget": "The document token budget was reached.",
  "kill switch": "The document spend cap stopped further attempts.",
  "no new evidence": "The same evidence returned on consecutive attempts.",
  "no retries": "This mode allows only one attempt.",
};

function humanHandoff(detail, lane) {
  if (lane !== "candidate" || detail?.outcome !== "handoff" || !detail.attempts?.length) return null;
  const count = detail.attempts.length;
  const tried = `The invoice did not pass after ${count} ${count === 1 ? "attempt" : "attempts"}.`;
  const issues = detail.errors.map(invoiceIssue);
  const stop = handoffStops[detail.stop] || `Stopped: ${attemptStopLabel(detail.stop)}.`;
  const what = [tried, stop, ...issues.map(([why]) => why)];
  const inputs = [...new Set(issues.map(([, input]) => input))];
  const { output } = detail;
  const draft = output && [output.invoice_number, output.invoice_date,
    output.currency && Number.isFinite(output.total) && `${output.currency} ${num(output.total)}`].filter(Boolean).join(" · ");
  const card = el("section", null, "handoff");
  card.setAttribute("aria-label", "Human handoff");
  const fields = el("dl");
  fields.append(el("dt", "What happened"), el("dd", what.join(" ")));
  if (draft) fields.append(el("dt", "Last extraction (unapproved)"), el("dd", draft));
  fields.append(el("dt", "Input needed", "handoff-next"),
    el("dd", inputs.join(" ") || "Review the original invoice and confirm any needed corrections."));
  card.append(el("h3", "Human handoff"), fields);
  return card;
}

function usageText(tokens) {
  return [
    tokens.uncached && `${num(tokens.uncached)} uncached`,
    tokens.cache_write && `${num(tokens.cache_write)} written`,
    tokens.cached && `${num(tokens.cached)} cached`,
    tokens.completion && `${num(tokens.completion)} output`,
    tokens.reasoning && `${num(tokens.reasoning)} reasoning`,
  ].filter(Boolean).join(" · ") || "0 model tokens";
}

function laneCard(row, name, scale, lever, phase, openInspect) {
  const cell = el("div", null, "lane");
  cell.append(el("p", laneLabels[name], "lane-name"));
  if (!row) {
    cell.append(el("p", phase, "muted lane-pending"));
    return cell;
  }
  const { lever_detail: d = {}, totals: t, calls = [] } = row;
  const tokens = t.tokens || {};
  const cacheHit = d.cache_action === "hit";
  const actualModels = d.answer_model ? [d.answer_model]
    : [...new Set(calls.map(c => c.deployment_model || c.response_model || c.deployment).filter(Boolean))];
  if (d.answered_by && !cacheHit && !actualModels.includes(d.answered_by)) actualModels.unshift(d.answered_by);
  const modelText = cacheHit ? "No answer model called" : actualModels.join(" · ") || "No model reported";
  const head = el("div", null, "lane-head");
  const numbers = el("div", null, "receipt-numbers");
  const cost = row.status === "price_missing" ? "Price missing" : t.cost_usd == null ? "Cost unavailable" : usd(t.cost_usd, 5);
  const handoff = humanHandoff(d, name);
  const badge = el("strong", handoff ? "Handoff" : row.status === "error" ? "Error" : row.pass ? "✓ Pass" : "✕ Miss",
    `receipt-grade ${handoff ? "warn" : row.status !== "error" && row.pass ? "pass" : "miss"}`);
  const button = el("button", "Inspect");
  button.type = "button";
  button.setAttribute("aria-label", `Inspect ${row.request_id} ${name}`);
  button.setAttribute("aria-description", laneLabels[name]);
  button.onclick = () => openInspect(row, name);
  numbers.append(el("strong", cost), badge, button);
  head.append(el("span", modelText, `receipt-model${cacheHit ? "" : " tech"}`), numbers);
  cell.append(head);
  const agents = agentLine("Foundry agent", calls.map(call => call.foundry_agent));
  if (agents && !cacheHit) cell.append(agents);
  if (lever === "prompt_caching" && row.status !== "error") cell.append(bar(tokens, scale));
  if (d.attempts) {
    const attempts = d.attempts.map(a => `${attemptLabel(a.number)} ${a.errors.length ? "✕" : "✓"}`);
    if (!handoff) {
      attempts.push(d.outcome === "accepted" ? "Accepted" : attemptStopLabel(d.stop));
      if (d.outcome === "handoff") attempts.push("Handoff");
    }
    cell.append(el("p", attempts.join(" → "), "receipt-detail attempt-chain"));
    if (d.attempts.some(a => a.arithmetic_reconciliation)) {
      cell.append(el("p", "Recalculated amounts checked against the printed inputs.", "receipt-detail"));
    }
    if (d.attempts.some(a => a.subtotal_from_ocr)) {
      cell.append(el("p", "Subtotal verified from the printed invoice.", "receipt-detail"));
    }
    cell.append(el("small", `${calls.filter(c => c.kind === "chat" || c.kind === "decision").length} model calls`
      + ` · ${latency(t.latency_ms)} · FX tool simulated`));
  } else {
    cell.append(el("small", `${usageText(tokens)} · ${latency(t.latency_ms)}`));
  }
  if (d.routing_fee_usd != null) cell.append(el("p", `Routing fee ${usd(d.routing_fee_usd, 5)}`, "receipt-detail"));
  if (d.router_mode) cell.append(el("p", `${d.router_mode === "quality" ? "Quality" : "Low-cost"} pool · ${d.eligible_models.join(", ")}`, "receipt-detail"));
  if (d.confidence != null) cell.append(el("p", `${d.decision_tier} recommendation · ${pct(d.confidence * 100)} confidence · `
    + `${num(d.classified_tokens)} tokens classified · ${usd(d.classification_cost_usd, 5)}`, "receipt-detail"));
  if (d.cache_action) {
    const text = cacheHit
      ? d.wrong_hit ? `Wrong answer from cache ${d.entry}${d.similarity == null ? "" : ` · similarity ${Number(d.similarity).toFixed(2)}`}`
        : `From cache ${d.entry} · model skipped`
      : d.cache_action === "store" ? `Model used → stored ${d.entry}`
        : d.cache_action === "bypass" ? "Bypassed: no single exact pattern" : "Model used · cache miss";
    cell.append(el("p", text, `receipt-detail ${d.wrong_hit ? "miss" : cacheHit ? "pass" : ""}`));
  }
  const messages = reasons(row, handoff ? [d.stop, ...d.errors] : [d.stop]);
  if (messages.length) cell.append(el("p", messages.join(" · "), "reason"));
  if (handoff) cell.append(handoff);
  return cell;
}

const categories = { routine: "Routine", "multi-policy": "Multi-policy", trap: "Hard case",
  "deep-reasoning": "Deep reasoning", clean: "Clean invoice", recoverable: "Recoverable", runaway: "Runaway case" };

export function rows(config, lever, count, run, openInspect, root = $("requests")) {
  const results = run.results || [];
  const index = new Map(results.map(row => [`${row.request_id}/${row.lane}`, row]));
  const max = Math.max(1, ...results.map(({ totals: { tokens = {} } }) => (tokens.prompt || 0) + (tokens.completion || 0)));
  const focused = document.activeElement?.getAttribute("aria-label");
  root.replaceChildren(...config.requests.slice(0, count).map((request, i) => {
    const card = el("article", null, "request-card");
    const header = el("div", null, "request-head");
    const event = run.requests?.get(request.id);
    const text = event?.text || request.text;
    const question = el("p", text, "prompt-text");
    question.title = text;
    question.lang = request.language || "en";
    header.append(el("span", String(i + 1).padStart(2, "0"), "request-index"), question);
    if (request.category || request.expected_tier) {
      const meta = el("div", null, "request-meta");
      if (request.category) meta.append(el("small", categories[request.category] || request.category));
      if (request.expected_tier) meta.append(el("small", `Expected tier: ${request.expected_tier}`));
      header.append(meta);
    }
    const lanes = el("div", null, "lane-grid");
    for (const name of Object.keys(laneLabels)) {
      const attempt = run.attempts?.get(`${request.id}/${name}`);
      const label = attempt && attemptLabel(attempt.number, attempt.limit);
      const attemptPhase = label && `${label} · ${
        attempt.errors == null ? "running" : attempt.errors.length ? "checks failed" : "checks passed"}`;
      const phase = !run.results ? "Not run yet" : run.done ? "No result received"
        : event?.lanes.has(name) ? (attemptPhase || (run.source === "replay" ? "Playing…" : "Running…")) : "Waiting in queue";
      lanes.append(laneCard(index.get(`${request.id}/${name}`), name, max, lever, phase, row => openInspect(row, name, text)));
    }
    card.append(header, lanes);
    return card;
  }));
  if (focused?.startsWith("Inspect ")) focusReceipt(focused, root);
}

function focusReceipt(label, root) {
  [...root.querySelectorAll("button")].find(node => node.getAttribute("aria-label") === label)
    ?.focus({ preventScroll: true });
}

export function details(title, text) {
  const node = el("details");
  node.append(el("summary", title), el("pre", json(text)));
  return node;
}

const kinds = { chat: "Generation", router: "Routed generation", decision: "Decision call",
  embedding: "Similarity lookup (embedding)", tool: "Simulated tool", validator: "Validation (local code)" };

export function inspect(row, lane, question, prefixCount, source, sourceLabel, receipts = $("requests")) {
  const modal = $("inspect");
  const root = $("inspect-body");
  $("inspect-title").textContent = `${row.request_id} · ${laneLabels[lane]}`;
  $("inspect-accessible-title").textContent = `${row.request_id} · ${lane}`;
  const intro = el("section", null, "inspect-summary");
  intro.append(pill(source, sourceLabel));
  const handoff = humanHandoff(row.lever_detail, lane);
  const result = handoff ? "Needs human review" : row.status === "error" ? "Run error" : row.pass ? "Passed the checks" : "Did not pass";
  const cost = row.totals.cost_usd != null ? usd(row.totals.cost_usd, 5) : "Cost unavailable";
  intro.append(el("p", question, "muted"), el("p", `${result} · ${cost} · ${latency(row.totals.latency_ms)}`));
  if (!handoff) intro.append(el("p", row.answer_preview || "No answer returned."));
  const omit = handoff ? [row.lever_detail.stop, ...row.lever_detail.errors] : [];
  for (const reason of reasons(row, omit)) intro.append(el("p", reason, "miss"));
  root.replaceChildren(intro);
  if (handoff) root.append(handoff);
  const calls = row.calls || [];
  if (row.lever_detail?.cache_action === "hit") {
    root.append(el("p", calls.length ? "A saved answer was returned. The answer agent was not called; any lookup calls are listed below."
      : "A saved answer was returned without any model calls."));
  }
  for (const [i, call] of calls.entries()) {
    const article = el("article", null, "inspect-call");
    const heading = el("h3", `${i + 1}. ${kinds[call.kind] || call.kind}`);
    if (call.response_model || call.deployment) heading.append(" · ", el("code", call.deployment_model || call.response_model || call.deployment));
    article.append(heading);
    const agent = agentLine("Foundry agent", [call.foundry_agent]);
    if (agent) article.append(agent);
    if (call.deployment && call.latency_ms != null) {
      article.append(el("p", `Call latency: ${latency(call.latency_ms)}`, "muted"));
      if (call.deployment_verification_ms != null) {
        article.append(el("p", `Includes ${latency(call.deployment_verification_ms)} verifying the deployment alias.`, "muted"));
      }
    }
    const addID = (label, value) => {
      if (!value) return;
      const p = el("p", `${label}: `);
      p.append(el("code", value));
      article.append(p);
    };
    addID("Agent version", call.foundry_agent_version);
    addID("Foundry response ID", call.foundry_response_id);
    addID("Reasoning effort in published agent", call.published_reasoning_effort);
    addID("Reasoning effort reported", call.reasoning_effort);
    addID("Answer verbosity reported", call.verbosity);
    if (call.deployment_model) {
      addID("Model field returned by Foundry (deployment alias)", call.response_model);
      addID("Model and version verified from the Foundry deployment", call.deployment_model);
    }
    addID("Routing mode reported", call.routing_mode);
    const input = call.sent?.messages || call.sent?.input;
    for (const message of Array.isArray(input) ? input.filter(item => item?.role) : []) {
      const title = message.role === "system" ? "System instructions" : message.role === "user" ? "User message" : message.role;
      const text = Array.isArray(message.content) ? message.content.map(part => part.text || "").join("\n") : message.content;
      const policyMarker = "\n\n## Policies\n\n";
      if (typeof text === "string" && text.includes(policyMarker) && message.role === "system") {
        article.append(details(`${title} · stable prefix (~${num(prefixCount)} tokens estimated)`, message.content));
      } else if (typeof text === "string" && text.includes(policyMarker)) {
        const index = text.indexOf(policyMarker);
        article.append(details(`${title} · variable text`, text.slice(0, index)), details("Policy text", text.slice(index).trimStart()));
      } else article.append(details(title, message.content));
    }
    if (call.sent) article.append(details("Exact request body and parameters", call.sent.agent_reference ? call.sent : {
      model: call.deployment, ...Object.fromEntries(Object.entries(call.sent).filter(([k]) => k !== "extra_body")),
      ...call.sent.extra_body,
    }));
    if (call.output != null) article.append(details("Response", call.output));
    if (call.raw_usage != null) article.append(details("Raw usage", call.raw_usage));
    for (const item of call.calculation || []) {
      article.append(el("p", `${item.label}: ${num(item.tokens)} × ${item.per_1m_usd ?? "price missing"} / 1,000,000`
        + ` = ${item.cost_usd == null ? "price missing" : `$${item.cost_usd}`}`));
    }
    if (call.error) article.append(el("p", call.error, "miss"));
    if (call.x_request_id) addID("Service request ID", call.x_request_id);
    if (call.transport_retries != null) article.append(el("small", `Extra transport attempts: ${call.transport_retries}`, "muted"));
    root.append(article);
  }
  if (row.lever_detail?.attempts) root.append(details("Raw attempt evidence", row.lever_detail));
  if (row.miss_reasons?.length) root.append(details("Raw failed checks", row.miss_reasons));
  if (calls.some(call => call.sent?.prompt_cache_key || call.sent?.extra_body?.prompt_cache_key)) {
    root.append(el("p", "Cache hits may fall when more than about 15 requests per minute share one prefix and key.", "muted"));
  }
  modal.addEventListener("close", () => focusReceipt(`Inspect ${row.request_id} ${lane}`, receipts), { once: true });
  modal.scrollTop = 0;
  modal.showModal();
}

const modeNames = { small_all: "Small model for all", naive: "Naive similarity", decision_router: "Decision router · before policies" };
export const modeLabel = (key, name) => modeNames[key] || name;
const scoreLabel = (run, tabs) => modeLabel(run.mode, tabs[run.lever]?.modes[run.mode] || run.mode);
const scoreSource = run => sourceText(run.source, run.results_source);
const pairCell = (left, right) => {
  const grid = el("div", null, "stat-pair");
  grid.append(el("span", left), el("span", "→"), el("span", right));
  return grid;
};

const combinedKey = "combined/all_levers";
const measuredCost = value => (typeof value === "number" || (typeof value === "string" && value.trim() !== ""))
  && Number.isFinite(Number(value)) && Number(value) >= 0;

function combinedProjectionIssue(run) {
  if (`${run.lever}/${run.mode}` !== combinedKey || run.earlier_policy || !run.summary) {
    return "This result does not match the combined workload.";
  }
  const issue = comparisonIssue(run);
  if (issue) return issue;
  if (!Number.isInteger(run.count) || run.count <= 0) return "The combined batch size is missing.";
  for (const lane of [run.summary.control, run.summary.candidate]) {
    if (lane?.done !== run.count) return "Both lanes must finish the full batch.";
    if (lane.complete === false || !Number.isInteger(lane.accepted) || lane.accepted <= 0
        || lane.accepted > lane.done || !measuredCost(lane.cpa_usd)) return "Both lanes need a measured cost per accepted outcome.";
  }
  return "";
}

export function projection(runs, tabs, prefs, { combinedOnly = false, combined = null, loadCombined, openCombined, replayOnly } = {}) {
  const card = el("section", null, "projection");
  const about = el("div"), assumption = el("p");
  about.append(el("span", "Illustrative seat economics", "eyebrow"), el("h2", "Power-user month"),
    el("p", combinedOnly ? "Projection from one combined run, not a forecast." : "Projection from one run, not a forecast."), assumption);
  const output = el("div", null, "projection-results");
  const controls = el("div", null, "projection-controls");
  const pick = combinedOnly ? null : el("select"), quantity = el("input"), price = el("input");
  quantity.type = price.type = "number";
  quantity.min = price.min = "0";
  quantity.value = prefs.volume;
  price.value = prefs.seat;
  price.step = "0.01";
  output.setAttribute("aria-live", "polite");
  if (pick) {
    for (const run of runs) {
      const option = el("option", `${tabs[run.lever]?.title || run.lever} · ${scoreLabel(run, tabs)} · ${scoreSource(run)}`);
      option.value = `${run.lever}/${run.mode}`;
      pick.append(option);
    }
    const option = el("option", "All levers together");
    option.value = combinedKey;
    pick.append(option);
    if ([...pick.options].some(option => option.value === prefs.pick)) pick.value = prefs.pick;
  }
  for (const [title, control] of [["Run", pick], ["Requests per power user per month · your assumption", quantity],
    ["Seat price, USD per month · illustrative", price]]) {
    if (!control) continue;
    const label = el("label", title);
    label.append(control);
    controls.append(label);
  }
  let loading = false, loadFailed = false;
  function unavailable(reason, badge) {
    output.replaceChildren(...(badge ? [badge] : []), el("p", reason),
      el("small", replayOnly ? "Record a full Combined comparison on a Live server and make that recording available here."
        : "In Demo Mode, open Combined comparison and run the full support and invoice batch. Replay uses a saved result, not a new measurement."));
    if (openCombined) {
      const button = el("button", "Open Combined comparison");
      button.type = "button";
      button.onclick = openCombined;
      output.append(button);
    }
  }
  function update() {
    const allLevers = combinedOnly || pick.value === combinedKey;
    assumption.textContent = allLevers
      ? "Cost per accepted outcome × monthly successful requests, at this run’s support and invoice mix. Individual savings are not added together."
      : "Multiply cost per accepted outcome by the number of successful requests you want to deliver.";
    if (allLevers && loadCombined) {
      loading = true;
      loadCombined().then(result => { combined = result; }).catch(() => { loadFailed = true; })
        .finally(() => { loading = false; update(); });
      loadCombined = null;
    }
    if (allLevers && loading) {
      output.replaceChildren(el("p", "Loading the combined measurement…"));
      return;
    }
    if (allLevers && loadFailed) {
      output.replaceChildren(el("p", "The combined measurement could not be loaded. Reopen the Scoreboard to try again."));
      return;
    }
    const r = allLevers ? combined : runs[pick.selectedIndex], n = quantity.valueAsNumber, seat = price.valueAsNumber;
    if (!r || (allLevers && (!["live", "fake"].includes(r.results_source) || ![r.results_source, "replay"].includes(r.source)))) {
      unavailable("No comparable combined result is available.");
      return;
    }
    const badge = pill(r.source, `Source: ${scoreSource(r)}`);
    const labels = allLevers ? { control: "Without any lever", candidate: "With all applicable levers" } : laneLabels;
    if (allLevers) {
      const issue = combinedProjectionIssue(r);
      if (issue) {
        unavailable(`Projection unavailable. ${issue}`, badge);
        return;
      }
    }
    const render = name => {
      const value = r.summary[name]?.cpa_usd;
      const valid = measuredCost(value) && r.summary.complete !== false && n >= 0 && Number.isFinite(n);
      const monthly = valid ? Number(value) * n : NaN;
      const node = el("div");
      node.append(el("small", labels[name]), el("strong", Number.isFinite(monthly) ? usd(monthly, 2) : "n/a"));
      if (seat > 0 && Number.isFinite(monthly / seat)) node.append(el("small", `${pct(monthly * 100 / seat)} of seat price`));
      return node;
    };
    const results = el("div", null, "stat-pair");
    results.append(render("control"), el("span", "→"), render("candidate"));
    const note = r.source === "fake" || r.results_source === "fake" ? "Synthetic values for illustration only."
      : r.source === "replay" ? "Uses the saved values, not a new measurement." : "Model usage only; excludes hosting and human work.";
    output.replaceChildren(badge);
    if (allLevers) output.append(el("small", `Combined batch · ${r.count} inputs · ${ist(r.recorded_at || r.started_at, true)}`));
    output.append(results, el("small", note));
    if (r.summary.candidate.accepted < r.summary.control.accepted || (allLevers && r.summary.signal?.quality_holds === false)) {
      output.append(el("small", allLevers ? "Quality fell in at least one group."
        : "Fewer outcomes passed with the lever in this run.", "quality-note miss"));
    }
  }
  pick?.addEventListener("change", () => {
    prefs.pick = pick.value;
    update();
  });
  for (const node of [quantity, price]) node.addEventListener("input", () => {
    Object.assign(prefs, { volume: quantity.value, seat: price.value });
    update();
  });
  about.append(controls);
  card.append(about, output);
  update();
  return card;
}

export function scoreboard(root, runs, tabs, prefs, options) {
  root.replaceChildren(projection(runs, tabs, prefs, options));
  if (!runs.length) {
    root.append(el("p", "No individual runs yet. The table shows each mode’s latest completed run.", "empty-note"));
    return;
  }
  const header = el("div", null, "section-head");
  header.append(el("h2", "Latest run by mode"), el("p", "Without the lever → With the lever · USD"));
  const ledger = el("section", null, "score-ledger");
  const group = el("div", null, "table-wrap");
  group.setAttribute("role", "region");
  group.setAttribute("aria-label", "Latest run metrics by mode");
  group.tabIndex = 0;
  const table = el("table"), head = el("thead"), tr = el("tr");
  const labels = ["Experiment / mode", "Cost per accepted", "Unit-cost change", "Avg. latency", "Time / source"];
  for (const label of labels) {
    const th = el("th", label);
    th.scope = "col";
    tr.append(th);
  }
  head.append(tr);
  const tbody = el("tbody");
  for (const r of runs) {
    const row = el("tr");
    const { control: c, candidate: a } = r.summary;
    const complete = r.summary.complete !== false;
    const name = el("div", tabs[r.lever]?.title || r.lever);
    name.append(el("small", scoreLabel(r, tabs)));
    if (c.done === a.done && a.accepted < c.accepted) {
      name.append(el("small", "Fewer outcomes passed", "quality-note miss"));
    }
    const time = el("div"), timestamp = r.recorded_at || r.started_at;
    const date = el("div", ist(timestamp, true));
    date.title = ist(timestamp);
    time.append(date, pill(r.source, scoreSource(r)));
    const duration = el("div");
    duration.append(pairCell(latency(c.avg_latency_ms), latency(a.avg_latency_ms)));
    if (c.avg_latency_ms > 0 && a.avg_latency_ms > c.avg_latency_ms) {
      duration.append(el("small", `${latencyComparison(c, a)} with the lever`, "warn"));
    }
    const values = [name, pairCell(unitCost(c, !complete), unitCost(a, !complete)),
      complete ? comparison(r.summary.cpa_change_pct) : "Incomplete", duration, time];
    for (const [i, value] of values.entries()) {
      const td = el("td", null, i === 1 || i === 2 ? "score-unit" : i === labels.length - 1 ? "score-source" : "");
      td.dataset.label = labels[i];
      td.append(value);
      row.append(td);
    }
    tbody.append(row);
  }
  table.append(head, tbody);
  group.append(table);
  ledger.append(header, group);
  root.append(ledger);
}
