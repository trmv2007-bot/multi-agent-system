# Architecture

v2 is one explicit node engine with three graphs on top of it (research, build,
computer), one provider supervisor under all of them, and two append-only
records beside them: the **trace** (what happened, in order) and the **ledger**
(what was claimed, and what was decided about it). The HTTP API and the
dashboard render those records; they do not hold a second copy of the truth.

The design is deliberately small: no graph framework, no agent framework, no
message bus. A node is an object with a `name` and an `async run(state, ctx)`;
a graph is an ordered list of nodes; a run is a JSONL file. Everything else is
an adapter at the edge.

## Module map

| Module | One line |
| --- | --- |
| `mas/contracts.py` | The event contract: the `RunEvent` envelope, one payload model per kind, the verdict enum, and the monotonic ULID. |
| `mas/trace.py` | One fsynced JSONL file per run, one writer under an OS byte lock, torn-tail repair, tolerant reads, a derived SQLite index. |
| `mas/jsonl.py` | The append discipline (`write_line`, `truncate_torn_tail`, `iter_json_lines`) shared by the trace and the ledger. |
| `mas/blobs.py` | Content-addressed text blobs under a run's trace directory, used to replay recorded model replies and prompts. |
| `mas/settings.py` | The one configuration surface: gateway/Ollama/stub, budgets, breaker, concurrency, roles, directories. |
| `mas/supervisor.py` | Every model call: one deadline, transient-only retries, one repair, a per-link circuit breaker, typed failures. |
| `mas/providers/types.py` | The provider boundary: one `Provider` protocol, one `Completion`, one typed `ProviderError`. |
| `mas/providers/openai_compat.py` | The gateway adapter: non-streaming OpenAI-compatible Chat Completions. |
| `mas/providers/ollama.py` | The optional local `/api/chat` adapter, disabled unless configured. |
| `mas/providers/stub.py` | A scripted provider and a scripted web, so a whole run works with no gateway. |
| `mas/providers/faulty.py` | The fault injector the `providers` suite drives: every failure class, deterministic or seeded. |
| `mas/providers/recorded.py` | Replays a recorded run's answers instead of calling a model again. |
| `mas/agents/context.py` | The explicit `AgentContext` every agent function takes, plus the typed-payload parse helper. |
| `mas/agents/extractor.py` | Claim extraction: the model proposes claims and quotes, code re-finds the quote in the snapshot. |
| `mas/agents/validator.py` | Claim validation: one claim, one excerpt, one verdict, with the code-enforced window and the guard. |
| `mas/agents/writer.py` | The writer: supported claims in, a cited answer out, markers and word cap checked by code. |
| `mas/agents/review.py` | The build reviewer: one model call that returns typed findings. |
| `mas/ledger/verify.py` | Quote resolution: whether a quote really occurs in a snapshot, and at what offset. |
| `mas/ledger/models.py` | `Claim`, `VerdictVersion`, `ClaimRecord` and `finalise_verdict`, the one place a `supported` verdict can be produced. |
| `mas/ledger/snapshots.py` | Content-addressed snapshots: the text a verdict is allowed to be checked against, with a re-hash on read. |
| `mas/ledger/store.py` | The run's append-only claim ledger: claims, sequential verdict versions, extraction audits, a summary. |
| `mas/ledger/cache.py` | The source cache: captures indexed by normalised URL, a windowed lookup that re-hashes the object, stats and a reference-safe prune. |
| `mas/ledger/extractions.py` | Reusable extraction records: a claim set addressed by (snapshot sha256, prompt hash, model), verified field by field on read. |
| `mas/ledger/atomic.py` | The one atomic write: temp file, fsync, rename. Used by snapshots and extraction records. |
| `mas/tools/registry.py` | The one seam through which a run touches the world: permissions, validation, timeout, and a `tool.call`/`tool.result` pair. |
| `mas/tools/search.py` | Web search as a registry tool: one query through the DuckDuckGo HTML, DuckDuckGo lite and Mojeek providers (phase 18), with per-provider attempts and, from phase 20, the health memory's ordering. |
| `mas/tools/provider_health.py` | The chain's memory across runs: a provider that challenged inside its cooldown is tried last, never skipped; the file is atomic and a corrupt one is no memory (phase 20). |
| `mas/tools/fetch.py` | Fetch and text extraction (HTML, PDF, JSON, text) with the SSRF guard on every hop. |
| `mas/tools/computer.py` | Eight desktop tools over one guarded backend, with normalised coordinates and typed outcomes. |
| `mas/runtime/state.py` | The typed `RunState` a run carries between nodes, and the counters it reports. |
| `mas/runtime/engine.py` | The explicit runtime: ordered nodes over one persisted state, the SQLite resume index, replay, cancel. |
| `mas/runtime/research.py` | The research graph: plan, gather, extract, validate, write, finish. |
| `mas/runtime/inheritance.py` | What a follow-up may take from its parent: the question's significant terms, the capture inheritance rule, the parent's claim ids to refuse, and the refusals (phase 32). |
| `mas/runtime/queries.py` | The deterministic query shaper: a question in, one to three short queries out, which plan path produced them, and the base/adversarial pair with protected metric and period (phases 19-20). |
| `mas/runtime/contested.py` | A question's two sides: which questions are contested and why, the contrary query built from the plan's own words, each captured claim's side, and the one sentence the answer carries when it has one side (phase 30). |
| `mas/runtime/breadth.py` | The bounded wider search: deterministic selection, a shaped base query and a disagreement variant per claim, at most two fetches, honest non-outcomes. |
| `mas/runtime/doctor.py` | The pre-flight report: gateway, search providers, directories, cache, roles, optional extras (phase 19). |
| `mas/runtime/build.py` | The build graph: plan, draft sections, assemble, deterministic checks, review, fix, finish. |
| `mas/runtime/computer.py` | The computer graph: observe, decide, act, repeat, with the budget and the typed refusals. |
| `mas/runtime/saved.py` | A name for one finished answer: what can be saved, the default title, and the refusals (phase 33). |
| `mas/runtime/export.py` | One answer as one self-contained HTML file: numbered citations, each cited claim's quote, verdict and source, and the run's disclosures, built from the run's state and ledger only (phase 33). |
| `mas/runtime/cli.py` | `mas`: run (and `run --resume`), build, resume, replay, cancel, runs, save, saved, export, cache, doctor. |
| `mas/api/app.py` | The FastAPI app: runs, claims, evidence, trace, SSE, files, actions, voice, the static dashboard. |
| `mas/api/manager.py` | The one process that runs up to two runs at a time, queues, cancels, resumes and serves summaries. |
| `mas/api/sse.py` | SSE framing and inclusive `Last-Event-ID` replay. |
| `mas/api/config.py` | Loopback default, the token rule for a non-loopback bind, body limits. |
| `mas/dashboard/` | One static page and plain ES modules; no build step, no network at page load. |
| `mas/evals/harness.py` | Cases in, declared checks out, pass/fail/unmeasured, committed baselines, exit 0/2/3. |
| `mas/evals/runner.py` | The single entry point: `--list`, `--suite`, `--suite all`, baselines. |
| `mas/evals/suites.py` | Which suites are live, and one line on what each measures. |
| `mas/overlay/` | The optional cursor overlay: pure geometry, a trace-driven observer, a click-through Tk window. |
| `mas/voice.py` | Optional local speech-to-text and speech, guarded imports, 501 without the extra. |

