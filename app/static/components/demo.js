import { unitCost } from "./evidence.js";
import { byId as $, comparison, el, ist, latency, num, pair, pill, sourceText, usd } from "./format.js";
import { modeLabel, projection } from "./render.js";

const source = run => pill(run.source, sourceText(run.source, run.results_source));
const modeName = (run, tabs) => modeLabel(run.mode, tabs[run.lever]?.modes[run.mode] || run.mode);
const passCounts = (c, a, count) => pair(`${c.accepted}/${count}`, `${a.accepted}/${count}`);
const latencyChange = (c, a) => c.avg_latency_ms > 0 && a.avg_latency_ms != null
  ? comparison((a.avg_latency_ms / c.avg_latency_ms - 1) * 100) : "Unavailable";

function measure(label, value, note = "") {
  const field = el("div", null, "demo-measure");
  const detail = el("dd", value);
  if (note) detail.append(el("small", note));
  field.append(el("dt", label), detail);
  return field;
}

function summaryMetrics(summary) {
  const { control: c, candidate: a } = summary;
  const metrics = el("dl", null, "demo-measures");
  metrics.append(measure("Cost per accepted outcome", pair(unitCost(c, !summary.complete), unitCost(a, !summary.complete)),
    summary.cpa_change_pct == null ? "No comparable change" : comparison(summary.cpa_change_pct)),
  measure("Average latency", pair(latency(c.avg_latency_ms), latency(a.avg_latency_ms)), latencyChange(c, a)));
  return metrics;
}

function verdict(summary, originalSource, pricesVerified) {
  if (summary.baseline_stop_requested) return "Presenter stop: no savings verdict.";
  if (summary.prompt_cache_activity) return "Unexpected input-cache activity prevents a savings verdict.";
  if (!summary.complete) return "Some calls or prices are missing. No savings verdict.";
  if (originalSource === "live" && pricesVerified !== true) return "Prices are not verified. No savings verdict.";
  if (summary.signal?.quality_holds === false) return "Quality fell. Not a win.";
  if (summary.cpa_change_pct == null) return "No comparable cost per accepted outcome.";
  return "";
}

function outcome(root, result, best, strategy, reason) {
  const { summary } = result;
  const flag = verdict(summary, result.results_source || result.source, result.prices_verified) || reason;
  const header = el("div", null, "demo-outcome-heading");
  header.append(el("span", best ? "Best Outcome" : "Current outcome", "eyebrow"), source(result));
  root.append(header, summaryMetrics(summary), el("p", `Strategy: ${strategy}`, "demo-strategy"),
    el("p", flag || (summary.signal?.keep ? "Quality held." : "No unit-cost improvement."), flag ? "warn" : "demo-note"));
}

export function renderDemoExperiment(run, count, lever, mode, tabs, benchmark) {
  const root = $("demo-experiment");
  const lanes = el("p", null, "demo-compared");
  lanes.append("Without the lever → ", el("strong", "With the lever"));
  root.replaceChildren(lanes);
  const strategy = modeName({ lever, mode }, tabs);
  if (!run.results) {
    if (benchmark?.result && benchmark.mode === mode && benchmark.count === count) {
      outcome(root, benchmark.result, benchmark.best, strategy, benchmark.reason);
    } else {
      root.append(el("p", "Run both lanes or replay the last recording to see the result.", "demo-note"));
    }
    return;
  }
  if (!run.done || run.error || !run.kpis) {
    root.append(el("p", run.error || "Comparing both lanes…", run.error ? "warn" : "demo-note"));
    return;
  }
  const result = { ...run, summary: run.kpis, results_source: run.recording_source };
  const best = benchmark?.best && benchmark.result.run_id === run.id;
  outcome(root, result, best, strategy);
  if (benchmark?.best && benchmark.mode !== mode) {
    root.append(el("p", `Best comparable strategy: ${modeName(benchmark, tabs)}.`, "demo-note"));
  }
  if (lever === "retry_killswitch") {
    const handoffs = run.results.filter(row => row.lane === "candidate" && row.lever_detail.outcome === "handoff");
    if (handoffs.length) root.append(el("p", `${handoffs.length} ${handoffs.length === 1 ? "invoice needs" : "invoices need"} human review. See details for the required input.`, "warn"));
  }
}

