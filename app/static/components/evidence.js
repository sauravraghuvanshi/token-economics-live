import { attemptStopLabel, byId as $, comparison, el, latency, num, pair, pct, usd } from "./format.js";

const asNum = value => value == null ? "—" : num(value);
const graded = (lane, count) => lane?.done ? `${lane.accepted}/${count}` : "—";
export const unitCost = (lane, incomplete = false) => {
  if (!lane?.done || incomplete || lane.complete === false) return "—";
  return lane.accepted === 0 ? "n/a" : usd(lane.cpa_usd, 5);
};
export const latencyComparison = (control, candidate) => control.avg_latency_ms > 0 && candidate.avg_latency_ms != null
  ? comparison((candidate.avg_latency_ms / control.avg_latency_ms - 1) * 100) : "Unavailable";

export function comparisonProgress(run, input) {
  if (!run?.results) return { compared: 0, text: "" };
  const { runCount: count, results } = run;
  if (!count) return { compared: 0, text: run.error || "Loading recording…" };
  const baseline = new Set(results.filter(row => row.lane === "control").map(row => row.request_id));
  const pairs = new Set(results.filter(row => row.lane === "candidate" && baseline.has(row.request_id))
    .map(row => row.request_id));
  const compared = pairs.size;
  const phase = run.error ? "stopped" : run.done ? compared === count ? "complete" : "incomplete"
    : run.reconnecting ? "reconnecting" : "running";
  return { compared, text: `${compared}/${count} ${input}${count === 1 ? "" : "s"} compared · ${phase}` };
}

export function comparisonIssue(run) {
  const { summary } = run;
  if (summary.baseline_stop_requested) return "The presenter stopped the baseline.";
  if (summary.prompt_cache_activity) return "Unexpected input-cache activity prevents comparison.";
  if (!summary.complete) return "Some calls or prices are missing.";
  if ((run.results_source || run.source) === "live" && run.prices_verified !== true) return "Prices are not verified.";
  return "";
}

const modelMix = lane => Object.entries(lane?.model_mix || {});
const modelCount = models => `${models.length} ${models.length === 1 ? "model" : "models"}`;
const modelNames = models => models.map(([model, n]) => `${n} × ${model.replace(/-\d{4}-\d{2}-\d{2}$/, "")}`).join(" · ");

export function metrics(lever, data, count) {
  const c = data?.control || {}, a = data?.candidate || {};
  const quality = !c.done || c.done !== a.done || data.baseline_stop_requested || data.prompt_cache_activity
    ? null : a.accepted - c.accepted;
  const priced = data?.complete !== false;
  const matchedLatency = c.done === a.done && c.avg_latency_ms > 0 && a.avg_latency_ms != null;
  const signal = value => value > 0 ? "pass" : value < 0 ? "miss" : "";
  const metric = (label, left, right, note, tone) => ({ label, left, right, note, tone });
  const routes = modelMix(a);
  const entries = [
    metric("Cost per accepted outcome", unitCost(c, !priced), unitCost(a, !priced),
      !priced ? "Incomplete costs"
        : data?.cpa_change_pct != null ? `${comparison(data.cpa_change_pct)} with the lever`
          : c.done && a.done && (!c.accepted || !a.accepted) ? "n/a when no outcomes pass" : "Total cost divided by passes",
      data?.cpa_change_pct == null ? "" : signal(-data.cpa_change_pct)),
    metric("Accepted outcomes", graded(c, count), graded(a, count),
      quality == null ? "Passed the same checks"
        : quality === 0 ? "Same number passed" : `${Math.abs(quality)} ${quality > 0 ? "more" : "fewer"} passed with the lever`,
      quality == null ? "" : signal(quality)),
    metric("Average latency", latency(c.avg_latency_ms), latency(a.avg_latency_ms),
      matchedLatency ? `${latencyComparison(c, a)} with the lever` : "All recorded calls per input",
      matchedLatency ? signal(c.avg_latency_ms - a.avg_latency_ms) : ""),
    {
      prompt_caching: metric("Cached input share", pct(c.cached_share_pct), pct(a.cached_share_pct), "Cache reads ÷ input tokens"),
      model_routing: metric("Answer models with the lever", routes.length ? modelCount(routes) : "—", null,
        routes.length ? modelNames(routes) : "Models that answered, not requested tiers"),
      response_cache: metric("Answer model calls", asNum(c.model_calls), asNum(a.model_calls),
        data ? `${num(a.cache_hits)} skipped with the lever · input cache reads ${pair(num(c.tokens.cached), num(a.tokens.cached))}`
          : "A hit skips the answer call"),
      retry_killswitch: metric("Paid model calls", asNum(c.calls), asNum(a.calls),
        a.wasted_token_share_pct != null ? `${pair(pct(c.wasted_token_share_pct), pct(a.wasted_token_share_pct))} repeated-evidence token share`
          : "Extractor and reviewer calls"),
    }[lever],
  ];
  const root = $("kpis"), old = [...root.querySelectorAll(".metric-value")].map(node => node.textContent);
  const nodes = entries.map(({ label, left, right, note, tone }, i) => {
    const card = el("article", null, "metric");
    const value = el("p", null, `metric-value${right == null ? " compact" : ""}`);
    value.append(el("span", left));
    if (right != null) value.append(el("span", " → ", "metric-arrow"), el("span", right, "with-value"));
    if (value.textContent !== old[i]) value.classList.add("changed");
    card.append(el("p", label, "metric-label"), value, el("p", note, `metric-sub ${tone || ""}`));
    return card;
  });
  root.replaceChildren(...nodes);
}

