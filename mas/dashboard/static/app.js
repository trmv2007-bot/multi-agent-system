/* The dashboard controller.
 *
 * One rule shapes this file: **the stream is the only thing that changes a live
 * run, and it changes the store, not the DOM**. Events are merged by seq into
 * the run model; a render pass reads the model. The recorded run is fetched
 * from the API exactly twice per run - once when it is selected, and once when
 * it reaches a terminal state, so the ledger's word (which a challenge can
 * change) wins over the stream's.
 *
 * A finished run is *recorded*: selecting it loads its state, answer, claims
 * and verdict history. Nothing re-executes; no model is called. The trace is
 * read for the terminal event only, so a failed or cancelled run can say why.
 */

import { AnswerView } from "./answer.js";
import { BuildTabs } from "./builds.js";
import { ComputerView, applyComputerEvent, computerFromActions, emptyComputer } from "./computers.js";
import { EvidencePanel } from "./evidence.js";
import * as fmt from "./format.js";
import { HomeView } from "./home.js";
import { RunsView } from "./runs.js";
import { SettingsPanel } from "./settings.js";
import { createStore, emptyRun, claimEntry } from "./state.js";
import { openRunStream, TERMINAL_KINDS } from "./stream.js";

const RUN_LIMIT = 30;
const HEALTH_MS = 15_000;
const RUNS_MS = 3_000;

const PHASE_WORDS = {
  created: "starting",
  plan: "planning queries",
  gather: "reading sources",
  extract: "extracting claims",
  validate: "checking claims",
  write: "writing the answer",
  finish: "finishing",
};

const FAILURE_WORDS = {
  auth: "The provider rejected the key. No run can succeed until it is fixed.",
  rate_limit: "The provider is rate-limiting this key; the run gave up after its retries.",
  timeout: "The provider did not answer in time.",
  network: "The provider could not be reached.",
  server_error: "The provider returned a server error.",
  context_overflow: "The prompt was larger than the model's context.",
  empty: "The model returned an empty answer.",
  reasoning_only: "The model returned reasoning and no answer.",
  invalid_json: "The model returned something that was not the JSON it was asked for.",
  truncated: "The model's answer was cut off at its output limit.",
  search_unavailable: "Every search provider blocked the run's queries, so nothing could be read from the web. That is not the same as the question having no answer.",
};

const STATUS_BADGE = {
  supported: "✓",
  contradicted: "✗",
  insufficient_evidence: "–",
  ambiguous: "≈",
  unvalidated: "…",
};

/* ── API ───────────────────────────────────────────────────────────────── */

function enc(value) {
  return encodeURIComponent(String(value));
}

async function request(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      headers: { Accept: "application/json", ...(options.headers ?? {}) },
      ...options,
    });
  } catch (error) {
    const failure = new Error("The API is not responding.");
    failure.kind = "offline";
    failure.cause = error;
    throw failure;
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const detail = body?.error ?? {};
    const failure = new Error(detail.message || `The API answered ${response.status}.`);
    failure.kind = detail.kind || "http_error";
    failure.status = response.status;
    throw failure;
  }
  return body;
}

const api = {
  health: () => request("/health"),
  runs: () => request(`/runs?limit=${RUN_LIMIT}`),
  saved: () => request("/saved"),
  run: (runId) => request(`/runs/${enc(runId)}`),
  claims: (runId) => request(`/runs/${enc(runId)}/claims`),
  claim: (runId, claimId) => request(`/runs/${enc(runId)}/claims/${enc(claimId)}`),
  source: (runId, sourceId, full) =>
    request(`/runs/${enc(runId)}/sources/${enc(sourceId)}${full ? "?full=true" : ""}`),
  challenge: (runId, claimId) =>
    request(`/runs/${enc(runId)}/claims/${enc(claimId)}/challenge`, { method: "POST" }),
  cancel: (runId) => request(`/runs/${enc(runId)}/cancel`, { method: "POST" }),
  resume: (runId) => request(`/runs/${enc(runId)}/resume`, { method: "POST" }),
  save: (runId, title) =>
    request(`/runs/${enc(runId)}/save`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    }),
  unsave: (runId) => request(`/runs/${enc(runId)}/save`, { method: "DELETE" }),
  exportUrl: (runId) => `/runs/${enc(runId)}/export.html`,
  deleteRun: (runId) => request(`/runs/${enc(runId)}`, { method: "DELETE" }),
  settings: () => request("/settings"),
  saveSettings: (payload) =>
    request("/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  submit: (question, maxSources, mode = "research", allowComputer = false, followUpOf = "") =>
    request("/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(
        mode === "build"
          ? { mode: "build", brief: question }
          : mode === "computer"
            ? { mode: "computer", task: question, allow_computer: Boolean(allowComputer) }
            : {
                question,
                mode,
                max_sources: maxSources,
                ...(followUpOf ? { follow_up_of: followUpOf } : {}),
              },
      ),
    }),
  files: (runId) => request(`/runs/${enc(runId)}/files`),
  file: (runId, path) =>
    request(`/runs/${enc(runId)}/files/${String(path).split("/").map(enc).join("/")}`),
  actions: (runId) => request(`/runs/${enc(runId)}/actions`),
  artifact: (runId) => `/runs/${enc(runId)}/artifacts/page.html`,
  trace: (runId, sinceSeq, limit = 500) =>
    request(`/runs/${enc(runId)}/trace?since_seq=${sinceSeq}&limit=${limit}`),
};

/* ── store ─────────────────────────────────────────────────────────────── */

const store = createStore({
  runs: [],
  saved: [],
  loaded: false,
  selectedId: null,
  home: true,
  homeLive: null,
  settings: null,
  run: emptyRun(),
  health: null,
  healthError: null,
  notice: null,
  selectedClaim: null,
  submitting: false,
  followUpOf: null,
  followUpQuestion: "",
  parentRun: null,
  confirm: null,
  deleting: false,
  maxSources: Number(localStorage.getItem("mas.maxSources") ?? 4) || 4,
  mode: ["research", "deep", "build", "computer"].includes(localStorage.getItem("mas.mode"))
    ? localStorage.getItem("mas.mode")
    : "research",
  allowComputer: false,
  activeBuild: null,
  tick: 0,
});

store.subscribe(() => scheduleRender());

let stream = null;
let homeStream = null;
let homeStreamId = null;
let renderQueued = false;
let runsTimer = null;
let healthTimer = null;
let tickTimer = null;

const $ = (id) => document.getElementById(id);
const el = {
  shell: $("shell"),
  health: $("health"),
  healthText: $("health").querySelector(".health__text"),
  wordmark: $("wordmark"),
  homeOpen: $("home-open"),
  settingsOpen: $("settings-open"),
  home: $("home"),
  runTools: $("run-tools"),
  runToolsId: $("run-tools-id"),
  deleteRun: $("delete-run"),
  settings: $("settings"),
  settingsBody: $("settings-body"),
  settingsClose: $("settings-close"),
  confirm: $("confirm"),
  confirmTitle: $("confirm-title"),
  confirmText: $("confirm-text"),
  confirmError: $("confirm-error"),
  confirmCancel: $("confirm-cancel"),
  confirmDelete: $("confirm-delete"),
  savedList: $("saved-list"),
  savedGroup: $("saved-group"),
  runsList: $("runs-list"),
  runsGroup: $("runs-group"),
  buildsGroup: $("builds-group"),
  buildsList: $("builds-list"),
  computersGroup: $("computers-group"),
  computersList: $("computers-list"),
  allowWrap: $("allow-wrap"),
  allowComputer: $("allow-computer"),
  computer: $("computer-view"),
  computerBanner: $("computer-banner"),
  computerBannerText: $("computer-banner-text"),
  computerCancel: $("computer-cancel"),
  computerShot: $("computer-shot"),
  computerShotMeta: $("computer-shot-meta"),
  computerBudget: $("computer-budget"),
  computerMeter: $("computer-meter"),
  computerEmpty: $("computer-empty"),
  computerActions: $("computer-actions"),
  computerStop: $("computer-stop"),
  runsNone: $("runs-none"),
  newRun: $("new-run"),
  composer: $("composer"),
  question: $("question"),
  followupBanner: $("followup-banner"),
  followupBannerQuestion: $("followup-banner-question"),
  followupClear: $("followup-clear"),
  followup: $("followup"),
  followupQuestion: $("followup-question"),
  followupAnswer: $("followup-answer"),
  followupMeta: $("followup-meta"),
  ask: $("ask"),
  mode: $("mode"),
  maxSources: $("max-sources"),
  builds: $("builds"),
  buildTabs: $("build-tabs"),
  buildPanels: $("build-panels"),
  notice: $("notice"),
  hud: $("hud"),
  answer: $("answer"),
  answerBody: $("answer-body"),
  answerMeta: $("answer-meta"),
  answerActions: $("answer-actions"),
  state: $("state"),
  claims: $("claims"),
  claimsList: $("claims-list"),
  claimsHeading: $("claims-heading"),
  sources: $("sources"),
  sourcesList: $("sources-list"),
  blank: $("blank"),
  panel: $("panel"),
  panelBody: $("panel-body"),
  panelWhere: $("panel-where"),
  panelClose: $("panel-close"),
  live: $("live"),
};