function card(benchmark, tabs, index, rows, expanded, open) {
  const { lever, mode, count, result, best, samples, reason } = benchmark;
  const tile = el("article", null, "demo-card");
  const head = el("div", null, "demo-card-head");
  head.append(el("span", String(index + 1).padStart(2, "0"), "demo-index"), el("h3", tabs[lever].title));
  tile.append(head);
  if (result) {
    outcome(tile, result, best, modeName(benchmark, tabs), reason);
  } else {
    tile.append(el("p", reason, "demo-no-result"));
  }
  const actions = el("div", null, "demo-card-actions");
  const button = el("button", "Open experiment");
  button.type = "button";
  button.setAttribute("aria-label", `Open ${tabs[lever].title} experiment`);
  button.onclick = () => open(lever, mode, count);
  actions.append(button);
  const disclosure = el("details", null, "demo-disclosure demo-card-history");
  disclosure.dataset.lever = lever;
  const content = el("div");
  disclosure.append(el("summary", "View History"), content);
  const show = () => {
    if (!disclosure.open || content.hasChildNodes()) return;
    renderDemoHistory(content, rows, tabs, lever);
    if (best && samples > 1) content.prepend(el("p", `${samples} matched runs. The card shows the measured result closest to their median.`));
  };
  disclosure.addEventListener("toggle", show);
  disclosure.open = expanded;
  if (expanded) show();
  tile.append(actions, disclosure);
  return tile;
}

export function renderDemoHistory(root, rows, tabs, lever) {
  const runs = rows?.filter(row => row.lever === lever);
  root.replaceChildren();
  if (!runs?.length) {
    if (!rows) {
      root.append(el("p", "Loading run history…", "demo-note"));
      return;
    }
    root.append(el("p", "No completed measurements or recordings yet.", "demo-note"));
    return;
  }
  const group = el("div", null, "table-wrap");
  group.setAttribute("role", "region");
  group.setAttribute("aria-label", `${tabs[lever]?.title || "Combined"} measurements and recordings`);
  group.tabIndex = 0;
  const table = el("table"), head = el("thead"), row = el("tr"), body = el("tbody");
  const labels = ["Strategy", "Batch", "Cost per accepted", "Average latency", "Accepted", "Time and source"];
  for (const label of labels) {
    const th = el("th", label);
    th.scope = "col";
    row.append(th);
  }
  head.append(row);
  for (const run of runs) {
    const tr = el("tr");
    const { control: c, candidate: a } = run.summary;
    const name = el("div", lever === "combined" ? "All applicable levers" : modeName(run, tabs));
    if (run.earlier_policy) name.append(el("small", "Earlier invoice attempt policy", "warn"));
    else {
      const message = verdict(run.summary, run.results_source, run.prices_verified);
      if (message) name.append(el("small", message, "warn"));
    }
    const timestamp = el("div", ist(run.started_at, true));
    timestamp.append(source(run));
    const cost = el("div", pair(unitCost(c, !run.summary.complete), unitCost(a, !run.summary.complete)));
    cost.append(el("small", comparison(run.summary.cpa_change_pct), "demo-note"));
    const time = el("div", pair(latency(c.avg_latency_ms), latency(a.avg_latency_ms)));
    time.append(el("small", latencyChange(c, a), "demo-note"));
    const values = [name, run.count, cost, time, passCounts(c, a, run.count), timestamp];
    for (const [i, value] of values.entries()) {
      const td = el("td");
      td.dataset.label = labels[i];
      td.append(value);
      tr.append(td);
    }
    body.append(tr);
  }
  table.append(head, body);
  group.append(table);
  root.append(group);
}

