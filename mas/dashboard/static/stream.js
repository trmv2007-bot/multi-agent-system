/* The SSE client for one run.
 *
 * Framing is fixed by docs/CONTRACTS.md §6: every frame carries `id:` (the
 * event's seq), `event:` (its kind) and `data:` (the whole RunEvent). Two
 * properties of the server shape this file:
 *
 *  - Replay after a reconnect is *inclusive*, so a frame is applied only when
 *    its seq is greater than the last one applied. That makes at-least-once
 *    delivery idempotent here, which is the whole point of the seq.
 *  - A gap is never silently accepted. If a seq arrives that is not
 *    `last + 1`, the listener is told, and the app reloads the run's recorded
 *    state instead of pretending the missing events did not happen.
 *
 * EventSource reconnects on its own and sends `Last-Event-ID` for us; a custom
 * header is impossible from a browser, which is why the server's inclusive
 * replay matters. The stream closes after the terminal event, so the source is
 * closed by this file at that moment: a finished run must not be re-connected
 * to, and an interrupted run is closed by the app after it reads the status.
 */

export const TERMINAL_KINDS = new Set(["run.finished", "run.failed", "run.cancelled"]);

/* Every kind in ``mas.contracts.EVENT_KINDS``, in that order.
 *
 * This is not a filter for the views: ``applyEvent`` has no case for many of
 * these and simply ignores them. It is the client's seq bookkeeping.
 * ``EventSource`` dispatches named events, so a kind with no listener is
 * dropped before ``onFrame`` can advance ``lastSeq``; the next subscribed event
 * then looks like a gap and the app refetches the whole run. A list missing a
 * kind is a false gap every time a run emits it (the computer kinds were
 * missing, and every computer-only stretch refetched the run).
 * ``tests_v2/test_dashboard.py`` pins this list to the contract.
 */
const KINDS = [
  "run.started",
  "run.finished",
  "run.failed",
  "run.cancelled",
  "run.resumed",
  "phase.started",
  "phase.finished",
  "model.request",
  "model.response",
  "model.retry",
  "model.failure",
  "model.skip",
  "tool.call",
  "tool.result",
  "source.captured",
  "source.analysed",
  "source.unanalysed",
  "source.reused",
  "source.cache_missed",
  "source.fetch_retry",
  "cache.bypassed",
  "claim.extracted",
  "follow_up.inherited",
  "follow_up.claims_dropped",
  "claim.reattached",
  "claims.reused",
  "extraction.retried",
  "claim.verdict",
  "claim.conflict",
  "breadth.query",
  "breadth.result",
  "search.fallback",
  "search.provider",
  "search.unavailable",
  "search.health",
  "search.retry",
  "plan.queries",
  "search.shaped_retry",
  "search.shaped_retry.result",
  "answer.delta",
  "answer.final",
  "answer.completeness",
  "build.file",
  "build.check",
  "build.plan",
  "build.review",
  "build.fix",
  "build.finish",
  "progress",
  "computer.capture",
  "computer.decision",
  "action.requested",
  "action.completed",
  "computer.finish",
  "replay.started",
  "replay.finished",
];

export function openRunStream(runId, handlers) {
  const url = `/runs/${encodeURIComponent(runId)}/stream`;
  const source = new EventSource(url);
  let lastSeq = 0;
  let applied = 0;
  let terminal = false;
  let closed = false;

  function close() {
    if (closed) return;
    closed = true;
    source.close();
  }

  function onFrame(message) {
    let event;
    try {
      event = JSON.parse(message.data);
    } catch {
      return;
    }
    const seq = Number(event?.seq ?? message.lastEventId);
    if (!Number.isFinite(seq) || seq <= lastSeq) return;
    if (lastSeq > 0 && seq !== lastSeq + 1) handlers.onGap?.(seq, lastSeq);
    lastSeq = seq;
    applied += 1;
    try {
      handlers.onEvent?.(event);
    } catch (error) {
      // A view bug must not kill the stream; the console gets the reason.
      console.error("dashboard: event handler failed", error); // eslint-disable-line no-console
    }
    if (TERMINAL_KINDS.has(event.kind)) {
      // Phase 39: the app is asked first. A resumed run's trace holds the
      // run.failed that stopped it, and replaying that frame must not close the
      // stream: the run moved on, and its next events are the resume.
      if (handlers.onTerminal?.(event) === "stale") return;
      terminal = true;
      close();
    }
  }

  for (const kind of KINDS) source.addEventListener(kind, onFrame);

  source.onerror = () => {
    if (closed || terminal) return;
    if (source.readyState === EventSource.CLOSED) {
      handlers.onDisconnect?.("closed");
      return;
    }
    // EventSource is about to retry with Last-Event-ID; the app may still need
    // to know, because a run that ended without a terminal frame looks exactly
    // like a dropped connection until you ask the run's status.
    handlers.onDisconnect?.("retrying");
  };

  return {
    close,
    get lastSeq() {
      return lastSeq;
    },
    get events() {
      return applied;
    },
  };
}
