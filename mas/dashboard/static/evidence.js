/* The evidence panel: one claim, its verdict, the words it rests on, and every
 * version of the verdict ever recorded.
 *
 * The capture is rendered with text nodes and one <mark>, never with innerHTML:
 * the snapshot is a page someone else wrote, and it is displayed as text, not
 * as markup. The highlight is placed from the stored offset and verified
 * against the stored quote before it is drawn; if the two disagree, the panel
 * says so instead of highlighting the wrong sentence.
 *
 * A challenge re-runs validation against the stored snapshot on the server and
 * appends a version. This file never edits an old version; it asks the server
 * for the claim again and renders whatever history now exists.
 */

import { ago, chars, clock, count, displays, href, mark, verdictWord } from "./format.js";

const METHOD_WORDS = {
  model: "read by the validator model",
  "guard:window": "read through a window of a long capture",
  "guard:quote_not_found": "refused: the quote was not in the capture",
  "guard:invalid_output": "refused: the validator's answer could not be used",
};

/**
 * When this source was captured, and whether this run fetched it (phase 15).
 *
 * A reused page was not fetched by this run, so the line says "captured 2 days
 * ago" rather than implying now: the age is the whole point of showing it. A
 * run from before phase 15 has neither field, and falls back to the old line.
 */
function captureLine(source) {
  const when = source.captured_ago || ago(source.fetched_at);
  if (source.reused) return when ? `reused, captured ${when}` : "reused from the cache";
  if (source.age_s === 0 || source.captured_ago) return `captured ${when || "now"}`;
  return source.fetched_at ? `fetched ${clock(source.fetched_at)}` : "";
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function verdictBlock(verdict, { reason, model, method } = {}) {
  const state = verdict || "unvalidated";
  const wrap = element("div", "panel__verdict");
  const badge = element("span", "verdict");
  badge.dataset.verdict = state;
  const markNode = element("span", "verdict__mark", mark(state));
  markNode.setAttribute("aria-hidden", "true");
  const word = element(
    "span",
    "verdict__word",
    state === "unvalidated" ? "no verdict recorded" : verdictWord(state),
  );
  badge.append(markNode, word);
  wrap.append(badge);
  if (reason) wrap.append(element("p", "panel__reason", reason));
  if (model || method) {
    const meta = element("p", "panel__source-meta");
    meta.textContent = [model ? `checked by ${model}` : "", METHOD_WORDS[method] ?? method ?? ""]
      .filter(Boolean)
      .join(" · ");
    wrap.append(meta);
  }
  if (state === "unvalidated") {
    wrap.append(
      element(
        "p",
        "panel__reason",
        "This claim was extracted and never validated. It is not evidence, and it is not shown as support.",
      ),
    );
  }
  return wrap;
}

export class EvidencePanel {
  constructor({ panel, body, where, closeButton, api, onClose, onChanged }) {
    this.panel = panel;
    this.body = body;
    this.where = where;
    this.closeButton = closeButton;
    this.api = api;
    this.onClose = onClose ?? (() => {});
    this.onChanged = onChanged ?? (() => {});
    this.runId = null;
    this.claimId = null;
    this.detail = null;
    this.versions = [];
    this.captures = new Map();
    this.challenging = false;
    this.isLive = false;
    this.serial = 0;
    this.label = "";
    this.conflicts = [];
    this.conflictSignature = "";

    closeButton.addEventListener("click", () => this.close());
    this.panel.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        this.close();
      }
    });
  }

  get isOpen() {
    return !this.panel.hidden;
  }

  setRun(runId, { live = false, label = null } = {}) {
    if (this.runId !== runId) {
      this.captures.clear();
      this.detail = null;
      this.versions = [];
      this.label = "";
    }
    this.runId = runId;
    this.isLive = live;
    if (label !== null) this.label = label;
  }

  setConflicts(conflicts) {
    const list = Array.isArray(conflicts) ? conflicts : [];
    const signature = JSON.stringify(list);
    if (signature === this.conflictSignature) return;
    this.conflictSignature = signature;
    this.conflicts = list;
    if (this.isOpen && this.detail) this.render();
  }

  async open(claimId, { label = "" } = {}) {
    if (!this.runId) return;
    this.label = label || this.label;
    this.claimId = claimId;
    this.panel.hidden = false;
    this.panel.dataset.open = "true";
    this.panel.closest(".shell")?.setAttribute("data-panel", "open");
    this.panel.focus({ preventScroll: true });
    if (!this.detail || this.detail.claim?.claim_id !== claimId) {
      this.body.replaceChildren(element("p", "panel__loading", "Loading the evidence…"));
    }
    await this.load();
  }

  close() {
    if (!this.isOpen) return;
    this.panel.hidden = true;
    this.panel.dataset.open = "false";
    this.panel.closest(".shell")?.setAttribute("data-panel", "closed");
    const claimId = this.claimId;
    this.claimId = null;
    this.onClose(claimId);
  }

  async load() {
    const serial = ++this.serial;
    const claimId = this.claimId;
    if (!claimId) return;
    try {
      const detail = await this.api.claim(this.runId, claimId);
      if (serial !== this.serial) return;
      this.detail = detail;
      this.versions = Array.isArray(detail.verdicts) ? detail.verdicts : [];
      this.render();
      if (!this.captures.has(this.captureKey(detail))) await this.loadCapture(false);
    } catch (error) {
      if (serial !== this.serial) return;
      this.body.replaceChildren(
        element(
          "p",
          "panel__missing",
          error?.kind === "not_found"
            ? "This claim is not in the run's ledger."
            : `The evidence could not be loaded (${error?.kind ?? "request failed"}).`,
        ),
      );
    }
  }

  captureKey(detail = this.detail) {
    return `${this.runId}:${detail?.evidence?.source_id ?? detail?.claim?.source_id}:${
      detail?.evidence?.sha256 ?? ""
    }`;
  }

  async loadCapture(full) {
    const detail = this.detail;
    if (!detail) return;
    const sourceId = detail.evidence?.source_id ?? detail.claim?.source_id;
    const key = this.captureKey();
    try {
      const payload = await this.api.source(this.runId, sourceId, full);
      this.captures.set(key, payload);
      if (this.claimId === detail.claim?.claim_id) this.render();
    } catch (error) {
      this.captures.set(key, { error: error?.kind ?? "request failed" });
      if (this.claimId === detail.claim?.claim_id) this.render();
    }
  }

  render() {
    const detail = this.detail;
    if (!detail) return;
    const claim = detail.claim ?? {};
    const latest = detail.latest_verdict ?? null;
    const evidence = detail.evidence ?? {};
    const source = detail.source ?? {};
    const quote = evidence.quote || claim.quote || "";
    const offset = Number.isFinite(evidence.offset) ? evidence.offset : claim.quote_offset;

    this.where.textContent = this.label || "Evidence";
    const body = document.createDocumentFragment();

    body.append(element("p", "panel__claim", claim.text ?? ""));
    if (evidence.reused) {
      const when = evidence.captured_ago || ago(evidence.captured_at);
      const text =
        when && when !== "now"
          ? `This claim rests on a capture from ${when}, not from this run.`
          : "This claim rests on a capture this run reused rather than fetched.";
      body.append(element("p", "panel__reuse", text));
    }
    if (evidence.claim_reused) {
      const when = evidence.extracted_ago || ago(evidence.extracted_at);
      const by = evidence.extracted_by || "an earlier extraction";
      const text =
        when && when !== "now"
          ? `Extracted ${when} by ${by}, not by this run.`
          : `Extracted by ${by} in an earlier run.`;
      body.append(element("p", "panel__reuse", text));
    }

    body.append(
      verdictBlock(latest?.verdict ?? null, {
        reason: latest?.reason,
        model: latest?.validator_model,
        method: latest?.method,
      }),
    );

    const disagreement = this.disagreementSection(claim.claim_id);
    if (disagreement) body.append(disagreement);
    body.append(this.captureSection(quote, offset));
    body.append(this.sourceSection(source));
    body.append(this.historySection());

    const actions = element("div", "panel__actions");
    const challenge = element(
      "button",
      "btn btn--primary",
      this.challenging ? "Challenging…" : "Challenge this verdict",
    );
    challenge.type = "button";
    challenge.id = "challenge";
    challenge.disabled = this.challenging || this.isLive || !this.versions.length;
    challenge.addEventListener("click", () => this.challenge());
    actions.append(challenge);
    const hint = element(
      "p",
      "panel__hint",
      this.isLive
        ? "Available when the run finishes."
        : "Re-reads the stored capture with the validator model and appends a version.",
    );
    actions.append(hint);
    body.append(actions);
    this.body.replaceChildren(body);
  }

  /** Both sides of a detected disagreement, with each claim's quote and source. */
  disagreementSection(claimId) {
    const groups = Array.isArray(this.conflicts) ? this.conflicts : [];
    const group = groups.find(
      (item) => Array.isArray(item.claim_ids) && item.claim_ids.includes(claimId),
    );
    if (!group) return null;
    const section = element("section", "panel__section panel__section--conflict");
    const label = element("h3", "panel__label", "Sources disagree");
    section.append(label);
    const values = (group.values ?? []).map((item) => item.display).join(" vs ");
    const handled = group.handling === "presented" ? "presented in the answer" : group.handling === "omitted" ? "omitted from the answer" : "not presented";
    const note =
      group.kind === "qualitative_contradiction"
        ? `${values} — two supported statements that cannot both be true. The run handled this as ${handled}; it does not pick a side.`
        : `${values} for the same ${group.metric} in ${group.period}. The run handled this as ${handled}; it does not pick a value.`;
    section.append(element("p", "panel__note", note));
    const list = element("ul", "conflict-list");
    for (const item of group.values ?? []) {
      const row = element("li", "conflict-side");
      row.append(element("span", "conflict-side__value", item.display ?? ""));
      row.append(element("p", "conflict-side__claim", item.text ?? ""));
      if (item.quote) row.append(element("blockquote", "version__quote", `“${item.quote}”`));
      if (item.source_url) {
        const link = element("a", "panel__source-url", href(item.source_url));
        link.href = item.source_url;
        link.target = "_blank";
        link.rel = "noreferrer noopener";
        row.append(link);
      } else if (item.source_id) {
        row.append(element("span", "quiet", item.source_id));
      }
      list.append(row);
    }
    section.append(list);
    return section;
  }

  captureSection(quote, offset) {
    const section = element("section", "panel__section");
    const label = element("h3", "panel__label");
    label.append(document.createTextNode("In the capture"));
    section.append(label);
    const payload = this.captures.get(this.captureKey());
    if (!payload) {
      section.append(element("p", "capture__note", "Loading the captured text…"));
      return section;
    }
    if (payload.error) {
      section.append(
        element(
          "p",
          "capture__note",
          payload.error === "snapshot_missing"
            ? "The stored snapshot is missing from the ledger, so the quote cannot be shown."
            : `The captured text could not be loaded (${payload.error}).`,
        ),
      );
      return section;
    }
    const text = String(payload.text ?? "");
    const total = Number(payload.total_chars ?? text.length);
    label.append(element("span", "quiet", chars(total)));

    const capture = this.buildCapture(text, quote, offset);
    section.append(capture.node);
    if (capture.note) section.append(element("p", "capture__note", capture.note));

    if (payload.truncated) {
      const button = element("button", "btn btn--quiet", `Show the full capture (${chars(total)})`);
      button.type = "button";
      button.dataset.full = "true";
      button.style.marginTop = "6px";
      button.addEventListener("click", async () => {
        button.disabled = true;
        button.textContent = "Loading the whole capture…";
        await this.loadCapture(true);
      });
      section.append(button);
    } else {
      section.append(element("p", "capture__note", "The whole stored capture is shown."));
    }
    return section;
  }

  /** The captured text around the quote, with the quote itself marked. */
  buildCapture(text, quote, offset) {
    const box = element("div", "capture");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "Captured text around the evidence quote");
    if (!text) {
      return { node: element("p", "capture__note", "The stored capture is empty."), note: "" };
    }
    const found = locate(text, quote, offset);
    if (!found) {
      box.append(document.createTextNode(text));
      return {
        node: box,
        note: "The recorded offset does not hold this quote in the loaded text.",
      };
    }
    const { at } = found;
    const stop = at + quote.length;
    const lead = windowStart(text, at);
    const tail = Math.max(stop, windowEnd(text, stop));
    if (lead > 0) box.append(element("span", "capture__cut", "… "));
    if (at > lead) box.append(document.createTextNode(text.slice(lead, at)));
    const marked = document.createElement("mark");
    marked.textContent = text.slice(at, stop);
    box.append(marked);
    if (tail > stop) box.append(document.createTextNode(text.slice(stop, tail)));
    if (tail < text.length) box.append(element("span", "capture__cut", " …"));
    return { node: box, note: "" };
  }

  sourceSection(source) {
    const section = element("section", "panel__section");
    const label = element("h3", "panel__label");
    label.append(document.createTextNode("Source"));
    section.append(label);

    const block = element("div", "panel__source");
    const title = element(
      "p",
      "panel__source-title",
      source.title || displays(source.url) || "Captured source",
    );
    block.append(title);
    const link = href(source.final_url || source.url);
    if (link) {
      const anchor = document.createElement("a");
      anchor.className = "panel__source-url";
      anchor.href = link;
      anchor.target = "_blank";
      anchor.rel = "noreferrer noopener";
      anchor.textContent = displays(link);
      block.append(anchor);
    } else {
      block.append(element("p", "panel__source-url", source.url ?? ""));
    }
    const bits = [];
    const captured = captureLine(source);
    if (captured) bits.push(captured);
    if (source.fetch_status) bits.push(`HTTP ${source.fetch_status}`);
    if (source.extractor_version) bits.push(source.extractor_version);
    if (source.chars) bits.push(chars(source.chars));
    if (source.sha256) bits.push(`sha256 ${source.sha256.slice(0, 12)}…`);
    const meta = element("p", "panel__source-meta", bits.join(" · "));
    if (source.fetched_at) meta.title = `captured ${source.fetched_at}`;
    block.append(meta);
    section.append(block);
    return section;
  }

  historySection() {
    const section = element("section", "panel__section");
    const label = element("h3", "panel__label");
    label.append(
      document.createTextNode("History"),
      element("span", "quiet", count(this.versions.length, "version")),
    );
    section.append(label);
    const list = element("div", "panel__history");
    const ordered = [...this.versions].sort((left, right) => right.version - left.version);
    for (const version of ordered) {
      const row = element("div", "version");
      const isLatest = ordered[0]?.version === version.version;
      if (isLatest) row.classList.add("is-latest");
      const head = element("div", "version__head");
      head.append(element("span", "version__n", `v${version.version}`));
      const badge = element("span", "verdict");
      badge.dataset.verdict = version.verdict;
      const glyph = element("span", "verdict__mark", mark(version.verdict));
      glyph.setAttribute("aria-hidden", "true");
      badge.append(glyph, element("span", "verdict__word", verdictWord(version.verdict)));
      head.append(badge);
      head.append(element("span", "", `${version.validator_model} · ${clock(version.created_at)}`));
      row.append(head);
      if (version.reason) row.append(element("p", "version__reason", version.reason));
      if (version.evidence_quote) {
        row.append(element("blockquote", "version__quote", `“${version.evidence_quote}”`));
      }
      const meta = element("p", "version__meta");
      meta.textContent = [
        METHOD_WORDS[version.method] ?? version.method,
        version.evidence_offset !== null && version.evidence_offset !== undefined
          ? `quote at offset ${version.evidence_offset}`
          : "",
      ]
        .filter(Boolean)
        .join(" · ");
      if (meta.textContent) row.append(meta);
      list.append(row);
    }
    section.append(list);
    return section;
  }

  async challenge() {
    if (this.challenging || !this.claimId || !this.runId) return;
    this.challenging = true;
    const button = this.body.querySelector("#challenge");
    if (button) {
      button.disabled = true;
      button.textContent = "Challenging…";
    }
    try {
      const result = await this.api.challenge(this.runId, this.claimId);
      const claimId = this.claimId;
      await this.load();
      const note = element(
        "p",
        "panel__note",
        `Version ${result?.versions ?? "?"} added. The earlier versions are unchanged.`,
      );
      this.body.append(note);
      this.onChanged(claimId);
    } catch (error) {
      const note = element("p", "panel__note", challengeMessage(error));
      note.dataset.tone = "bad";
      this.body.append(note);
      if (button) button.disabled = false;
    } finally {
      this.challenging = false;
      const fresh = this.body.querySelector("#challenge");
      if (fresh) {
        fresh.textContent = "Challenge this verdict";
        fresh.disabled = this.isLive || !this.versions.length;
      }
    }
  }
}