const plural = (n, label, many = `${label}s`) => `${n} ${n === 1 ? label : many}`;
const select = (rows, predicate) => rows.filter(row => predicate(row.lever_detail || {}, row));
const examples = rows => rows.length ? ` (${rows.map(row => row.request_id).join(", ")})` : "";
const inputCache = (c, a) => ` Input-cache reads: ${pair(num(c.tokens.cached), num(a.tokens.cached))}; writes: ${pair(num(c.tokens.cache_write), num(a.tokens.cache_write))}.`;

function routingTime(rows) {
  const stages = rows.map(row => {
    const [decision, answer] = row.calls || [];
    if (row.status !== "ok" || row.calls?.length !== 2 || decision?.kind !== "decision"
        || !["chat", "router"].includes(answer?.kind) || !Number.isFinite(decision.latency_ms)
        || !Number.isFinite(answer.latency_ms)) return null;
    return [decision.latency_ms, answer.latency_ms];
  });
  if (!stages.length || stages.includes(null)) return "";
  const mean = i => stages.reduce((sum, stage) => sum + stage[i], 0) / stages.length;
  return ` Per routed input: ${num(Math.round(mean(0)))} ms choosing a tier + ${latency(Math.round(mean(1)))} answering (including verification).`;
}

function measured(lever, mode, run) {
  const changed = run.results.filter(row => row.lane === "candidate");
  const { control: c, candidate: a } = run.kpis;
  switch (lever) {
    case "prompt_caching": {
      const readers = changed.filter(row => row.totals.tokens?.cached > 0);
      const read = pair(num(c.tokens?.cached || 0), num(a.tokens?.cached || 0));
      const written = pair(num(c.tokens?.cache_write || 0), num(a.tokens?.cache_write || 0));
      const first = readers.some(row => row.idx === 1) ? " The first request reported a read." : "";
      return `Token reads: ${read} (${readers.length}/${a.done} requests with the lever); writes: ${written}.${first}`;
    }
    case "model_routing": {
      const mix = modelMix(a);
      const output = changed.some(row => row.lever_detail?.answer_profile)
        ? ` Billed output tokens (including reasoning): ${pair(num(c.tokens.completion), num(a.tokens.completion))}.` : "";
      const starts = mix.length ? `With the lever: ${modelNames(mix)}. ` : "";
      const dips = changed.filter(row => row.status !== "error" && !row.pass);
      if (mode === "small_all") return `${starts}${dips.length ? `Misses${examples(dips)}.` : "No misses in the changed lane."}`;
      if (mode === "decision_router" || mode === "direct_router") {
        const classified = select(changed, d => d.confidence != null);
        const escalated = select(classified, d => d.decision_tier === "small" && d.tier === "frontier");
        return `${starts}${plural(classified.length, "recorded decision")}; ${plural(escalated.length, "small recommendation")} sent to frontier.`
          + (mode === "direct_router" ? ` Answers were sent directly to the selected agents.${routingTime(changed)}${output}${inputCache(c, a)}` : "");
      }
      const fees = select(changed, d => d.routing_fee_usd != null);
      const pools = select(changed, d => d.router_mode === "quality");
      return `${starts}${plural(pools.length, "request")} used the quality pool; ${plural(fees.length, "request")} reported a routing fee.`
        + routingTime(changed) + output + inputCache(c, a);
    }
    case "response_cache": {
      const hits = select(changed, d => d.cache_action === "hit");
      const wrong = select(hits, d => d.wrong_hit);
      const bypassed = select(changed, d => d.cache_action === "bypass");
      const embeddings = changed.reduce((n, row) => n + (row.calls || []).filter(call => call.kind === "embedding").length, 0);
      return `${plural(hits.length, "hit")} skipped answer generation; ${plural(wrong.length, "reused answer")} failed checks${examples(wrong)}. `
        + (mode === "naive" ? `${plural(embeddings, "embedding lookup")} recorded.` : `${plural(bypassed.length, "question")} bypassed the cache.`)
        + inputCache(c, a);
    }
    case "retry_killswitch": {
      const recovered = rows => select(rows, (d, row) => row.pass && d.attempts?.length > 1).length;
      const handed = select(changed, d => d.outcome === "handoff");
      const stop = mode === "tight" ? "kill switch" : mode === "no_retries" ? "no retries" : "retry limit";
      const stopped = select(handed, d => d.stop === stop);
      return `Recovered after multiple attempts: ${pair(recovered(run.results.filter(row => row.lane === "control")), recovered(changed))}. `
        + `With the lever: ${plural(handed.length, "handoff")}; ${stopped.length} stopped by the ${attemptStopLabel(stop)}${examples(stopped)}.`;
    }
    default: return "";
  }
}

