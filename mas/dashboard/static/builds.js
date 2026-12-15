/* Build tabs: one client-side tab per build, each with its own stream.
 *
 * A build is a different shape from a research run and deserves its own view,
 * not a third mode inside the answer renderer. The rule from the phase-5
 * controller still holds: **the stream changes the model, and a render reads
 * the model.** Each tab owns its model and its EventSource, so switching tabs
 * only toggles hidden attributes; a build in a hidden tab keeps receiving
 * events and is current when the person comes back.
 *
 * The trace is the record. Opening a finished tab replays its events through
 * the same reducer the live stream uses, so a reloaded page and a live run
 * cannot disagree about which checks ran, which findings were fixed, or what
 * the page contains. Files are the workspace's: page.html and one fragment per
 * section, served by the API, previewed in a sandboxed iframe.
 */

import { openRunStream } from "./stream.js";
import { count, elapsed, isLive, statusWord, truncate } from "./format.js";

const PHASE_WORDS = {
  created: "starting",
  plan: "planning sections",
  draft_sections: "writing sections",
  assemble: "assembling the page",
  checks: "running checks",
  review: "reviewing the page",
  fix: "fixing findings",
  finish: "finishing",
};

const STATUS_MARK = {
  passed: "✓",
  failed: "✗",
  skipped: "–",
  written: "✓",
  fixed: "✓",
  pending: "·",
};

const REVIEW_ROUNDS = 2;

function node(tag, className, text) {
  const created = document.createElement(tag);
  if (className) created.className = className;
  if (text !== undefined) created.textContent = text;
  return created;
}

function emptyModel(runId) {
  return {
    runId,
    brief: "",
    title: "",
    status: "loading",
    phase: "",
    degraded: false,
    live: true,
    lastSeq: 0,
    sections: [],
    checks: [],
    reviews: [],
    fixes: [],
    finish: null,
    files: [],
    changes: {},
    pageVersion: 0,
    pageBytes: 0,
    progress: null,
    design: null,
    unmet: [],
    workspace: "",
    error: null,
    failed: null,
    cancelledBy: null,
    stream: "idle",
  };
}