function challengeMessage(error) {
  if (!error) return "The challenge did not run.";
  if (error.kind === "run_active") return "The run is still live; a challenge is available when it finishes.";
  if (error.kind === "challenge_unavailable") {
    return "No validator is configured for a challenge on this server.";
  }
  return error.message || `The challenge failed (${error.kind ?? "unknown"}).`;
}

/** Where the quote really is: the recorded offset first, then a literal search. */
function locate(text, quote, offset) {
  if (!quote) return null;
  if (Number.isFinite(offset) && text.slice(offset, offset + quote.length) === quote) {
    return { at: offset };
  }
  const found = text.indexOf(quote);
  return found >= 0 ? { at: found } : null;
}

function windowStart(text, at) {
  const floor = Math.max(0, at - 340);
  if (floor === 0) return 0;
  const para = text.lastIndexOf("\n", at);
  if (para > floor && at - para < 420) return para + 1;
  const space = text.lastIndexOf(" ", at);
  return space > floor ? space + 1 : floor;
}

function windowEnd(text, at) {
  const ceiling = Math.min(text.length, at + 340);
  if (ceiling === text.length) return text.length;
  const para = text.indexOf("\n", at);
  if (para >= 0 && para < ceiling + 80) return para;
  const space = text.indexOf(" ", ceiling);
  return space > 0 && space < ceiling + 80 ? space : ceiling;
}

export { challengeMessage };
