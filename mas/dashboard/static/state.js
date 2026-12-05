/* A tiny store. No framework, no dependency, no diffing: a change replaces one
 * plain object and calls the subscribers once.
 *
 * The run's own history is *not* refetched on an event. Events mutate this
 * object in place through `update()`, and the view reads it. A refetch happens
 * only at a boundary: when a run is selected, and once when it reaches a
 * terminal state (so the ledger's word for a verdict - which a challenge can
 * change - wins over what the stream said).
 */

export function createStore(initial) {
  let state = initial;
  const listeners = new Set();

  function emit() {
    for (const listener of listeners) listener(state);
  }

  return {
    get() {
      return state;
    },
    /** Replace fields. `patch` may be an object or `(state) => object`. */
    set(patch) {
      const next = typeof patch === "function" ? patch(state) : patch;
      if (!next) return state;
      state = { ...state, ...next };
      emit();
      return state;
    },
    update(mutator) {
      mutator(state);
      emit();
      return state;
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

/** A fresh view of one run. Claims are kept by id, in answer order when known. */
export function emptyRun() {
  return {
    id: null,
    mode: "research",
    summary: null,
    state: null,
    computer: null,
    claims: new Map(),
    claimOrder: [],
    sources: [],
    answerText: "",
    answerReason: null,
    answerFinal: false,
    answerShown: false,
    phase: "",
    status: "idle",
    live: false,
    lastSeq: 0,
    events: 0,
    stream: "idle",
    startedAt: null,
    endedAt: null,
    error: null,
    failed: null,
    cancelledBy: null,
    notes: [],
    degraded: false,
    recording: false,
  };
}

export function claimEntry(claimId, text = "", sourceId = "") {
  return {
    claim_id: claimId,
    text,
    source_id: sourceId,
    state: "unvalidated",
    quote: "",
    quote_offset: null,
    source_url: "",
    source_sha256: "",
    cited_in_answer: false,
    answer_span: null,
    verdict: null,
    verdict_count: 0,
    challenged: false,
    checking: true,
  };
}