function applyEvent(model, event) {
  const seq = Number(event?.seq ?? 0);
  if (seq && model.lastSeq && seq <= model.lastSeq) return false;
  if (seq) model.lastSeq = seq;
  const payload = event?.payload ?? {};
  switch (event?.kind) {
    case "run.started":
      model.status = "running";
      break;
    case "build.plan":
      model.title = payload.title ?? model.title;
      model.sections = (payload.sections ?? []).map((section) => ({
        name: section.name,
        heading: section.heading,
        brief: section.brief ?? "",
        status: "pending",
        chars: 0,
      }));
      model.design = payload.design ?? null;
      model.unmet = Array.isArray(payload.unmet) ? payload.unmet : [];
      if (payload.workspace) model.workspace = String(payload.workspace);
      break;
    case "build.file": {
      const path = String(payload.path ?? "");
      if (path) model.changes[path] = String(payload.change ?? "");
      if (path === "page.html") {
        model.pageVersion += 1;
        model.pageBytes = Number(payload.bytes ?? 0);
      } else if (path.startsWith("sections/") && path.endsWith(".html")) {
        const name = path.slice("sections/".length, -".html".length);
        let section = model.sections.find((item) => item.name === name);
        if (!section) {
          section = { name, heading: name, brief: "", status: "written", chars: 0 };
          model.sections.push(section);
        }
        if (section.status !== "fixed") section.status = "written";
        section.chars = Number(payload.bytes ?? section.chars);
      }
      // The file list is the live progress: a row appears the moment its
      // build.file event does, not at the end. The API's inventory replaces
      // this list when the run ends (it also knows about changes.diff).
      if (path) {
        const bytes = Number(payload.bytes ?? 0);
        const change = String(payload.change ?? "");
        const existing = model.files.find((item) => item.path === path);
        if (existing) {
          existing.bytes = bytes;
          if (change) existing.change = change;
        } else {
          model.files.push({ path, bytes, change });
        }
      }
      break;
    }
    case "build.check": {
      const status = payload.status ?? (payload.ok ? "passed" : "failed");
      const entry = {
        name: payload.name,
        status,
        excerpt: payload.excerpt ?? "",
        reason: payload.reason ?? "",
      };
      const existing = model.checks.find((item) => item.name === entry.name);
      if (existing) Object.assign(existing, entry);
      else model.checks.push(entry);
      break;
    }
    case "build.review":
      model.reviews.push({
        round: Number(payload.round ?? model.reviews.length + 1),
        findings: Array.isArray(payload.findings) ? payload.findings : [],
      });
      break;
    case "build.fix": {
      const fix = {
        round: Number(payload.round ?? 1),
        section: payload.section ?? "",
        issue: payload.issue ?? "",
        ok: Boolean(payload.ok),
        detail: payload.detail ?? "",
      };
      model.fixes.push(fix);
      if (fix.ok) {
        const section = model.sections.find((item) => item.name === fix.section);
        if (section) section.status = "fixed";
      }
      break;
    }
    case "build.finish":
      model.finish = {
        rounds: Number(payload.rounds ?? 0),
        remaining: Array.isArray(payload.remaining) ? payload.remaining : [],
        checks_ok: Boolean(payload.checks_ok),
      };
      if (Array.isArray(payload.unmet) && payload.unmet.length) model.unmet = payload.unmet;
      if (payload.design) model.design = payload.design;
      if (payload.workspace) model.workspace = String(payload.workspace);
      break;
    case "progress":
      model.progress = payload;
      break;
    case "phase.started":
      model.phase = payload.phase ?? model.phase;
      if (model.status === "queued") model.status = "queued";
      else if (model.live) model.status = "running";
      break;
    case "run.finished":
      model.status = "succeeded";
      model.degraded = model.degraded || payload.status === "degraded";
      model.live = false;
      break;
    case "run.failed":
      model.status = "failed";
      model.failed = { kind: payload.kind ?? "error", message: payload.message ?? "" };
      model.error = payload.message ?? model.error;
      model.live = false;
      break;
    case "run.cancelled":
      model.status = "cancelled";
      model.cancelledBy = payload.by ?? "someone";
      model.live = false;
      break;
    default:
      break;
  }
  return true;
}

function fixKey(round, section, issue) {
  return `${round}\u0000${section}\u0000${issue}`;
}

function fixFor(model, round, finding) {
  const key = fixKey(round, finding.section, finding.issue);
  return model.fixes.find((item) => fixKey(item.round, item.section, item.issue) === key) ?? null;
}

function statusChip(status, text) {
  const chip = node("span", "chip", `${STATUS_MARK[status] ?? "·"} ${text}`);
  chip.dataset.status = status;
  return chip;
}

function checkDetail(check) {
  if (check.reason) return check.reason;
  return check.excerpt || "";
}

function joinPath(directory, name) {
  const base = String(directory ?? "").replace(/[\\/]+$/, "");
  if (!base) return name;
  return `${base}${base.includes("\\") ? "\\" : "/"}${name}`;
}

async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      /* fall through to the selection copy */
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "-1000px";
  document.body.append(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  area.remove();
  return ok;
}

export class BuildTabs {
  constructor({ tabList, panels, api, onActivate, onDeactivate }) {
    this.tabList = tabList;
    this.panels = panels;
    this.api = api;
    this.onActivate = onActivate ?? (() => {});
    this.onDeactivate = onDeactivate ?? (() => {});
    this.tabs = new Map();
    this.activeId = null;
  }

  get count() {
    return this.tabs.size;
  }

  get active() {
    return this.activeId;
  }

  open(runId) {
    if (!runId) return;
    let tab = this.tabs.get(runId);
    if (tab === undefined) {
      tab = this._create(runId);
      this.tabs.set(runId, tab);
      void this._load(tab);
    }
    this.activate(runId);
  }

  activate(runId) {
    const tab = this.tabs.get(runId);
    if (!tab) return;
    for (const [id, other] of this.tabs) {
      const active = id === runId;
      other.panel.hidden = !active;
      other.button.setAttribute("aria-selected", active ? "true" : "false");
      other.button.tabIndex = active ? 0 : -1;
    }
    this.activeId = runId;
    this.onActivate(runId);
  }