export function renderDemoBoard(data, tabs, prefs, open) {
  const names = data ? { ...tabs, [data.combined.lever]: {
    title: "All applicable levers", modes: { [data.combined.mode]: "Support and invoices" },
  } } : tabs;
  const cards = data?.benchmarks || [];
  const results = cards.map(item => item.result).filter(run =>
    run && !verdict(run.summary, run.results_source, run.prices_verified));
  const combined = data?.combined_result;
  if (combined && !verdict(combined.summary, combined.results_source, combined.prices_verified)) results.push(combined);
  $("demo-projection").replaceChildren(projection(results, names, prefs, true));
  const root = $("demo-cards");
  const expanded = new Set([...root.querySelectorAll("details[open]")].map(node => node.dataset.lever));
  root.replaceChildren(...cards.map((item, index) =>
    card(item, names, index, data.history, expanded.has(item.lever), open)));
}

export function renderCombined(run, saved, config) {
  const progress = $("demo-progress"), workload = $("demo-workload"), root = $("demo-combined-result");
  const count = run?.runCount || saved?.count || config?.requests.length;
  const result = run?.done ? (run.kpis && { ...run, summary: run.kpis, results_source: run.recording_source })
    : run ? null : saved;
  workload.textContent = config ? `${config.support_count} support tickets + ${config.requests.length - config.support_count} invoices · same inputs in both lanes` : "";
  const message = run?.error || (run ? `${run.results.length}/${2 * count} lane results · ${
    run.done ? "complete" : run.reconnecting ? "reconnecting" : "streaming"}` : "");
  if (progress.textContent !== message) progress.textContent = message;
  root.replaceChildren();
  if (!result?.summary || run?.error) {
    if (config && !run) root.append(el("p", !config.decision_configured
      ? "No combined result yet. A Decision deployment is required to run it."
      : config.recording_available ? "Play the saved comparison to see its results."
        : "No combined result yet. Run both lanes to measure it.", "demo-no-result"));
    return;
  }
  const summary = result.summary;
  const data = el("div", null, "demo-combined-data");
  data.append(el("p", "Without the levers → With the levers", "demo-compared"), summaryMetrics(summary), source(result));
  const cohorts = el("dl", null, "demo-measures demo-cohorts");
  for (const [key, title] of [["support", "Support accepted"], ["invoices", "Invoices accepted"]]) {
    const { control: c, candidate: a } = summary.cohorts[key];
    cohorts.append(measure(title, passCounts(c, a, c.done)));
  }
  const spend = summary.complete ? pair(usd(summary.control.cost_usd), usd(summary.candidate.cost_usd)) : "Unavailable";
  cohorts.append(measure("Total model spend", spend));
  const support = summary.cohorts.support.candidate;
  const mix = Object.entries(support.model_mix).map(([model, uses]) => `${model}: ${uses}`).join(" · ");
  const evidence = `${support.cache_hits} answer-cache hits · ${num(support.tokens.cached)} cached support input tokens`
    + ` · ${num(support.tokens.cache_write)} written${mix ? ` · ${mix}` : ""}`;
  const handoffs = summary.cohorts.invoices.candidate.handoffs;
  const label = verdict(summary, result.results_source || result.source, result.prices_verified);
  const takeaway = summary.signal?.keep ? "Lower cost per accepted outcome, with quality held in both groups."
    : "Cost per accepted outcome did not fall.";
  data.append(cohorts, el("p", label || takeaway, label ? "warn" : ""), el("p", evidence, "demo-note"));
  if (handoffs) data.append(el("p", `${handoffs} ${handoffs === 1 ? "invoice needs" : "invoices need"} human review. See receipts for the blockers and required inputs.`, "warn"));
  data.append(el("p", "Measured together, not a sum of individual savings percentages.", "demo-note"));
  root.append(data);
}
