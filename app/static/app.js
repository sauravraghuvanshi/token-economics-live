import { experiments, laneLabels, orchestrationNote, pages, responsesExample, supportAgentNote } from "./components/briefs.js";
import { renderCombined, renderDemoBoard, renderDemoExperiment, renderDemoHistory } from "./components/demo.js";
import { comparisonProgress, metrics, readout } from "./components/evidence.js";
import { attemptLabel, attemptStopLabel, byId as $, el, ist, json, pill, sourceText, usd } from "./components/format.js";
import { agentLine, details, inspect, layout, modeLabel, rows, scoreboard } from "./components/render.js";

const state = {
  config: null, status: null, active: null, lever: "scoreboard", tabs: {}, mode: {}, count: {},
  runs: {}, cache: {}, starting: false, cacheWorking: false, boardReplay: false,
  projection: { volume: "2000", seat: "25", pick: "prompt_caching/default" },
  demoView: false, demoData: null, combinedRun: null,
  demoProjection: { volume: "2000", seat: "25" },
};
const tab = () => state.config?.tabs[state.lever];
const hasRoutingProfile = () => state.lever === "model_routing" && ["direct_router", "foundry_router"].includes(state.mode[state.lever]);
const budgetPilot = () => hasRoutingProfile() && $("routing-profile").value === "published_effort";
const currentKey = () => `${state.lever}/${state.mode[state.lever]}${budgetPilot() ? "/published_effort" : ""}`;
const routingAgents = mode => {
  const agents = tab()?.agents?.[mode];
  return budgetPilot() && agents ? { ...agents, candidate: state.config.routing_budget_agents[mode] } : agents;
};
const current = () => state.runs[currentKey()] || {};
const viewSource = () => current().source || state.status?.mode || state.config?.mode;
const busy = () => Boolean(state.active || state.starting || state.cacheWorking);
const demoBoard = () => state.demoView && state.lever === "scoreboard";
const modeReady = (lever, mode) => state.status?.ready_modes?.[lever]?.includes(mode) === true;
const replayView = () => state.active?.source === "replay" || current().source === "replay" || state.boardReplay
  || (demoBoard() && state.combinedRun?.source === "replay");
const readStored = (storage, key) => {
  try { return window[storage].getItem(key); } catch { return null; }
};
function writeStored(storage, key, value) {
  try {
    if (value) window[storage].setItem(key, value);
    else window[storage].removeItem(key);
  } catch { /* Themes and demo access can still work without browser storage. */ }
}
let memoryCode = null;
const savedCode = () => memoryCode || readStored("sessionStorage", "demo-access");

let toastTimer;
function toast(text) {
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 6200);
}