  deactivate() {
    for (const other of this.tabs.values()) other.panel.hidden = true;
    for (const other of this.tabs.values()) other.button.setAttribute("aria-selected", "false");
    this.activeId = null;
    this.onDeactivate();
  }

  close(runId) {
    const tab = this.tabs.get(runId);
    if (!tab) return;
    tab.stream?.close?.();
    tab.stream = null;
    if (tab.ticker) {
      window.clearInterval(tab.ticker);
      tab.ticker = null;
    }
    tab.button.remove();
    tab.panel.remove();
    this.tabs.delete(runId);
    if (this.activeId === runId) {
      const next = this.tabs.keys().next();
      if (!next.done) this.activate(next.value);
      else this.deactivate();
    }
  }

  /* ── one tab ─────────────────────────────────────────────────────────── */

  _create(runId) {
    const model = emptyModel(runId);
    const button = node("button", "tab");
    button.type = "button";
    button.setAttribute("role", "tab");
    button.dataset.runId = runId;
    button.setAttribute("aria-selected", "false");
    const label = node("span", "tab__label", "Build");
    const dot = node("span", "tab__dot");
    dot.dataset.status = "queued";
    const close = node("span", "tab__close", "×");
    close.setAttribute("aria-hidden", "true");
    button.append(dot, label, close);
    button.addEventListener("click", () => this.activate(runId));
    close.addEventListener("click", (event) => {
      event.stopPropagation();
      this.close(runId);
    });
    this.tabList.append(button);

    const panel = node("section", "build-panel");
    panel.setAttribute("role", "tabpanel");
    panel.hidden = true;
    this.panels.append(panel);

    const nodes = this._build(panel, runId);
    const tab = { runId, button, label, dot, panel, nodes, model, stream: null, loading: false };
    nodes.cancel.addEventListener("click", () => this._cancel(tab));
    this._render(tab);
    return tab;
  }

  _build(panel, runId) {
    const head = node("header", "build__head");
    const heading = node("div", "build__heading");
    const kicker = node("p", "build__kicker");
    const title = node("h2", "build__title", "Build");
    const brief = node("p", "build__brief");
    heading.append(kicker, title, brief);

    const actions = node("div", "build__actions");
    const download = node("a", "btn btn--quiet", "Download page.html");
    download.download = "page.html";
    download.href = this.api.artifact(runId);
    const cancel = node("button", "btn btn--quiet", "Cancel");
    cancel.type = "button";
    actions.append(download, cancel);
    head.append(heading, actions);

    const meta = node("p", "build__meta");
    const progress = node("div", "build__progress");
    const progressText = node("span", "build__progress-text");
    const progressTrack = node("div", "build__progress-track");
    const progressFill = node("div", "build__progress-fill");
    progressTrack.append(progressFill);
    progress.append(progressText, progressTrack);
    progress.hidden = true;
    const error = node("p", "build__error");
    error.hidden = true;

    const unmet = node("section", "build__unmet");
    const unmetList = node("ul", "build__unmet-list");
    unmet.append(node("p", "build__unmet-title", "Not produced"), unmetList);
    unmet.hidden = true;

    const bars = node("div", "build__bars");
    const left = node("div", "build__col");
    const right = node("div", "build__col");

    const sectionsCard = this._card("Sections");
    const sectionsList = node("ol", "build__sections");
    sectionsCard.append(sectionsList);

    const checksCard = this._card("Checks");
    const checksList = node("ul", "build__checks");
    checksCard.append(checksList);

    const filesCard = this._card("Files");
    const filesList = node("ul", "file-list");
    filesCard.append(filesList);

    const findingsCard = this._card("Review");
    const findings = node("div", "build__findings");
    findingsCard.append(findings);

    const pageCard = this._card("Page");
    const artifact = node("div", "build__artifact");
    const openPage = node("a", "btn btn--quiet build__open", "Open in a new tab");
    openPage.target = "_blank";
    openPage.rel = "noopener noreferrer";
    openPage.href = this.api.artifact(runId);
    openPage.title = "Open page.html outside this dashboard";
    const pagePath = node("a", "build__path");
    pagePath.target = "_blank";
    pagePath.rel = "noopener noreferrer";
    pagePath.href = this.api.artifact(runId);
    const copyPath = node("button", "btn btn--quiet build__copy", "Copy path");
    copyPath.type = "button";
    copyPath.title = "Copy the page's path on this machine";
    artifact.append(openPage, pagePath, copyPath);
    artifact.hidden = true;
    const frameWrap = node("div", "frame-wrap");
    const frame = node("iframe", "build__frame");
    frame.setAttribute("sandbox", "");
    frame.setAttribute("title", "Built page preview");
    frame.loading = "lazy";
    const frameEmpty = node("p", "build__empty", "The page appears once the sections are assembled.");
    frameWrap.append(frame, frameEmpty);
    pageCard.append(artifact, frameWrap);

    copyPath.addEventListener("click", () => {
      const text = pagePath.textContent ?? "";
      void copyText(text).then((ok) => {
        copyPath.textContent = ok ? "Copied" : "Copy failed";
        window.setTimeout(() => {
          copyPath.textContent = "Copy path";
        }, 1_600);
      });
    });

    left.append(sectionsCard, checksCard, filesCard);
    right.append(findingsCard, pageCard);
    bars.append(left, right);

    panel.append(head, meta, progress, error, unmet, bars);

    return {
      kicker, title, brief, meta, error, cancel, download,
      progress, progressText, progressFill,
      unmet, unmetList, artifact,
      openPage, pagePath, copyPath,
      sectionsList, checksList, filesList, findings, frame, frameEmpty,
    };
  }

