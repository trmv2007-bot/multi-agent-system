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

const KINDS = [
  "run.started",
  "run.finished",
  "run.failed",
  "run.cancelled",
  "phase.started",
  "phase.finished",
  "model.request",
  "model.response",
  "model.retry",
  "model.failure",
  "tool.call",
  "tool.result",
  "source.captured",
  "claim.extracted",
  "claim.verdict",
  "answer.delta",
  "answer.final",
  "build.file",
  "build.check",
  "build.plan",
  "build.review",
  "build.fix",
  "build.finish",
  "progress",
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
      terminal = true;
      close();
      handlers.onTerminal?.(event);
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