const answer = new AnswerView(el.answerBody, { onOpenClaim: (claimId) => openClaim(claimId) });
const parentAnswer = new AnswerView(el.followupAnswer, {
  onOpenClaim: (claimId) => openParentClaim(claimId),
});
const savedView = new RunsView(el.savedList, {
  onSelect: (runId) => selectRun(runId),
  onDelete: (runId) => requestDelete(runId),
});
const runsView = new RunsView(el.runsList, {
  onSelect: (runId) => selectRun(runId),
  onDelete: (runId) => requestDelete(runId),
});
const buildsView = new RunsView(el.buildsList, {
  onSelect: (runId) => selectRun(runId),
  onDelete: (runId) => requestDelete(runId),
});
const computersView = new RunsView(el.computersList, {
  onSelect: (runId) => selectRun(runId),
  onDelete: (runId) => requestDelete(runId),
});
const homeView = new HomeView(el.home, { onOpenRun: (runId) => selectRun(runId) });
const settingsPanel = new SettingsPanel({
  panel: el.settings,
  body: el.settingsBody,
  closeButton: el.settingsClose,
  api,
  onSaved: (settings) => applySettingsDefaults(settings),
});
const buildTabs = new BuildTabs({
  tabList: el.buildTabs,
  panels: el.buildPanels,
  api,
  onActivate: (runId) => {
    store.set({ activeBuild: runId, selectedId: runId, notice: null });
    scheduleRender();
  },
  onDeactivate: () => {
    store.set({ activeBuild: null });
    scheduleRender();
  },
});
const computerView = new ComputerView({
  root: el.computer,
  banner: el.computerBanner,
  bannerText: el.computerBannerText,
  cancel: el.computerCancel,
  image: el.computerShot,
  meta: el.computerShotMeta,
  budget: el.computerBudget,
  meter: el.computerMeter,
  list: el.computerActions,
  stop: el.computerStop,
  empty: el.computerEmpty,
});
el.computerCancel.addEventListener("click", () => cancelRun());
const panel = new EvidencePanel({
  panel: el.panel,
  body: el.panelBody,
  where: el.panelWhere,
  closeButton: el.panelClose,
  api,
  onClose: (claimId) => restoreFocus(claimId),
  onChanged: () => refreshActiveRun(),
});

/* ── small helpers ─────────────────────────────────────────────────────── */

function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    render();
  });
}

function node(tag, className, text) {
  const created = document.createElement(tag);
  if (className) created.className = className;
  if (text !== undefined) created.textContent = text;
  return created;
}

function announce(message) {
  el.live.textContent = "";
  window.setTimeout(() => {
    el.live.textContent = message;
  }, 30);
}

function markerOrder(text) {
  const order = [];
  const pattern = /\[(c_[0-9A-HJKMNP-TV-Z]{26})\]/g;
  let match;
  while ((match = pattern.exec(text)) !== null) {
    if (!order.includes(match[1])) order.push(match[1]);
  }
  return order;
}

function orderClaims(run) {
  const seen = new Set();
  const order = [];
  for (const claimId of markerOrder(run.answerText)) {
    if (run.claims.has(claimId) && !seen.has(claimId)) {
      order.push(claimId);
      seen.add(claimId);
    }
  }
  for (const claimId of run.claims.keys()) {
    if (!seen.has(claimId)) order.push(claimId);
  }
  run.claimOrder = order;
}

/* ── run model from the API ────────────────────────────────────────────── */

function runFrom(detail, claims, terminal) {
  const state = detail.state ?? {};
  const run = emptyRun();
  run.id = detail.run_id ?? state.run_id;
  run.mode = state.mode ?? "research";
  run.summary = detail.summary ?? null;
  run.saved = Boolean(detail.summary?.saved);
  run.savedTitle = detail.summary?.saved_title ?? "";
  run.state = state;
  if (run.mode === "computer") {
    run.computer = emptyComputer(run.id);
    run.computer.allowed = Boolean(state.allow_computer);
  }
  run.status = state.status ?? "unknown";
  run.phase = state.phase ?? "";
  run.question = state.question ?? "";
  run.followUpOf = state.follow_up_of ?? "";
  run.startedAt = state.started_at ?? null;
  run.endedAt = state.updated_at ?? null;
  run.answerText = state.answer?.text ?? "";
  run.answerFinal = Boolean(state.answer);
  run.answerReason = state.answer?.reason ?? null;
  run.degraded = Boolean(state.degraded);
  run.notes = Array.isArray(state.notes) ? state.notes : [];
  run.sources = Array.isArray(state.sources) ? state.sources : [];
  run.error = state.error ?? null;
  run.outcome = state.outcome || detail.summary?.outcome || run.status;
  const handled = new Map(
    (Array.isArray(state.answer?.conflicts) ? state.answer.conflicts : []).map((item) => [
      item.group_id,
      item,
    ]),
  );
  run.conflicts = (Array.isArray(detail.conflicts) ? detail.conflicts : []).map((group) => ({
    ...group,
    handling: handled.get(group.group_id)?.handling ?? null,
    violations: handled.get(group.group_id)?.violations ?? 0,
  }));
  run.live = fmt.isLive(run.status);
  run.recording = !run.live;

  for (const item of claims?.claims ?? []) {
    const entry = claimEntry(item.claim_id, item.text, item.source_id);
    Object.assign(entry, {
      state: item.state ?? "unvalidated",
      quote: item.quote ?? "",
      quote_offset: item.quote_offset ?? null,
      source_url: item.source_url ?? "",
      source_sha256: item.source_sha256 ?? "",
      cited_in_answer: Boolean(item.cited_in_answer),
      answer_span: item.answer_span ?? null,
      verdict: item.latest_verdict ?? null,
      verdict_count: item.verdict_count ?? 0,
      challenged: Boolean(item.challenged),
      checking: false,
    });
    run.claims.set(item.claim_id, entry);
  }
  orderClaims(run);

  if (terminal) applyTerminal(run, terminal);
  return run;
}

function applyTerminal(run, terminal) {
  const payload = terminal.payload ?? {};
  // A terminal event older than the run's current state is history, not the
  // run's end: it was resumed after this event was written, and the state is
  // the authority on what the run is doing now (phase 39).
  const updated = run.summary?.updated_at ?? run.state?.updated_at ?? "";
  if (terminal.ts && updated && String(terminal.ts) < String(updated)) return false;
  if (terminal.kind === "run.finished") {
    run.status = "succeeded";
    run.degraded = run.degraded || payload.status === "degraded";
    run.endedAt = terminal.ts ?? run.endedAt;
  } else if (terminal.kind === "run.failed") {
    run.status = "failed";
    run.failed = { kind: payload.kind ?? "error", message: payload.message ?? "" };
    run.error = payload.message ?? run.error;
  } else if (terminal.kind === "run.cancelled") {
    run.status = "cancelled";
    run.cancelledBy = payload.by ?? "someone";
  }
  run.live = false;
  return true;
}

async function terminalEvent(runId) {
  try {
    const head = await api.trace(runId, 0, 1);
    const lastSeq = Number(head?.last_seq ?? 0);
    if (!lastSeq) return null;
    const tail = await api.trace(runId, Math.max(0, lastSeq - 1));
    return (tail?.events ?? []).find((event) => TERMINAL_KINDS.has(event.kind)) ?? null;
  } catch {
    return null;
  }
}

/* ── selecting a run ───────────────────────────────────────────────────── */

async function selectRun(runId, { force = false } = {}) {
  const current = store.get();
  if (!runId) return;
  if (!force && current.selectedId === runId && current.activeBuild === runId) {
    focusComposerIfEmpty();
    return;
  }
  if (
    !force &&
    current.selectedId === runId &&
    current.activeBuild === null &&
    current.run.status !== "idle" &&
    !current.run.error
  ) {
    focusComposerIfEmpty();
    return;
  }
  stopStream();
  panel.close();
  store.set({
    selectedId: runId,
    selectedClaim: null,
    notice: null,
    parentRun: null,
    home: false,
  });
  try {
    const detail = await api.run(runId);
    if (store.get().selectedId !== runId) return;
    if (detail.state?.mode === "build") {
      // A build is its own tab. The research model is left exactly as it was,
      // not replaced with a loading placeholder, so closing the tab restores
      // the run that was visible before it opened.
      store.set({ home: false });
      buildTabs.open(runId);
      history.replaceState(null, "", `#${runId}`);
      ensureRunsPoll();
      scheduleRender();
      return;
    }
    buildTabs.deactivate();
    const pending = emptyRun();
    pending.id = runId;
    pending.status = "loading";
    store.set({ run: pending });
    const [claims, actions] = await Promise.all([
      api.claims(runId),
      detail.state?.mode === "computer" ? api.actions(runId) : Promise.resolve(null),
    ]);
    if (store.get().selectedId !== runId) return;
    const live = fmt.isLive(detail.state?.status);
    const terminal = live ? null : await terminalEvent(runId);
    if (store.get().selectedId !== runId) return;
    const run = runFrom(detail, claims, terminal);
    if (actions) run.computer = computerFromActions(actions, detail.state);
    const parentRun = run.followUpOf ? await loadParentRun(run.followUpOf) : null;
    if (store.get().selectedId !== runId) return;
    store.set({ run, selectedClaim: null, activeBuild: null, parentRun });
    panel.setRun(runId, { live: run.live });
    panel.setConflicts(run.conflicts);
    if (run.live) openStream(runId);
    else ensureNoTicker();
    history.replaceState(null, "", `#${runId}`);
    ensureRunsPoll();
  } catch (error) {
    if (store.get().selectedId !== runId) return;
    if (error.kind === "not_found") {
      showHome({
        tone: "warn",
        text: `Run ${runId} is gone: its state row, trace and ledger were deleted. This is the home view.`,
      });
      return;
    }
    store.set({ notice: noticeFor(error), run: emptyRun(), home: true });
  }
  scheduleRender();
}