  _card(title) {
    const card = node("section", "card");
    card.append(node("h3", "card__title", title));
    return card;
  }

  _renderTabLabel(tab) {
    const title = tab.model.title || truncate(tab.model.brief, 40) || "Build";
    tab.label.textContent = truncate(title, 34);
    tab.dot.dataset.status = tab.model.status;
    tab.button.title = `${statusWord(tab.model.status)} · ${title}`;
  }

  _render(tab) {
    const model = tab.model;
    const nodes = tab.nodes;
    this._renderTabLabel(tab);

    const phase = PHASE_WORDS[model.phase] ?? model.phase;
    const bits = [statusWord(model.status)];
    if (phase && model.status !== "succeeded") bits.push(phase);
    if (model.live) bits.push(elapsed(Date.now() - Date.parse(tab.startedAt ?? "")));
    if (model.degraded) bits.push("degraded");
    nodes.kicker.textContent = bits.filter(Boolean).join(" · ");
    nodes.kicker.dataset.status = model.status;
    nodes.title.textContent = model.title || truncate(model.brief, 90) || "Build";
    nodes.brief.textContent = model.brief;

    const written = model.sections.filter((section) => section.status !== "pending").length;
    const checksPassed = model.checks.filter((check) => check.status === "passed").length;
    const checksFailed = model.checks.filter((check) => check.status === "failed").length;
    const checksSkipped = model.checks.filter((check) => check.status === "skipped").length;
    const design = model.design
      ? `${model.design.layout ?? ""}${model.design.theme ? ` · ${model.design.theme}` : ""}`
      : "";
    const meta = [
      count(model.sections.length, "section"),
      `${written} written`,
      model.pageVersion ? `${model.pageBytes.toLocaleString()} bytes` : "",
      `${checksPassed} passed, ${checksFailed} failed, ${checksSkipped} skipped`,
      model.reviews.length ? `${count(model.reviews.length, "review round")}` : "",
      design,
    ].filter(Boolean);
    nodes.meta.textContent = meta.join(" · ");

    // The progress strip is the live answer to "is it doing anything?": the
    // section count comes from the build's own `progress` events while the
    // sections are being written, and from the written section rows after the
    // first one lands.
    const inDraft = model.progress?.phase === "draft_sections";
    const showProgress = model.live && model.sections.length > 0 && (inDraft || model.phase === "draft_sections");
    if (showProgress) {
      const done = inDraft ? Number(model.progress?.done ?? written) : written;
      const total = Math.max(
        1,
        inDraft ? Number(model.progress?.total ?? model.sections.length) : model.sections.length,
      );
      const label = inDraft ? String(model.progress?.label ?? "") : "";
      nodes.progressText.textContent = `${Math.min(done, total)} of ${total} sections written${label ? ` · ${label}` : ""}`;
      nodes.progressFill.style.width = `${Math.round((Math.min(done, total) / total) * 100)}%`;
      nodes.progress.hidden = false;
    } else {
      nodes.progress.hidden = true;
    }

    const reason = model.failed?.message || model.error || "";
    nodes.error.textContent = reason;
    nodes.error.hidden = !reason;

    nodes.cancel.hidden = !model.live;
    nodes.cancel.disabled = model.stream === "cancelling";
    nodes.cancel.textContent = model.stream === "cancelling" ? "Cancelling…" : "Cancel";
    nodes.download.hidden = !model.pageVersion;

    const hasPage = model.pageVersion > 0;
    const pagePath = hasPage
      ? model.workspace
        ? joinPath(model.workspace, "page.html")
        : this.api.artifact(tab.runId)
      : "";
    nodes.artifact.hidden = !hasPage;
    nodes.pagePath.textContent = pagePath;
    nodes.pagePath.title = pagePath;
    nodes.pagePath.href = this.api.artifact(tab.runId);
    nodes.openPage.href = this.api.artifact(tab.runId);

    nodes.unmet.hidden = model.unmet.length === 0;
    nodes.unmetList.replaceChildren();
    for (const item of model.unmet) {
      const row = node("li", "build__unmet-row");
      row.append(node("span", "build__unmet-ask", item.ask ?? ""));
      if (item.reason) row.append(node("span", "build__unmet-reason", item.reason));
      nodes.unmetList.append(row);
    }

    this._renderSections(tab);
    this._renderChecks(tab);
    this._renderFiles(tab);
    this._renderFindings(tab);
    this._renderFrame(tab);
  }

