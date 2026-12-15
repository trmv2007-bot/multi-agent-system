/* The landing view: what is happening right now, before any run is opened.
 *
 * Home is built from the same API the rail reads - `/health`, `/runs`,
 * `/saved` - plus the aria-live progress of the one run that is in flight.
 * It never fetches a run's whole detail: a card is a door, and opening the run
 * loads it the way a rail click does.
 */

import { count, elapsed, isLive, statusWord, truncate } from "./format.js";

const PHASES = ["created", "plan", "gather", "extract", "validate", "breadth", "write", "finish"];

const PHASE_WORDS = {
  created: "starting",
  plan: "planning queries",
  gather: "reading sources",
  extract: "extracting claims",
  validate: "checking claims",
  breadth: "widening the search",
  write: "writing the answer",
  finish: "finishing",
  computer: "driving the desktop",
  done: "done",
  draft_sections: "writing sections",
  assemble: "assembling the page",
  checks: "running checks",
  review: "reviewing the page",
  fix: "fixing findings",
};

function node(tag, className, text) {
  const created = document.createElement(tag);
  if (className) created.className = className;
  if (text !== undefined) created.textContent = text;
  return created;
}

function phaseWord(run) {
  if (run.status === "queued") return "waiting for the worker";
  return PHASE_WORDS[run.phase] ?? run.phase ?? "running";
}

function healthLine(health) {
  if (!health) return "The API is not answering.";
  const provider = health.provider === "stub" ? "scripted provider" : "gateway";
  const queue = health.queue ?? {};
  const bits = [
    health.provider_configured ? provider : `${provider} (not configured)`,
    `queue ${queue.depth ?? 0} of ${queue.max_queued ?? 0}`,
  ];
  const open = (health.breakers ?? []).filter((breaker) => breaker.state !== "closed");
  if (open.length) bits.push(open.length === 1 ? "1 breaker open" : `${open.length} breakers open`);
  return bits.join(" · ");
}

function runRow(run, { live, onOpen }) {
  const item = node("li", "home__row");
  const button = node("button", "home__run");
  button.type = "button";
  button.dataset.runId = run.run_id;
  button.title = `Open ${run.run_id}`;
  button.addEventListener("click", () => onOpen(run.run_id));

  const head = node("span", "home__run-head");
  const question = node("span", "home__run-question", truncate(run.question, 140));
  const status = node("span", "home__run-status");
  status.dataset.status = run.status;
  const detail =
    live && run.status !== "queued"
      ? `${statusWord(run.status)} · ${phaseWord({ ...run, phase: live.phase ?? run.phase })}`
      : statusWord(run.status);
  status.textContent = detail;
  head.append(status, question);

  const meta = node("span", "home__run-meta");
  const bits = [
    elapsed(run.duration_ms),
    count(run.claims_total, "claim"),
    count(run.sources_total, "source"),
  ];
  if (run.saved && run.saved_title) bits.push(`saved as “${run.saved_title}”`);
  if (run.error) bits.push(truncate(run.error, 90));
  meta.textContent = bits.join(" · ");

  button.append(head, meta);
  if (live) {
    const position = Math.max(0, PHASES.indexOf(live.phase ?? run.phase ?? "created"));
    const meter = node("span", "home__meter");
    const bar = node("span", "home__meter-bar");
    bar.style.width = `${Math.round(((position + 0.6) / PHASES.length) * 100)}%`;
    meter.append(bar);
    const progress = node("span", "home__progress");
    const claims = Number(live.claims ?? run.claims_total ?? 0);
    const sources = Number(live.sources ?? run.sources_total ?? 0);
    progress.textContent = `${count(sources, "source")} read · ${count(claims, "claim")} so far`;
    button.append(meter, progress);
  }
  item.append(button);
  return item;
}

function savedRow(run, onOpen) {
  const item = node("li", "home__row");
  const button = node("button", "home__run");
  button.type = "button";
  button.dataset.runId = run.run_id;
  button.addEventListener("click", () => onOpen(run.run_id));
  const head = node("span", "home__run-head");
  head.append(
    node("span", "home__saved-mark", "★"),
    node("span", "home__run-question", run.saved_title || truncate(run.question, 120)),
  );
  const meta = node("span", "home__run-meta");
  meta.textContent = [
    statusWord(run.status),
    run.saved_at ? run.saved_at.slice(0, 10) : "",
    count(run.claims_total, "claim"),
  ]
    .filter(Boolean)
    .join(" · ");
  button.append(head, meta);
  item.append(button);
  return item;
}