## The run lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant P as Person - CLI or API
    participant E as Engine
    participant N as Node - research, build or computer
    participant S as Supervisor
    participant T as Trace JSONL
    participant L as Ledger
    P->>E: start a run (question / brief / task)
    E->>T: run.started (seq 1)
    loop each node not already completed
        E->>T: phase.started
        N->>S: model call (role, messages, deadline)
        S-->>N: Completion, or a typed SupervisorError
        N->>L: snapshot / claim / verdict (append-only)
        N->>T: model.*, tool.*, source.*, claim.*, answer.*, progress
        E->>T: phase.finished
    end
    E->>T: run.finished / run.failed / run.cancelled (last event)
    T-->>P: CLI table, or SSE frames with id = seq
```

1. **Start.** The CLI or the API creates the run: `run_id` (`run_` + ULID),
   `run.started` with the mode and the input digest (and `allow_computer` when
   the run is a computer run). The engine creates the row in the resume index.
2. **Nodes.** The engine runs the ordered nodes that are not already completed.
   For each one it writes `phase.started`, saves a node row, calls the node, and
   writes `phase.finished` with `ok` and a duration. A node never writes a
   result the engine does not see: its returned state replaces the previous one.
3. **Model calls.** A node never talks to a provider directly. It calls the
   supervisor with a role name; the supervisor picks the role's link chain,
   retries only transient faults, repairs a quality fault once, counts the call
   against the run budget, and writes `model.request` / `model.response` /
   `model.retry` / `model.failure`. A link the breaker removes before any
   attempt (open breaker, exhausted deadline) writes `model.skip` and a
   `LinkRecord` on the run's `model_calls` account, so a two-link chain reduced
   to one never looks like a chain that was configured with one.
4. **World effects.** A node touches the web or the desktop only through the
   registry. The registry checks permissions before validation, writes
   `tool.call` immediately before the callable runs and exactly one
   `tool.result` after it. A denied call leaves the trace untouched.
5. **Evidence.** The research and build graphs persist snapshots, claims and
   verdicts in the ledger before the answer is written. The answer event names
   the claims and sources it used.
6. **End.** Exactly one terminal event closes the run: `run.finished` (with its
   own status word, `ok` or `degraded`, the cause codes behind `degraded` in
   `degraded_causes`, and the per-role chain account in `model_calls`),
   `run.failed` (with the failure kind and the same account) or
   `run.cancelled`. No event may follow it. A trace with no terminal event is an
   open or crashed run, and a reader must present it as running or interrupted.

**A follow-up is a second run over a first run's evidence.** The research graph
reads `RunState.follow_up_of` (or the `--follow-up` argument), resolves the
parent's state, and gathers the parent's captures that still answer the new
question's terms inside the cache policy. The child keeps the parent's capture
ids, so its evidence cites the exact snapshot it read; it never keeps a parent
claim id, never reuses an extraction record, and validates every claim it
cites itself. The parent's ledger and answer are read-only inputs to the
child's plan context, never to its answer.

**Resume** reads the SQLite index for the nodes that committed, reopens the
trace, and continues from the first node that did not. SQLite is the authority
on *what completed*, because a process can die after the node row commits and
before the next event is appended. The trace remains the authority on *what
happened and what was said*. **Replay** rebuilds the state at a chosen node from
the index and re-executes the tail against `RecordedProvider`, so it calls no
model and reaches the same claims and verdicts or reports a mismatch.

## Where the records live, and which one is the truth

| Record | Location | Authority |
| --- | --- | --- |
| **Trace** | `.mas/traces/runs/<run_id>/events.jsonl` | **The run's record.** What happened, in order. The API, dashboard, CLI and evals read it. |
| Trace objects | `.mas/traces/objects/<sha256>.txt` | The exact model replies and prompts named by `text_sha256` / `prompt_sha256`; replay reads them. |
| Thread index | `.mas/traces/index.db` | Derived SQLite index of `(run_id, seq, ts, kind)`. Written after the event line is durable; rebuildable with `rebuild_index()`. Never the truth. |
| **Ledger** | `.mas/ledger/runs/<run_id>/ledger.jsonl` | **The evidence record.** Claims, sequential verdict versions, extraction audits. Append-only; a challenge appends a version. |
| Snapshots | `.mas/ledger/objects/<sha256>.txt` + `.meta.json` | The exact text a verdict may cite, addressed by its own SHA-256; re-hashed on read. |
| Source index | `.mas/ledger/sources.jsonl` | One line per capture: `source_id`, URL, status, hash, extractor. |
| Reuse index | `.mas/ledger/cache.jsonl` | One line per capture, keyed by normalised URL: the address a later run looks itself up by. Written by the snapshot store, so it cannot drift from the source index. |
| Extraction records | `.mas/ledger/extractions/<key>.json` | One immutable record per (snapshot sha256, extractor prompt hash, model): the claims that extraction produced, with `extracted_at`, the raw count and the retry provenance (phase 16). |
| **Resume index** | `.mas/state/runs.db` | SQLite: the latest state per run and one row per executed node. The authority for **resume** (what completed), not for what happened. |
| Build workspace | `.mas/builds/<run_id>/page.html` + `sections/` | The build's files; `build.file` events in the trace are the record of writes. |
| Captures | `.mas/captures/<run_id>/` | A computer run's PNGs; `computer.capture` events name them. |

The rule of thumb: **if it is not in the trace or the ledger, it did not
happen.** The SQLite files are indexes that make resume and lookup fast; the
JSONL files are the records. That is why `runs.db` can be deleted and a crashed
run marked interrupted rather than silently resumed, and why `index.db` has a
rebuild function.

## The event contract's role

`docs/CONTRACTS.md` is the contract every component obeys: the API, the
dashboard, the CLI, the evals and replay. Its job is to make one append-only
file sufficient.

- **One envelope.** `run_id`, `seq`, `ts` (UTC), `kind`, `payload`,
  `schema_version`. Writers validate the payload strictly; readers keep it raw,
  so a trace from a newer build still reads.
- **Gapless `seq`.** Assigned by the single writer under the run's lock and
  fsynced before the next event. SSE uses it as `id:`, clients resume with
  `Last-Event-ID` inclusively and deduplicate by `seq`; `read(since_seq)` is the
  same operation.
- **Closed lifecycle.** First event `run.started`, exactly one terminal event,
  nothing after it. A reader can tell a finished run from a crashed one without
  a separate status field.
- **Forward compatibility.** Unknown kinds survive as `UnknownEvent` with their
  payload and extra fields; writers reject unknown kinds. Adding a kind is a
  deliberate edit to `mas/contracts.py`.
- **No inference from absence.** A claim with no `claim.verdict` event is
  `unvalidated`, never `supported` and never `insufficient_evidence`. The four
  verdict values are the whole vocabulary, and there are no confidence scores.

## The evidence path

```mermaid
flowchart LR
    F[fetch tool] -->|FetchResult text| S[SnapshotStore.put]
    S -->|objects/sha256.txt| O[(content-addressed<br/>snapshot)]
    S -->|source.captured| TR[(trace JSONL)]
    O --> X[extractor: claim + quote]
    X --> Q[find_quote:<br/>re-find in the snapshot]
    Q -->|quote + offset| V[validator<br/>different model family]
    V -->|verdict + evidence quote| G[finalise_verdict:<br/>code guard]
    G -->|guard fail| I[insufficient_evidence<br/>+ reason]
    G -->|quote resolves| L[(ledger.jsonl<br/>version N)]
    I --> L
    L -->|supported claims only| W[writer]
    W -->|markers checked,<br/>word cap applied| A[answer.final]
    A --> TR
```

The two guards are the point. `find_quote` normalises whitespace, quotes,
dashes and zero-width characters, maps the match back to an offset in the
original text, and refuses a quote under 12 characters. `finalise_verdict`
recomputes that offset for the validator's own evidence, refuses a
caller-supplied offset that is wrong, refuses evidence outside the window the
validator was shown, and turns every other outcome into
`insufficient_evidence` with `guard:quote_not_found`, `guard:invalid_output` or
`guard:window`. A `supported` or `contradicted` verdict without a real quote
cannot be constructed.

The writer is the last guard: it resolves every `[c_...]` marker against the
supported set, strips and counts a marker that names anything else, counts the
sentences with no marker, and trims to 220 words at a sentence boundary. The
answer event carries the text, the cited claim IDs and the sources; the API and
the dashboard render those IDs as citation chips that open the claim's verdict
and quote, not as decoration.