  _renderSections(tab) {
    const list = tab.nodes.sectionsList;
    list.replaceChildren();
    if (!tab.model.sections.length) {
      list.append(node("li", "build__empty", "The plan has not returned yet."));
      return;
    }
    tab.model.sections.forEach((section, index) => {
      const item = node("li", "section-row");
      item.append(node("span", "section-row__n", String(index + 1)));
      const body = node("div");
      body.append(node("span", "section-row__heading", section.heading || section.name));
      body.append(node("p", "section-row__brief", section.brief || section.name));
      item.append(body);
      const status = section.status === "fixed" ? "fixed" : section.status;
      item.append(statusChip(status, status === "fixed" ? "rewritten" : status));
      list.append(item);
    });
  }

  _renderChecks(tab) {
    const list = tab.nodes.checksList;
    list.replaceChildren();
    if (!tab.model.checks.length) {
      list.append(node("li", "build__empty", "No check has run yet."));
      return;
    }
    for (const check of tab.model.checks) {
      const item = node("li", "check-row");
      item.append(node("span", "check-row__name", check.name));
      item.append(statusChip(check.status, check.status));
      item.append(node("span", "check-row__detail", checkDetail(check)));
      list.append(item);
    }
  }

  _renderFiles(tab) {
    const list = tab.nodes.filesList;
    list.replaceChildren();
    if (!tab.model.files.length) {
      list.append(node("li", "build__empty", "No file has been written yet."));
      return;
    }
    for (const file of tab.model.files) {
      const item = node("li", "file-row");
      const head = node("div", "file-row__head");
      const open = node("button", "file-row__open", file.path);
      open.type = "button";
      open.title = `Open ${file.path}`;
      open.setAttribute("aria-expanded", "false");
      head.append(open);
      if (file.change) {
        const change = node("span", "file-row__change", file.change);
        change.dataset.change = file.change;
        head.append(change);
      }
      head.append(
        node("span", "file-row__bytes", `${Number(file.bytes).toLocaleString()} bytes`),
      );
      item.append(head);
      const text = node("pre", "file-row__text");
      text.hidden = true;
      item.append(text);
      open.addEventListener("click", () => void this._toggleFile(tab, file.path, text, open));
      list.append(item);
    }
  }