async function refreshActiveRun() {
  const current = store.get();
  const runId = current.selectedId;
  if (!runId || current.activeBuild) return;
  try {
    const computer = store.get().run.mode === "computer";
    const [detail, claims, actions] = await Promise.all([
      api.run(runId),
      api.claims(runId),
      computer ? api.actions(runId) : Promise.resolve(null),
    ]);
    if (store.get().selectedId !== runId) return;
    const live = fmt.isLive(detail.state?.status);
    const terminal = live ? null : await terminalEvent(runId);
    const run = runFrom(detail, claims, terminal);
    if (actions) run.computer = computerFromActions(actions, detail.state);
    if (run.answerText === "" && store.get().run.answerText) run.answerText = store.get().run.answerText;
    orderClaims(run);
    store.set({ run });
    panel.setRun(runId, { live: run.live });
    panel.setConflicts(run.conflicts);
    if (!live) {
      ensureNoTicker();
      loadRuns();
      loadHealth();
    }
    scheduleRender();
  } catch {
    /* a refresh that fails leaves the last good view in place */
  }
}

/* ── the stream ────────────────────────────────────────────────────────── */

function stopStream() {
  if (stream) {
    stream.close();
    stream = null;
  }
  ensureNoTicker();
}

function openStream(runId) {
  stopStream();
  store.update((state) => {
    state.run.stream = "connecting";
    state.run.status = state.run.status === "queued" ? "queued" : "running";
    state.run.live = true;
  });
  ensureTicker();
  stream = openRunStream(runId, {
    onEvent: (event) => applyEvent(event),
    onTerminal: (event) => finalise(runId, event),
    onDisconnect: (reason) => {
      if (reason === "retrying") {
        store.update((state) => {
          state.run.stream = "reconnecting";
        });
        scheduleRender();
        return;
      }
      // EventSource has given up (a 404, or a stream that closed without a
      // terminal frame). Ask the run what it is, and stop pretending it is live
      // if the answer is terminal.
      checkRunEnded(runId);
    },
    onGap: () => {
      // A missed seq is not silently accepted: reload the recorded run and let
      // the stream's own Last-Event-ID replay continue after it.
      refreshActiveRun();
    },
  });
}

function applyEvent(event) {
  const run = store.get().run;
  if (!run || run.id !== event.run_id) return;
  if (run.lastSeq && event.seq <= run.lastSeq) return;
  run.lastSeq = event.seq;
  run.events = (run.events ?? 0) + 1;
  const payload = event.payload ?? {};
  run.stream = "live";

  switch (event.kind) {
    case "run.started":
      run.status = "running";
      run.mode = payload.mode ?? run.mode;
      run.answerShown = false;
      break;
    case "phase.started":
      run.phase = payload.phase ?? run.phase;
      run.status = "running";
      break;
    case "progress":
      run.progress = payload;
      break;
    case "model.response":
      run.modelCalls = (run.modelCalls ?? 0) + 1;
      break;
    case "source.captured": {
      const exists = run.sources.some((item) => item.source_id === payload.source_id);
      if (!exists) {
        run.sources = [
          ...run.sources,
          {
            source_id: payload.source_id,
            url: payload.url ?? "",
            final_url: payload.url ?? "",
            sha256: payload.sha256 ?? "",
            status: payload.status ?? 0,
            chars: payload.bytes ?? 0,
          },
        ];
      }
      break;
    }
    case "claim.extracted": {
      const existing = run.claims.get(payload.claim_id);
      const entry = existing ?? claimEntry(payload.claim_id, payload.text ?? "", payload.source_id ?? "");
      entry.text = payload.text ?? entry.text;
      entry.source_id = payload.source_id ?? entry.source_id;
      entry.checking = true;
      run.claims.set(payload.claim_id, entry);
      orderClaims(run);
      break;
    }
    case "claim.verdict": {
      const entry =
        run.claims.get(payload.claim_id) ?? claimEntry(payload.claim_id, "", "");
      entry.state = payload.verdict ?? "unvalidated";
      entry.checking = false;
      entry.verdict_count = (entry.verdict_count ?? 0) + 1;
      entry.verdict = {
        verdict: payload.verdict,
        reason: payload.reason,
        validator_model: payload.validator_model,
        evidence_quote: payload.evidence_quote ?? null,
        evidence_offset: payload.quote_offset ?? null,
        method: payload.method ?? "model",
      };
      entry.quote = payload.evidence_quote ?? entry.quote;
      entry.quote_offset = payload.quote_offset ?? entry.quote_offset;
      run.claims.set(payload.claim_id, entry);
      break;
    }
    case "answer.delta":
      run.answerText = `${run.answerText}${payload.text ?? ""}`;
      run.answerShown = true;
      orderClaims(run);
      break;
    case "answer.final":
      run.answerText = payload.text ?? run.answerText;
      run.answerFinal = true;
      run.answerShown = true;
      orderClaims(run);
      announce("The answer is ready.");
      break;
    case "run.finished":
      applyTerminal(run, event);
      break;
    case "run.failed":
      applyTerminal(run, event);
      break;
    case "run.cancelled":
      applyTerminal(run, event);
      break;
    case "run.resumed":
      run.status = "running";
      run.live = true;
      run.failed = null;
      run.error = null;
      run.cancelledBy = null;
      run.phase = payload.from_node ?? run.phase;
      break;
    case "computer.capture":
    case "computer.decision":
    case "action.requested":
    case "action.completed":
    case "computer.finish":
      if (!run.computer) run.computer = emptyComputer(run.id);
      applyComputerEvent(run.computer, event);
      break;
    default:
      break;
  }
  scheduleRender();
}

async function checkRunEnded(runId) {
  try {
    const detail = await api.run(runId);
    if (store.get().selectedId !== runId) return;
    if (fmt.isLive(detail.state?.status)) {
      store.set({
        notice: {
          tone: "warn",
          text: "The live stream closed. Reload the page to reconnect to this run.",
        },
      });
      return;
    }
    await refreshActiveRun();
  } catch {
    store.set({
      notice: { tone: "bad", text: "The run could not be read; it may have been removed." },
    });
  }
}

async function finalise(runId, event) {
  const run = store.get().run;
  if (run) {
    run.lastSeq = Math.max(run.lastSeq, event.seq);
    run.events = (run.events ?? 0) + 1;
    if (applyTerminal(run, event) === false) {
      // History: the run was resumed after this event was written, so this is
      // not its end. Tell the stream to keep reading (phase 39), and ask the run
      // what it is now: if the state says it is over, the refresh ends it here
      // and the guard's one risk - a stale verdict on a real ending - heals.
      scheduleRender();
      void refreshActiveRun();
      return "stale";
    }
    run.stream = "ended";
    run.answerShown = run.answerText.length > 0;
  }
  ensureNoTicker();
  scheduleRender();
  if (event.kind === "run.finished") announce("The run finished.");
  if (event.kind === "run.failed") announce("The run failed.");
  if (event.kind === "run.cancelled") announce("The run was cancelled.");
  await refreshActiveRun();
  loadRuns();
  loadHealth();
  ensureRunsPoll();
}

/* ── lists ─────────────────────────────────────────────────────────────── */

async function loadRuns() {
  try {
    // The saved list is asked for beside the recent runs, not derived from
    // them: a saved answer may be older than the thirty runs the rail shows,
    // and a link to it has to keep working.
    const [payload, savedPayload] = await Promise.all([api.runs(), api.saved()]);
    const saved = savedPayload?.saved ?? [];
    const merged = new Map((payload?.runs ?? []).map((run) => [run.run_id, run]));
    for (const run of saved) merged.set(run.run_id, run);
    store.set({ runs: [...merged.values()], saved });
    ensureRunsPoll();
  } catch (error) {
    if (error.kind === "offline") store.set({ healthError: error });
  }
}

async function loadHealth() {
  try {
    const health = await api.health();
    store.set({ health, healthError: null });
  } catch (error) {
    store.set({ healthError: error });
  }
}

function ensureRunsPoll() {
  // Home is a view of a moving system: even with nothing live in the list it
  // polls, so a run started from a terminal or a second tab appears without a
  // reload. A run view polls only while it has something live to show.
  const wanted = store.get().home || store.get().runs.some((run) => fmt.isLive(run.status));
  if (wanted && !runsTimer) {
    runsTimer = window.setInterval(loadRuns, RUNS_MS);
  } else if (!wanted && runsTimer) {
    window.clearInterval(runsTimer);
    runsTimer = null;
  }
}

function ensureTicker() {
  if (tickTimer) return;
  tickTimer = window.setInterval(() => {
    const run = store.get().run;
    if (!run.live) {
      ensureNoTicker();
      return;
    }
    const now = Date.now();
    if (run.summary) {
      run.summary.duration_ms = fmt.since(run.startedAt ?? run.summary.created_at, now);
    }
    store.set({ tick: store.get().tick + 1 });
    scheduleRender();
  }, 1000);
}

function ensureNoTicker() {
  if (!tickTimer) return;
  window.clearInterval(tickTimer);
  tickTimer = null;
}

/* ── rendering ─────────────────────────────────────────────────────────── */

const rendered = {
  followup: "",
  answerActions: "",
  runs: "",
  notice: "",
  health: "",
  hud: "",
  answer: "",
  state: "",
  claims: "",
  sources: "",
  blank: "",
  composer: "",
};

function render() {
  const state = store.get();
  const run = state.run;
  renderRunTools(state);
  renderRuns(state);
  renderNotice(state);
  renderHealth(state);
  renderComposer(state);
  renderHud(state);
  renderFollowUp(state);
  renderAnswer(state);
  renderAnswerActions(state.run);
  renderState(state);
  renderClaims(state);
  renderSources(state);
  renderBlank(state);
  renderComputer(state);
  renderBuildVisibility(state);
  renderHome(state);
  renderConfirm(state);
  panel.setRun(state.selectedId, { live: run.live });
}