function take(lever, run) {
  const d = run.kpis;
  if (run.error) return ["Run stopped", run.error, "miss"];
  if (!run.results?.length && !run.done) return run.results
    ? ["Starting", "Waiting for the first lane result.", ""]
    : ["Ready to compare", "Run both lanes to see cost, passes and the trade-off for this mode.", ""];
  if (!run.done) return ["Measuring", run.reconnecting ? "The stream was interrupted. Reconnecting to the same run…"
    : "Each request appears as its lanes finish. The verdict waits for the full batch.", ""];
  if (!d || d.complete === false || d.control.done !== run.runCount || d.candidate.done !== run.runCount
      || run.results.some(row => row.status === "error" || row.status === "price_missing")) {
    return ["Incomplete", "Some results or prices are missing. There’s no reliable cost-per-outcome verdict for this batch.", "warn"];
  }
  if (d.baseline_stop_requested) {
    const message = d.baseline_stopped ? "Costs include attempts that already ran."
      : "No further attempt was pending when the run ended.";
    return [d.baseline_stopped ? "Extra baseline attempts stopped" : "Baseline stop requested",
      `${message} This batch does not produce a savings verdict.`, "warn"];
  }
  if (d.prompt_cache_activity) {
    return ["Prompt-cache activity detected", "Both lanes' costs are shown, but this run cannot isolate the selected lever.", "warn"];
  }
  const accepted = d.candidate.accepted - d.control.accepted;
  const change = d.cpa_change_pct == null ? null : Number(d.cpa_change_pct);
  const quality = accepted === 0 ? "Pass count held" : `${Math.abs(accepted)} ${accepted < 0 ? "fewer" : "more"} passed with the lever`;
  if (change == null) {
    const zeroPasses = !d.control.accepted || !d.candidate.accepted;
    return ["No cost verdict", `${quality}. ${zeroPasses ? "At least one lane had no passes." : "There is no comparable baseline unit cost."}`, "warn"];
  }
  const cost = change === 0 ? "Unit cost unchanged at displayed precision" : `Unit cost ${comparison(change)}`;
  if (lever === "model_routing" && accepted >= 0 && change < 0 && d.control.avg_latency_ms > 0
      && d.candidate.avg_latency_ms != null) {
    const faster = d.candidate.avg_latency_ms < d.control.avg_latency_ms;
    return [faster ? "Lower cost and latency" : "Lower cost, not faster",
      `${cost}; ${quality.toLowerCase()}. Average full-response latency: ${latencyComparison(d.control, d.candidate)}.`,
      faster ? "pass" : "warn"];
  }
  return accepted < 0 ? ["Quality fell", `${cost}; ${quality}.`, "miss"]
    : change < 0 ? ["Worth keeping in this run", `${cost}; ${quality.toLowerCase()}.`, "pass"]
      : ["No unit-cost improvement", `${cost}. ${quality}.`, "warn"];
}

export function readout(lever, mode, run) {
  const root = $("readout");
  const [label, body, tone] = take(lever, run);
  const evidence = run.done && !run.error && run.kpis && run.results?.length
    ? measured(lever, mode, run) : "";
  const text = `${body}${evidence ? ` ${evidence}` : ""}`;
  if (root.dataset.text === `${label}: ${text}`) return;
  root.dataset.text = `${label}: ${text}`;
  root.className = `readout ${tone}`;
  root.replaceChildren(el("strong", label, "eyebrow"), el("p", text));
}
