/* The run list: one row per run, honest about what happened to it.
 *
 * A row is a button, so the list is reachable and operable from the keyboard
 * without inventing a roving-tabindex widget. Its status word is the API's own
 * (`queued`, `running`, `succeeded` reads as "finished", `failed`, `cancelled`,
 * `interrupted`); an interrupted run is never shown as running, because nothing
 * is writing it any more.
 */

import { count, elapsed, isLive, mark, statusWord, truncate, verdictWord } from "./format.js";

const PHASE_WORDS = {
  created: "starting",
  plan: "planning",
  gather: "reading sources",
  extract: "extracting claims",
  validate: "checking claims",
  breadth: "widening the search",
  write: "writing the answer",
  finish: "finishing",
};

const COMPUTER_PHASE_WORDS = {
  created: "starting",
  computer: "driving the desktop",
  finish: "finishing",
  done: "finished driving",
};

const BUILD_PHASE_WORDS = {
  created: "starting",
  plan: "planning sections",
  draft_sections: "writing sections",
  assemble: "assembling the page",
  checks: "running checks",
  review: "reviewing the page",
  fix: "fixing findings",
  finish: "finishing",
};

function phrase(summary) {
  if (summary.mode === "computer") {
    if (summary.status === "running") {
      return COMPUTER_PHASE_WORDS[summary.phase] ?? summary.phase ?? "driving the desktop";
    }
    if (summary.status === "queued") return "waiting for the worker";
    if (summary.status === "interrupted") return "stopped before it finished";
    if (summary.status === "cancelled") return "cancelled on request";
    return "";
  }
  if (summary.mode === "build") {
    if (summary.status === "running") {
      return BUILD_PHASE_WORDS[summary.phase] ?? summary.phase ?? "building";
    }
    if (summary.status === "queued") return "waiting for the worker";
    if (summary.status === "interrupted") return "stopped before it finished";
    if (summary.status === "cancelled") return "cancelled on request";
    return "";
  }
  if (summary.status === "running") return PHASE_WORDS[summary.phase] ?? summary.phase ?? "running";
  if (summary.status === "queued") return "waiting for the worker";
  if (summary.status === "interrupted") return "stopped before it finished";
  if (summary.status === "cancelled") return "cancelled on request";
  return "";
}

function tally(summary) {
  const verdicts = summary.verdicts ?? {};
  const parts = [];
  for (const [verdict, n] of Object.entries(verdicts)) {
    if (!n || verdict === "insufficient_evidence" || verdict === "ambiguous") continue;
    parts.push({ verdict, n });
  }
  const other = (verdicts.insufficient_evidence ?? 0) + (verdicts.ambiguous ?? 0);
  if (other) parts.push({ verdict: "insufficient_evidence", n: other, combined: true });
  return parts;
}

function titleFor(summary) {
  const bits = [`${statusWord(summary.status)} · ${elapsed(summary.duration_ms)}`];
  if (summary.mode === "build") bits.push("build");
  else {
    bits.push(
      `${count(summary.claims_total, "claim")}, ${count(summary.sources_total, "source")}`,
    );
  }
  const verdicts = summary.verdicts ?? {};
  const spoken = Object.entries(verdicts)
    .filter(([, n]) => n)
    .map(([verdict, n]) => `${n} ${verdictWord(verdict)}`);
  if (spoken.length) bits.push(spoken.join(", "));
  if (summary.status === "interrupted") bits.push("resume it with mas.runtime.cli resume");
  if (summary.saved && summary.saved_title) bits.push(`saved as “${summary.saved_title}”`);
  if (summary.follow_up_of) bits.push(`follow-up of ${summary.follow_up_of}`);
  if (summary.error) bits.push(summary.error);
  return bits.join("\n");
}

export class RunsView {
  constructor(root, { onSelect, onDelete } = {}) {
    this.root = root;
    this.onSelect = onSelect ?? (() => {});
    this.onDelete = onDelete ?? (() => {});
    this.signature = "";
    this.root.addEventListener("click", (event) => {
      const remove = event.target.closest?.("button.run__delete");
      if (remove) {
        this.onDelete(remove.dataset.runId);
        return;
      }
      const button = event.target.closest?.("button.run");
      if (!button) return;
      this.onSelect(button.dataset.runId);
    });
  }