function renderComputer(state) {
  const run = state.run;
  const isComputer = run.mode === "computer";
  computerView.render(run);
  if (!isComputer) return;
  // The computer panel owns this run's story: there is no answer, no claim and
  // no source, and a research renderer would say "no supported claims" about a
  // run that never looked for any.
  el.answer.hidden = true;
  el.state.hidden = true;
  el.claims.hidden = true;
  el.sources.hidden = true;
  el.hud.hidden = true;
}

/* ── home, run tools and delete ───────────────────────────────────────── */

function renderHome(state) {
  const showing = Boolean(state.home) && !state.activeBuild;
  el.home.hidden = !showing;
  document.body.classList.toggle("home-active", showing);
  if (!showing) {
    closeHomeStream();
    return;
  }
  // Home owns the page: a run that was open in the model above is not the
  // thing being read, and every research region is put away, not left hidden
  // by whichever renderer ran last.
  el.answer.hidden = true;
  el.state.hidden = true;
  el.claims.hidden = true;
  el.sources.hidden = true;
  el.hud.hidden = true;
  el.computer.hidden = true;
  el.followup.hidden = true;
  el.followupBanner.hidden = true;
  el.blank.hidden = true;
  el.builds.hidden = true;
  homeView.render(state);
  ensureHomeStream(state);
}

function renderRunTools(state) {
  const runId = state.activeBuild ?? (state.home ? null : state.run.id);
  const summary = runId ? state.runs.find((run) => run.run_id === runId) : null;
  const status = summary?.status ?? state.run.status;
  const show = Boolean(runId) && Boolean(status) && status !== "loading" && !fmt.isLive(status);
  el.runTools.hidden = !show;
  if (show) {
    el.runToolsId.textContent = `${runId} · ${fmt.statusWord(status)}`;
    el.deleteRun.disabled = Boolean(state.deleting);
  }
}

function renderConfirm(state) {
  const confirm = state.confirm;
  el.confirm.hidden = !confirm;
  if (!confirm) {
    el.confirmError.hidden = true;
    el.confirmDelete.disabled = false;
    el.confirmDelete.textContent = "Delete";
    return;
  }
  const subject = confirm.savedTitle
    ? `the saved answer “${confirm.savedTitle}”`
    : confirm.mode === "build"
      ? "this build"
      : "this run";
  el.confirmTitle.textContent = `Delete ${subject}?`;
  const keeps =
    confirm.mode === "build"
      ? "Its generated files stay in the builds folder."
      : "Its captured pages stay until mas cache prune.";
  el.confirmText.textContent =
    `${confirm.question || confirm.runId}\n\n` +
    `This deletes ${confirm.runId}'s state row, trace and ledger` +
    (confirm.savedTitle ? ", and forgets its saved name" : "") +
    `. ${keeps}`;
  el.confirmError.hidden = true;
  el.confirmDelete.disabled = Boolean(state.deleting);
  el.confirmDelete.textContent = state.deleting ? "Deleting…" : "Delete";
}

async function requestDelete(runId) {
  if (!runId) return;
  const state = store.get();
  let summary = state.runs.find((run) => run.run_id === runId) ?? null;
  if (!summary && state.saved.find((run) => run.run_id === runId)) {
    summary = state.saved.find((run) => run.run_id === runId);
  }
  if (!summary && state.run.id === runId) {
    summary = {
      run_id: runId,
      question: state.run.question,
      mode: state.run.mode,
      status: state.run.status,
      saved_title: state.run.savedTitle,
    };
  }
  if (!summary) {
    try {
      const detail = await api.run(runId);
      summary = {
        run_id: runId,
        question: detail.state?.question ?? "",
        mode: detail.state?.mode ?? "research",
        status: detail.state?.status ?? "unknown",
        saved_title: detail.summary?.saved_title ?? "",
      };
    } catch (error) {
      store.set({ notice: noticeFor(error) });
      scheduleRender();
      return;
    }
  }
  store.set({
    confirm: {
      runId,
      question: summary.question ?? "",
      mode: summary.mode ?? "research",
      status: summary.status ?? "",
      savedTitle: summary.saved_title ?? "",
    },
    notice: null,
  });
  scheduleRender();
}

async function confirmDelete() {
  const confirm = store.get().confirm;
  if (!confirm || store.get().deleting) return;
  store.set({ deleting: true });
  el.confirmError.hidden = true;
  el.confirmDelete.disabled = true;
  el.confirmDelete.textContent = "Deleting…";
  try {
    await api.deleteRun(confirm.runId);
  } catch (error) {
    store.set({ deleting: false });
    el.confirmError.hidden = false;
    el.confirmError.textContent = noticeFor(error)?.text ?? "The run was not deleted.";
    el.confirmDelete.disabled = false;
    el.confirmDelete.textContent = "Delete";
    return;
  }
  store.set({ confirm: null, deleting: false });
  if (confirm.mode === "build") buildTabs.close(confirm.runId);
  const notice = {
    tone: "good",
    text: `Deleted ${confirm.runId}. Its captured pages stay until mas cache prune.`,
  };
  if (store.get().selectedId === confirm.runId || store.get().activeBuild === confirm.runId) {
    showHome(notice);
  } else {
    store.set({ notice });
    await loadRuns();
    await loadHealth();
  }
  scheduleRender();
}

function showHome(notice = null) {
  stopStream();
  closeHomeStream();
  panel.close();
  if (buildTabs.active) buildTabs.deactivate();
  store.set({
    home: true,
    selectedId: null,
    selectedClaim: null,
    activeBuild: null,
    parentRun: null,
    followUpOf: null,
    followUpQuestion: "",
    run: emptyRun(),
    confirm: null,
    deleting: false,
    notice,
  });
  history.replaceState(null, "", location.pathname);
  loadHealth();
  loadRuns();
  scheduleRender();
}

function applySettingsDefaults(settings) {
  if (!settings?.defaults) return;
  const mode = ["research", "deep", "build", "computer"].includes(settings.defaults.mode)
    ? settings.defaults.mode
    : "research";
  const maxSources = Number(settings.defaults.max_sources) || 4;
  localStorage.setItem("mas.mode", mode);
  localStorage.setItem("mas.maxSources", String(maxSources));
  store.set({ settings, mode, maxSources, allowComputer: false });
  scheduleRender();
}

function ensureHomeStream(state) {
  const activeId = state.health?.queue?.active_run_id ?? null;
  const liveId = state.runs.find((run) => fmt.isLive(run.status))?.run_id ?? null;
  const target = activeId || liveId;
  if (!target) {
    closeHomeStream();
    return;
  }
  if (homeStream && homeStreamId === target) return;
  closeHomeStream();
  const summary = state.runs.find((run) => run.run_id === target);
  homeStreamId = target;
  store.set({
    homeLive: {
      runId: target,
      phase: summary?.phase ?? "",
      // The stream replays from seq 0, so its counts are the whole run's; the
      // summary's totals would double-count those replayed events.
      claims: 0,
      sources: 0,
      lastSeq: 0,
      status: summary?.status ?? "running",
    },
  });
  homeStream = openRunStream(target, {
    onEvent: (event) => {
      const live = store.get().homeLive;
      if (!live || live.runId !== target) return;
      if (event.seq <= (live.lastSeq ?? 0)) return;
      live.lastSeq = event.seq;
      const payload = event.payload ?? {};
      if (event.kind === "phase.started") live.phase = payload.phase ?? live.phase;
      else if (event.kind === "run.started") live.status = "running";
      else if (event.kind === "claim.extracted") live.claims = Number(live.claims ?? 0) + 1;
      else if (event.kind === "source.captured") live.sources = Number(live.sources ?? 0) + 1;
      store.set({ homeLive: live });
    },
    onTerminal: (event) => {
      const live = store.get().homeLive;
      if (live && live.runId === target) {
        live.status =
          event.kind === "run.finished"
            ? "succeeded"
            : event.kind === "run.cancelled"
              ? "cancelled"
              : "failed";
        store.set({ homeLive: live });
      }
      closeHomeStream();
      loadRuns();
      loadHealth();
    },
    onDisconnect: () => {},
    onGap: () => {},
  });
}

function closeHomeStream() {
  if (homeStream) {
    homeStream.close();
    homeStream = null;
  }
  homeStreamId = null;
  if (store.get().homeLive) store.set({ homeLive: null });
}

function renderBuildVisibility(state) {
  el.builds.hidden = buildTabs.count === 0;
  // A build tab is the page while it is active. The research regions keep
  // their own hidden state instead of being clobbered here, so closing the
  // last tab restores exactly what was visible before it opened.
  document.body.classList.toggle("build-active", Boolean(state.activeBuild));
}

function renderNotice(state) {
  const notice = state.notice;
  const signature = JSON.stringify(notice);
  if (signature === rendered.notice) return;
  rendered.notice = signature;
  if (!notice) {
    el.notice.hidden = true;
    el.notice.replaceChildren();
    return;
  }
  el.notice.hidden = false;
  el.notice.dataset.tone = notice.tone ?? "bad";
  el.notice.textContent = notice.text;
}