export class HomeView {
  constructor(root, { onOpenRun }) {
    this.root = root;
    this.onOpenRun = onOpenRun;
    this.signature = "";
  }

  render(state) {
    const health = state.health;
    const runs = state.runs ?? [];
    const saved = state.saved ?? [];
    const live = state.homeLive?.runId ? state.homeLive : null;
    const signature = JSON.stringify([
      state.healthError ? "offline" : health,
      runs.map((run) => [
        run.run_id,
        run.status,
        run.phase,
        run.question,
        Math.round(run.duration_ms / 1000),
        run.claims_total,
        run.sources_total,
        run.saved_title,
        run.error,
      ]),
      saved.map((run) => [run.run_id, run.saved_title, run.saved_at, run.status]),
      live,
    ]);
    if (signature === this.signature) return;
    this.signature = signature;

    const liveRuns = runs.filter((run) => isLive(run.status));
    const recent = runs.filter((run) => !isLive(run.status)).slice(0, 6);
    const queue = health?.queue ?? {};

    const head = node("div", "home__head");
    head.append(
      node("h1", "home__title", "What is going on"),
      node(
        "p",
        "home__lede",
        liveRuns.length
          ? `${count(liveRuns.length, "run")} in flight. Ask above; open one below.`
          : "Nothing is in flight. Ask a question above, or open one of the last runs.",
      ),
    );

    const grid = node("div", "home__grid");

    const healthCard = node("article", "home__card home__card--health");
    healthCard.append(node("h2", "home__heading", "Gateway"));
    const line = node(
      "p",
      "home__health",
      state.healthError ? "The API is not answering." : healthLine(health),
    );
    line.dataset.tone = state.healthError
      ? "bad"
      : health?.provider_configured
        ? "ok"
        : "warn";
    const dot = node("span", "home__dot");
    dot.setAttribute("aria-hidden", "true");
    line.prepend(dot);
    healthCard.append(line);
    const facts = node("p", "home__note");
    facts.textContent = health
      ? `version ${health.version ?? "?"} · ${health.status ?? "ok"}`
      : "No health response.";
    healthCard.append(facts);
    const openBreakers = (health?.breakers ?? []).filter((breaker) => breaker.state !== "closed");
    if (openBreakers.length) {
      const list = node("ul", "home__breakers");
      for (const breaker of openBreakers) {
        list.append(
          node("li", "", `${breaker.provider}/${breaker.model}: ${breaker.state}`),
        );
      }
      healthCard.append(list);
    }
    grid.append(healthCard);

    const liveCard = node("article", "home__card home__card--live");
    liveCard.append(node("h2", "home__heading", "Running now"));
    if (liveRuns.length) {
      const list = node("ol", "home__list");
      for (const run of liveRuns.slice(0, 4)) {
        list.append(
          runRow(run, {
            live: live && live.runId === run.run_id ? live : null,
            onOpen: this.onOpenRun,
          }),
        );
      }
      liveCard.append(list);
    } else {
      liveCard.append(
        node(
          "p",
          "home__empty",
          queue.depth
            ? `${queue.depth} run${queue.depth === 1 ? "" : "s"} waiting for the worker.`
            : "Nothing is running. The queue is empty.",
        ),
      );
    }
    liveCard.append(
      node(
        "p",
        "home__note",
        queue.active_run_id
          ? `worker is on ${queue.active_run_id}`
          : "the worker is idle",
      ),
    );
    grid.append(liveCard);

    const recentCard = node("article", "home__card home__card--recent");
    recentCard.append(node("h2", "home__heading", "Last runs"));
    if (recent.length) {
      const list = node("ol", "home__list");
      for (const run of recent) {
        list.append(runRow(run, { live: null, onOpen: this.onOpenRun }));
      }
      recentCard.append(list);
    } else {
      recentCard.append(node("p", "home__empty", "No finished runs yet."));
    }
    grid.append(recentCard);

    const savedCard = node("article", "home__card home__card--saved");
    savedCard.append(node("h2", "home__heading", "Saved answers"));
    if (saved.length) {
      const list = node("ol", "home__list");
      for (const run of saved.slice(0, 6)) list.append(savedRow(run, this.onOpenRun));
      savedCard.append(list);
    } else {
      savedCard.append(
        node(
          "p",
          "home__empty",
          "Nothing saved yet. Open an answer and press ☆ to keep it.",
        ),
      );
    }
    grid.append(savedCard);

    this.root.replaceChildren(head, grid);
  }
}