  async _toggleFile(tab, path, text, button) {
    if (!text.hidden) {
      text.hidden = true;
      button.setAttribute("aria-expanded", "false");
      return;
    }
    if (!text.dataset.loaded) {
      text.textContent = "Loading…";
      text.hidden = false;
      button.setAttribute("aria-expanded", "true");
      try {
        const detail = await this.api.file(tab.runId, path);
        text.textContent = detail.text;
        text.dataset.loaded = "1";
      } catch (error) {
        text.textContent = error?.message ?? "The file could not be read.";
      }
      return;
    }
    text.hidden = false;
    button.setAttribute("aria-expanded", "true");
  }

  _renderFindings(tab) {
    const container = tab.nodes.findings;
    container.replaceChildren();
    const model = tab.model;
    if (!model.reviews.length) {
      container.append(node("p", "build__empty", "The reviewer has not read the page yet."));
      return;
    }
    for (const review of model.reviews) {
      const heading = node("p", "finding__round", `Round ${review.round} of ${REVIEW_ROUNDS}`);
      container.append(heading);
      if (!review.findings.length) {
        container.append(node("p", "build__empty", "No findings."));
        continue;
      }
      for (const finding of review.findings) {
        const fix = fixFor(model, review.round, finding);
        const item = node("article", "finding");
        const head = node("div", "finding__head");
        const severity = node("span", "chip", finding.severity);
        severity.dataset.status = finding.severity === "blocking" ? "failed" : "skipped";
        head.append(severity);
        head.append(node("span", "", finding.section || "(no section)"));
        if (finding.line) head.append(node("span", "", `line ${finding.line}`));
        if (fix) {
          const fixed = node(
            "span",
            fix.ok ? "finding__fixed" : "finding__not-fixed",
            fix.ok ? "fixed" : "not applied",
          );
          head.append(fixed);
        } else {
          head.append(node("span", "", "reported"));
        }
        item.append(head);
        item.append(node("p", "finding__issue", finding.issue));
        if (finding.suggested_fix) {
          item.append(node("p", "finding__fix", `Fix: ${finding.suggested_fix}`));
        }
        if (fix && !fix.ok && fix.detail) {
          item.append(node("p", "finding__fix", fix.detail));
        }
        container.append(item);
      }
    }
    const remaining = model.finish?.remaining ?? [];
    if (remaining.length) {
      const block = node("div", "finding__remaining");
      block.append(
        node("p", "finding__round", `Remaining after ${model.finish.rounds} round(s)`),
      );
      for (const finding of remaining) {
        block.append(
          node("p", "finding__issue", `${finding.section || "(no section)"}: ${finding.issue}`),
        );
      }
      container.append(block);
    }
  }

  _renderFrame(tab) {
    const model = tab.model;
    const hasPage = model.pageVersion > 0;
    tab.nodes.frameEmpty.hidden = hasPage;
    tab.nodes.frame.hidden = !hasPage;
    if (!hasPage) return;
    if (tab.frameVersion === model.pageVersion) return;
    tab.frameVersion = model.pageVersion;
    tab.nodes.frame.src = `${this.api.artifact(tab.runId)}?v=${model.pageVersion}`;
  }

  /* ── loading and streaming ───────────────────────────────────────────── */

  async _load(tab) {
    tab.loading = true;
    tab.startedAt = new Date().toISOString();
    try {
      const detail = await this.api.run(tab.runId);
      const state = detail.state ?? {};
      const model = tab.model;
      model.brief = state.question ?? "";
      model.title = state.build_title ?? "";
      model.status = state.status ?? "running";
      model.phase = state.phase ?? "";
      model.degraded = Boolean(state.degraded);
      model.live = isLive(model.status);
      model.sections = (state.build_sections ?? []).map((section) => ({
        name: section.name,
        heading: section.heading,
        brief: section.brief ?? "",
        status: section.status ?? "pending",
        chars: section.chars ?? 0,
      }));
      model.checks = (state.build_checks ?? []).map((check) => ({
        name: check.name,
        status: check.status,
        excerpt: check.excerpt ?? "",
        reason: check.reason ?? "",
      }));
      const events = await this._events(tab.runId);
      for (const event of events) applyEvent(model, event);
      model.status = state.status ?? model.status;
      model.live = isLive(model.status);
      try {
        const files = await this.api.files(tab.runId);
        model.files = this._mergeFiles(model, files.files);
      } catch {
        model.files = [];
      }
      tab.loading = false;
      this._render(tab);
      if (model.live) this._stream(tab);
    } catch (error) {
      tab.loading = false;
      tab.error = error;
      tab.model.error = error?.message ?? "The build could not be read.";
      tab.model.live = false;
      this._render(tab);
    }
  }