  render(runs, { selectedId, now = Date.now() } = {}) {
    const signature = JSON.stringify([
      runs.map((run) => [
        run.run_id,
        run.mode,
        run.status,
        run.phase,
        Math.round(run.duration_ms / 1000),
        run.claims_total,
        run.verdicts,
        run.conflicts,
        run.outcome,
        run.question,
        run.error,
        run.follow_up_of,
        run.saved,
        run.saved_title,
      ]),
      selectedId,
    ]);
    if (signature === this.signature) return;
    this.signature = signature;

    const focused = document.activeElement?.closest?.("button.run")?.dataset.runId ?? null;
    const list = document.createDocumentFragment();
    const byId = new Map(runs.map((summary) => [summary.run_id, summary]));
    const children = new Map();
    for (const summary of runs) {
      const parentId = summary.follow_up_of;
      if (!parentId || parentId === summary.run_id || !byId.has(parentId)) continue;
      const group = children.get(parentId) ?? [];
      group.push(summary);
      children.set(parentId, group);
    }

    const addRow = (summary, depth) => {
      const item = document.createElement("li");
      item.className = "run-row";
      const button = document.createElement("button");
      button.type = "button";
      button.className = depth > 0 ? "run run--followup" : "run";
      if (depth > 1) button.style.paddingLeft = `${14 + 14 * depth}px`;
      button.dataset.runId = summary.run_id;
      button.title = titleFor(summary);
      if (summary.run_id === selectedId) button.setAttribute("aria-current", "true");

      const question = document.createElement("span");
      question.className = "run__question";
      question.textContent = truncate(summary.question, 120);

      const meta = document.createElement("span");
      meta.className = "run__meta";
      const status = document.createElement("span");
      status.className = "run__status";
      status.dataset.status = summary.status;
      const live = isLive(summary.status);
      const detail = phrase(summary);
      status.textContent = live && detail ? `${statusWord(summary.status)} · ${detail}` : statusWord(summary.status);
      const time = document.createElement("span");
      time.className = "run__time";
      time.textContent = elapsed(summary.duration_ms);
      meta.append(status, time);

      if (summary.conflicts) {
        const flag = document.createElement("span");
        flag.className = "flag flag--conflict";
        flag.textContent =
          summary.conflicts === 1 ? "sources disagree" : `${summary.conflicts} disagreements`;
        flag.title = "This run found at least two supported claims that cannot all be true.";
        button.append(flag);
      }

      const tallyRow = document.createElement("span");
      tallyRow.className = "run__tally";
      for (const part of tally(summary)) {
        const cell = document.createElement("span");
        cell.title = part.combined
          ? `${part.n} insufficient or ambiguous`
          : `${part.n} ${verdictWord(part.verdict)}`;
        const glyph = document.createElement("span");
        glyph.className = "mark";
        glyph.dataset.verdict = part.verdict;
        glyph.textContent = mark(part.verdict);
        cell.append(glyph, document.createTextNode(String(part.n)));
        tallyRow.append(cell);
      }

      button.append(question, meta);
      // A named answer shows the name it was given: the rail's Saved heading
      // says where it is, and this says what it is called.
      if (summary.saved && summary.saved_title) {
        const named = document.createElement("span");
        named.className = "run__saved-name";
        named.textContent = `★ ${summary.saved_title}`;
        named.title = `Saved as “${summary.saved_title}”`;
        button.append(named);
      }
      if (summary.mode !== "build" && tallyRow.childNodes.length) button.append(tallyRow);
      item.append(button);
      // Deleting a run is offered only once it has stopped: while it is live,
      // the worker is still appending, and the API refuses the request.
      if (!isLive(summary.status)) {
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "run__delete";
        remove.dataset.runId = summary.run_id;
        remove.textContent = "×";
        remove.title = summary.saved && summary.saved_title
          ? `Delete the saved answer “${summary.saved_title}” and its run`
          : "Delete this run's records";
        remove.setAttribute(
          "aria-label",
          summary.saved && summary.saved_title
            ? `Delete the saved answer ${summary.saved_title} and its run`
            : `Delete run ${summary.run_id}`,
        );
        item.append(remove);
      }
      list.append(item);
    };

    // A follow-up sits under the run it follows up on, not where its own
    // timestamp would put it: the pair reads in the order a person asked. A
    // follow-up of a follow-up nests one level deeper, so the whole chain
    // stays visible.
    const placed = new Set();
    const place = (summary, depth) => {
      if (placed.has(summary.run_id)) return;
      placed.add(summary.run_id);
      addRow(summary, depth);
      for (const child of children.get(summary.run_id) ?? []) place(child, depth + 1);
    };
    for (const summary of runs) {
      const parentId = summary.follow_up_of;
      if (parentId && parentId !== summary.run_id && byId.has(parentId)) continue;
      place(summary, 0);
    }
    this.root.replaceChildren(list);

    if (focused) {
      const again = this.root.querySelector(`button.run[data-run-id="${focused}"]`);
      if (again) again.focus({ preventScroll: true });
    }
    this.root.dataset.count = String(runs.length);
    void now;
  }
}
