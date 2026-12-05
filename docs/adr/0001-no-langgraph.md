# ADR 0001 — No LangGraph: an explicit node engine

Status: accepted, 2026-12-05. Supersedes the v1 choice of LangGraph for the v2
runtime.

## Context

v1 built five graphs on LangGraph and its checkpointers. The parts of v1 that
mattered in practice were the graph and the checkpointer, and the framework also
brought its own state model, its own streaming, its own persistence and its own
exception surface — a second vocabulary beside the product's own.

v2 needs four things from a runtime:

1. **Replay.** Re-execute a recorded run's nodes without calling a model, and
   compare claims and verdicts to the original.
2. **Resume.** A process can be killed between any two instructions. Resume must
   continue from the first node that did not commit, without duplicating a
   section or re-running a captured source.
3. **Testability.** A node must run in a unit test with fake stores, a scripted
   provider and no framework process.
4. **One branch.** The only real branch in any graph is the supervisor's choice
   of provider link. There is no dynamic fan-out topology: research, build and
   computer are fixed ordered lists.

## Decision

The runtime is an explicit ordered list of nodes (`mas/runtime/engine.py`). A
node is an object with a `name` and `async run(state, ctx) -> NodeResult`. The
engine:

- writes `run.started` (seq 1), then for each node `phase.started`, a SQLite
  node row, the node's `phase.finished` and the state it returned;
- writes exactly one terminal event;
- treats SQLite as the authority on *what completed* for resume, and the trace
  as the record of *what happened*;
- replays by rebuilding the state at a chosen node from the index and running
  the tail against `RecordedProvider`.

Branching lives in `mas/supervisor.py`. Concurrency that a node genuinely needs
(research validation) is a `ThreadPoolExecutor` inside that node, bounded by
`ctx.concurrency`; the engine itself runs one node at a time.

## Consequences

- **Good:** replay and resume are ordinary code with ordinary tests. A node can
  be tested alone. The trace format is the product's own contract, not a
  framework's. There is no checkpoint schema to migrate and no LangGraph,
  LangChain or LangSmith dependency in v2.
- **Cost:** we own the node lock, the state rows, the torn-tail repair and the
  crash story (about a thousand lines including tests). A new graph must be an
  ordered list; a genuinely dynamic topology would need a new engine feature.
- **Constraint accepted:** a run is one process at a time. A second writer gets
  `TraceLockedError`, and the API is one manager with a queue, not a worker
  fleet.

## Alternatives considered

- Keep LangGraph for v2 and write replay on top of it: rejected because the
  parts we need (recorded responses, node rows, exact resume) are outside its
  model, and the parts it gives (streaming, checkpointers) duplicate what the
  trace and SSE already do.
- A general DAG scheduler: rejected as unused complexity. Every graph today is
  a list.