  async _events(runId) {
    const events = [];
    let since = 0;
    for (let page = 0; page < 20; page += 1) {
      const body = await this.api.trace(runId, since);
      const batch = body?.events ?? [];
      events.push(...batch);
      if (!body?.has_more || !batch.length) break;
      since = Number(body.next_since_seq ?? batch[batch.length - 1].seq);
    }
    return events;
  }

  _stream(tab) {
    if (tab.stream) return;
    if (!tab.ticker) {
      tab.ticker = window.setInterval(() => {
        if (tab.model.live) this._render(tab);
        else {
          window.clearInterval(tab.ticker);
          tab.ticker = null;
        }
      }, 1_000);
    }
    tab.model.stream = "connecting";
    tab.stream = openRunStream(tab.runId, {
      onEvent: (event) => {
        tab.model.stream = "live";
        if (applyEvent(tab.model, event)) this._render(tab);
      },
      onTerminal: (event) => {
        applyEvent(tab.model, event);
        tab.model.stream = "ended";
        tab.model.live = false;
        tab.stream = null;
        if (tab.ticker) {
          window.clearInterval(tab.ticker);
          tab.ticker = null;
        }
        this._render(tab);
        void this._refreshFiles(tab);
      },
      onDisconnect: (reason) => {
        if (reason === "retrying") {
          tab.model.stream = "reconnecting";
          this._render(tab);
          return;
        }
        void this._checkEnded(tab);
      },
      onGap: () => {
        void this._reload(tab);
      },
    });
    this._render(tab);
  }

  async _checkEnded(tab) {
    try {
      const detail = await this.api.run(tab.runId);
      const state = detail.state ?? {};
      if (isLive(state.status)) {
        tab.model.stream = "reconnecting";
        this._render(tab);
        return;
      }
      tab.model.status = state.status ?? "interrupted";
      tab.model.live = false;
      tab.model.stream = "ended";
      this._render(tab);
      void this._refreshFiles(tab);
    } catch {
      tab.model.stream = "ended";
      this._render(tab);
    }
  }

  async _reload(tab) {
    tab.stream?.close?.();
    tab.stream = null;
    tab.model.lastSeq = 0;
    tab.model.reviews = [];
    tab.model.fixes = [];
    tab.model.checks = [];
    tab.model.finish = null;
    await this._load(tab);
  }

  _mergeFiles(model, files) {
    const merged = (files ?? []).map((file) => ({
      ...file,
      change: model.changes?.[file.path] ?? "",
    }));
    // The trace's build.file event is the size at the moment it was written; a
    // post-run section rebuild changes page.html without an event. The file
    // list is the current workspace, so its page.html size is the honest one.
    const page = merged.find((file) => file.path === "page.html");
    if (page) model.pageBytes = Number(page.bytes);
    return merged;
  }

  async _refreshFiles(tab) {
    try {
      const files = await this.api.files(tab.runId);
      tab.model.files = this._mergeFiles(tab.model, files.files);
      this._render(tab);
    } catch {
      /* a failed refresh leaves the last good file list in place */
    }
  }

  async _cancel(tab) {
    if (!tab || !tab.model.live) return;
    tab.model.stream = "cancelling";
    this._render(tab);
    try {
      await this.api.cancel(tab.runId);
    } catch (error) {
      if (error?.kind !== "conflict") tab.model.error = error?.message ?? "Cancel failed.";
    }
    window.setTimeout(() => {
      if (tab.model.live) {
        tab.model.stream = "live";
        this._render(tab);
      }
    }, 1_500);
  }
}

export { applyEvent, emptyModel };