async function api(url, opts = {}) {
  const response = await fetch(url, { cache: "no-store", ...opts });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const error = new Error(typeof payload?.detail === "string" ? payload.detail : `The request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function access() {
  const existing = savedCode();
  if (!state.config.access_code_required || existing) return Promise.resolve(existing);
  const modal = $("access"), input = $("access-code");
  input.value = "";
  modal.returnValue = "";
  return new Promise(resolve => {
    modal.addEventListener("close", () => {
      const code = modal.returnValue === "allow" ? input.value : null;
      input.value = "";
      if (code) {
        memoryCode = code;
        writeStored("sessionStorage", "demo-access", code);
      }
      resolve(code);
    }, { once: true });
    modal.showModal();
  });
}

async function post(path, body, protectedAction = false) {
  const code = protectedAction ? await access() : null;
  if (protectedAction && state.config.access_code_required && !code) return null;
  try {
    return await api(path, { method: "POST", headers: { "Content-Type": "application/json",
      ...(code ? { "X-Demo-Code": code } : {}) }, body: JSON.stringify(body) });
  } catch (error) {
    if (error.status === 401) {
      memoryCode = null;
      writeStored("sessionStorage", "demo-access", null);
    }
    throw error;
  }
}

function shownSource(run) {
  if (run.source === "replay" && run.recorded_at) {
    return `REPLAY · recorded ${ist(run.recorded_at)}${run.recording_source === "fake" ? " · FAKE DATA" : ""}`;
  }
  return sourceText(run.source, run.recording_source);
}

function statusUI() {
  const status = state.status, run = current(), source = viewSource();
  let tone = source, label;
  if (source === "replay") label = shownSource(run);
  else if (source === "fake" || source === "replay-only") {
    label = sourceText(source);
    if (source === "replay-only") tone = "replay";
  } else {
    const ready = tab() ? modeReady(state.lever, state.mode[state.lever])
      : demoBoard() ? modeReady("combined", "all_levers") : status?.foundry === "ok";
    tone = ready ? "live" : "offline";
    label = tone === "live" ? "Foundry live" : status ? "Live mode not ready" : "Connecting…";
  }
  const badge = $("status");
  if (badge.textContent !== label) badge.textContent = label;
  badge.className = `pill ${tone}`;
  badge.title = source === "replay" ? "Playback of a saved run. No new model calls."
    : [status?.detail, status?.prices_verified && `List prices verified ${status.verified_on || ""}.`].filter(Boolean).join(" ");

  const messages = [];
  if (status?.unreachable || (source === "live" && status?.foundry !== "ok")) {
    messages.push(["Foundry status", status?.detail || "Checking the connection.", "miss"]);
  }
  if (source !== "fake" && run.recording_source !== "fake" && (run.prices_verified ?? status?.prices_verified) === false
      && (source !== "replay" || run.prices_verified === false)) {
    messages.push(["Pricing", "Prices not verified: fill config/pricing.json.", "warn"]);
  }
  const missing = source === "replay" ? [] : status?.missing_prices || [];
  if (missing.length || run.results?.some(result => result.status === "price_missing")) {
    messages.push(["Pricing", `Price missing: totals and savings are incomplete${missing.length ? ` · ${missing.join(", ")}` : ""}.`, "miss"]);
  }
  if (source === "fake" || run.recording_source === "fake") {
    messages.push(["Data source", "Synthetic answers, token counts, timings and test prices. No Azure calls.", "muted"]);
  }
  if (source === "replay" && state.lever === "retry_killswitch") {
    const cap = state.config.retry_attempts.candidate;
    const earlier = [...run.attempts.values()].some(a => a.lane === "candidate" && a.limit > cap)
      || run.results.some(row => row.lane === "candidate" && row.lever_detail.attempts?.length > cap);
    if (earlier) messages.push(["Earlier attempt policy",
      `This replay used a higher attempt limit. New runs allow up to ${cap} attempts per invoice with the lever.`, "warn"]);
  }
  const banners = $("banners");
  const text = JSON.stringify(messages);
  if (banners.dataset.messages === text) return;
  banners.dataset.messages = text;
  banners.replaceChildren(...messages.map(([title, detail, css]) => {
    const p = el("p", null, `banner ${css}`);
    p.append(el("strong", `${title} · `), detail);
    return p;
  }));
}

function buttons() {
  const playing = busy(), live = state.config?.mode === "live";
  const isReplayOnly = state.config?.mode === "replay-only";
  if (demoBoard()) {
    const config = state.demoData?.combined;
    const offline = live && !modeReady("combined", "all_levers");
    $("demo-run").disabled = playing || isReplayOnly || offline || !config?.decision_configured;
    $("demo-run").title = isReplayOnly ? "This server only plays recordings." : offline ? "Foundry is unavailable."
      : config && !config.decision_configured ? "Configure a Decision deployment to run this comparison." : "";
    $("demo-replay").disabled = playing || !config?.recording_available;
    $("demo-replay").title = config?.recording_available ? "Play back the saved comparison without model calls."
      : "No combined recording is available for this workload.";
  }
  if (!tab()) return;
  const offline = live && !modeReady(state.lever, state.mode[state.lever]);
  $("count").disabled = playing || isReplayOnly;
  $("mode").disabled = playing;
  $("routing-profile-option").hidden = !hasRoutingProfile() || isReplayOnly;
  $("routing-profile").disabled = playing || isReplayOnly;
  $("run").disabled = playing || isReplayOnly || offline;
  $("run").title = isReplayOnly ? "This server only plays recordings." : offline ? "Foundry is unavailable. Try a recording." : "";
  const label = `Run ${state.count[state.lever]} ${state.lever === "retry_killswitch" ? "documents" : "requests"}`;
  if ($("run").textContent !== label) $("run").textContent = label;
  $("run").setAttribute("aria-label", label);
  const recorded = tab().recordings?.includes(state.mode[state.lever]);
  $("replay").disabled = playing || !recorded || budgetPilot();
  $("replay").title = budgetPilot() ? "Pilot runs are kept in history, not saved over the default replay."
    : recorded ? "Play back the saved batch. No access code or model calls." : "This mode has no saved recording.";
}

function portalLink() {
  const value = state.config?.foundry_agents_url;
  if (!value || state.config.mode !== "live" || replayView()) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password) return null;
    const link = el("a", "View agents in Foundry ↗");
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch { return null; }
}

function brief() {
  const page = pages[state.lever], mode = state.mode[state.lever], experiment = experiments[mode];
  if (!experiment) return;
  const help = budgetPilot() ? `${experiment.when} Pilot: Run checks the staged agents before spending. Both lanes get identical messages; Inspect shows the reasoning effort Foundry returned.` : experiment.when;
  if ($("mode-use").textContent !== help) $("mode-use").textContent = help;
  const agents = current().source !== "replay" && state.config.mode === "live" ? routingAgents(mode) : null;
  const grid = el("div", null, "brief-grid");
  for (const [index, title, copy, lane] of [
    ["01", laneLabels.control, page.baseline, "control"],
    ["02", laneLabels.candidate, experiment.change, "candidate"],
    ["03", "What to look for", experiment.watch, null],
  ]) {
    const section = el("div", null, `brief-part${lane === "candidate" ? " lever-part" : ""}`);
    const h = el("h2");
    const n = el("i", index);
    n.setAttribute("aria-hidden", "true");
    h.append(n, title);
    if (lane === "candidate" && experiment.counterexample) h.append(el("span", "Counterexample", "tag"));
    const names = lane && agentLine("Configured Foundry agent", agents?.[lane]);
    let text = state.lever === "response_cache" && names ? copy.replace("answer model", "answer agent") : copy;
    if (lane === "control" && state.lever === "retry_killswitch") {
      text += ` Baseline ceiling: ${state.config.retry_attempts.control} attempts per invoice.`;
    }
    if (lane === "candidate" && state.lever === "model_routing" && !replayView() && current().source !== "replay") {
      if (budgetPilot()) {
        text += mode === "direct_router" ? " The pilot uses a Luna agent with reasoning set to none and a Sol agent with low reasoning."
          : " The pilot uses a separate router agent with low reasoning in both pools.";
      } else if (hasRoutingProfile() && state.config.routing_answer_profile === "adaptive") {
        text += " Both lanes get the full question and policies. Only the routed lane adds a writing instruction: one cited sentence for a lookup, a short cited answer per action for harder cases. The models keep their own reasoning settings.";
      }
      const receipt = state.status?.small_model_receipt;
      text += state.config.mode === "live" && receipt && modeReady(state.lever, mode)
        ? ` Verified small model: ${receipt.model}.`
        : ` Required small model: ${state.config.support_small_model}.`;
    }
    if (lane === "control" && state.lever === "response_cache" && state.config.prompt_cache_mode === "auto") {
      text = "Generate every answer from scratch. This deployment can still cache input tokens; check the reported usage.";
    }
    section.append(h, el("p", text));
    if (names) section.append(names);
    grid.append(section);
  }
  $("brief").replaceChildren(grid);
  $("foundry-portal").replaceChildren(...[portalLink()].filter(Boolean));
}

function cachePanel(run) {
  const root = $("cache-panel");
  const visible = state.lever === "response_cache";
  $("comparison").classList.toggle("has-cache", visible);
  root.hidden = !visible;
  if (!visible) return;
  const key = state.mode.response_cache, local = run.source === "replay" ? {} : state.cache[key] || {};
  if (!root.firstChild) {
    const form = el("form"), label = el("label", "Ask a question against the cache"), input = el("input");
    input.id = "follow-up";
    input.placeholder = "Try another wording of a demo question";
    input.required = true;
    input.maxLength = 500;
    label.append(input);
    const ask = el("button", "Ask · not graded");
    ask.type = "submit";
    form.append(label, ask);
    form.onsubmit = event => {
      event.preventDefault();
      const mode = state.mode.response_cache;
      cacheAction(async () => {
        const result = await post("/api/cache/ask", { mode, question: input.value }, true);
        if (result) state.cache[mode] = result;
      });
    };
    const clear = el("button", "Clear cache");
    clear.id = "clear-cache";
    clear.type = "button";
    clear.onclick = () => cacheAction(async () => {
      if (await post("/api/cache/clear", {}, true)) {
        state.cache = { fact_guarded: { entries: [] }, naive: { entries: [] } };
        toast("Response cache cleared.");
      }
    });
    const title = el("div", null, "cache-title");
    title.append(el("h2", "Answer cache"), clear);
    const note = el("p", null, "muted"); note.id = "cache-note";
    const entries = el("div"); entries.id = "cache-entries";
    const response = el("p"); response.id = "follow-up-result";
    response.setAttribute("role", "status");
    root.append(title, note, form, response, entries);
  }
  const frozen = state.config.mode === "replay-only" || run.source === "replay";
  const actionsBlocked = frozen || busy();
  $("clear-cache").disabled = actionsBlocked;
  $("follow-up").disabled = actionsBlocked;
  root.querySelector("button[type=submit]").disabled = actionsBlocked;
  $("cache-note").textContent = frozen ? "Recorded entries only. Follow-up and clearing are disabled during playback."
    : "Each run starts with an empty cache. A follow-up uses the current cache and may cost money.";
  const entries = local.entries || run.entries || [];
  const entryRoot = $("cache-entries");
  if (entryRoot.renderedEntries !== entries) {
    entryRoot.renderedEntries = entries;
    entryRoot.replaceChildren(...(entries.length ? entries.map(entry => {
      const item = el("article"), disclosure = el("details");
      disclosure.append(el("summary", `${entry.id} · ${entry.hits} ${entry.hits === 1 ? "hit" : "hits"}`),
        el("code", entry.key), el("p", entry.question, "muted"), el("p", entry.answer));
      item.append(disclosure);
      return item;
    }) : [el("p", "Cache is empty.", "muted")]));
  }
  $("follow-up-result").textContent = local.answer
    ? `${local.cache_action} · ${local.key || "no key"} · ${usd(local.cost_usd, 5)} · not graded — ${local.answer}` : "";
}

async function cacheAction(action) {
  if (busy() || current().source === "replay") return;
  state.cacheWorking = true;
  buttons();
  cachePanel(current());
  try { await action(); } catch (error) { toast(error.message); }
  finally {
    state.cacheWorking = false;
    buttons();
    cachePanel(current());
  }
}

function renderRun() {
  if (!tab()) return;
  const run = current(), count = run.runCount || state.count[state.lever];
  const source = $("evidence-source");
  source.hidden = !run.source;
  source.className = `pill ${run.source || ""}`;
  source.textContent = run.source === "replay" ? `Viewing ${sourceText(run.source, run.recording_source)}` : sourceText(run.source);
  if (state.demoView) {
    const benchmark = !budgetPilot() && state.demoData?.benchmarks.find(item => item.lever === state.lever);
    renderDemoExperiment(run, count, state.lever, state.mode[state.lever], state.config.tabs, benchmark, budgetPilot());
  }
  if (!state.demoView || $("demo-details").open) {
    metrics(state.lever, run.kpis, count);
    readout(state.lever, state.mode[state.lever], run);
    rows(tab(), state.lever, count, run, (row, lane, question) => inspect(row, lane, question,
      state.config.prefix_layout?.prefix || 0, run.source, shownSource(run)));
    cachePanel(run);
  }
  const progress = comparisonProgress(run, state.lever === "retry_killswitch" ? "document" : "request");
  if ($("progress").textContent !== progress.text) $("progress").textContent = progress.text;
  const meter = $("run-meter");
  meter.hidden = !run.runCount;
  meter.max = run.runCount || 1;
  meter.value = progress.compared;
  retryMonitor(run);
  buttons();
  statusUI();
}

function retryMonitor(run) {
  const liveRun = state.active === run && run.source !== "replay";
  const finishedBaseline = run.results?.some(row => row.lane === "control" && row.idx === run.runCount);
  $("retry-monitor").hidden = state.lever !== "retry_killswitch" || !run.results
    || (run.done && !run.baseline_stop_requested);
  if ($("retry-monitor").hidden) return;
  const stop = $("stop-baseline");
  stop.hidden = !liveRun;
  stop.setAttribute("aria-disabled", String(Boolean(run.stopping || run.baseline_stop_requested || finishedBaseline)));
  const label = run.baseline_stop_requested ? "Stop requested" : run.stopping ? "Sending stop…"
    : finishedBaseline ? "Baseline finished" : "Stop extra baseline attempts";
  if (stop.textContent !== label) stop.textContent = label;
  const note = run.baseline_stop_requested && run.done
    ? "This run did not replace the Scoreboard or the last recording."
    : run.baseline_stop_requested
      ? "The current attempt can finish. Later baseline invoices get one attempt, and the lever lane keeps running."
      : run.source === "replay" ? "Playing recorded attempts."
        : finishedBaseline ? "The baseline has finished. The lever lane is still running."
          : "Stop further attempts on failed baseline invoices without interrupting the lever lane.";
  if ($("stop-note").textContent !== note) $("stop-note").textContent = note;
  for (const lane of Object.keys(laneLabels)) {
    const node = $(`retry-${lane}`), attempt = run.lastAttempts?.[lane];
    let text = "Waiting for the first invoice.";
    if (attempt) {
      const { request_id, number, limit, errors, repeated } = attempt;
      const label = attemptLabel(number, limit);
      const outcome = attemptStopLabel(attempt.stop) || (errors == null ? "running"
        : errors.length ? repeated ? "same error" : "checks failed" : "checks passed");
      node.className = errors?.length ? "warn" : errors ? "pass" : "";
      text = `${request_id.toUpperCase()} · ${label} · ${outcome}`;
    } else node.className = "muted";
    if (node.textContent !== text) node.textContent = text;
  }
}

async function stopBaseline() {
  const run = current();
  if (state.lever !== "retry_killswitch" || state.active !== run || run.source === "replay"
      || $("stop-baseline").getAttribute("aria-disabled") === "true") return;
  run.stopping = true;
  retryMonitor(run);
  try {
    const result = await post(`/api/runs/${encodeURIComponent(run.id)}/stop-baseline`, {}, true);
    if (result) run.baseline_stop_requested = result.baseline_stop_requested;
  } catch (error) { toast(error.message); }
  finally {
    run.stopping = false;
    if (run === current()) retryMonitor(run);
  }
}

const setOptions = (select, values, active) => {
  select.replaceChildren(...values.map(([value, name]) => {
    const option = el("option", name);
    option.value = value;
    return option;
  }));
  select.value = active;
};

async function loadCombinedProjection() {
  const { combined_result: measured } = await api("/api/demo");
  const playback = state.combinedRun;
  // Keep the playback label only when it is this same eligible measurement, not an earlier recording.
  if (measured && playback?.source === "replay" && playback.done && !playback.error
      && playback.recorded_at === measured.started_at && playback.recording_source === measured.results_source) {
    return { ...measured, source: "replay" };
  }
  return measured;
}

function openCombinedComparison() {
  selectView(true);
  const finale = $("demo-finale");
  finale.open = true;
  finale.querySelector("summary").focus();
}

let boardSequence = 0;
async function refreshBoard() {
  const root = $("scoreboard"), sequence = ++boardSequence;
  root.setAttribute("aria-busy", "true");
  try {
    const data = await api("/api/scoreboard");
    if (sequence === boardSequence && state.lever === "scoreboard" && !state.demoView) {
      scoreboard(root, data.runs, state.config.tabs, state.projection, {
        loadCombined: loadCombinedProjection, openCombined: openCombinedComparison, replayOnly: state.config.mode === "replay-only",
      });
    }
  } catch (error) {
    if (sequence === boardSequence && state.lever === "scoreboard" && !state.demoView) {
      root.replaceChildren(el("p", `The Scoreboard could not load. ${error.message}`, "empty-note"));
    }
  } finally { if (sequence === boardSequence) root.removeAttribute("aria-busy"); }
}

function drawCombined() {
  const run = state.combinedRun, data = state.demoData, evidence = $("demo-evidence");
  renderCombined(run, data?.combined_result, data?.combined, state.demoProjection);
  evidence.hidden = !run?.results.length;
  if (!evidence.hidden && evidence.open && data) {
    const receipts = $("demo-receipts");
    rows(data.combined, data.combined.lever, run.runCount, run, (row, lane, question) =>
      inspect(row, lane, question, state.config.prefix_layout?.prefix || 0, run.source, shownSource(run), receipts),
    receipts);
  }
}

function openDemoExperiment(lever, mode, count) {
  state.mode[lever] = mode;
  const saved = state.runs[`${lever}/${mode}`];
  state.count[lever] = saved?.runCount ?? count;
  selectTab(lever);
  $("workbench").focus();
}

function drawHistory(root, lever) {
  renderDemoHistory($(root), state.demoData?.history, state.config.tabs, lever);
}

let demoSequence = 0;
async function refreshDemo() {
  const sequence = ++demoSequence;
  $("demo-overview").setAttribute("aria-busy", "true");
  if (!state.demoData && demoBoard()) {
    $("demo-status").textContent = "Loading comparison evidence…";
  }
  try {
    const data = await api("/api/demo");
    if (sequence !== demoSequence) return;
    state.demoData = data;
    $("demo-status").textContent = "";
    if (demoBoard()) {
      renderDemoBoard(data, state.config.tabs, openDemoExperiment);
      drawCombined();
      if ($("demo-combined-history").open) drawHistory("demo-combined-history-content", data.combined.lever);
    } else if (tab()) {
      if ($("experiment-history").open) drawHistory("experiment-history-content", state.lever);
      if (state.demoView) renderRun();
    }
  } catch (error) {
    if (sequence === demoSequence) {
      const message = `Demo evidence could not load. ${error.message}`;
      $("demo-status").textContent = message;
      if (tab() && $("experiment-history").open) {
        $("experiment-history-content").replaceChildren(el("p", message, "warn"));
      }
    }
  } finally {
    if (sequence === demoSequence) $("demo-overview").removeAttribute("aria-busy");
    buttons();
  }
}

function selectView(demo) {
  if (!state.config || state.demoView === demo) return;
  state.demoView = demo;
  $("demo-mode").setAttribute("aria-pressed", String(demo));
  $("self-drive-mode").setAttribute("aria-pressed", String(!demo));
  const name = demo ? "Demo overview" : "Scoreboard";
  state.tabs.scoreboard.textContent = name;
  state.tabs.scoreboard.setAttribute("aria-label", name);
  if (demo) {
    document.documentElement.dataset.view = "demo";
    $("demo-detail-content").append($("brief"), $("ledger"), $("receipt-area"));
  } else {
    delete document.documentElement.dataset.view;
    $("run-form").before($("brief"));
    $("bench").append($("ledger"), $("receipt-area"));
  }
  selectTab(state.lever, state.boardReplay);
  if (demo && tab()) refreshDemo();
}

function selectTab(key, boardReplay = key === "scoreboard" && replayView()) {
  const isBoard = key === "scoreboard";
  state.boardReplay = boardReplay;
  state.lever = key;
  for (const [lever, button] of Object.entries(state.tabs)) {
    if (lever === key) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  $("bench").hidden = isBoard;
  $("scoreboard").hidden = !isBoard || state.demoView;
  $("demo-overview").hidden = !demoBoard();
  $("demo-experiment").hidden = isBoard || !state.demoView;
  $("demo-details").hidden = isBoard || !state.demoView;
  $("demo-details").open = false;
  $("experiment-history").hidden = isBoard;
  $("experiment-history").open = false;
  $("title").textContent = isBoard ? state.demoView ? "Lever outcomes" : "Scoreboard" : tab().title;
  $("subtitle").textContent = demoBoard() ? "Keep a lever only if unit cost falls and quality holds."
    : state.demoView ? pages[key].question : pages[key].intro;
  const index = String(Object.keys(state.tabs).indexOf(key) + 1).padStart(2, "0");
  $("eyebrow").textContent = demoBoard() ? "Demo Mode · Contoso CloudDesk"
    : isBoard ? "Run history · Contoso CloudDesk" : `Experiment ${index} / 04 · Contoso CloudDesk`;
  $("howto-btn").disabled = isBoard;
  if (isBoard) {
    statusUI();
    if (demoBoard()) {
      drawCombined();
      buttons();
      refreshDemo();
    } else {
      if (!$("scoreboard").hasChildNodes()) $("scoreboard").append(el("p", "Loading the latest runs…", "empty-note"));
      refreshBoard();
    }
    return;
  }
  setOptions($("mode"), Object.entries(tab().modes).map(([m, label]) => [m, modeLabel(m, label)]), state.mode[key]);
  setOptions($("count"), Array.from({ length: tab().max - tab().min + 1 }, (_, i) =>
    [tab().min + i, tab().min + i]), state.count[key]);
  $("count-label").textContent = key === "retry_killswitch" ? "Documents" : "Requests";
  $("receipt-note").textContent = pages[key].receipt;
  $("receipts-title").textContent = key === "retry_killswitch" ? "Invoice receipts" : "Request receipts";
  const prompt = key === "prompt_caching" ? state.config.prefix_layout : null;
  $("receipt-area").classList.toggle("has-layout", Boolean(prompt));
  layout(prompt);
  brief();
  renderRun();
}

function connect(id, key, run, lever, mode, combined) {
  const events = new EventSource(`/api/runs/${encodeURIComponent(id)}/events`);
  const isShown = () => combined ? demoBoard() : key === currentKey();
  let renderFrame = 0, recovering = false;
  const update = () => {
    if (!isShown() || renderFrame) return;
    renderFrame = requestAnimationFrame(() => {
      renderFrame = 0;
      if (isShown()) (combined ? drawCombined : renderRun)();
    });
  };
  const on = (name, callback) => events.addEventListener(name, event => {
    run.reconnecting = false;
    callback(JSON.parse(event.data));
    update();
  });
  function finish() {
    if (run.done) return;
    events.close();
    state.active = null;
    run.done = true;
    buttons();
    if (isShown() && document.activeElement === $("stop-baseline")) $("run").focus({ preventScroll: true });
    if (state.lever === "scoreboard" && !demoBoard()) refreshBoard();
    if (demoBoard() || (run.source !== "replay" && tab() && (state.demoView || $("experiment-history").open))) {
      refreshDemo();
    }
    if (run.source !== "replay") checkStatus();
    update();
  }
  on("run_started", data => Object.assign(run, data, { runCount: data.count }));
  on("request_started", data => {
    const request = run.requests.get(data.request_id) || { text: data.text, lanes: new Set() };
    request.lanes.add(data.lane);
    run.requests.set(data.request_id, request);
  });
  const trackAttempt = data => {
    run.attempts.set(`${data.request_id}/${data.lane}`, data);
    run.lastAttempts[data.lane] = data;
  };
  on("attempt_started", trackAttempt);
  on("attempt_checked", trackAttempt);
  on("baseline_stop_requested", () => { run.baseline_stop_requested = true; });
  on("lane_result", data => {
    const i = run.results.findIndex(row => row.request_id === data.request_id && row.lane === data.lane);
    if (i < 0) run.results.push(data);
    else run.results[i] = data;
    if (data.lever_detail?.entries) run.entries = data.lever_detail.entries;
    const last = run.lastAttempts[data.lane];
    if (last?.request_id === data.request_id) {
      run.lastAttempts[data.lane] = { ...last, stop: data.lever_detail?.stop || "finished" };
    }
  });
  on("kpis", data => { run.kpis = data; });
  on("run_completed", data => {
    run.kpis = data.summary;
    run.baseline_stop_requested = data.summary.baseline_stop_requested;
    if (data.saved_replay) {
      if (combined) state.demoData.combined.recording_available = true;
      else {
        const saved = state.config.tabs[lever].recordings;
        if (!saved.includes(mode)) saved.push(mode);
      }
    }
    finish();
  });
  on("run_error", data => {
    toast(data.message);
    if (data.fatal) {
      run.error = data.message;
      finish();
    }
  });
  events.onerror = async () => {
    if (run.done || recovering) return;
    run.reconnecting = recovering = true;
    update();
    try {
      const snapshot = await api(`/api/runs/${encodeURIComponent(id)}`);
      if (run.done || !snapshot.done) return;
      run.results = snapshot.results;
      run.kpis = snapshot.summary;
      run.runCount = snapshot.count;
      run.recorded_at = snapshot.recorded_at;
      run.recording_source = snapshot.recording_source;
      run.baseline_stop_requested = snapshot.baseline_stop_requested;
      run.entries = [...run.results].reverse().find(row => row.lever_detail?.entries)?.lever_detail.entries;
      if (!run.kpis) run.error = snapshot.error || "The run ended before a summary could be saved.";
      finish();
    } catch (error) {
      if (!run.done && (error.status === 404 || events.readyState === EventSource.CLOSED)) {
        run.error = "The result stream could not be recovered. Try another run or a recording.";
        finish();
      }
    } finally { recovering = false; }
  };
}

async function start(replay = false, combined = false) {
  const config = combined && demoBoard() ? state.demoData?.combined : null;
  const control = $(combined ? replay ? "demo-replay" : "demo-run" : replay ? "replay" : "run");
  if (busy() || (combined ? !config : !tab()) || control.disabled) return;
  const lever = config?.lever || state.lever, mode = config?.mode || state.mode[lever];
  const count = config?.requests.length || state.count[lever], key = currentKey();
  state.starting = true;
  buttons();
  cachePanel(current());
  try {
    const result = await (replay ? post(`/api/replays/${lever}/${mode}`, {})
      : post("/api/runs", { lever, mode, count, ...(!combined && budgetPilot() ? { published_effort: true } : {}) }, true));
    if (!result) return;
    const run = { id: result.run_id, source: replay ? "replay" : state.config.mode, results: [],
      requests: new Map(), attempts: new Map(), lastAttempts: {}, runCount: replay ? null : count, done: false };
    state.active = run;
    if (combined) state.combinedRun = run;
    else state.runs[key] = run;
    if (lever === "response_cache" && !replay) delete state.cache[mode];
    connect(result.run_id, key, run, lever, mode, combined);
    if (combined && demoBoard()) drawCombined();
    else if (!combined && currentKey() === key) {
      brief();
      renderRun();
    }
  } catch (error) {
    toast(error.message);
  } finally {
    state.starting = false;
    buttons();
    cachePanel(current());
  }
}

let openingHowTo = false;
async function howto() {
  if (!tab() || openingHowTo || document.querySelector("dialog[open]")) return;
  const key = currentKey(), lever = state.lever, mode = state.mode[lever], page = pages[lever], experiment = experiments[mode];
  openingHowTo = true;
  try {
    const snippet = await api(`/static/howto/${lever}-${mode}.json`);
    if (key !== currentKey() || document.querySelector("dialog[open]")) return;
    const run = current();
    const grid = el("div", null, "diff");
    for (const name of Object.keys(laneLabels)) {
      const column = el("div");
      column.append(el("h3", laneLabels[name]), el("pre", json(snippet[name])));
      grid.append(column);
    }
    const steps = el("section", null, "implementation-steps"), list = el("ol");
    list.append(...experiment.steps.map(s => el("li", s)));
    steps.append(el("h3", "Start here"), list);
    const body = $("howto-body");
    body.replaceChildren(pill(viewSource(), run.source ? shownSource(run) : $("status").textContent),
      el("h3", `${tab().title} · ${modeLabel(mode, tab().modes[mode])}`), steps, el("p", page.acceptance));
    body.append(el("p", snippet.note || ""));
    const context = el("div");
    const agents = state.config.mode === "live" && !replayView() ? routingAgents(mode) : null;
    for (const name of Object.keys(laneLabels)) {
      const names = agentLine(`${laneLabels[name]} · configured Foundry agent`, agents?.[name]);
      if (names) context.append(names);
    }
    if (context.childElementCount) {
      body.append(context, el("p", lever === "response_cache" ? supportAgentNote : orchestrationNote));
      const link = portalLink();
      if (link) body.append(link);
    }
    const livePath = el("p");
    livePath.append("In Live, the app sends generation to ", el("code", "/openai/v1/responses"),
      " with an ", el("code", "agent_reference"), " that names the published agent version. Azure reports cache reads and writes in ",
      el("code", "input_tokens_details"), " when available. Inspect a receipt for the raw usage and confirmed response ID.");
    body.append(livePath, details("Advanced · call a published Foundry agent", responsesExample),
      el("p", "The recipes below show the underlying request or app logic.", "muted"), grid);
    if (snippet.shared) body.append(details("Advanced · shared connection code for the recipes", snippet.shared));
    const modal = $("howto");
    modal.scrollTop = 0;
    modal.showModal();
  } catch (error) { toast(error.message); }
  finally { openingHowTo = false; }
}

let statusPending = false;
async function checkStatus() {
  if (statusPending || replayView() || state.config?.mode === "replay-only") return;
  statusPending = true;
  try {
    const code = savedCode();
    state.status = await api("/api/status", { headers: code ? { "X-Demo-Code": code } : {} });
  } catch {
    state.status = { foundry: "error", mode: state.config?.mode || "live", unreachable: true,
      detail: "Unable to reach the app.", missing_prices: [] };
  } finally { statusPending = false; }
  statusUI();
  buttons();
}

function toggle(key, button, on) {
  const root = document.documentElement;
  if (root.dataset[key] === on) delete root.dataset[key];
  else root.dataset[key] = on;
  $(button).setAttribute("aria-pressed", String(root.dataset[key] === on));
  writeStored("localStorage", key, root.dataset[key]);
}

$("dark").onclick = () => toggle("theme", "dark", "dark");
$("large").onclick = () => toggle("large", "large", "true");
$("howto-btn").onclick = howto;
$("demo-howto-btn").onclick = howto;
$("demo-mode").onclick = () => selectView(true);
$("self-drive-mode").onclick = () => selectView(false);
$("demo-details").addEventListener("toggle", () => { if ($("demo-details").open) renderRun(); });
$("experiment-history").addEventListener("toggle", () => {
  if (!$("experiment-history").open || !tab()) return;
  drawHistory("experiment-history-content", state.lever);
  refreshDemo();
});
$("demo-combined-history").addEventListener("toggle", () => {
  if ($("demo-combined-history").open && state.demoData) {
    drawHistory("demo-combined-history-content", state.demoData.combined.lever);
  }
});
$("demo-run").onclick = () => start(false, true);
$("demo-replay").onclick = () => start(true, true);
$("demo-evidence").addEventListener("toggle", () => { if ($("demo-evidence").open) drawCombined(); });
$("mode").onchange = e => { state.mode[state.lever] = e.target.value; brief(); renderRun(); };
$("routing-profile").onchange = () => { brief(); renderRun(); };
$("count").onchange = e => {
  state.count[state.lever] = Number(e.target.value);
  const key = `${state.lever}/${state.mode[state.lever]}`;
  delete state.runs[key];
  if (hasRoutingProfile()) delete state.runs[`${key}/published_effort`];
  brief();
  renderRun();
};
$("run-form").onsubmit = e => { e.preventDefault(); start(); };
$("replay").onclick = () => start(true);
$("stop-baseline").onclick = stopBaseline;
document.addEventListener("keydown", event => {
  if (event.ctrlKey || event.altKey || event.metaKey || event.repeat || document.querySelector("dialog[open]")
      || ["INPUT", "SELECT", "TEXTAREA"].includes(event.target.tagName) || event.target.isContentEditable) return;
  const key = event.key.toLowerCase(), target = Object.keys(state.tabs)[Number(key) - 1];
  if (target) { event.preventDefault(); selectTab(target); }
  if (key === "r" && (!demoBoard() || $("demo-finale").open)) start(false, demoBoard());
  if (key === "p" && (!demoBoard() || $("demo-finale").open)) start(true, demoBoard());
  if (key === "h") howto();
  if (key === "d") $("dark").click();
  if (key === "+") $("large").click();
});
for (const [key, button] of [["theme", "dark"], ["large", "large"]]) {
  const value = readStored("localStorage", key);
  if (value) {
    document.documentElement.dataset[key] = value;
    $(button).setAttribute("aria-pressed", "true");
  }
}

try {
  const [, config] = await Promise.all([checkStatus(), api("/api/config")]);
  state.config = config;
  for (const [key, data] of Object.entries({ ...config.tabs, scoreboard: { title: "Scoreboard" } })) {
    const button = el("button", data.title);
    button.type = "button";
    button.dataset.index = String(Object.keys(state.tabs).length + 1).padStart(2, "0");
    button.setAttribute("aria-label", data.title);
    button.onclick = () => selectTab(key);
    state.tabs[key] = button;
    $("tabs").append(button);
    if (data.modes) {
      state.mode[key] = Object.keys(data.modes)[0];
      state.count[key] = data.default;
    }
  }
  selectView(true);
  $("demo-mode").disabled = false;
  $("self-drive-mode").disabled = false;
  setInterval(checkStatus, 5000);
} catch (error) {
  $("startup-error").textContent = `The lab could not load. ${error.message} Reload to try again.`;
  $("startup-error").hidden = false;
}