function renderRuns(state) {
  const savedOrder = new Map(state.saved.map((run, index) => [run.run_id, index]));
  const kept = [];
  const keptChains = [];
  const ordinary = [];
  for (const chain of chainsOf(state.runs)) {
    const keptAt = chain
      .map((run) => savedOrder.get(run.run_id))
      .filter((index) => index !== undefined);
    // A chain belongs to Saved when any run in it was saved, so a follow-up is
    // never separated from the answer it stands on by a rail heading.
    if (keptAt.length) keptChains.push({ chain, rank: Math.min(...keptAt) });
    else ordinary.push(...chain);
  }
  keptChains.sort((left, right) => left.rank - right.rank);
  for (const item of keptChains) kept.push(...item.chain);
  const research = ordinary.filter((run) => run.mode !== "build" && run.mode !== "computer");
  const builds = ordinary.filter((run) => run.mode === "build");
  const computers = ordinary.filter((run) => run.mode === "computer");
  savedView.render(kept, { selectedId: state.activeBuild ? null : state.selectedId });
  runsView.render(research, { selectedId: state.activeBuild ? null : state.selectedId });
  buildsView.render(builds, { selectedId: state.activeBuild });
  computersView.render(computers, { selectedId: state.activeBuild ? null : state.selectedId });
  el.runsNone.hidden = state.runs.length > 0;
  el.savedGroup.hidden = kept.length === 0;
  el.savedList.hidden = kept.length === 0;
  el.runsGroup.hidden = research.length === 0;
  el.buildsGroup.hidden = builds.length === 0;
  el.computersGroup.hidden = computers.length === 0;
  el.runsList.hidden = research.length === 0;
}

// One chain per root: the follow-up nesting RunsView renders, computed here so
// the rail can decide which heading a whole conversation belongs under.
function chainsOf(runs) {
  const byId = new Map(runs.map((run) => [run.run_id, run]));
  const childrenOf = new Map();
  for (const run of runs) {
    const parent = run.follow_up_of;
    if (!parent || parent === run.run_id || !byId.has(parent)) continue;
    const group = childrenOf.get(parent) ?? [];
    group.push(run);
    childrenOf.set(parent, group);
  }
  const placed = new Set();
  const chains = [];
  const place = (run, chain) => {
    if (placed.has(run.run_id)) return;
    placed.add(run.run_id);
    chain.push(run);
    for (const child of childrenOf.get(run.run_id) ?? []) place(child, chain);
  };
  for (const run of runs) {
    const parent = run.follow_up_of;
    if (parent && parent !== run.run_id && byId.has(parent)) continue;
    const chain = [];
    place(run, chain);
    chains.push(chain);
  }
  // A cycle, or a run whose parent is missing from the list, still gets a row.
  for (const run of runs) {
    if (!placed.has(run.run_id)) chains.push([run]);
  }
  return chains;
}

function healthText(health) {
  if (!health) return { text: "API not responding", tone: "bad", title: "" };
  const queue = health.queue ?? {};
  const open = (health.breakers ?? []).filter((breaker) => breaker.state !== "closed");
  const provider = health.provider === "stub" ? "scripted provider" : "gateway";
  const bits = [];
  if (!health.provider_configured) {
    bits.push("no provider configured");
  } else if (open.length) {
    bits.push(open.length === 1 ? "1 breaker open" : `${open.length} breakers open`);
  } else {
    bits.push(provider);
  }
  bits.push(`queue ${queue.depth ?? 0}/${queue.max_queued ?? 0}`);
  const title = [
    `API ${health.version ?? ""}`,
    `provider ${provider}${health.provider_configured ? "" : " (not configured)"}`,
    `queue depth ${queue.depth ?? 0} of ${queue.max_queued ?? 0}`,
    ...open.map((breaker) => `${breaker.provider}/${breaker.model}: ${breaker.state}`),
  ].join("\n");
  const tone = !health.provider_configured || open.length ? "warn" : "ok";
  return { text: bits.join(" · "), tone, title };
}

function renderHealth(state) {
  const view = state.healthError
    ? { text: "API not responding", tone: "bad", title: state.healthError.message ?? "" }
    : healthText(state.health);
  const signature = JSON.stringify(view);
  if (signature === rendered.health) return;
  rendered.health = signature;
  el.health.dataset.tone = view.tone;
  el.healthText.textContent = view.text;
  el.health.title = view.title || view.text;
}

function renderComposer(state) {
  const busy = state.submitting;
  const mode = state.mode;
  const allow = Boolean(state.allowComputer);
  const followUp = mode === "research" ? state.followUpOf : null;
  const signature = JSON.stringify([busy, mode, allow, followUp, state.followUpQuestion]);
  if (signature !== rendered.composer) {
    rendered.composer = signature;
    const blocked = mode === "computer" && !allow;
    el.ask.disabled = busy || blocked;
    el.ask.textContent = busy
      ? mode === "build"
        ? "Building…"
        : mode === "computer"
          ? "Driving…"
          : "Asking…"
      : mode === "build"
        ? "Build"
        : mode === "computer"
          ? "Drive this PC"
          : followUp
            ? "Ask follow-up"
            : "Ask";
    el.followupBanner.hidden = !followUp;
    el.followupBannerQuestion.textContent = state.followUpQuestion;
    el.followupBannerQuestion.title = state.followUpQuestion;
    el.ask.title = blocked ? "Tick the permission first" : "";
    el.maxSources.closest(".setting").hidden = mode !== "research" && mode !== "deep";
    el.allowWrap.hidden = mode !== "computer";
    el.allowComputer.checked = allow;
  }
  if (document.activeElement !== el.mode && el.mode.value !== mode) el.mode.value = mode;
  if (document.activeElement !== el.question) {
    el.question.placeholder =
      mode === "build"
        ? "Describe the page you need — a docs page, a report, a spec"
        : mode === "computer"
          ? "Describe the task — e.g. save the draft, then open the report"
          : followUp
            ? "Ask the next question — it reuses what still answers, and inherits no claims"
            : "Ask a question the sources can settle";
  }
  if (document.activeElement !== el.question && Number(el.maxSources.value) !== state.maxSources) {
    el.maxSources.value = String(state.maxSources);
  }
}

function hudModel(run) {
  if (!run.id || !run.live || run.mode === "computer") return null;
  const phase =
    run.status === "queued"
      ? "waiting for the worker"
      : PHASE_WORDS[run.phase] ?? run.phase ?? "running";
  const tally = { supported: 0, contradicted: 0, insufficient_evidence: 0, ambiguous: 0, unvalidated: 0 };
  for (const claim of run.claims.values()) {
    const key = claim.state ?? "unvalidated";
    tally[key] = (tally[key] ?? 0) + 1;
  }
  return {
    phase,
    status: run.status,
    elapsed: fmt.elapsed(fmt.since(run.startedAt ?? run.summary?.created_at)),
    sources: run.sources.filter((source) => !source.error).length,
    claims: run.claims.size,
    tally,
    lastSeq: run.lastSeq,
  };
}

let hudNodes = null;

function hudShell() {
  if (hudNodes) return hudNodes;
  const phase = node("span", "hud__phase");
  const dot = node("span", "hud__dot");
  const phaseText = document.createTextNode("");
  phase.append(dot, phaseText);

  const elapsed = node("span", "hud__stat");
  const elapsedValue = node("b", "", "0.0s");
  elapsed.append(elapsedValue, document.createTextNode(" elapsed"));

  const sources = node("span", "hud__stat");
  const sourcesValue = node("b", "", "0");
  sources.append(sourcesValue, document.createTextNode(" sources"));

  const claims = node("span", "hud__stat");
  const claimsValue = node("b", "", "0");
  claims.append(claimsValue, document.createTextNode(" claims"));

  const tally = node("span", "hud__verdicts");
  const cancel = node("button", "btn btn--quiet hud__cancel", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", () => cancelRun());

  hudNodes = { phase, phaseText, elapsedValue, sourcesValue, claimsValue, tally, cancel };
  el.hud.replaceChildren(phase, elapsed, sources, claims, tally, cancel);
  return hudNodes;
}

function renderHud(state) {
  const model = hudModel(state.run);
  const signature = model ? JSON.stringify(model) : "";
  if (signature === rendered.hud) return;
  rendered.hud = signature;
  if (!model) {
    el.hud.hidden = true;
    return;
  }
  el.hud.hidden = false;
  el.hud.dataset.status = model.status;
  const nodes = hudShell();
  nodes.phaseText.textContent = model.phase;
  nodes.elapsedValue.textContent = model.elapsed;
  nodes.sourcesValue.textContent = String(model.sources);
  nodes.claimsValue.textContent = String(model.claims);
  nodes.tally.replaceChildren();
  for (const verdict of ["supported", "contradicted", "insufficient_evidence", "ambiguous", "unvalidated"]) {
    if (!model.tally[verdict]) continue;
    const cell = node("span", "mark", `${STATUS_BADGE[verdict]}${model.tally[verdict]}`);
    cell.dataset.verdict = verdict;
    cell.title = `${model.tally[verdict]} ${fmt.verdictWord(verdict)}`;
    nodes.tally.append(cell);
  }
}

function stat(value, label) {
  const wrapper = node("span", "hud__stat");
  wrapper.append(node("b", "", String(value)), document.createTextNode(` ${label}`));
  return wrapper;
}

function renderAnswer(state) {
  const run = state.run;
  const hasText = run.answerText.trim().length > 0;
  const signature = JSON.stringify([hasText, run.answerText, run.answerFinal, run.status, run.summary, run.state?.answer ?? null, run.state?.breadth ?? null, run.state?.completeness ?? null]);
  if (signature !== rendered.answer) {
    rendered.answer = signature;
    el.answer.hidden = !hasText;
    if (hasText) {
      answer.setText(run.answerText);
      answer.setClaims(run.claims);
      answer.setConflicts(run.conflicts);
      answer.setSelected(state.selectedClaim);
      renderAnswerMeta(run);
    } else {
      answer.clear();
    }
  }
  answer.setClaims(run.claims);
  answer.setConflicts(run.conflicts);
  answer.setSelected(state.selectedClaim);
}

function renderAnswerMeta(run) {
  const recorded = run.state?.answer ?? null;
  const words = recorded?.word_count ?? run.answerText.trim().split(/\s+/).length;
  const cited = recorded?.cited_claim_ids?.length ?? markerOrder(run.answerText).length;
  const uncited = recorded?.uncited_sentences ?? 0;
  const duration = run.summary?.duration_ms ?? 0;
  const bits = [fmt.count(words, "word"), fmt.count(cited, "citation")];
  if (run.followUpOf) bits.push("follow-up of an earlier answer");
  if (!run.live && duration) bits.push(`finished in ${fmt.elapsed(duration)}`);
  el.answerMeta.replaceChildren(document.createTextNode(bits.join(" · ")));
  const disagreements = Array.isArray(run.conflicts) ? run.conflicts : [];
  if (disagreements.length) {
    const presented = disagreements.filter((group) => group.handling === "presented").length;
    const omitted = disagreements.filter((group) => group.handling === "omitted").length;
    const parts = [
      `${disagreements.length} disagreement${disagreements.length === 1 ? "" : "s"}`,
      presented ? `${presented} presented` : "",
      omitted ? `${omitted} omitted` : "",
    ].filter(Boolean);
    el.answerMeta.append(
      document.createTextNode(" · "),
      node("span", "flag flag--conflict", parts.join(", ")),
    );
  }
  const breadth = fmt.breadthLine(run.state?.breadth);
  if (breadth) {
    el.answerMeta.append(
      document.createTextNode(" · "),
      node("span", "flag flag--breadth", breadth),
    );
  }
  const search = fmt.searchLine(run.state?.search);
  if (search) {
    el.answerMeta.append(
      document.createTextNode(" · "),
      node("span", "flag flag--search", search),
    );
  }
  const completeness = run.state?.completeness ?? null;
  const unresolved = completeness?.unresolved?.length ?? 0;
  if (unresolved > 0) {
    el.answerMeta.append(
      document.createTextNode(" · "),
      node(
        "span",
        "flag flag--unresolved",
        `${unresolved} disagreement${unresolved === 1 ? "" : "s"} left unresolved`,
      ),
    );
  }
  const periodFlags = completeness?.period_flags?.length ?? 0;
  if (periodFlags > 0) {
    el.answerMeta.append(
      document.createTextNode(" · "),
      node(
        "span",
        "flag",
        `${periodFlags} claim${periodFlags === 1 ? "" : "s"} dated outside the quote`,
      ),
    );
  }
  const quantityFlags = completeness?.quantity_flags?.length ?? 0;
  if (quantityFlags > 0) {
    el.answerMeta.append(
      document.createTextNode(" · "),
      node(
        "span",
        "flag",
        `${quantityFlags} figure${quantityFlags === 1 ? "" : "s"} outside the quote`,
      ),
    );
  }
  if (uncited > 0) {
    el.answerMeta.append(
      document.createTextNode(" · "),
      node(
        "span",
        "flag",
        `${uncited} ${uncited === 1 ? "sentence carries" : "sentences carry"} no citation`,
      ),
    );
  } else if (!run.live && recorded) {
    el.answerMeta.append(document.createTextNode(" · every sentence cites a claim"));
  }
  if (!run.live && run.status === "succeeded" && run.mode === "research") {
    const follow = node("button", "btn btn--quiet followup__open", "Ask a follow-up");
    follow.type = "button";
    follow.addEventListener("click", () => beginFollowUp(run));
    el.answerMeta.append(document.createTextNode(" · "), follow);
  }
}

/* ── follow-ups ────────────────────────────────────────────────────────── */

function beginFollowUp(run) {
  if (!run?.id) return;
  store.set({
    followUpOf: run.id,
    followUpQuestion: run.question || run.state?.question || "",
    mode: "research",
    notice: null,
  });
  scheduleRender();
  focusComposer();
  announce("Following up on this answer. Ask the next question.");
}

function clearFollowUp() {
  if (!store.get().followUpOf) return;
  store.set({ followUpOf: null, followUpQuestion: "" });
  scheduleRender();
}

async function loadParentRun(parentId) {
  try {
    const [detail, claims] = await Promise.all([api.run(parentId), api.claims(parentId)]);
    const terminal = fmt.isLive(detail.state?.status) ? null : await terminalEvent(parentId);
    return runFrom(detail, claims, terminal);
  } catch {
    return null;
  }
}

function openParentClaim(claimId) {
  const parent = store.get().parentRun;
  if (!parent?.id || !claimId) return;
  parentAnswer.setSelected(claimId);
  panel.setRun(parent.id, { live: false });
  panel.open(claimId, { label: "The earlier answer's evidence" });
}

/* Saved answers (phase 33): a star names one, a link hands it to someone.
 *
 * Both actions appear only where they mean something: a terminal research run
 * with an answer. A live run's answer is not final, a build has no answer, and
 * a failed run has nothing to name.
 */
function renderAnswerActions(run) {
  const shown = Boolean(run.id) && run.mode === "research" && run.answerFinal && !run.live;
  const signature = JSON.stringify([shown, run.id, run.saved, run.savedTitle, run.live]);
  if (signature === rendered.answerActions) return;
  rendered.answerActions = signature;
  el.answerActions.hidden = !shown;
  if (!shown) {
    el.answerActions.replaceChildren();
    return;
  }
  const star = node(
    "button",
    run.saved ? "btn btn--quiet star star--on" : "btn btn--quiet star",
    run.saved ? "★ Saved" : "☆ Save this answer",
  );
  star.type = "button";
  star.setAttribute("aria-pressed", run.saved ? "true" : "false");
  star.title = run.saved
    ? `Saved as “${run.savedTitle}” — click to remove the name; the answer is not changed`
    : "Name this answer so it can be found again after a restart";
  star.addEventListener("click", () => toggleSave(run));

  const link = node("a", "btn btn--quiet export", "Export this answer");
  link.href = api.exportUrl(run.id);
  link.setAttribute("download", `answer-${run.id}.html`);
  link.title =
    "Download one self-contained HTML file: the answer, each cited quote, the verdict and the source";
  const parts = [star, link];
  if (run.saved && run.savedTitle) {
    parts.push(node("span", "answer__saved-as", `Saved as “${run.savedTitle}”`));
  }
  el.answerActions.replaceChildren(...parts);
}

async function toggleSave(run) {
  const runId = run.id;
  try {
    if (run.saved) {
      await api.unsave(runId);
      store.set({
        notice: {
          tone: "good",
          text: "The name was removed. The answer, its evidence and its ledger are unchanged.",
        },
      });
    } else {
      const suggested = fmt.truncate(run.question || "Untitled answer", 80);
      const given = window.prompt("Name this answer", suggested);
      if (given === null) return;
      const saved = await api.save(runId, given.trim() || suggested);
      store.set({ notice: { tone: "good", text: `Saved as “${saved.title}”.` } });
    }
  } catch (error) {
    store.set({ notice: noticeFor(error) });
    return;
  }
  await loadRuns();
  if (store.get().selectedId === runId) await refreshActiveRun();
  scheduleRender();
}

function renderFollowUp(state) {
  const run = state.run;
  const parent = state.parentRun;
  const shown = Boolean(run.id && run.followUpOf);
  const signature = JSON.stringify([
    shown,
    run.id,
    run.followUpOf,
    parent?.id ?? null,
    parent?.status ?? null,
    parent?.answerText ?? null,
    parent?.claims.size ?? 0,
    state.selectedClaim,
  ]);
  if (signature === rendered.followup) return;
  rendered.followup = signature;
  el.followup.hidden = !shown;
  if (!shown) {
    parentAnswer.clear();
    return;
  }
  if (!parent) {
    el.followupQuestion.textContent = "Loading the answer this one follows up on…";
    el.followupMeta.replaceChildren(
      node("span", "", `it is run ${run.followUpOf}`),
    );
    parentAnswer.clear();
    return;
  }
  el.followupQuestion.textContent = parent.question || "(no question)";
  parentAnswer.setText(parent.answerText || "");
  parentAnswer.setClaims(parent.claims);
  parentAnswer.setConflicts(parent.conflicts);
  const parentCitations = markerOrder(parent.answerText).length;
  const meta = [
    fmt.statusWord(parent.status),
    fmt.count(parent.claims.size, "claim"),
    fmt.count(parentCitations, "citation"),
  ];
  if (parent.answerText.trim() === "" && parent.answerFinal) meta.push("no supported claims");
  const open = node("button", "btn btn--quiet followup__open", "Open this run");
  open.type = "button";
  open.addEventListener("click", () => selectRun(parent.id));
  el.followupMeta.replaceChildren(
    document.createTextNode(meta.join(" · ")),
    document.createTextNode(" · "),
    open,
  );
}

function renderState(state) {
  const run = state.run;
  const signature = JSON.stringify([run.id, run.status, run.failed, run.error, run.phase, run.answerReason, run.notes, run.cancelledBy, run.answerText.length]);
  if (signature === rendered.state) return;
  rendered.state = signature;
  el.state.replaceChildren();
  const view = stateModel(run);
  if (!view) {
    el.state.hidden = true;
    return;
  }
  el.state.hidden = false;
  el.state.dataset.tone = view.tone ?? "";
  el.state.append(node("h2", "state__title", view.title));
  if (view.body) el.state.append(node("p", "state__body", view.body));
  if (view.detail) el.state.append(node("p", "state__detail", view.detail));
  if (view.actions?.length) {
    const actions = node("div", "state__actions");
    for (const action of view.actions) {
      const button = node("button", "btn", action.label);
      button.type = "button";
      button.addEventListener("click", action.run);
      actions.append(button);
    }
    el.state.append(actions);
  }
  if (view.notes?.length) {
    const details = node("details", "state__notes");
    details.append(node("summary", "", `What happened (${view.notes.length})`));
    const list = node("ul");
    for (const note of view.notes) list.append(node("li", "", note));
    details.append(list);
    el.state.append(details);
  }
}

function stateModel(run) {
  if (!run.id) return null;
  if (run.mode === "computer") return null;
  const resumes = Number(run.state?.resumes ?? 0);
  const resumed = resumes > 0;
  const askAgain = {
    label: "Ask this question again",
    run: () => {
      refillComposer(run.question || run.state?.question || run.summary?.question || "");
      submit();
    },
  };
  const followUpAction = {
    label: "Ask a follow-up",
    run: () => beginFollowUp(run),
  };
  // Resume is the one action that continues *this* run: same id, same captures,
  // same ledger, starting at the first step that has no completed row. A
  // computer run never gets it - the desktop it saw is gone - and stateModel
  // already returns null for computer runs.
  const resumeAction = {
    label: resumed ? "Resume again" : "Resume this run",
    run: () => resumeRun(run.id),
  };
  const tries = resumed ? ` It has already been resumed ${run.state.resumes} time${run.state.resumes === 1 ? "" : "s"}.` : "";
  if (run.status === "failed") {
    const kind = run.failed?.kind ?? "error";
    return {
      tone: "bad",
      title: `The run failed at ${run.phase || "its first step"}.`,
      body: `${FAILURE_WORDS[kind] ?? `The run stopped with a ${kind} failure.`}${tries}`,
      detail: run.failed?.message || run.error || "",
      notes: run.notes,
      actions: [resumeAction, askAgain],
    };
  }
  if (run.status === "cancelled") {
    return {
      tone: "warn",
      title: `Cancelled at ${run.phase || "the start"}.`,
      body: "No answer was written. Anything captured before the stop is below, and it stays marked as evidence, not as an answer.",
      detail: run.error || "",
      notes: run.notes,
      actions: [askAgain],
    };
  }
  if (run.status === "interrupted") {
    return {
      tone: "warn",
      title: "This run was interrupted.",
      body: `The server stopped while the run was working, so nothing will finish it on its own. Resume continues from the step it stopped at, with the pages it already captured.${tries}`,
      detail: `or run: mas run --resume ${run.id}`,
      notes: run.notes,
      actions: [resumeAction, askAgain],
    };
  }
  if (run.status === "succeeded" && run.answerText.trim() === "") {
    return {
      tone: "",
      title: "No supported claims.",
      body:
        run.answerReason ||
        "None of the captured sources produced a claim the validator supported, so there is nothing to answer with. The run did not guess.",
      notes: run.notes,
      actions: [askAgain, followUpAction],
    };
  }
  return null;
}

function renderClaims(state) {
  const run = state.run;
  const claims = run.claimOrder.map((claimId) => run.claims.get(claimId)).filter(Boolean);
  syncClaimSelection(state.selectedClaim);
  const signature = JSON.stringify([
    claims.map((claim) => [
      claim.claim_id,
      claim.state,
      claim.verdict_count,
      claim.cited_in_answer,
      claim.text,
      claim.source_url,
      claim.checking,
    ]),
    run.live,
  ]);
  if (signature === rendered.claims) return;
  rendered.claims = signature;
  el.claims.hidden = claims.length === 0;
  const focused = document.activeElement?.closest?.("button.claim")?.dataset.claimId ?? null;
  el.claimsHeading.replaceChildren(
    document.createTextNode("Evidence"),
    node("span", "claims__count", ` · ${fmt.count(claims.length, "claim")}`),
  );
  const list = document.createDocumentFragment();
  claims.forEach((claim, index) => {
    const item = node("li");
    const button = node("button", "claim");
    button.type = "button";
    button.dataset.claimId = claim.claim_id;
    button.dataset.state = claim.state ?? "unvalidated";
    button.append(node("span", "claim__n", String(index + 1)));
    button.append(node("span", "claim__text", claim.text || "…"));
    const meta = node("span", "claim__meta");
    meta.append(verdictChip(claim));
    if (claim.verdict?.validator_model) {
      meta.append(node("span", "", `checked by ${claim.verdict.validator_model}`));
    }
    const sourceUrl = claim.source_url || run.sources.find((s) => s.source_id === claim.source_id)?.url || "";
    if (sourceUrl) meta.append(node("span", "", fmt.displays(sourceUrl) || fmt.host(sourceUrl)));
    const note = claimNote(claim, run);
    if (note) {
      const noteNode = node("span", "claim__note", note.text);
      if (note.tone) noteNode.dataset.tone = note.tone;
      meta.append(noteNode);
    }
    button.append(meta);
    button.addEventListener("click", () => openClaim(claim.claim_id, index + 1));
    item.append(button);
    list.append(item);
  });
  el.claimsList.replaceChildren(list);
  syncClaimSelection(state.selectedClaim);
  if (focused) {
    const again = el.claimsList.querySelector(`button.claim[data-claim-id="${focused}"]`);
    if (again) again.focus({ preventScroll: true });
  }
}

function syncClaimSelection(claimId) {
  for (const row of el.claimsList.querySelectorAll("button.claim")) {
    if (row.dataset.claimId === claimId) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
  }
}

function claimNote(claim, run) {
  if (claim.state === "contradicted") return { text: "not used in the answer", tone: "bad" };
  if (claim.state === "insufficient_evidence") return { text: "not used in the answer", tone: "" };
  if (claim.state === "ambiguous") return { text: "not used in the answer", tone: "" };
  if (claim.state === "unvalidated") {
    return { text: run.live ? "checking…" : "not checked", tone: "" };
  }
  if (!claim.cited_in_answer && run.answerFinal) return { text: "not cited", tone: "" };
  return null;
}

function verdictChip(claim) {
  const state = claim.state ?? "unvalidated";
  const badge = node("span", "verdict");
  badge.dataset.verdict = state;
  const glyph = node("span", "verdict__mark", STATUS_BADGE[state] ?? "·");
  glyph.setAttribute("aria-hidden", "true");
  const word = node(
    "span",
    "verdict__word",
    state === "unvalidated" ? (claim.checking === false ? "no verdict" : "checking") : fmt.verdictWord(state),
  );
  badge.append(glyph, word);
  return badge;
}

function renderSources(state) {
  const run = state.run;
  const sources = run.sources ?? [];
  const signature = JSON.stringify(sources);
  if (signature === rendered.sources) return;
  rendered.sources = signature;
  el.sources.hidden = sources.length === 0;
  const list = document.createDocumentFragment();
  for (const source of sources) {
    const item = node("li", "source");
    const unanalysed = !source.error && source.analysis === "unanalysed";
    item.dataset.state = source.error ? "failed" : unanalysed ? "unanalysed" : "ok";
    item.dataset.analysis = source.analysis ?? (source.error ? "not_captured" : "pending");
    const title = source.title || fmt.displays(source.url) || fmt.host(source.url) || "captured source";
    item.append(node("span", "source__title", title));
    const meta = node("span", "source__meta");
    meta.textContent = [
      source.error ? "failed" : "captured",
      source.chars ? fmt.chars(source.chars) : "",
      source.analysis === "analysed" && source.analysis_claims
        ? fmt.count(source.analysis_claims, "claim")
        : "",
    ]
      .filter(Boolean)
      .join(" · ");
    item.append(meta);
    const shown = fmt.displays(source.final_url || source.url) || source.url || "";
    if (shown && shown !== title) item.append(node("span", "source__url", shown));
    if (unanalysed) {
      // Neutral, not an error: the page was captured and the run says it did
      // not read it. The tooltip carries the reason the run recorded.
      const reason = source.analysis_reason || "no reason recorded";
      const marker = node("span", "source__analysis", "unanalysed");
      marker.title = `analysis did not finish (${reason})`;
      item.append(marker);
    }
    if (source.error) item.append(node("span", "source__error", source.error));
    list.append(item);
  }
  el.sourcesList.replaceChildren(list);
}

function renderBlank(state) {
  const show = state.loaded && state.runs.length === 0 && buildTabs.count === 0;
  const signature = String(show);
  if (signature === rendered.blank) return;
  rendered.blank = signature;
  el.blank.hidden = !show;
}

/* ── actions ───────────────────────────────────────────────────────────── */

function focusComposer() {
  el.question.focus();
  const end = el.question.value.length;
  el.question.setSelectionRange(end, end);
}

function focusComposerIfEmpty() {
  if (document.activeElement === document.body) focusComposer();
}

function refillComposer(question) {
  clearFollowUp();
  el.question.value = question;
  growComposer();
  focusComposer();
}

function growComposer() {
  el.question.style.height = "auto";
  el.question.style.height = `${Math.min(el.question.scrollHeight, 200)}px`;
}

function noticeFor(error) {
  if (!error) return null;
  if (error.kind === "offline") {
    return { tone: "bad", text: "The API is not responding. Is mas-api still running?" };
  }
  if (error.kind === "queue_full") {
    return { tone: "warn", text: "The queue is full (two runs waiting). Wait for one to finish, then ask again." };
  }
  if (error.kind === "unauthorized") {
    return { tone: "bad", text: "This API requires a bearer token, and the page does not send one." };
  }
  if (error.kind === "computer_not_allowed") {
    return {
      tone: "bad",
      text: "Computer use is off: tick “allow this run to drive this PC” before starting it.",
    };
  }
  return { tone: "bad", text: error.message || "The request failed." };
}

async function submit() {
  const state = store.get();
  if (state.submitting) return;
  const mode = state.mode;
  const question = el.question.value.trim();
  if (!question) {
    focusComposer();
    return;
  }
  if (mode === "computer" && !state.allowComputer) {
    store.set({
      notice: {
        tone: "bad",
        text: "Computer use is off: tick “allow this run to drive this PC” before starting it.",
      },
    });
    return;
  }
  const followUpOf = mode === "research" ? state.followUpOf : null;
  store.set({ submitting: true, notice: null });
  try {
    const created = await api.submit(
      question,
      state.maxSources,
      mode,
      state.allowComputer,
      followUpOf ?? "",
    );
    el.question.value = "";
    growComposer();
    const now = new Date().toISOString();
    const optimistic = {
      run_id: created.run_id,
      question,
      mode,
      status: "queued",
      phase: "created",
      follow_up_of: followUpOf ?? "",
      created_at: now,
      updated_at: now,
      duration_ms: 0,
      claims_total: 0,
      verdicts: { supported: 0, contradicted: 0, insufficient_evidence: 0, ambiguous: 0, unvalidated: 0 },
      sources_total: 0,
      sources_failed: 0,
      error: null,
    };
    store.set({
      runs: [optimistic, ...store.get().runs],
      submitting: false,
      followUpOf: null,
      followUpQuestion: "",
    });
    await selectRun(created.run_id);
    loadRuns();
    ensureRunsPoll();
  } catch (error) {
    store.set({ submitting: false, notice: noticeFor(error) });
    announce(error.message || (mode === "build" ? "The build could not be started." : "The question could not be asked."));
  }
  scheduleRender();
}

async function resumeRun(runId) {
  if (!runId) return;
  try {
    await api.resume(runId);
  } catch (error) {
    store.set({ notice: noticeFor(error) });
    announce("This run could not be resumed.");
    scheduleRender();
    return;
  }
  announce("The run is continuing from where it stopped.");
  store.set({ notice: null });
  // The state says queued, so selectRun follows the run again. Its stream
  // replays the failure that stopped it; that frame is stale (the state moved
  // on), so the stream keeps reading and the next events are the resume.
  await selectRun(runId, { force: true });
  loadRuns();
  loadHealth();
}

async function cancelRun() {
  const run = store.get().run;
  if (!run.id) return;
  const button = el.hud.querySelector(".hud__cancel") ?? el.computerCancel;
  if (button) {
    button.disabled = true;
    button.textContent = "Cancelling…";
  }
  try {
    await api.cancel(run.id);
  } catch (error) {
    if (error.kind !== "conflict") store.set({ notice: noticeFor(error) });
    await refreshActiveRun();
  }
  scheduleRender();
}

function openClaim(claimId, number) {
  const state = store.get();
  const run = state.run;
  if (!run.id || !claimId) return;
  panel.setRun(run.id, { live: run.live });
  const total = run.claimOrder.length || run.claims.size;
  const index = number ?? run.claimOrder.indexOf(claimId) + 1;
  const label = total ? `Claim ${index} of ${total}` : "Evidence";
  store.set({ selectedClaim: claimId });
  scheduleRender();
  panel.open(claimId, { label });
}

function restoreFocus(claimId) {
  if (!claimId) return;
  const chip = [...document.querySelectorAll("button.cite")].find((node) => node.dataset.claim === claimId);
  const row = [...document.querySelectorAll("button.claim")].find((node) => node.dataset.claimId === claimId);
  const target = chip ?? row;
  if (target && document.contains(target)) target.focus({ preventScroll: false });
  else focusComposerIfEmpty();
}

function claimElements() {
  const state = store.get();
  const chips = new Map();
  for (const chip of document.querySelectorAll("button.cite")) {
    if (!chips.has(chip.dataset.claim)) chips.set(chip.dataset.claim, chip);
  }
  const rows = new Map();
  for (const row of document.querySelectorAll("button.claim")) {
    rows.set(row.dataset.claimId, row);
  }
  return state.run.claimOrder
    .map((claimId) => ({ claimId, node: chips.get(claimId) ?? rows.get(claimId) ?? null }))
    .filter((entry) => entry.node);
}

function moveClaim(step) {
  const entries = claimElements();
  if (!entries.length) return;
  const active = document.activeElement?.closest?.("button.cite, button.claim");
  const activeId = active?.dataset.claim ?? active?.dataset.claimId ?? store.get().selectedClaim;
  let index = entries.findIndex((entry) => entry.claimId === activeId);
  if (index < 0) index = step > 0 ? -1 : 0;
  const next = Math.min(entries.length - 1, Math.max(0, index + step));
  const target = entries[next];
  store.set({ selectedClaim: target.claimId });
  target.node.focus({ preventScroll: false });
  if (panel.isOpen) openClaim(target.claimId, next + 1);
  scheduleRender();
}

/* ── events ────────────────────────────────────────────────────────────── */

el.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  submit();
});

el.question.addEventListener("input", growComposer);
el.question.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    submit();
  }
});

el.maxSources.addEventListener("change", () => {
  const value = Number(el.maxSources.value) || 4;
  localStorage.setItem("mas.maxSources", String(value));
  store.set({ maxSources: value });
});

el.mode.addEventListener("change", () => {
  const mode = ["research", "deep", "build", "computer"].includes(el.mode.value)
    ? el.mode.value
    : "research";
  localStorage.setItem("mas.mode", mode);
  store.set({ mode, allowComputer: false });
  // Deep mode's own default is forty sources; a research pick of four would
  // make the mode pointless, so the picker starts where the mode starts.
  if (mode === "deep" && store.get().maxSources < 10) {
    el.maxSources.value = "40";
    localStorage.setItem("mas.maxSources", "40");
    store.set({ maxSources: 40 });
  }
  scheduleRender();
  focusComposer();
});

el.followupClear.addEventListener("click", () => {
  clearFollowUp();
  focusComposer();
});

el.allowComputer.addEventListener("change", () => {
  store.set({ allowComputer: el.allowComputer.checked });
  scheduleRender();
});

el.newRun.addEventListener("click", () => {
  clearFollowUp();
  el.question.value = "";
  growComposer();
  focusComposer();
  if (window.matchMedia("(max-width: 859px)").matches) el.question.scrollIntoView({ block: "center" });
});

el.wordmark.addEventListener("click", (event) => {
  event.preventDefault();
  showHome();
});

el.homeOpen.addEventListener("click", () => showHome());

el.settingsOpen.addEventListener("click", () => settingsPanel.show());

el.deleteRun.addEventListener("click", () => {
  const state = store.get();
  requestDelete(state.activeBuild ?? state.selectedId);
});

el.confirmCancel.addEventListener("click", () => {
  store.set({ confirm: null, deleting: false });
  scheduleRender();
});

el.confirmDelete.addEventListener("click", () => confirmDelete());

for (const example of document.querySelectorAll(".example")) {
  example.addEventListener("click", () => {
    refillComposer(example.dataset.question ?? "");
  });
}

document.addEventListener("keydown", (event) => {
  const target = event.target;
  const typing =
    target instanceof HTMLElement &&
    (target.matches("input, textarea, select") || target.isContentEditable);
  if (event.key === "/" && !typing) {
    event.preventDefault();
    focusComposer();
    return;
  }
  if (event.key === "Escape" && settingsPanel.open) {
    event.preventDefault();
    settingsPanel.close();
    return;
  }
  if (event.key === "Escape" && store.get().confirm) {
    event.preventDefault();
    store.set({ confirm: null, deleting: false });
    scheduleRender();
    return;
  }
  if (event.key === "Escape" && panel.isOpen) {
    event.preventDefault();
    panel.close();
    return;
  }
  if (typing) return;
  if (store.get().activeBuild) {
    // The build tab has its own controls; the claim keymap belongs to a
    // research run and must not act on a hidden claims list.
    if (["j", "k", "ArrowDown", "ArrowUp", "Enter"].includes(event.key)) return;
  }
  const onClaim = Boolean(target.closest?.("button.cite, button.claim"));
  if (event.key === "j" || event.key === "ArrowDown") {
    if (event.key === "ArrowDown" && !onClaim && !panel.isOpen) return;
    event.preventDefault();
    moveClaim(1);
    return;
  }
  if (event.key === "k" || event.key === "ArrowUp") {
    if (event.key === "ArrowUp" && !onClaim && !panel.isOpen) return;
    event.preventDefault();
    moveClaim(-1);
    return;
  }
  if (event.key === "Enter" && !onClaim && store.get().selectedClaim && !panel.isOpen) {
    event.preventDefault();
    openClaim(store.get().selectedClaim);
  }
});

/* ── boot ──────────────────────────────────────────────────────────────── */

async function boot() {
  el.maxSources.value = String(store.get().maxSources);
  el.mode.value = store.get().mode;
  el.question.placeholder =
    store.get().mode === "build"
      ? "Describe the page you need — a docs page, a report, a spec"
      : store.get().mode === "computer"
        ? "Describe the task — e.g. save the draft, then open the report"
        : "Ask a question the sources can settle";
  growComposer();

  const hash = decodeURIComponent(location.hash.replace(/^#/, ""));
  await Promise.all([loadHealth(), loadRuns()]);
  try {
    const settings = await api.settings();
    store.set({ settings });
    applySettingsDefaults(settings);
  } catch {
    /* A page served by an older API still works; settings are additive. */
  }
  store.set({ loaded: true });
  scheduleRender();

  // A hash opens that run, even when it is not in the rail: a saved answer is
  // a link, and it may be older than the thirty runs the rail lists. Without
  // one the landing view is home, not the newest run.
  if (hash) await selectRun(hash);
  else store.set({ home: true });
  scheduleRender();
  ensureRunsPoll();
  healthTimer = window.setInterval(loadHealth, HEALTH_MS);
  window.addEventListener("hashchange", () => {
    const id = decodeURIComponent(location.hash.replace(/^#/, ""));
    if (id) {
      if (id !== store.get().selectedId) selectRun(id);
    } else {
      showHome();
    }
  });
}

boot();
