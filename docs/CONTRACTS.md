# v2 contracts

Status: phase 0, 2026-12-04. Fixed before the API and dashboard exist so neither
can drift from the trace later.

The trace is the record of a run. The API serves it, the dashboard renders it and
the eval suite asserts on it. Anything that happened in a run and is not in the
trace did not happen as far as v2 is concerned.

Code: `mas/contracts.py` (events), `mas/trace.py` (storage, locking, recovery),
`mas/providers/types.py` (the provider boundary).

## 1. Event envelope

Every event is one JSON object on one line:

| field | type | rule |
| --- | --- | --- |
| `run_id` | string | `run_` + 26-character ULID |
| `seq` | integer | 1-based, gapless, assigned by the run's single writer |
| `ts` | string | UTC ISO-8601, `YYYY-MM-DDTHH:MM:SS.ffffffZ` |
| `kind` | string | one of the kinds in section 3 |
| `payload` | object | the kind's fields, exactly as declared |
| `schema_version` | integer | `1` for this contract |

IDs are ULIDs: 48-bit millisecond timestamp plus 80 bits of randomness in
Crockford base32 (26 characters). The generator is monotonic per process, so
IDs created in the same millisecond still sort in creation order. Source IDs are
`s_` + ULID and claim IDs are `c_` + ULID.

Writers validate the payload against the kind's model and reject unknown or
missing fields. Readers keep the payload as a raw object, so a trace written by
a newer build still reads here (section 8).

## 2. Run lifecycle

1. `run.started` is always the first event and always has `seq` 1.
2. Zero or more `phase.*`, `model.*`, `tool.*`, `source.*`, `claim.*`,
   `answer.*`, `build.*` and `progress` events follow.
3. Exactly one terminal event ends **an attempt**: `run.finished`, `run.failed`
   or `run.cancelled`. A resumed run (phase 39) appends a `run.resumed` event
   and more work after the failure that stopped it, so the run can hold more
   than one terminal event; the last one is the run's end and the state row is
   what says the run is over. Nothing else may follow a terminal event.

A trace with no terminal event is an open or crashed run. A reader must present
it as running or interrupted, never as a success.

The API adds two *state* statuses (not trace kinds, so `schema_version` does not
move): `queued` for a run the API has created but not started, and `interrupted`
for a run no live writer holds and no terminal event closed. Section 15.

## 3. Event kinds

| kind | payload fields | meaning |
| --- | --- | --- |
| `run.started` | `mode`, `input_digest`, `allow_computer?` | A run was created. `input_digest` is the SHA-256 of the input. `allow_computer` (additive, default false) is the permission the run was created with. |
| `run.finished` | `status`, `duration_ms`, `cost_usd?`, `degraded_causes?`, `model_calls?` | The run completed. `status` is the run's own word for it (`ok`, `degraded`, ...); `degraded_causes` (additive, phase 22) names each cause code; `model_calls` (additive, phase 23) is the same per-role chain account the CLI prints, empty when every first link answered. |
| `run.failed` | `kind`, `message`, `model_calls?` | The run ended in a typed failure. `kind` is the failure taxonomy value; `model_calls` (additive, phase 23) says which role, which links, which error class and whether a link was retried, so an empty run is never silent. |
| `run.cancelled` | `by` | A person or the supervisor cancelled the run. |
| `run.resumed` | `from_node`, `status_before`, `attempt`, `completed` | A run continued after a stop (phase 39). `from_node` is the first node with no completed row, `status_before` is what the run was when the resume was accepted, `attempt` counts resumes on this run, and `completed` lists the nodes that were not re-run. |
| `phase.started` | `phase` | A named phase began. |
| `phase.finished` | `phase`, `ok`, `duration_ms` | That phase ended. |
| `model.request` | `role`, `provider`, `model`, `attempt`, `prompt_tokens_est` | One attempt is about to be sent. |
| `model.response` | `role`, `provider`, `model`, `attempt`, `latency_ms`, `prompt_tokens`, `completion_tokens`, `cost_usd?`, `outcome`, `text_sha256?`, `prompt_sha256?` | A usable answer arrived. `outcome` is `ok` or `repaired` (a JSON repair attempt produced it). `text_sha256` addresses the reply text under `<trace_dir>/objects/<sha256>.txt`; `prompt_sha256` addresses the messages that produced it. Both are additive: a reader that ignores them loses replay, not comprehension. |
| `model.retry` | `role`, `provider`, `model`, `attempt`, `kind`, `delay_ms` | Attempt `attempt` failed with `kind`; the supervisor will wait `delay_ms` and try again. |
| `model.failure` | `role`, `provider`, `model`, `kind`, `attempts`, `fell_back_to?` | This provider/model link is exhausted. `attempts` counts attempts made on the link; `fell_back_to` names the next link (`provider`, or `provider:model` when the next link is the same provider with a different model), or is null. |
| `model.skip` | `role`, `provider`, `model`, `kind`, `reason`, `fell_back_to?` | Additive in phase 23. The breaker removed this link from the call before any attempt was made; `kind` is the last failure the breaker saw and `reason` is `circuit open for provider:model`. This is the event Q4 could not show: a two-link chain had been reduced to one. |
| `tool.call` | `tool`, `effect`, `args_digest` | A tool is about to run. `effect` is its side-effect class; `args_digest` is the SHA-256 of the arguments. |
| `tool.result` | `tool`, `ok`, `duration_ms`, `bytes` | The tool returned. `bytes` is the size of its serialised result. |
| `source.captured` | `source_id`, `url`, `status`, `sha256`, `bytes` | A fetch was persisted as an immutable snapshot. `sha256` addresses the stored text. |
| `source.reused` | `url`, `sha256`, `age_s`, `source_id`, `inherited_from?` | A run took a page from the source cache instead of the network (phase 15). `age_s` is the capture's age at reuse, `source_id` names the earlier capture — the one this run's claims will cite. `inherited_from` (additive, phase 32) is the parent run whose capture a follow-up inherited; empty on an ordinary cache reuse. |
| `source.cache_missed` | `url`, `reason`, `age_s?` | The cache had a record for that URL and could not use it: `stale` (outside the window), `corrupt` (the object no longer hashes to its address) or `missing` (the object is gone). A URL the cache never saw is not announced. Additive. |
| `cache.bypassed` | `reason`, `max_age_s` | The run refused the cache on purpose (`reason` is `fresh`). Written once per run, by gather, before its first fetch. Additive. |
| `claim.extracted` | `claim_id`, `text`, `source_id`, `reused?` | A claim was extracted from a source. `reused` (additive, default false) is true when this run read it from an extraction record rather than a model call (phase 16). |
| `follow_up.inherited` | `parent_run_id`, `considered`, `matched`, `reused`, `fetched`, `overflow`, `skips` | What one follow-up took from its parent (phase 32). `reused` parent captures contained the new question's terms and passed the cache policy; `fetched` is what gather captured itself by the time it emitted (the state report's final `fetched` also counts the wider search's pages, because the partition is over every captured page); `skips` counts the parent captures it did not reuse by reason (`not_relevant`, `stale`, `unreadable`, `missing`, `corrupt`, `challenge`, `already_held`, `no_terms`, `cache_off`), and `overflow` counts matched captures past the inheritance cap. Emitted by gather once its own fetches are known. The finish report repeats the final partition. Additive. |
| `follow_up.claims_dropped` | `parent_run_id`, `source_id`, `count` | A follow-up extracted claims from an inherited capture and refused `count` of them because the parent already held those exact claim ids (phase 32). The refused claims never enter the child's ledger and can never be cited. Additive. |
| `claims.reused` | `source_id`, `sha256`, `count`, `extracted_at`, `model`, `prompt_hash?`, `retried?` | This run read a source's claim set from an earlier extraction instead of asking the model (phase 16). `sha256` is the snapshot, `count` the claims recorded against this run, and `extracted_at`/`model` the provenance the evidence shows. `retried` says the reused extraction itself needed the coverage floor. Additive. |
| `extraction.retried` | `source_id`, `sha256`, `reason`, `chars`, `requested?` | A zero-claim extraction over a long document was retried once with the stricter instruction (phase 16). `reason` is `zero_claims`; one retry, then the result is accepted. Additive. |
| `claim.verdict` | `claim_id`, `verdict`, `reason`, `validator_model`, `evidence_quote?`, `quote_offset?`, `method?` | A validator graded the claim. `quote_offset` is the character offset of the quote in the captured snapshot. `method` (additive, defaults to `model`) is one of `model`, `guard:quote_not_found`, `guard:invalid_output`, `guard:window`; a reader that ignores it reads a windowed verdict as a full one. |
| `claim.conflict` | `group_id`, `kind`, `claim_ids`, `sources`, `values`, `displays`, `subject`, `metric`, `period`, `relative_difference`, `tolerance` | Two or more supported claims that cannot all be true as written. Additive in phase 9. `kind` is `value_mismatch`, `cross_measure` or (phase 10) `qualitative_contradiction`; the payload names both sides and carries no winner. A qualitative group's `values` carry the two guarded quotes as displays and `0.0` as numbers; its `judgement` lives on the record in the run state, not in the event. |
| `breadth.query` | `query`, `claim_id` | One query the bounded wider search issued, and the uncorroborated claim it was built from. Additive in phase 11. |
| `breadth.result` | `found`, `fetched`, `skipped_reason` | What the wider search found after dedupe, how many pages it captured, and why it stopped early (empty when it ran to its own end). Additive in phase 11; `found=0` and `fetched=0` are honest outcomes, not failures. |
| `search.fallback` | `query`, `from_provider`, `to_provider`, `reason`, `detail` | The chain rotated: `from_provider` refused or failed with `reason` (`challenged`, `empty`, `http_error`, `error`), so `to_provider` was tried. One event per rotation. Additive in phase 18. |
| `search.provider` | `query`, `provider`, `state`, `results`, `rotated`, `attempts` | One query's chain result. `provider` served it (empty when every provider failed), `state` is `ok`, `no_results` or `search_unavailable`, and `attempts` is the full per-provider audit. Additive in phase 18. |
| `search.unavailable` | `query`, `providers`, `reasons` | Every provider failed for this query. `reasons` names each provider's reason, so a trace reader can tell a block from an empty result set. Additive in phase 18. |
| `search.retry` | `query`, `backoff_s`, `providers`, `reasons` | The whole chain is about to be tried once more, after a recorded backoff, because the run's budget allowed it. Additive in phase 18. |
| `plan.queries` | `question`, `path`, `queries`, `planned`, `failure`, `contested`, `reason`, `contrary`, `displaced` | What the plan node decided to search, and which path produced it: `planned` (the model's own queries, all inside the budget), `shaped_after_plan_failure` (the call failed or returned nothing) or `shaped_for_budget` (a planned query was too long). Additive in phase 19. Phase 30 adds the question's shape: `contested`, the plan's `reason` for it, the `contrary` query and the planned query it `displaced`. |
| `search.shaped_retry` | `query`, `shaped_query`, `backoff_s`, `providers`, `reasons` | A blocked planned query is about to be retried as the shaper's short query, which is a different query, not the same sentence twice. Additive in phase 19. |
| `search.shaped_retry.result` | `query`, `provider`, `state`, `results` | What the shaped retry itself returned. Additive in phase 19. |
| `answer.delta` | `text` | A streaming chunk of the answer. |
| `answer.final` | `text`, `claims`, `sources` | The answer, with the IDs of the claims and sources it uses. |
| `answer.completeness` | `conclusion`, `cited`, `uncited`, `conflict_sentences`, `single_source`, `unresolved`, `appended`, `numeric_checked`, `numeric_violations`, `numeric_repairs`, `numeric_stripped`, `relation_checked`, `relation_violations`, `relation_repairs`, `relation_stripped`, `period_repairs`, `period_flag_count`, `period_repair_attempted` | How complete the answer is, decided in code (phase 14). `conclusion` is `resolved`, `unresolved` or empty when no disagreement was detected; `single_source` and `unresolved` carry claim and group IDs, and `appended` carries the lines code added verbatim. The numeric fields are phase 22's, the relation fields phase 31's, and the period fields phase 26's: flags left in the final answer, sentences the one repair rewrote, and whether it was called. |
| `build.file` | `path`, `change`, `bytes`, `diff?` | A file was written by build mode. `change` is `created` or `modified`; `diff` (additive, phase 35) names the workspace's `changes.diff` receipt when a replaced file's before/after was appended, and is absent for a created file. |
| `build.check` | `name`, `ok`, `excerpt?`, `status?`, `reason?` | A deterministic check ran over a build. `status` is `passed`, `failed` or `skipped` (additive; absent means pass/fail by `ok`). A skipped check never counts as a pass. |
| `build.plan` | `title`, `sections` | The planned page. Each section is `{name, heading, brief}`, ordered, at most eight. |
| `build.review` | `round`, `findings` | One review round. Each finding is `{section, line?, severity, issue, suggested_fix}`. |
| `build.fix` | `round`, `section`, `issue`, `ok`, `detail?` | The fix node applied (or refused) one blocking finding. |
| `build.finish` | `rounds`, `remaining`, `checks_ok`, `not_checked?` | The last round's unresolved blocking findings and whether the checks all ran and passed. `not_checked` (additive, phase 35) names the checks that were skipped; a non-empty list means `checks_ok=false`. Emitted before the terminal event. |
| `progress` | `phase`, `done`, `total`, `label` | Coarse progress for a UI. Never the source of truth for a verdict. |
| `computer.capture` | `name`, `left?`, `top?`, `width`, `height`, `bytes`, `sha256?`, `focused?`, `windows?` | A screenshot was taken. `name` is a file name inside `<capture_dir>/<run_id>/`, never a path. `left`/`top` (additive, default 0) are the virtual desktop's origin: `left + round(x*(width-1))` maps an `action.requested` point back to its pixel. |
| `computer.decision` | `observation`, `done`, `summary?`, `actions`, `ok?`, `reason?` | One model decision. `ok=false` means code refused it before any action; `reason` is the typed refusal. |
| `action.requested` | `index`, `action`, `target?`, `x?`, `y?`, `capture_width?`, `capture_height?` | One desktop action is about to run. `index` is 1-based across the run. |
| `action.completed` | `index`, `action`, `target?`, `ok`, `outcome`, `error?`, `duration_ms?` | Its outcome: `ok`, `refused`, `unsupported` or `failed`. |
| `computer.finish` | `reason`, `actions`, `budget`, `done?`, `detail?` | Why the loop stopped, and what it spent. Emitted before the terminal event. |
| `replay.started` | `original_run_id`, `start_node`, `responses` | A replay run began from `start_node`, with `responses` recorded answers at its disposal. |
| `replay.finished` | `original_run_id`, `ok`, `status`, `claims_total`, `claims_matched`, `verdicts_total`, `verdicts_matched`, `duration_ms`, `detail?` | The comparison is done. `status` is `matched`, `mismatched` or `failed`. Emitted before the replay run's terminal event, because the terminal event must be last. |

The `kind` inside a `run.failed`, `model.retry` or `model.failure` payload is the
failure kind, not the event kind. The two namespaces are separate.

`attempt` starts at 1 and identifies one send. A retry keeps the same `role` and
`model` and increments `attempt`.

## 4. Ordering and `seq`

* The first event of a run has `seq` 1.
* Every later event has exactly `seq - 1` of its predecessor. No gaps, no
  duplicates, no reordering.
* The writer assigns `seq` immediately before writing the line, under the run's
  writer lock.
* A line with `seq` N is flushed and fsynced before the writer starts event
  N+1. A trace read from disk is therefore a prefix of the true history: it may
  be missing its tail, and it can never contain a later event before an earlier
  one.
* `TraceStore.last_seq(run_id)` returns the last good `seq` in the file, and
  `read(run_id, since_seq)` yields every complete event with a greater `seq`.

`seq` is the identity used by SSE (`id:`), by clients resuming a stream and by
`read()`. It is not a timestamp and must not be compared across runs.

## 5. Crash safety

Windows, one user, and the process can be killed between any two instructions.

* One JSONL file per run: `<base>/runs/<run_id>/events.jsonl`.
* One writer per run, enforced by an OS-level byte lock on
  `<base>/runs/<run_id>/writer.lock`. A second writer gets `TraceLockedError`
  and writes nothing. The lock belongs to the open file handle, so a killed
  process releases it; there is no stale lock to clear by hand.
* Every append does one `write`, then `flush`, then `fsync`. When `append()`
  returns, the event is on disk.
* Opening a writer scans to the last complete event and truncates any torn final
  line before appending. Without that step the next append would glue itself
  onto the fragment and the recovery would lose two events instead of one.
* Reading never raises on damage at the tail. It returns every complete event
  before the damage and stops. `last_seq()` reports the last good `seq`.
* `<base>/index.db` is a derived SQLite index of `(run_id, seq, ts, kind)`. The
  index row is written after the event line is durable, so the index can lag the
  file but never lead it. `TraceStore.rebuild_index()` reconstructs it from the
  files when needed. The file is the truth; the index is a lookup.

## 6. SSE framing

The phase-4 API streams a run's events as Server-Sent Events. The contract:

* Every frame carries an `id:` line. Its value is the event's `seq`, as a
  decimal integer. A frame without `id:` is a contract violation.
* `event:` is the event `kind`, so `EventSource`-based clients can listen by
  kind as well as parse the data.
* `data:` is the complete `RunEvent` JSON object, one frame per event, with no
  transformation.
* A blank line ends each frame.

```
id: 42
event: model.response
data: {"run_id":"run_01M90...","seq":42,"ts":"2026-12-04T14:44:24.123456Z","kind":"model.response","payload":{"role":"writer","provider":"gateway","model":"gpt-x","attempt":2,"latency_ms":850,"prompt_tokens":120,"completion_tokens":40,"cost_usd":0.001,"outcome":"ok"},"schema_version":1}

```

Reconnection:

* A client that reconnects sends `Last-Event-ID: <seq>`.
* The server replays from that `seq` **inclusive**: the event with that `seq` is
  sent again, then everything after it. This is deliberate at-least-once
  delivery: a duplicate is recoverable, a gap is not.
* Clients must deduplicate by `seq`. Applying an event twice must be idempotent
  for every kind in this contract.
* The inclusive replay matches `read(run_id, since_seq=last_event_id - 1)`,
  since `read` is exclusive.
* When the run has already finished, the server sends every remaining frame and
  then closes the stream. There is no synthetic end frame: the terminal event
  (`run.finished`, `run.failed` or `run.cancelled`) is the end of the stream,
  unless the run's state is no longer terminal - a resumed run keeps its stream
  open across the `run.failed` that stopped it (phase 39).
* If `Last-Event-ID` is missing, the server starts at `seq` 1.

The API must set `Cache-Control: no-cache` and disable proxy buffering on the
stream. A heartbeat comment (`: keepalive`) may be sent between events; it
carries no `id:` and must not be counted as an event.

## 7. Claim verdicts

The only verdict values are:

| verdict | meaning |
| --- | --- |
| `supported` | The cited snapshot contains the claim at the recorded offsets. |
| `contradicted` | The cited snapshot says the opposite. |
| `insufficient_evidence` | The snapshot does not settle the claim either way. |
| `ambiguous` | The snapshot can be read both ways. |

There are no confidence scores. A score invites the reader to trust a number
instead of the evidence.

**A claim verdict is never inferred from the absence of an event.** If a claim
has no `claim.verdict` event, its state is `unvalidated`. It is not
`insufficient_evidence`, it is not `supported` and it is not a silent pass. The
API and dashboard must render the absence explicitly. `insufficient_evidence`
exists as a value precisely because it has to be asserted by a validator that
looked and could not settle the claim.

A challenge appends a new `claim.verdict` event for the same `claim_id`; it
never edits or deletes an earlier verdict. The latest verdict for a claim is the
highest-`seq` event for that `claim_id`. Earlier verdicts remain readable as
history.

A **post-run** challenge, which is the only kind the API allows, is an append to
the ledger and not to the trace. The run is terminal by then, and section 2
forbids an event after the terminal one; the ledger is the append-only evidence
record, so the new version is durable and readable there. A challenge during a
live run is refused (409) because it would race the run's own ledger writer.

## 8. Forward compatibility

* **Unknown kinds are preserved.** A kind this build does not know is read as
  `UnknownEvent`: `kind` and the raw `payload` survive, extra top-level fields
  survive, and re-serialising reproduces the input. A reader never raises on an
  unknown kind and never drops it.
* **Writers reject unknown kinds.** Adding a kind is a deliberate edit to
  `mas/contracts.py`, not something a caller can invent at runtime.
* **Payloads are strict on write and opaque on read.** A reader does not
  validate a known kind's payload until something asks it to
  (`typed_payload()`), so a newer payload with extra fields still reads.
* **Breaking a payload shape bumps `schema_version`.** Additive fields do not.
  A reader must accept every `schema_version` it has seen and treat a higher
  one as "preserve, do not interpret".
* Deleting or renaming an event kind is a contract break, not an additive
  change.

## 9. `summarize()`

`TraceStore.summarize(run_id)` derives, from the JSONL file (not the index):

| field | derivation |
| --- | --- |
| `attempts` | count of `model.request` events |
| `responses` | count of `model.response` events |
| `retries_by_kind` | `model.retry` grouped by payload `kind` |
| `failures_by_kind` | `model.failure` grouped by payload `kind` |
| `prompt_tokens`, `completion_tokens`, `total_tokens` | summed from `model.response` |
| `cost_usd` | summed from `model.response.cost_usd`; `reported_cost_usd` carries `run.finished.cost_usd` when present |
| `wall_ms` | last event `ts` minus first event `ts` |
| `reported_duration_ms` | `run.finished.duration_ms` when present |
| `status` | the last terminal event's status, else `running` |
| `seq_gaps` | number of places where `seq` is not exactly previous + 1 |

A non-zero `seq_gaps` means the file was edited or corrupted; the run is not
trustworthy for eval purposes.

## 10. Provider boundary

Every model call goes through `Provider.complete` and returns a `Completion`
(`text`, `model`, `prompt_tokens`, `completion_tokens`, `finish_reason`,
`reasoning`, `raw`). Failures raise `ProviderError` with a `kind`:

* availability: `rate_limit`, `timeout`, `network`, `server_error` — retryable;
* quality: `empty`, `reasoning_only`, `invalid_json`, `truncated` — the adapter
  returns a completion that the supervisor must detect and repair, exactly as
  the real gateway returns a 200 with unusable content;
* terminal: `context_overflow`, `auth`.

`text=None` with a populated `reasoning` is a real gateway response
(`reasoning_only`), not an empty answer. `text=""` is `empty`. They are
different failures and must not be collapsed.

## 11. Supervisor

`mas/supervisor.py` is the only place that sleeps, retries or gives up. A
caller asks for a role and gets a `SupervisorResult` or a `SupervisorError`;
there is no third outcome and no partial answer.

* **One budget per run.** `RunBudget` carries the wall deadline and the attempt
  budget. Pass the same object to every call in a run; `remaining_s()` is the
  only clock the retry policy reads, so no backoff, sleep or request timeout
  can outlast the deadline.
* **A later phase can hold part of that clock (phase 29).** `RunBudget.hold()`
  takes a slice out of reach of the calls running now; `remaining_s()` reports
  what they may spend and `gross_remaining_s()` is the run's own clock.
  `release_hold()` gives the slice back when its phase starts. The research
  graph holds the writer's slice (180 s by default, capped at a third of the
  deadline and at half of what is left) from extract onward, so two 90 s extract
  retries cannot leave the writer 2.5 s.
* **Transient faults retry the same link.** `rate_limit`, `timeout`, `network`
  and `server_error` back off 0.5 s doubling with 0–25 % jitter, capped at the
  provider's `Retry-After` and at what remains of the deadline.
* **Terminal faults move on.** `auth` and `context_overflow` are called once per
  link. A gateway that answers `404` for a model id is in this class: retrying
  an unknown model can only waste the budget.
* **Quality faults are repaired once, not retried.** `empty`,
  `reasoning_only`, `invalid_json` and `truncated` spend at most one call on the
  `repair` role, with the original prompt, the parse error and the schema.
  Deterministic cleanup (fences, trailing commas, single-quoted keys, a BOM,
  prose around the value) happens first and is recorded as `ok`, never as
  `repaired`.
* **The breaker counts availability only.** Three consecutive transient
  failures open a `(provider, model)` link for the cooldown; the next call is a
  single half-open probe and a success closes it. A quality fault is proof the
  provider is up and resets the count.
* **Skipped links are recorded as `model.skip` (phase 23).** An open breaker or
  an exhausted deadline means no attempt was made, and `model.request` is
  written only before a real attempt. Until phase 23 the skip existed only in
  `Supervisor.health().skipped_open`, which is why Q4's trace could not show that
  validate's first link was gone. The event names the role, the link, the
  breaker's last kind and where the chain went next; the same skip is a
  `LinkRecord` on the run's `model_calls` account.
* **The default route is the gateway.** `pooled-model` is the first link of the
  heavy roles and `pooled-deepseek` the second and the first link for `repair`
  and `classify`. No local model is in a default chain and the Ollama adapter is
  disabled unless `MAS_OLLAMA_ENABLED=true`.

## 12. Tools, fetching and source snapshots

A run may touch the world only through `mas.tools.registry.Registry`. The
registry is the seam where a function call becomes an auditable event, and the
place where phase 7 will put the per-run permission UI.

**A tool** is `Tool(name, fn, description, input_model, effect, timeout_s)`.
`fn` receives one keyword argument per field of `input_model`, which must set
`extra="forbid"` — a misspelled field has to fail, not be dropped. `effect` is
`read`, `write` or `external`; the default policy allows only `read`.

**A call** is `registry.call(name, payload, *, trace=None, run_id=None,
permissions=None)`. The order is fixed:

1. the tool is resolved (`invalid_input` when it is unknown);
2. the permissions policy runs on the raw payload (`denied`), before validation,
   so a refusal does not reveal which shapes the tool would accept;
3. the payload is validated (`invalid_input`);
4. `tool.call` is written — `tool`, `effect`, `args_digest`, never the arguments;
5. the callable runs in a worker thread, bounded by `timeout_s`;
6. `tool.result` is written — `tool`, `ok`, `duration_ms`, `bytes`;
7. the value is returned, or a `ToolError` is raised.

Two invariants follow, and a trace reader may rely on them: **`tool.call` is
written only when the callable is about to run**, so a denied or invalid call
leaves the trace untouched; and **every `tool.call` is followed by exactly one
`tool.result`**, with `ok=false, bytes=0` when the call timed out or raised.

`ToolError.kind` is the whole taxonomy: `invalid_input`, `timeout`, `denied`,
`failed`. A tool's own exception is chained and re-raised as `failed`; it never
escapes as a bare traceback. A timeout abandons the worker thread (it is a
daemon) rather than cancelling it — a sync callable cannot be interrupted
portably.

**`fetch`** is `mas.tools.fetch.fetch(url, *, max_bytes=5_000_000,
timeout_s=20, allow_private=False) -> FetchResult`, registered as the `fetch`
tool with `effect="external"` and a 25 s registry timeout. It is `external`, so
the default policy refuses it and the research phase must grant it explicitly.

`FetchResult` is frozen and carries `url`, `final_url`, `status`,
`content_type`, `fetched_at` (UTC, serialised with `Z`), `body_sha256` (the
bytes actually read, after truncation), `text`, `text_chars`,
`extractor_version`, `extractor_ok`, `warnings`. `text_chars` must equal
`len(text)`; the model refuses to be constructed otherwise.

**An HTTP response is never an exception.** 404, 500, an empty body, an
encrypted PDF and a binary blob all come back as a `FetchResult` with `status`,
`extractor_ok` and `warnings` set. Only transport failures raise `FetchError`,
with `kind` in `invalid_url`, `blocked_address`, `dns`, `connection`, `tls`,
`timeout`, `too_many_redirects`, `transport`.

Extractor versions: `lxml-main-v1` (article, then main, then body; script,
style, noscript, svg, iframe, nav, footer, aside and form are dropped; one block
element becomes one paragraph), `pypdf-v1` (page by page; encrypted or broken is
`extractor_ok=false` with a warning), `json-v1` (pretty-printed), `text-v1`, and
`none-v1` for a body that could not be read as text.

The SSRF guard runs before the request and again on every redirect hop.
Loopback, RFC1918, CGNAT, link-local, reserved, multicast and cloud-metadata
addresses are refused both as literals and as every DNS answer for the name;
`allow_private=True` is the explicit opt-in and only tests and evals use it. The
check is at resolution time, not connect time, so a rebinding DNS server is out
of scope.

**A snapshot** is `mas.ledger.snapshots.SnapshotStore(ledger_dir, *,
trace=None, run_id=None)` over one ledger directory:

```
objects/<sha256>.txt         the extracted text, UTF-8, never rewritten
objects/<sha256>.meta.json   url, final_url, status, content_type, fetched_at,
                             extractor_version, bytes, text_chars,
                             extractor_ok, warnings, title
sources.jsonl                one line per capture, append-only
```

`sha256` addresses the **stored text**, not the response body.
`put(fetch_result)` writes a temp file in the objects directory, fsyncs it and
renames it into place, and never replaces an existing object; it returns
`Snapshot(source_id, sha256, text_path, chars)`. The `source_id` is the capture's
identity, and it is returned because a claim has to name the source it came from;
reading it back from the index tail would race the next capture. `get(sha256)` re-hashes what it reads and
raises `SnapshotCorruptError` rather than returning text that is not the text
the address names. `sources.jsonl` gets one line per capture with `source_id`
(`s_<ulid>`), `url`, `final_url`, `sha256`, `fetched_at`, `status` and
`extractor_version` — the same text captured twice is one object and two
captures. `put` emits `source.captured` with `source_id`, `url`, `status`,
`sha256` and `bytes` (the size of the stored text).

**The source cache (phase 15).** `mas.ledger.cache.SourceCache(ledger_dir)` is
an index over the same ledger directory, in `cache.jsonl`:

```
cache.jsonl   one line per capture, keyed by the normalised URL:
              url, requested_url, final_url, source_id, sha256, fetched_at,
              status, content_type, extractor_version, title, chars
```

It is written by `SnapshotStore.put` and nowhere else, under the same lock as
`sources.jsonl`, so the two indexes cannot drift: every capture is reusable and
every reusable line is a capture. An entry is written only for a response a run
may reuse — status below 400, non-empty text, `extractor_ok` — so a 403 is never
indexed and the next run asks again.

`normalise_url(url)` is the key: case in the scheme and host, a leading `www.`,
a default port, a trailing slash, a fragment and the tracking parameters
(`utm_*`, `gclid`, `fbclid`, `ref`, `ref_src`, `mc_cid`, `mc_eid`, `source`) do
not make a second page; a meaningful query parameter does.

`lookup(url, *, max_age_s)` returns the newest capture of that URL when it is
inside the window **and its object still verifies**; a missing object or one
that does not hash to its address is a miss, so a damaged disk can never become
a quotation. `lookup_detail` also returns the reason (`not_indexed`, `stale`,
`missing`, `corrupt`) for the trace. `stats()` reports objects, bytes, the
capture range and the index entries with no object.

`prune(older_than_days, *, dry_run=True, referenced=None)` deletes an object only
when every capture naming it is older than the cutoff **and** no claim in any
run's ledger cites it; `ledger_references(ledger_dir)` is that set, read from
the claim lines. It is a dry run unless asked, because deleting evidence is
irreversible.

`put` also repairs: an object that exists but no longer hashes to its address is
rewritten from the bytes in hand, because the alternative is that a re-fetch of
the same page produces the same address, is never stored, and every later read
of that capture fails.

**Threading the trace.** Both the registry and the snapshot store take `trace`
and `run_id` as optional keyword arguments (the store also accepts them at
construction, as the defaults for every put). A `trace` is anything with
`TraceStore.append`'s signature; without one the work still happens and no
events are written. A run gets its ledger directory from `settings.ledger_dir`;
one ledger serves many runs, which is why the store takes the run id per put as
an override.

**Dependencies.** v2 imports pydantic, pydantic-settings, httpx, lxml and pypdf,
and nothing else outside the standard library. The v2 CI job installs exactly
that list.

## 13. Claims, verdicts and the quote guard

Phase 2b owns the half of the evidence pipeline that decides whether the system
can be trusted: what a source is said to assert, and whether it really does.

**The verdict policy.** There are four verdicts and no confidence score:
`supported`, `contradicted`, `insufficient_evidence`, `ambiguous`. A verdict is
never inferred from the absence of an event; a claim with no verdict is
`unvalidated`. The distinction a reader can predict:

* `supported` — the source states the claim, including its quantity, date,
  entity and scope.
* `contradicted` — the source states a mutually incompatible value, or the
  opposite, for what is recognisably the same metric, entity, period and scope.
  A different number is a contradiction only when the comparison can actually be
  made; "same metric, different period" is not automatically a contradiction.
* `insufficient_evidence` — the source does not address the claim, or the
  comparison cannot be made because entity, period, scope or measure differ in a
  way the excerpt cannot align.
* `ambiguous` — the source itself reads both ways, or conflicts internally and
  the excerpt cannot resolve it.

**The quote guard is code, not a request in a prompt.** `mas/ledger/verify.py`
decides whether a quote exists in a snapshot; `mas/ledger/models.py` is the only
place that can build a verdict with `method="model"`. The rules:

* Every claim and every verdict carries a verbatim quote and the offset where it
  starts in the captured text, so a UI can highlight it and a later challenge can
  re-check it.
* Matching is whitespace-normalised and case-sensitive. Runs of whitespace
  (including tabs, newlines and non-breaking spaces) collapse to one space;
  typographic quotes, en/em dashes and the ellipsis normalise to ASCII;
  zero-width characters are dropped. Everything else must match exactly.
* A match maps back to an offset in the **original** text, not in the normalised
  string, because that offset is what is stored and displayed.
* A quote under 12 characters is refused (`QuoteTooShortError`) rather than
  reported as missing: it is too weak to be evidence, and the caller has to be
  able to say which of the two happened.
* A quote that only occurs inside a longer word is not a match. `increase` in
  `increases` is a paraphrase, and the guard says so.
* `supported` and `contradicted` without a quote become `insufficient_evidence`;
  a quote that is not in the snapshot becomes `insufficient_evidence` with
  `method="guard:quote_not_found"`; an unknown verdict, a missing reason or a
  quote already outside the visible window becomes `insufficient_evidence` with
  `method="guard:invalid_output"`. The record's constructor refuses to hold a
  rejecting guard with a real verdict, or a real verdict without evidence.
* `LedgerStore.add_claim` re-proves the quote against the snapshot before it
  writes, so a claim cannot enter the ledger with an offset the snapshot
  disagrees with, even if a caller builds the record by hand.

**A claim says when and by what it was extracted (phase 16).** Every claim
record carries `extracted_at` (when the extraction that produced it actually
ran) and `reused` (true when this run read it from an extraction record instead
of a model call). For a fresh claim `extracted_at` is this run's moment; for a
reused one it is the earlier run's, because that is when the model was asked.
The record's own `created_at` still says when this run wrote it. The evidence
payload and the panel read these fields, so an old claim is never presented as
one this run paid for. See §13e.

**Extraction and validation are different model families.** Extraction runs on
role `extract` (`pooled-model`), validation on role `validate`
(`pooled-deepseek`, a different family). The two failures that matter are
inventing support and missing a contradiction; shared weights share blind spots,
and an extractor grading its own output is not a check. A challenge re-runs
validation, so a reader can see whether the system changed its mind because a
different model looked, not only because the source did.

**The window rule.** The validator sees the whole snapshot when it is at most
12 000 characters. Above that it sees the first 1 200 characters plus 2 000
characters either side of the extractor's quote, and the verdict records
`method="guard:window"` so the reader knows exactly what the validator was
shown. Evidence that exists in the snapshot but outside that window is refused
(`guard:invalid_output`): a model cannot have read what it was not shown. The
extractor itself is shown the first 20 000 characters; chunking a longer document
is a phase-3 decision, and pretending it happened would hide how much of a source
a run actually read.

**The one honest limitation.** The guard proves that a quote exists, not that it
entails the claim. A genuinely quoted sentence can be true while the document
contradicts it elsewhere — or can be cherry-picked from a passage that means the
opposite in context — and every offset and hash check in this system will still
pass. The window mitigates this by showing the validator the surrounding text and
the document's opening, the validator's prompt demands a named check (negation,
dates, quantities, scope, entity identity, hedging), and a challenge can re-read
the full snapshot. None of that eliminates it. A verdict is evidence of a reading,
not proof of a fact.


### Cross-claim consistency (phase 9, additive)

A verdict grades one claim against one snapshot. It does not compare claims, and
two supported claims can still contradict each other: on 2026-12-05 a real run
cited 7.1% from ICCT and 7.4% from the EIA for the same Q2 2024 battery-electric
share. Both quotes were correct, both verdicts were correct, and the answer read
as if the sources agreed. `mas/runtime/consistency.py` runs after validation and
before writing, on supported claims only.

**The signature is deterministic.** Each supported claim is reduced to a
subject noun phrase, a metric, a numeric value with its unit and scale, and a
time period. The parser knows percentages, percentage points, currency with a
magnitude word (million, billion, ...), counts, and dates, quarters, months,
years and the common relative phrases; `2Q24`, `Q2 2024` and "the second
quarter of 2024" normalise to one period. A share's subject is the numerator
and the denominator together. A claim that does not yield all four parts has no
signature and never joins a group — silence beats a false conflict.

**Grouping.** Claims group when subject, metric, period and unit class match
after normalisation (case, plurals, `U.S.`/`US`, unit synonyms, scale). The
measure words a share is taken over (market, sales, revenue, volume, units,
shipments, registrations, deliveries) are removed from the key and recorded as
the group's *scope*; two claims whose scope differs are a candidate for the
ambiguity call rather than for an automatic conflict.

**Conflict.** Within a group, values are compared after scale conversion
(`4.2 billion` equals `4200 million`) and a relative difference above 1% is a
disagreement. The record carries `group_id`, `kind`
(`value_mismatch` or `cross_measure`), every claim id, every value with its
display form, and every source id. `claim.conflict` is emitted once per group
(additive to the event contract), and the same record is stored in the run
state's `conflicts` list.

**One model call, only for ambiguity.** When two claims in a group describe
their measure with different scope words, one typed call may answer
`same_quantity` or `different_measure`. It may not choose a value. If the call
fails, the group is treated as `same_quantity` with the failure on the record:
a failed ambiguity check degrades to a conflict, never to silence. A run makes
at most four such calls; past the cap the group is treated as the same quantity
with the reason recorded.

**The writer must be honest, and code checks it.** The writer is handed every
group with both values and both sources and told to present each group in one
sentence naming both values and both sources, or to leave the group out
entirely. `mas/agents/writer.py` then checks the draft: citing every claim in a
group is `presented`, citing none is `omitted`, and citing exactly one is a
violation. The one-sided citation is stripped, counted in
`conflict_violations`, and the writer is asked once more with an explicit
instruction. If the rewrite still cites one side, both citations are removed
and the group is recorded as `violated` with the reason. The answer gains a
`conflicts` list of `{group_id, kind, claim_ids, values, source_ids, handling,
violations, rewritten, reason?}`.

**A conflicted run is not a plain success.** `state.conflicted` is true, and
`state.outcome` (and the API summary's `outcome`) is `succeeded (conflicted)`.
The terminal status stays `succeeded`: the run produced an answer, and the
qualifier says the answer presents a disagreement instead of hiding it.

**No winner, ever.** A conflict is never resolved by picking one value,
averaging the two, preferring the newer source, or preferring the more
authoritative one. The record has no `winner` field for the same reason a
verdict has no confidence score: the system reports the disagreement and the
evidence behind each side, and a person decides. The rule is the same for a
qualitative contradiction: recency, source authority and a tie-break are not
evidence, and the system uses none of them.

### Qualitative contradictions (phase 10)

The numeric detector cannot see two supported claims that contradict without a
comparable number: one source reports a resignation, another reports the person
still in the job. Phase 10 adds one bounded pass after the numeric one.

**Candidate pairs are deterministic.** Two supported claims from **different
sources** are a candidate when they share a normalised subject and a compatible
period. When both carry a phase-9 signature the subject is that signature's
noun phrase, which is exact; otherwise the pair needs a content-word overlap of
at least 0.6 (stopwords, reporting verbs and bare numbers removed, plurals and
`-ing`/`-ed` reduced) with at least two shared words. The period rule is: both
absent, or at least one overlapping key (a year contains its quarters, months
and dates). A pair is never formed when the two claims come from one source (a
source contradicting itself is a different problem this pass does not claim to
catch), when the numeric detector already groups them (`same group_id`), or
when their words are identical once the numbers are removed — that difference is
a number, and phase 9 owns numbers. Pairs are ordered by score, descending, with
a stable tie-break on the claim ids, capped at 24 per run; the pairs past the
cap are counted as `leftovers` and reported, never dropped silently.

**One judgment call per run.** The candidate pairs go to a single typed call on
role `validate` (the deepseek family, the same family that validates claims). It
answers `contradicts`, `consistent` or `unrelated` per pair, with a one-sentence
reason and, for `contradicts`, one verbatim quote from each claim's snapshot.

**Code enforces the quotes.** A `contradicts` verdict is kept only when both
quotes are found by `find_quote` in that claim's own snapshot, at a real offset;
a quote that is too short, missing, or ends inside a longer word is not a quote.
A verdict without two locatable quotes is downgraded to `unrelated` with
`method="guard:quote_not_found"`, recorded with the verdict's quotes and no
offsets. This is the same discipline as a claim verdict: a model cannot assert a
contradiction whose evidence it cannot point at.

**Failure is a recorded miss, never a find.** A provider error, a bad payload
or a missing judgment records `judgement_failed` with the reason and adds no
conflict; the run is exactly as it was before the pass. When the remaining run
budget is below 30 seconds the call is skipped and recorded as
`skipped: budget`. Both outcomes carry the candidate count and the leftovers, so
`RunState.qualitative` and the summary show what was not asked.

**The record and downstream policy are unchanged.** A kept contradiction becomes
a `ConflictRecord` with `kind="qualitative_contradiction"`, every claim id and
source id, its two quotes as the values' displays, and a `judgement` field with
the label, reason, quotes, offsets and method. It goes through the same writer
rule (present both sides with both sources, or omit both; a one-sided citation is
stripped, counted and retried once), the same `succeeded (conflicted)` outcome,
the same `GET /runs/{id}/conflicts` field and the same dashboard badge.

## 13b. Retrieval breadth (phase 11, additive)

Phase 9's detector could not flag the 7.1%/7.4% disagreement because the run
never captured a page that said 7.4%. Phase 11 adds one node, `breadth`, between
`validate` and `consistency`; its job is retrieval, not detection.

**Selection is deterministic and small.** From the supported claims it counts the
signature groups the consistency module already forms. Priority one is a numeric
claim whose group has exactly one member; priority two is a strongly worded claim
(`first`, `only`, `never`, superlatives) asserted by a single source. Claims are
ordered by question relevance then claim id inside each priority and capped at
two per run; the claims past the cap are counted in `overflow`, never dropped
silently. Relevance is three deterministic parts: shared content words between
the question and the claim, a matching year in the signature's period, and the
signature's metric named in the question.

**Two queries per claim, two fetches per run.** The first query is the claim's
subject, metric and period; the second asks for a disagreement (`different
figure` for a number, `disputed` for a strong statement). Since phase 20 both are
built from the signature through the query shaper, so both are inside the
measured budget, and a suffix that cannot fit is dropped and recorded (section
13h). Results are deduped by
a normalised URL — scheme, host, default port, trailing slash, fragment and
tracking parameters removed — against every URL the run already captured, so a
search that keeps returning the same page costs nothing and is not fetched
again. Pages past the two-fetch cap are counted in `fetch_overflow`.

**New evidence takes the existing path.** A captured page goes through the same
`extract_claims` and `validate_claim` calls as a gathered source, so the wider
claim set reaches the numeric and qualitative detectors with the same quote guard
and verdict policy as everything else. The pass makes no extra model call of its
own; the one extract call per page and the bounded validate calls behind it are
the existing path. A search error, a 404, an extraction failure or a validation
failure is recorded per source and the run continues.

**The ceiling binds the calls, not just the loop.** The extract and validate calls
the pass makes receive a budget whose deadline is the smaller of the run's
remaining time and the pass's own ceiling. A page that would have taken three
90-second extraction attempts stops at the ceiling, is counted in
`extract_skipped`/`validation_skipped` (or `extract_failures` when the attempt
itself failed), and the run continues; it cannot hold the whole run hostage.

**Honest non-outcomes.** `RunState.breadth` is a `BreadthReport` with `status`
(`disabled`, `not_needed`, `skipped`, `no_new_sources`, `widened`), `queries`,
`fetched`, `new_claims`, `skipped_reason` and the cap/failure counts.
`skipped_reason` is `budget` (the run's own time left), `ceiling` (the pass's
wall-clock limit) or `cancelled`, and it is recorded before the first query when
the run is already short; finding nothing new records `no_new_sources` with the run unchanged and
still `succeeded`. The CLI prints the one line in its report table, and the
dashboard shows it in the answer meta without warning styling.

**Disabled means the pre-phase run.** `MAS_BREADTH__ENABLED=false` keeps the node
out of the graph entirely: the same nodes, trace, state and answer as phase 10.

## 13c. Answer completeness (phase 14, additive)

Phases 9–13 made the run detect and retrieve both sides of a disagreement when
retrieval allowed. Phase 14 makes the *answer text* honest about the cases where
it did not. All of it is deterministic post-processing of the writer's output
plus records the run already has: no model call is added, and nothing in this
section can be argued away by a model, because no model runs here.

**Every sentence is classified.** After the writer returns, each sentence of the
model's own text becomes a record with `index` (1-based, reading order),
`text_sha256` (the sentence with its markers removed and whitespace collapsed)
and exactly one `sentence_class`:

| class | meaning |
| --- | --- |
| `cited` | carries at least one `[c_...]` marker that resolved to a supported claim |
| `uncited` | carries no marker |
| `conflict` | carries a marker naming a claim from a detected disagreement group |

The classes are exhaustive and checked in that order, so a sentence that
presents both sides of a disagreement is a `conflict` sentence rather than a
plain citation. `Answer.uncited_sentences` stays as the count of the `uncited`
class; `Answer.sentences` is the record. A line code appends is not a sentence
the model wrote: it is never in that list and never counted as uncited.

**Single-source figures are marked, not hidden.** Every supported claim whose
text parses to a signature — subject, metric, period, unit class — carries
`corroboration`:

| value | meaning |
| --- | --- |
| `corroborated` | another supported claim **from a different source** shares its signature group (same normalised subject, metric, period and unit class) |
| `single_source` | no other source does |
| `conflict` | it belongs to a detected disagreement group, so counting sources would hide that they disagree |

A claim with no comparable number is not assessed and carries no value: "nobody
else says this" is checkable for a figure and is not checkable for prose. Two
claims from one source never corroborate each other — one page saying a thing
twice is one source.

`breadth` now records the narrower fact too, per claim it chose to widen:
`BreadthReport.target_outcomes` carries `claim_id`, `reason`, `outcome`
(`corroborated` / `no_new_sources` / `not_reached`) and the corroborating claim
ids. `no_new_sources` means the pass searched and found nothing for that figure;
`not_reached` means it never got to search, and says nothing either way.

**The answer gains lines, never the model.** Code appends, in this order and in
this wording:

* `One figure in this answer comes from a single source.` (or
  `Two figures ... come from a single source each.`, `12 figures ...`), when the
  answer cites at least one `single_source` figure. The count is the cited
  figures, not every claim in the run.
* `One disagreement is left unresolved: <metric> of <subject> in <period>
  (<side> vs <side>); neither side is picked as correct.` (or
  `N disagreements are left unresolved: ...`), when a detected group is not
  fully cited.

Both are appended after the word cap has been applied, are excluded from
`Answer.word_count` (the count the cap governs), and are never appended twice:
the append checks the end of the text first, so the pass is idempotent. An empty
answer is never given a line.

**A disagreement the answer leaves out is unresolved, not settled.** The run
records `RunState.conclusion`:

* `resolved` — every detected group had all of its claims cited: the answer
  showed both sides.
* `unresolved` — at least one group was omitted, one-sided, or lost a citation to
  the strip rule. Its claims are named in the answer's final line.
* empty — the run detected no disagreement, so there is nothing to conclude.
  Reporting `resolved` there would claim a check that never happened.

`RunState.outcome` is unchanged (`succeeded (conflicted)` or empty), so an
existing reader keeps its meaning; `conclusion` is the new word and is carried on
the summary row, the run detail, the CLI's `completeness` row and the dashboard's
answer meta.

**Where a reader finds it.** `RunState.completeness` is a `CompletenessReport`
with the three sentence counts, the `corroboration` map, the cited
`single_source` / `corroborated` / `conflicted` claim ids, the unresolved groups
and the appended lines. `GET /runs/{id}` carries it as `completeness` and the
summary as `completeness` + `conclusion`; `GET /runs/{id}/claims` and
`GET /runs/{id}/claims/{claim_id}` carry `corroboration` and `breadth` per claim.
The dashboard draws a quiet dot on a `single_source` chip (muted ink, never the
warning colour) whose tooltip says whether the wider search looked and found
nothing, and a neutral "N disagreements left unresolved" flag on the answer.

**No new model call, no new dependency.** The writer is called once, exactly as
in phase 3; with no single-source figure and no conflict the answer text is
byte-identical to the phase-3 one, which the `runtime.answer_baseline_unchanged`
eval pins.

**Periods the quote does not contain (phase 17, rewritten in phase 26).** The
phase-17 audit found the same shape in four real runs: a claim or a sentence
carried a date that the quote behind the claim did not contain. The date was
often correct — the document's header or a table heading said it — but a reader
checking the quote alone could not see it. `CompletenessReport.period_flags`
records it on `RunState.completeness`, on the API's completeness block and in
the CLI's `completeness` row. The check is scoped to the answer sentence, the
same unit the figure check uses:

| kind | meaning |
| --- | --- |
| `claim_period_unquoted` | an answer sentence states a period that none of the claims it cites quotes, and a cited claim's own text states a period (the sentence is dating that claim from evidence that does not carry the date) |
| `sentence_period_unclaimed` | the answer sentence dates a claim whose text and quote carry no period at all |

A sentence's period is supported when a claim the sentence cites quotes it, at
equal or finer grain (`December 2024` is covered by `2024-12-09`), or when the
cited claim's source states it in the document's own title or opening heading.
The heading is quoted text, checked against the snapshot: a declared title is
used only when it appears verbatim in the captured text, and a PDF with no
usable title may use its opening heading block from that text (an HTML page's
title must be in its body); a filename or URL is never evidence. Heading periods
are filtered to years the claim's own text states, so a heading cannot
introduce a period the claim does not frame. A claim's own paraphrase may add a
period its quote lacks; that is a provenance gap in the extraction and is not,
by itself, an answer overreach. It becomes one only when a sentence citing the
claim states a period none of that sentence's cited quotes or headings
contains. This is the same union-of-citations rule the figure check uses, and
it is why a sentence that never states the date — Q4's `for the entire fiscal
year` next to a quoted `FY2024` — is not flagged.

When either kind fires, code appends one line after the existing lines: `One
cited claim carries a period that its quote does not contain.` (or the plural
with a count). The pass never rewrites the sentence, strips a citation or
changes a verdict: the date may be in the document, and deleting a correct
period would invent a different fact. The flag says what the quoted evidence
establishes, and the evidence panel shows the full snapshot.

**The writer is told the period its evidence carries (phase 26, additive).**
Each claim line in the writer's prompt now ends with the periods its quote
contains, the periods its source's own title or heading states (`heading
period: …`, with the quoted heading in the line) and, when the claim's own text
adds one, `text adds <period>`. Rule 6 of the system prompt says a stated
period must come from the quote or recorded heading of a claim the sentence
cites, and that a `text adds` period must be left out or supplied by another
cited claim's evidence. The prompt also carries the quote's act —
`quote: decision` or `quote: implementation` — and rule 7 says a sentence that
states a decision cites the quote that carries the decision, not the directive
that implements it. `mas/agents/writer.py` enforces the attachment rule
narrowly: in a sentence that states a decision and says nothing about
implementation, a cited implementation-only claim's marker is removed when
another cited claim's quote carries the decision and the remaining citations
still state every figure in the sentence. The removed ids are recorded in
`Answer.attachment_stripped`; the claim and its quote are never changed.

A draft that still states an unquoted period gets one bounded repair call
(`mas/runtime/period_repair.py`, the same shape as the phase-22 numeric repair;
both run on the `repair` role rather than the writer's since phase 29):
it rewrites only the flagged sentences and is accepted only when it is one
sentence, keeps every original marker, states no period its citations do not
quote or whose source heading does not state (it may add a supported claim
whose quote or heading carries the period), and does
not make the answer's prose longer. A rejected repair leaves the sentence and
the disclosure line as they were. `CompletenessReport.period_repairs` records
the accepted pairs and `period_repair_attempted` says whether the call was made.

`tests_v2/test_writer_periods.py` pins both rules and the repair on round 3's
own Q1 claims and quotes; `consistency.audit_q1_period_stated`,
`consistency.audit_q1_decision_over_directive`,
`consistency.audit_q1_period_repaired` and
`consistency.audit_q1_period_repair_rejected` are the eval cases.


**Figures the quote does not state (phase 21, additive).** The round-2 audit
found the writer changing a number: the IPCC quote says `internal variability
changed it by –2°C to 0.2°C`, and the answer said `–0.2°C to 0.2°C`. The
corrected number is the value the IPCC reports, and the citation no longer
contains it. `CompletenessReport.quantity_flags` records every unit-bearing
figure in a cited sentence that none of that sentence's cited claims' text or
quotes states, as `sentence_index`, `claim_ids`, `value` (as the answer wrote
it), `normalised` and `sentence`. When any fires, code appends one line after
the existing lines: `One cited figure does not appear in the quotes behind it.`
(or the plural with a count).

Three limits keep the check precise rather than noisy. Only the sentence side
needs a unit or a magnitude (`%`, a currency, a degree word, `million`):
`2024`, `600,000` and `12` are dates, counts and scores, and the period check
already owns the date-shaped ones. The evidence side is permissive — every
number in the cited claims counts, unit or not — because a source may write
`0.8C` where the answer writes `0.8°C`, and a permissive evidence side can only
miss a defect, never invent one. A sign is read from the character before the
dash, so `1850–1900` is a range and `–0.2°C` is negative. The flag says the
quote does not state the figure; it does not say the figure is wrong, and it
never rewrites the sentence. `tests_v2/test_quantities.py`,
`tests_v2/test_completeness.py` and the `consistency` case
`audit_q5_figure_not_in_quote` pin the real Q5 claim and quote.

## 13d. The source cache (phase 15, additive)

A run costs minutes and tens of thousands of tokens, and the ledger already holds
the exact text of every page it captured. Phase 15 makes that text reusable under
an explicit freshness policy, and makes the age of whatever it reuses impossible
to miss.

**The policy is two settings and one flag.**

| setting | default | meaning |
| --- | --- | --- |
| `MAS_CACHE__MAX_AGE_S` | `604800` (7 days) | the window, measured from the capture |
| `MAS_CACHE__ENABLED` | `true` | with it off, every fetch goes to the network as before, and the index is still written |

`--fresh` on `mas run` and `{"fresh": true}` on `POST /runs` bypass the cache for
that run. The flag is recorded as `RunState.fresh` before the run starts and is
never derived from an argument later, so a resumed run keeps the decision it was
started with. With the flag set, gather emits `cache.bypassed` once and fetches.

**Gather and breadth both consult the cache, in one place.** `capture_page` —
the function both nodes already use — asks the cache before the fetch, so the
two nodes cannot answer "may this page be reused?" differently. On a hit:

* no HTTP request is made and no `tool.call` for `fetch` is written;
* the source reuses the **earlier capture**: its `source_id`, its object and its
  timestamp, so the claims of this run cite when the page was read;
* the source carries `reused: true` and `age_s` (the capture's age), and the
  trace gets `source.reused` with `url`, `sha256`, `age_s` and `source_id`;
* the page is still read: extract and validate run on the stored text, because a
  claim is a fact about *this* run and a verdict is never inherited.

On a miss the run fetches and captures exactly as it did in phase 14. A stale,
missing or corrupt capture is a miss; the two interesting ones are announced as
`source.cache_missed` with the reason. Nothing else about the run changes: the
verdict, the writer, the detectors and the breadth policy are untouched.

**Freshness is visible, never assumed.** Every captured `SourceRef` carries
`reused`, `age_s` and `fetched_at`; a fresh capture is `age_s: 0`. The run
summary carries `sources_reused` (`Counters.sources_reused`, recomputed from the
sources by `refresh_analysis`), the CLI prints a `cache` row and the capture
window at the top of a run, and the API reports the same count. The evidence
panel prints `captured now` for a page this run fetched and `reused, captured 2
days ago` for one it did not, with the claim's own note when the claim rests on
a reused capture. The rule the wording follows: **a reused source's claims cite
the capture time, not the run time** — the panel never says "fetched" about a
page the run did not fetch.

**Storage is bounded on purpose.** `mas cache stats` prints the object count and
bytes, the oldest and newest capture, and how many index entries have no object.
`mas cache prune --older-than DAYS` deletes objects and their index entries that
are older than the cutoff and that no claim in any run's ledger cites; it keeps
and counts the ones a claim does cite (`kept_referenced`), and it is a dry run
unless `--yes` is passed, because a deleted object cannot be quoted again.

**The failure that is not allowed.** A non-2xx response, an empty body or a
failed extraction is not cached. A 403 stays a 403, is recorded as a failed
source for that run, and is retried by the next run — caching a refusal would
turn one bad minute at a publisher into a week of missing evidence.

## 13e. Extraction reuse and the coverage floor (phase 16, additive)

Phase 15 measured the same three page texts producing 2-4 claims on one run and
1 claim each on the next, on the same route. The claim set is the input to every
check that follows, so phase 16 makes it reproducible instead of re-measuring it
every run.

**The key is what produced the extraction.** An extraction record is addressed
by the SHA-256 of `(snapshot sha256, extractor prompt hash, model id)` and stored
at `<ledger_dir>/extractions/<key>.json`. The prompt hash covers the rendered
prompt — system instruction, question, visible text, claim cap, truncation note
— plus the extractor's policy version, and elides the capture's `source_id`,
which names where the text lives rather than what it says. A changed question, a
changed cap, a changed model or a changed extractor policy is a different key; a
stale record cannot answer a fresh request.

**What a record holds, and what it refuses.** `sha256`, `prompt_hash`, `model`,
`provider`, `extracted_at`, the raw claim count the model returned, the surviving
claims (text, quote, offset, model), and `retried`/`retry_prompt_hash` when the
coverage floor fired. The record repeats its key fields and is re-checked on
read against the caller, its own file name, the schema and the policy; anything
that does not verify — damaged, hand-edited, written by an older policy — is a
**miss**, never a hit. A record with no claims is not written at all.

**Reuse rebuilds, it does not inherit.** The record holds no run id and no
source id. A later run derives its own claim ids for its own capture, re-resolves
every quote against the snapshot, rejects the record if any quote or offset does
not resolve, and records the claims in its own ledger. It emits `claims.reused`
with the snapshot, the count, the original `extracted_at` and the model, and
every claim carries `extracted_at` and `reused: true`. Verdicts are **not**
reused: each reused claim is validated again by this run's validator.

**The coverage floor is one retry.** A fresh extraction that keeps zero claims
from a document longer than 500 characters is retried once with "return at least
one claim if the text states any factual sentence; quote it exactly". The trace
gets `extraction.retried` with `reason: zero_claims`, the ledger records both
attempts (`ExtractionAudit.attempt` 1 and 2), and the result — empty or not — is
accepted. A short document with no claims does not retry. The floor never asks
for fewer claims.

**The run summary keeps the two apart.** `Counters.claims_extracted` counts fresh
claims only; `claims_reused`, `extractions_reused` and `extractions_retried` are
added, the CLI's claims row reads `4 extracted, 7 reused, 1 rejected`, and the
API's run summary carries `claims_extracted`, `claims_reused` and
`extractions_retried`. The evidence payload for a claim carries `extracted_at`,
`extracted_by`, `extracted_ago` and `claim_reused`, and the panel prints
"Extracted 3 days ago by pooled-model, not by this run" beside the source's
"reused, captured 3 days ago".

**Temperature is requested, not assumed.** Extraction asks for
`temperature=0.0`. The `extraction` eval suite (live) runs three fixtures three
times each and records claim counts, pairwise Jaccard overlap and wall clock; it
asserts no variance threshold. The stub provider's exact stability (Jaccard 1.0)
is pinned offline by `tests_v2/test_extraction_stability.py`.

## 13f. The search provider chain (phase 18, additive)

Phase 17's audit found that a DuckDuckGo challenge could empty a whole run: three
of eight questions captured no evidence because every query was challenged, and
the empty answer could not say whether the question was unanswerable or the
search was blocked. Search is now a chain of three keyless providers, tried in
this order:

1. `duckduckgo-html` — the same form POST and the same parser as before.
2. `duckduckgo-lite` — the lite endpoint's GET and its own parser.
3. `mojeek` — `https://www.mojeek.com/search?q=`, an independent index, parsed
   with the same lxml path.

**One pass means one try per provider.** A challenge page, an empty parse, an
HTTP error or a transport error rotates to the next provider immediately; the
same provider is not tried twice in one pass. A valid page that says it found
nothing is different: it ends the pass as `no_results` and does not rotate,
because the search happened and the answer is "none".

**The happy path is unchanged.** When DuckDuckGo serves the query, the chain
stops at `duckduckgo-html` with the same parser, limit and ordering as phase 17.
The chain exists for failure, not to change results.

`SearchOutcome` (the tool's return value) is additive:

* `state` — `ok`, `no_results` or `search_unavailable`;
* `provider` — the provider that served the result set or the valid empty page,
  empty only when every provider failed;
* `attempts` — one `SearchAttempt` per provider try: `provider`, `state`
  (`ok`, `no_results`, `challenged`, `empty`, `http_error`, `error`), `detail`,
  `status`, `latency_ms`;
* `rotated` — true when more than one provider was tried.

An unavailable search is a **returned outcome**, not an exception: the run needs
the attempt list to say what happened. (A tool-level timeout or denial has no
provider attempts, so the gather node records one synthetic `search-chain`
attempt with the tool error.)

**Run state.** `RunState.search` is a `SearchReport`:

* `queries` — one `SearchQueryRecord` per query: `query`, `provider`, `state`,
  `results`, every `attempts` entry, `rotated`, `retries`;
* `providers` — per-provider `attempts`, `served`, `empty`, `failures`;
* totals — `attempts`, `rotations` (queries that rotated), `retries`,
  `served`, `no_results`, `unavailable`.

Gather records every chain pass. Breadth records its own queries in the same
block. The trace gets `search.fallback` per rotation, `search.provider` per
query result, `search.unavailable` when every provider failed, and
`search.retry` before a whole-chain retry.

**A retry is bounded and recorded.** After a query returns
`search_unavailable`, gather may try the whole chain once more, but only when
the run has at least 45 seconds left, only once per run, and only after one
second of backoff. The state says so (`retries`), and the retry's attempts are
appended to the same query record: a retried query is still one query.

**Blocked is not empty.** `no_results` means a provider answered with a valid
page that reported zero results. `search_unavailable` means no provider
produced a usable page. The answer's empty reason keeps the distinction: a
blocked run says the search was blocked and that this is not a finding that the
question has no answer; a zero-result run says the search ran and returned
nothing. If **every** query was blocked and no source was captured, gather
raises `SearchUnavailableError`; the run fails with `run.failed.kind =
search_unavailable`, the error names the providers and their reasons, and the
CLI/dashboard show that failure instead of an empty success.

**People can see who served.** The CLI's report has a `search` row
(`2 queries, served by duckduckgo-html 1, mojeek 1, 1 rotation(s)`) and the
dashboard's answer meta shows the same line. A failed blocked run shows the
provider reasons in its error and notes.

The offline `search` eval suite (`mas/evals/search.py`, `cases/search.json`)
pins the seven properties against real saved pages under
`mas/evals/fixtures/search/`: DuckDuckGo served, a challenge rotating
html → lite → Mojeek with three attempts, the Mojeek hit shape, all-blocked,
a valid zero-result page, the run-state counts, and no same-provider retry in
one pass. Phase 19 added three more cases to it: a planner failure becomes a
shaped plan, an over-long planned query becomes a budget plan, and a blocked
planned query is retried once in its shaped form and serves.
`tests_v2/test_search.py` and `tests_v2/test_search_resilience.py` run the same
parsers and records in the unit suite.

## 13g. Query shaping and `mas doctor` (phase 19, additive)

**Why a shaper.** Phase 18's live runs and phase 17's audit failed the same
way: when the planner fails, or returns a verbose query, the run sends the
whole natural-language question, and every provider in the chain answers it
with a challenge page. The same engines served four- to six-word keyword
queries seconds later. Query shape, not provider availability, was the
difference between evidence and a dead end.

**`mas/runtime/queries.py`.** `shape_query(question, plan_hint=None)` returns
one to three queries and is pure: no model, no network, no synonym list, no
operator. It strips politeness and the interrogative lead, drops stopwords and
trailing punctuation, keeps names, numbers, years and quoted phrases, drops
the dates that are not the year in question (a month survives only beside its
year; day numbers, ordinals and quarter words go), and splits a comparison
(`X vs Y`, `how does X compare to Y`, `compare X with Y`, `difference between X
and Y`, `A's and B's … compare`) into one query per operand when both fit.
Every output word is a word the person wrote, or a quote they used.

**The budget is measured.** `MAX_QUERY_WORDS = 7`, `MAX_QUERY_CHARS = 70`: the
phase-18 keyword queries that served were four to six words and 30–36
characters; the natural-language questions that were challenged were eight to
ten words and 46–56 characters. A query over either limit is cut by dropping
the least load-bearing word (an ordinary content word before a proper noun,
a proper noun before a number or a year), never by inventing one. `fits_budget`
is the one predicate the plan node and the gather node share.

**The plan node.** `plan_queries(question, planned)` decides and records the
path in `RunState.plan_path` and in `plan.queries`:

* `planned` — the model's queries exist and all fit the budget; they are used
  unchanged (the model is a better query writer than a filter when it works);
* `shaped_after_plan_failure` — the call failed, returned nothing, or returned
  junk; the shaper's queries are used;
* `shaped_for_budget` — at least one planned query is over the budget; the
  shaped fallback goes **first** and the planner's queries follow it, inside
  the three-query cap. The long query is kept, not discarded: it is tried
  after the one that is likely to be answered.

**The shaped retry.** When every provider blocks a planned query, gather may
retry once with the shaper's short query for the same question (at most once
per run, only with 45 s left, after the same one-second backoff). It is a
different query, so it is its own `SearchQueryRecord` with `shaped_retry`
set, and `SearchReport.shaped_retries` counts it. The trace gets
`search.shaped_retry` before the retry and `search.shaped_retry.result` after
it. The shaped retry goes before the whole-chain retry: sending the same
sentence to an address that just challenged it is the phase-18 dead end.
`SearchReport.line()` ends with `N shaped retry` when it fired, and the CLI's
report has a `plan` row (`shaped_after_plan_failure · 1 query: "…"`).

**`mas doctor`.** `mas/runtime/doctor.py`, exposed as `mas doctor`
(`--probe-query`, `--timeout-s`). Each check is one line with a verdict and a
fix: the gateway (configured, and a real one-token call from the plan node's
own model; the key is never rendered and every detail is scrubbed of it), the
search chain (one probe query per provider through the chain's own attempt
code, so a challenge is reported the same way the run sees it), the trace,
ledger and state directories (a real write and read), the cache index (a
damaged line is a failure, not a silent truncation), the role-to-model
mapping (and the four roles a research run calls must exist), and the optional
voice and desktop extras. Exit 0 when everything a research run needs works,
1 otherwise; a skip is reported with its cost and never changes the exit code.

The offline `queries` and `doctor` suites (`mas/evals/queries.py`,
`mas/evals/doctor.py`) pin the ten real questions' expected queries, the
budget fallback, the three-query cap, and the three doctor verdicts.

## 13h. Breadth within the budget, and the chain's memory (phase 20, additive)

Phase 19's live run lost both of its wider-search queries to challenges: breadth
built them from the claim's sentence, so they were 12-13 words and 65-77
characters, while every query inside the 7-word / 70-character budget was served
seconds later. The next run also spent an attempt on a provider that had
challenged the run before it. Phase 20 fixes both. Detection policy, writer
policy and the verdict vocabulary are untouched.

**Breadth's queries are built from the signature and shaped.** For a numeric
claim the text is the signature's subject (the writer's words for it), its
metric and its period; for a strong claim with no figure it is the claim's own
words without the strong verb. `shape_query` filters that text to the measured
budget, and the subject's head words, the metric and the period are protected:
a budget cut takes them last, because a query that keeps a descriptive word and
loses "share" or "2Q24" is a query for a different fact.

**The adversarial variant fits or is recorded as dropped.** The variant that
asks for a disagreement appends the tested suffix (`different figure` for a
figure, `disputed` for a strong claim) and is shaped with the suffix protected
too, so both queries are inside the budget by construction. When the wording
cannot hold the suffix — one word longer than the character budget, nothing left
to cut — the suffix is dropped and the record says so: `suffix_dropped` on the
shaper's pair, `dropped` and `drop_reason: "budget"` on the breadth record. A
dropped disagreement is a stated fact, never a silently missing query.

**The record.** `RunState.breadth.query_records` is one `BreadthQueryRecord` per
query the plan built: `claim_id`, `query` (what the chain receives), `asked`
(the claim-built text), `kind` (`base` or `adversarial`), `shaped`, `dropped`,
`drop_reason`, `words`, `chars`. `breadth.query` carries `asked` and `shaped`
(additive), and the run's notes say how many queries were shaped and how many
were dropped for the budget.

**The trace is phase 19's.** Before a shaped query is sent, breadth emits
`search.shaped_retry` with phase 19's fields — `query` is the claim-built text,
`shaped_query` is what the chain receives, `backoff_s` is 0, `providers` is
empty and `reasons` names the budget — and `search.shaped_retry.result` after
it. The search record carries `shaped_retry`, so `SearchReport.shaped_retries`
counts it and the search line ends with `N shaped retry`. No request is ever
spent on the over-budget form: a query that would have been challenged is
replaced, not retried.

**Provider health memory.** `mas/tools/provider_health.py` keeps one small file,
`<state_dir>/provider_health.json`, with a record per provider: `last_challenge_at`,
`consecutive_challenges`, `last_success_at`, `last_state` (epoch seconds, so it
survives a restart). A provider is **cooling** when it challenged more recently
than it answered and that challenge is inside the cooldown; cooling providers go
to the back of the chain, in their own order, behind every provider that is not
cooling — **tried last, never skipped**. A success clears the cooldown at once,
so a recovered provider is used in its own place on the next run without waiting
for a human; the cooldown only has to cover the case where the cooling provider
was never reached. HTTP errors, timeouts and empty pages do not demote a
provider: they are this machine's network or that minute's load, not the
engine's opinion of the query.

**The file is a cache of facts about other people's servers.** It is written
atomically (temp file in the same directory, fsync, `os.replace`), a missing or
corrupt file loads as "no memory" and never raises, and a write that cannot land
is dropped rather than failing the search. Two runs may write it at once: the
last writer wins, which is bounded and harmless because both wrote real
observations. It holds no query text, page content or credentials.

**Settings.** `MAS_SEARCH__HEALTH_ENABLED` (default true) and
`MAS_SEARCH__HEALTH_COOLDOWN_S` (default 600 s). Without a store — the stub
provider, a script, a test that calls `default_registry()` — every chain pass is
the phase-18 order and no file is read or written.

**Run state and trace.** `SearchOutcome.deferred` carries one `ProviderDeferral`
per moved provider (provider, reason, challenge age, streak);
`SearchQueryRecord.deferred` keeps them per query; `SearchReport.deferred`
aggregates them (`provider`, `passes`, `reason`) and `SearchReport.line()` ends
with `deprioritised <providers>`. The trace gets `search.health` per pass with
`deferred`, `reasons` and `tried`, so the chain ordering is never unexplained.


## 13i. Numeric fidelity, enforced (phase 22, additive)

Phase 21 detected a cited figure the quoted evidence did not state and appended a
caveat. Round 2 of the audit showed why that is not enough for this class: the
wrong number stays in the answer, and a reader who skims it has been misinformed
before reaching the line. Phase 22 enforces instead of disclosing.

**The comparator is deterministic.** `mas/runtime/quantities.py` reads every
numeral in a cited sentence — percentages, currency, degrees, magnitudes, signed
and decimal values, ranges and thousands separators — and normalises it before
comparison: `1,000` / `1000`, `7,1` / `7.1`, `-$20` / `−$20`, `4.03e12` / `4.03
trillion`, and `2°C` / `2 °C` / `2 degrees Celsius` are one value each. The
evidence side is the union of the cited claims' text and quotes, read
permissively. Dates and quarter labels (`2024`, `Q1`, `2Q24`, `2024-12-09`,
`28 September 2024`, a time) stay with the period check, and a numeral glued to
a word (`GPT-4`, `COVID-19`, `5-year`) is not read as a figure. A numeral the
evidence does not state is a violation.

**One repair, only when there is a violation.** `mas/runtime/fidelity.py` makes
at most one extra `write` call per run, and only if the first draft has a
violation. The prompt gives the model the sentence, the offending value, the
quoted values in that unit, and each cited claim's text and verbatim quote. It
asks for one replacement sentence per index and nothing else. A replacement is
accepted only when it is one sentence, keeps every original marker and keeps the
answer inside the word cap.

**The same comparator checks the repair.** A replacement that still states a
figure the evidence lacks is not a repair. That sentence keeps its words, loses
all of its citation markers, and its `SentenceRecord.reason` becomes
`uncited_numeric_violation`. It is never deleted. The answer then gains one line
after the existing lines: `One sentence's citation was removed because its
figure does not appear in the quoted evidence.` (or the plural with a count),
excluded from `Answer.word_count` and appended once.

**Where the record lives.** `CompletenessReport` carries `numeric_violations`,
`numeric_repairs` and `numeric_stripped`; `RunState.fidelity` carries the whole
`FidelityReport`; the `answer.completeness` trace event carries the checked
count, the violating values, the repair count and the strip count. The phase-21
`quantity_flags` and its line remain for the pure detector path
(`complete_answer` without a fidelity record), but a run through `WriteNode`
enforces, so a successful repair leaves no flag behind.

**Cost and limits.** No new dependency. The repair is one call, never more, and
a zero-violation run makes none. The comparator is only as good as the claim
text and quote: a claim that already miscopied its quote supports the miscopy.
Dates are deliberately out of scope here; the period check owns them.

## 13j. Role chains and the empty-run account (phase 23, additive)

Round 2 of the audit measured three empty first attempts out of eight and one
question that never answered at all. Its Q4 trace shows why: the validate role
configured `pooled-deepseek -> pooled-model`, but `pooled-deepseek`'s breaker had
opened on the extract role seconds earlier. The supervisor skipped it without an
event, tried `pooled-model` three times, and the run failed saying "3 attempt(s)
on gateway:pooled-model". The chain *was* consulted; the account could not say
so, and a skipped link looked identical to a chain that never had one.

**Two links, per role, checked per role.** Every role that can be asked to
produce something (`research`, `analyze`, `extract`, `write`, `validate`,
`repair`, `classify`, `computer`) resolves to two distinct links by default.
A capacity fault on link 1 — `rate_limit`, `server_error`, a timeout, a
connection reset, or a 200 whose `content` is empty while `reasoning_content`
holds the text and `finish_reason` is `length` — moves the same role to link 2.
The reasoning-only 200 is classified `output_limit` and is a **capacity** fault:
it does not spend the repair call, because re-asking the model that just spent
its whole output budget on reasoning is the next link's job. The tests are
per role (`tests_v2/test_role_chains.py`), not one supervisor test standing in
for all of them.

**The account has one shape everywhere.** `Supervisor` records every call that
retried, skipped a link, fell back or gave up as a `CallRecord` with a
`LinkRecord` per link: provider, model, last kind, attempts, `retried`,
`skipped`, `served`, reason. A call whose first link answered first time leaves
no record. `RunContext.sync_counters` copies the records onto
`RunState.model_calls`; the engine writes them into `run.finished` /
`run.failed`; the CLI prints a `MODEL CHAINS` section and a `models` row; a
failed run also gets one `models: ...` note per distinct call. A failed node
that needed the model and lost every link raises
`run.failed.kind = "model_unavailable"` (extract/validate) or the supervisor's
last kind (write and any other `SupervisorError`) — never a bare exception class.

**A fallback is not degraded.** A model that answered through link 2 is a step
that failed and was worked around, which is the phase-22 definition of
`degraded`. Phase 23 deliberately does **not** add it as a degraded cause: the
degraded word means "the answer is thinner than it should be", and every run
during a gateway outage would otherwise be branded degraded even when the answer
is complete. The fallback is on `model_calls` instead, named and countable, and
the answer's own status stays `ok`.

**`mas doctor` answers the empty-run question before a run spends time.**
`DoctorReport.chains` has one `ChainHealth` per configured role: the links, the
model each resolves to, and the state the last probe saw (`ok` or the error
kind). Two distinct links are probed once each (one token, at most
`GATEWAY_CALL_TIMEOUT_S`); no run is spent. A role with fewer than two links,
two identical links, or every link failing is a failed `chains` check, and the
summary says a research run will fail.

## 13k. The other side of a contested question (phase 30, additive)

Round 4's Q6 asked whether moderate alcohol consumption reduces cardiovascular
risk. The run answered from one observational review, the answer never said it
was one-sided, and nothing in the plan had asked for the contrary evidence: the
three planned queries were three ways of asking the same question. Rounds 2 and
3 measured the same class. Phase 30 makes the plan ask for the other side and
makes the answer say which side it has. It changes no policy downstream of the
claims: the writer, the validator and the conflict rules are untouched.

**The question's shape is read, not guessed.** `mas/runtime/contested.py`
classifies a question as contested when it says so itself, in one of four
shapes: a **dispute** question ("is X disputed", "the debate about X"), a
**verdict** question (a yes/no lead over an effect term — "does X reduce Y"), an
**evidence** question (a generic evidence noun heading the ask — "what does the
evidence say about X"), or a **comparison of two answers** to a verdict ("is X vs
Y better for Z"). Everything else is not contested: a dated number, a filing, a
document's own conclusion and a bare comparison of two figures each have one
answer, and a contrary query for them would spend a search slot on noise. The
vocabulary is the question's shape, never its subject, and `Shape.reason` states
it in the plan's words ("asks whether the finding holds (reduce)").

**The plan asks for the other side.** `contrary_query` builds one extra query
through the same `shape_pair` budget filter breadth uses, from the plan's own
longest query plus one suffix: `no effect` for a verdict or a comparison,
`criticism` for an evidence or dispute question. It is the plan's own words plus
a suffix, so it cannot introduce a fact. The three-query cap is unchanged: a
plan with room gains the query, a full plan gives up its last one, and
`ContraryPlan.displaced` records what was lost. A plan that already asks for the
other side (a planned query carrying a null finding or a criticism) is left
alone and `planned` says the model did it. `RunState.contested` carries the
shape and the plan; the trace's `plan.queries` gains `contested`, `reason`,
`contrary` and `displaced`; the run's notes name the reason and the query.

**The answer knows which side it has.** The write node sorts every supported
claim with `assess_sides`: a claim is `questions` when it carries a null finding
("no significant association") or a qualifier ("a limitation of this review"),
`supports` when it asserts the question's own pole ("lower risk" for a question
about reducing risk) and is about the question at all, and `unclear` otherwise.
A negation is read where it stands — within six tokens of the effect word it
denies — so "did not increase mortality" supports a question about harm while
"did not suggest that one type of drink was more cardioprotective" has no side.
`ContestedReport.sides` records the three lists and the contrary search's own
outcome.

**One sentence, and only when it is true.** `complete_answer` appends the
disclosure line: `The sources disagree: 1 of 5 captured claims question it, for
example "…".` when both sides were captured, `No source questioning this was
captured: the search for the contrary evidence ("…") returned 3 pages, 2 of them
could not be read, and none produced a claim against it.` when only one side was,
and nothing at all on a question that is not contested. The line is an appended
line like the single-source and period lines: it is not the model's prose, it is
not counted in the word budget, and it cannot be dropped by a repair.

**The status word.** `evidence_one_sided` is a degraded cause, and it fires only
when the contrary search ran, returned pages, and at least one of them could not
be read: a step the answer needed failed and the answer was produced anyway. A
contrary search that returned nothing is not a cause — the literature has
nothing there, which is an answer — and neither is a two-sided answer.

**The record.** `SearchQueryRecord.urls` holds the pages each query returned, so
the contrary query's refusals can be told from another query's.
`ContestedReport` is `RunState.contested` and travels in the API's state dump;
the CLI's report has a `sides` row (`1 support, 1 question, 3 unclear`) and a
`plan` row that lists every query, the contrary one included.

The offline `contested` suite (`mas/evals/contested.py`) pins the audit's eight
questions, the plan placement, the split and the three sentences.

## 13l. Relations, attachment choice and unused captures (phase 31, additive)

Round 4 left three cosmetic defects and every one was a failure of a check that
compared the wrong thing. Phase 31 adds the three checks without a new feature:
one is the numeric class extended to a relation word, one is a tie-break between
captured documents, one is a narrower definition of a failed step.

**A temporal relation is part of what a claim asserts.** `mas/runtime/temporal.py`
reads the words that set a time span - `between ... and`, `from ... to`,
`since`, `until`, `by`, `through`, `before`, `after`, `as of` - and normalises
them into a closed vocabulary. A word only counts when it governs a period the
text states, so `by the Committee` is not a relation and `by 2024` is;
`between X and Y` and `from X to Y` are one `range` relation because a writer
paraphrasing between the two spellings has not changed the claim. A sentence
that states a relation none of its cited quotes states is a violation of phase
22's class (round 4's Q5 quote said `between 1850-1900`; the answer said
`since`). The one repair call names the quoted relation, the repaired sentence
is re-checked by the same comparator, and a repair that fails costs the sentence
its citation with `SentenceRecord.reason = "uncited_relation_violation"` and the
appended line `One sentence's citation was removed because its time span does
not appear in the quoted evidence.` A quote that states no relation leaves the
sentence free: no flag, no repair, no strip.

`FidelityReport` carries `checked_relations`, `relation_violations`,
`relation_repairs` and `relation_stripped`; `CompletenessReport` carries the
same minus the denominator; the `answer.completeness` event carries the counts.
`relation_repaired` and `relation_citation_stripped` are degraded causes, the
same way the numeric repair and strip are. `enforce_numeric_fidelity` remains
the numeric-only entry point; `enforce_fidelity` runs both checks in the one
call.

**A derivative document is never chosen when the decision is captured.**
`mas/agents/attachment.py` reattaches a claim whose quote only *implements* a
decision (round 4's Q1: the Implementation Note, not the minutes) to the
captured sentence that states it. A candidate sentence must state every
non-period numeral the claim states, carry a decision verb and no implementation
context (the Desk, an effective date, open market operations), and share at least
one adjacent content-term pair with the claim; candidates are ranked by the
claim's own terms and pairs they contain, with the decision verbs weighted. The
replacement quote is a verbatim, offset-proved sentence from a snapshot the run
already holds. The extract node runs the pass after the planned sources are
extracted and before validation: the new claim is recorded against the better
source, the original stays in the ledger as history but leaves `state.claims`
without a verdict, so it can never be cited. A `claim.reattached` event records
the old and new source, the quote and the shared terms. A claim whose only
captured source is the directive is left exactly as it was, and a page whose
numerals differ is never a candidate however many object terms it shares.

**An unused capture is not a degraded run.** `RunState.claim_sources` records
which source each claim was drawn from. `refresh_analysis` marks an unanalysed
capture `unused` when no claim came from it, and `compute_degraded` counts only
the unanalysed captures a claim came from. The source line says
`3 captured, 2 analysed, 1 unused (deadline)` for the unused one and keeps
`unanalysed` for a needed one; `Counters.sources_unused` and the API's
`RunSummary.sources_unused` carry the count, and the per-source API record has
`unused`. `partial` keeps its phase-13 meaning (a capture was not read), so an
unused capture is still visible there; it is no longer a cause of `degraded`.

## 13m. Follow-ups on captured evidence (phase 32, additive)

A follow-up is a **new run** whose question is asked against a previous run's
captured evidence. It is not a chat history in a prompt: the parent's ledger
stays the parent's, the child validates its own claims, and every claim in
either answer still points at an immutable snapshot either run captured.

**Starting one.** `mas run "question" --follow-up <run_id>` and the API's
`POST /runs` with `follow_up_of` create the same run. The parent is refused
with one clear sentence when there is no such run, when it is a run of another
mode (build, computer or a replay), when it is still `queued`/`running`, or
when the request also asks for `fresh` — a follow-up reuses its parent only
while the cache policy allows it, and `fresh` forbids that. The magic is
refused before a trace exists: `mas` exits 2 and prints `cannot follow up:
<reason>`; the API answers 422 `invalid_request` with the same sentence.

**The field.** `RunState.follow_up_of` holds the parent's run id and is written
before the worker can see the run, so a resume keeps it. `RunState.follow_up`
is a `FollowUpReport`: the parent, `considered`/`matched`/`reused`/`fetched`,
the skip counts by reason, `claims_dropped` and `claims_validated`. Its `fetched`
is the final partition: every captured page the run did not inherit, the wider
search's included. The report's
one line — parent, sources reused, sources fetched, claims validated — is the
finish note, the CLI's `follow-up` row and `RunSummary.follow_up.line`, so the
same sentence is in the run, the table and the API.

**The inheritance rule.** At graph build the parent is resolved into its
question, its usable captures (`source_id`, `sha256`, url, title, chars,
`fetched_at`) and its claim id set. Gather asks the child's question for its
**significant terms**: lower-case alphanumeric tokens at least three characters
long and not stopwords, with numbers kept. A parent capture is inherited only
when every term appears in its own captured text (a term matches a word equal
to it or sharing its first five letters, so inflections count) **and** the
capture is inside `MAS_CACHE__MAX_AGE_S` **and** its object still hashes to its
address **and** it is not a browser challenge. With `MAS_CACHE__ENABLED=0`
nothing is inherited � that switch's meaning is that no capture is reused, so
every parent capture is counted under `cache_off` and the child fetches every
page itself while keeping the parent's question as plan context. The child keeps the parent's
`source_id` and `sha256`, marks the source `inherited_from`, and emits
`source.reused` with the parent's capture id and `inherited_from`. Inherited
captures are capped at the run's own source budget; a matching capture past the
cap is counted in `overflow`, never dropped silently. Everything else — the
plan's own queries, their search and their fetches — is the ordinary run, and
fetching stops before a page the child already holds so an inherited capture is
not captured twice. `max_sources` bounds what the child fetches itself, not the
evidence it inherits.

**Never a claim.** A follow-up's extract node reads every page it holds itself
(extraction-record reuse off), and the extractor refuses any claim id the
parent holds: a claim id is derived from `(source_id, text)`, and an inherited
capture keeps the parent's id, so re-extracting the parent's sentence would
otherwise reproduce the parent's claim id. The refused count is
`FollowUpReport.claims_dropped` and a `follow_up.claims_dropped` event; the
claim never enters the child's ledger. The child's validator judges every claim
it keeps, the writer only sees supported claims of that run, and the claim
filter is also applied to phase 31's attachment rewrite. The parent's
**question** is plan context — a follow-up such as "what about 2025?" is
unanswerable alone — never evidence, and nothing from the parent's answer enters
the child's.

**History.** A follow-up is an ordinary run with an ordinary id: `GET
/runs/{id}` reads it after a restart exactly because the SQLite index does, and
it is listed in `GET /runs` with `follow_up_of` on its summary. The dashboard
groups a child under its parent in the runs rail and renders the parent's
answer above the child's, each with its own citations and status.

## 13n. Saved answers and the one-file export (phase 33, additive)

An answer can be **named** and **handed to someone**. Both are additions around
the existing run: saving writes metadata and never touches the run's state, its
ledger or its trace, and the export reads only that state and that ledger.

**Saving is one row.** `mas save <run_id> --title "..."` and
`POST /runs/{run_id}/save` (body `{"title": "..."}`, optional) write one row in
the run index's own `saved` table: `run_id`, `title`, `saved_at`. Nothing else
is written. `mas save` refuses to name what it cannot name, in one sentence: an
unknown run, a `build`/`computer` run (there is no answer to name), and a run
that is still `queued`/`running` (its answer may still change). Without a title
the question becomes the name, collapsed to one line and cut at a word boundary
at 80 characters; an explicit title is kept as given up to 200 characters, and
a longer one is refused rather than silently cut. Re-saving renames the answer
and keeps the original `saved_at`, so a rename does not reorder a list.
`DELETE /runs/{run_id}/save` and un-starring forget the name; the answer, its
evidence and its ledger stay exactly as they were.

**The evidence stays because the ledger cites it.** `mas cache prune` deletes
only an object no claim in any run's ledger cites. Saving adds no second
protection: a saved answer's cited captures survive a short cutoff because the
claims that cite them are in the ledger, and un-saving cannot expose them.
`tests_v2/test_saved_answers.py` proves both halves on a real ledger directory:
a saved run's forty-day-old cited capture is `kept_referenced` and the run's
ledger bytes are unchanged, while an uncited capture of the same age is deleted.

**The list.** `mas saved` prints `TITLE`, `RUN`, `STATUS`, `SAVED` (the UTC
date), `WORDS`, newest save first. `STATUS` is the run's status with `(partial)`
and `(degraded)` when they apply; the causes stay where the run is opened.
`GET /saved` serves the same population in the `GET /runs` row shape, and every
`GET /runs`/`GET /runs/{id}` summary carries `saved`, `saved_title`, `saved_at`.
Both read the same table after a restart, because it is in the index every
process opens.

**The export.** `mas export <run_id> --out answer.html`,
`GET /runs/{run_id}/export.html` (an attachment) and the dashboard's *Export
this answer* link produce byte-identical documents. One HTML file, built from
the run's state and its ledger only:

* the saved title (or the question) as the document's name, the question, the
  status line, the run id, when it was asked and finished, the answer's word and
  citation counts, and when the export was made;
* the answer with every `[c_...]` marker replaced by a number assigned by first
  appearance (the same claim keeps one number everywhere), each number linking
  to the claim below;
* the lines code appended to the answer (single-source, period, figure and
  one-sided lines) as notes, never as citations;
* one card per cited claim: its text, its latest verdict and reason, the
  validator's model, version and method, the claim's exact quote and its
  offset, the validator's quote when it differs, and the source's title,
  address, capture date and `sha256` (plus its size, and whether the capture was
  reused or inherited);
* a disclosure section: every `degraded_cause`, every period, figure and
  temporal flag, every citation stripped by a failed repair, every unresolved
  disagreement, the contested question's one-sided sentence, and the count of
  uncited sentences;
* one entry per distinct capture, the verdict glossary, and a closing note
  saying the page itself is not embedded: the `sha256` identifies the evidence
  rather than reproducing it.

The file is inert by construction: one inline `<style>`, no `<script>`, no
`<link>`, no `src`, no font, no image, and a CSP meta of `default-src 'none';
style-src 'unsafe-inline'` so a later edit that added a resource would be
blocked as well as caught by the tests. Every dynamic value is escaped in its
own context. The fields are an allowlist, not a dump of the run, so there is no
path, host name or credential in the output; `tests_v2/test_saved_answers.py`
scans a produced file for a key shape, `C:\Users`, `/home/` and `Bearer`.

**Refusals.** A run still writing is refused (`... is still running; an answer
can be exported once it is finished`), a run with no answer (a build, or a run
that never reached the writer) is refused, and an answer whose marker names a
claim its ledger does not hold refuses the whole export rather than printing a
citation that opens nothing. The CLI prints the one sentence and exits 1; the API
answers 422 `invalid_request`; an unknown run is 404 `not_found`.


## 14. The explicit runtime: nodes, state, resume, cancel, replay

Phase 3 replaced the graph framework with a list of nodes and one persisted
state. Code: `mas/runtime/state.py`, `mas/runtime/engine.py`,
`mas/runtime/research.py`, `mas/providers/recorded.py`, `mas/agents/writer.py`,
`mas/tools/search.py`.

**A run is an ordered list of nodes.** A node has a `name` and an
`async run(state, ctx) -> NodeResult` that returns the new state and an optional
short progress label. Nodes do their own work (a model call, a fetch, a write)
and never write SQLite; the engine owns persistence.

**The state is typed and round-trips through JSON.** `RunState` carries
`run_id, mode, question, phase, status, sources, claims, answer, error,
counters, started_at, updated_at, completed_nodes, cancel_requested` and a few
additive fields (`degraded`, `notes`, `queries`, `model_calls`). `status` is
`running | succeeded | failed | cancelled`, plus the API's two additive values
`queued | interrupted` (section 15). Unknown fields are preserved and every
field but `run_id` has a default, so a state written by a later build loads here
with its extras intact.

**Claims are ids, not copies.** `RunState.claims` holds `c_...` identifiers; the
claim text, its quote and every verdict version live in the run's append-only
ledger. Embedding them would duplicate the authoritative record, and a later
challenge would leave every older state snapshot disagreeing with it.

**Claim ids are content-addressed.** `derived_claim_id(source_id, text)` is `c_`
plus 26 Crockford base32 characters of SHA-256 over the source id and the
whitespace-normalised claim text. That is a deliberate change from "a ULID per
claim", and it buys two things the runtime needs: a resume that re-extracts a
source produces the same ids (so the ledger reuses the claims instead of
duplicating them), and a replay reproduces the ids the answer's `[c_...]`
markers name. Source ids stay ULIDs.

**SQLite is the resume index.** `<state_dir>/runs.db`, WAL, `synchronous=FULL`,
one connection per process, parameterised SQL:

```
runs(run_id PK, mode, status, phase, created_at, updated_at, state_json,
     initial_state_json, cancel_requested, cancel_by)
nodes(run_id, name, seq, status, started_at, finished_at, error, state_json,
      PRIMARY KEY (run_id, seq))
```

`initial_state_json` and `nodes.state_json` are additive to the phase-3 sketch
and are what lets replay rebuild the state at a chosen node without re-executing
the prefix. A node's row and the run's new state are written in one
`BEGIN IMMEDIATE` transaction, then the node's `phase.finished` and `progress`
events are appended. A kill loses at most the node in flight.

**Resume** loads the state, takes `completed_nodes` from SQLite (the authority,
because a process can die after the row commits), and runs from the first node
with no completed row. Completed nodes are not re-run. A run that is not
`running` refuses to resume: failed, succeeded and cancelled are terminal.

**Ledger idempotency on resume.** `LedgerStore.add_claim(..., reuse=True)`
returns the stored record when the id and every field except `created_at` match,
and still raises for a genuine conflict; the extractor always passes
`reuse=True`. `record_extraction` skips an audit identical to one already
recorded. Without both, a crash in the middle of an extract node would double the
claim and rejected counts on the next resume.

**Cancellation is a flag, not an interrupt.** `RunStore.request_cancel(run_id)`
sets `runs.cancel_requested` (and records `cancel_by`) from any process. The
engine checks it before the first node and after every persisted node, so no
node starts after the request; the run's `RunBudget` carries the same check and
refuses a new attempt or a backoff. A node already inside a model call or an
HTTP request finishes that call: a sync callable cannot be interrupted portably,
and the state says `cancelled` only after the node it was in has returned.

**Failure.** A node exception persists `status=failed`, `error="<node>: ..."`
and a failed node row, emits `phase.finished{ok:false}` and `run.failed{kind,
message, model_calls}`, and raises `RunFailed(run_id, node, message, kind, cause,
state)`. `run.failed` is the last event of that trace. `kind` is the supervisor's
failure kind for a `SupervisorError`, `model_unavailable` when every item a
phase needed the model for lost every link, `replay_exhausted` for replay, and
the exception type name otherwise.

**Replay is against what happened.** The supervisor stores every response text
once under `<trace_dir>/objects/<sha256>.txt` and puts `text_sha256` and
`prompt_sha256` on `model.response` (additive, optional). A replay:

1. chooses a start node (default: the first node after the last node that emitted
   `source.captured`, because a capture is a live fetch that mints a new source
   id and cannot be replayed);
2. rebuilds the state at that node from `nodes.state_json` /
   `initial_state_json`;
3. starts a new trace run (`mode="replay:<mode>"`) and a new state row, seeds the
   prefix's claims into the new ledger (and their verdicts only when the start
   node is after the node that produced them), and emits `replay.started`;
4. runs the suffix with `RecordedProvider` keyed by `(role, attempt,
   prompt_sha256)`, with a same-prompt-any-attempt fallback for a call that was
   retried in the original run;
5. compares the replay ledger with the original: claim ids and content, and
   every verdict version. Emits `replay.finished` **before** the replay run's
   terminal event, because no event may follow a terminal one;
6. raises `ReplayExhausted` (typed) when the recording holds fewer answers than
   the replay asks for; a replay whose claims or verdicts differ returns a report
   with `ok=false` and the mismatches.

A replay starting at the first node of a graph with captures will ask for
capture-dependent prompts it cannot reproduce; the default start node avoids
that, and `--node` is explicit about the trade.

**Schema version handling.** Two event kinds and two optional payload fields were
added. `SCHEMA_VERSION` stays `1`: additive kinds and fields do not break a
reader (unknown kinds read as `UnknownEvent`, and payloads are opaque on read),
while a *newer* build reading an older trace sees no `text_sha256` and reports
"not replayable" instead of inventing answers. Deleting a kind or changing a
required field is still a breaking change and would bump the version.

**The research graph.** `plan` (one `classify` call; junk falls back to one
query) -> `gather` (search, fetch up to `max_sources`, snapshot each; a failed
fetch is a recorded `SourceRef.error`) -> `extract` (claims per source, quotes
checked by code; the pending pages are read together, bounded by the run's
concurrency, default 2) -> `validate` (bounded concurrency, default 2, over the claims)
-> `write` (supported claims only) -> `finish`. A source that fails to fetch or
extract is recorded and does not stop the run; extract or validate failing on
*every* item fails the run, because that is the model being unreachable, not the
sources being empty. Zero supported claims is a successful run with an empty
answer and a stated reason.

**The writer.** One `write` call with the supported claims, their ids and their
source URLs. Code then resolves every `[c_...]` marker against the supported
set: a marker naming a contradicted, ambiguous, insufficient, unvalidated or
unknown claim is stripped and counted in `stripped_citations`; sentences with no
marker are counted in `uncited_sentences` and kept; the word cap (220) drops
whole sentences from the end and never cuts one. `Answer(text, cited_claim_ids,
uncited_sentences, stripped_citations, word_count, reason?)`. The one thing code
does not attempt is a substring test of "the answer contains only supported
claims" — a paraphrase is not a substring — and section 13's honest limitation
applies here unchanged.

## 15. The phase-4 HTTP API

One process serves the API and runs up to two runs at once (phase 39; it was one
at a time), from a bounded queue of two waiting runs. Each run has its own
budget, supervisor, ledger and trace writer; the stores two runs share - the
SQLite state index, the capture object store and its two JSONL indexes - take a
lock per write. A run started through the API writes the same trace, ledger and
SQLite state a CLI run writes; the API keeps no second copy of a run's history.

**Two additive statuses.** A run created by `POST /runs` is `queued` until a
worker starts it, then `running`. If the API process dies, every run whose
writer lock is no longer held is marked `interrupted` at the next startup: it
has no terminal event and nothing will write it again. `interrupted` is
terminal, and so are `failed` and - for a resume - `queued` is not: a run that
stopped can be continued from its first node with no completed row. Resuming is
always explicit: `POST /runs/{id}/resume`, the dashboard's Resume button, or
`mas run --resume <run_id>`. A run the CLI is still writing holds its writer
lock, so the API leaves it alone.

**Endpoints.** All JSON except the stream. Errors are
`{"error": {"kind", "message"}}` with a stable `kind`; no stack trace is ever in
a body.

| method | path | answer |
| --- | --- | --- |
| GET | `/` | the phase-5 dashboard page (HTML; §16) |
| GET | `/api` | a JSON index naming every endpoint |
| GET | `/health` | version, provider, breaker states, queue depth, `provider_configured` (never a key) |
| POST | `/runs` | 202 `{run_id, status}`; `mode="research"` needs `question` (max 2000 chars), `mode="build"` needs `brief` (max 4000); `fresh: true` (research only, phase 15) bypasses the source cache and is refused with 422 on any other mode; `follow_up_of` (research only, phase 32) asks the question against a finished research run's captured evidence and is refused with 422 when the parent is missing, of another mode, still running, or combined with `fresh`; 422 for the wrong or missing field; 429 when the queue is full |
| GET | `/runs?limit=` | `{runs: [summary], count}` |
| GET | `/runs/{run_id}` | `{run_id, state: RunState, summary, conflicts}` |
| GET | `/runs/{run_id}/conflicts` | every disagreement group with its sources joined in: numeric (`value_mismatch`, `cross_measure`) and qualitative (`qualitative_contradiction`, with the judged `judgement`); `{run_id, conflicts, count, outcome}` |
| GET | `/runs/{run_id}/stream` | SSE, section 6 |
| GET | `/runs/{run_id}/claims` | claims with their latest verdict, source id and the answer span of the `[c_...]` marker |
| GET | `/runs/{run_id}/claims/{claim_id}` | one claim, every verdict version, the evidence quote and offset, the source metadata |
| POST | `/runs/{run_id}/claims/{claim_id}/challenge` | 200 with the appended verdict version; 409 for a live run |
| GET | `/runs/{run_id}/sources/{source_id}` | snapshot metadata and text, first 20 000 chars unless `?full=true` |
| GET | `/runs/{run_id}/trace?since_seq=` | events after `since_seq`, 500 per page, `next_since_seq` as the cursor |
| POST | `/runs/{run_id}/cancel` | 202 once the flag is set; 409 only when the run was already terminal |
| GET | `/runs/{run_id}/files` | a build's generated files, relative and sorted, with sizes |
| GET | `/runs/{run_id}/files/{path}` | one UTF-8 text file, at most 1 MB, path traversal refused (400) |
| GET | `/runs/{run_id}/artifacts/page.html` | the built page with a `Content-Security-Policy` header and `nosniff`, for a sandboxed iframe and a download |
| GET | `/runs/{run_id}/actions` | the computer action audit: requested/completed pairs, captures, budget and stop reason |
| GET | `/saved` | saved answers, newest save first, in the `GET /runs` row shape |
| POST | `/runs/{run_id}/save` | `{title?}` -> `{run_id, saved, title, saved_at}`; metadata only |
| DELETE | `/runs/{run_id}/save` | `{run_id, saved: false, cleared}`; the answer is untouched |
| GET | `/runs/{run_id}/export.html` | one answer as one self-contained HTML attachment |
| GET | `/runs/{run_id}/captures/{name}` | one PNG the run captured, served by name after the trace proves the name |
| POST | `/voice/transcribe` | multipart audio -> `{text, chars, filename}`; 501 `voice_unavailable` without the extra |
| POST | `/voice/speak` | `{text}` -> `audio/wav`; 501 `voice_unavailable` without the extra |

**The stream closes for a run that cannot produce more.** After the terminal
event the stream closes, as section 6 says. An `interrupted` run will never
write a terminal event, so its stream closes after a short grace period with no
synthetic end frame: the client reads the status from `GET /runs/{id}` and must
not present the run as a success.

`title` is additive on a source snapshot (phase 5): the document's own
`<title>`, collapsed and bounded, or `""` when the format has none. A claim
detail's `source` block carries it, so an evidence panel can name a capture
without guessing from its URL or its first line.

**Capture age is additive on every source payload (phase 15).** `GET
/runs/{id}/sources`, the claim detail's `source` block and `GET /runs`'s summary
carry `reused`, `age_s` and `captured_ago` (the words: `now`, `2 days ago`); the
claim detail's `evidence` block carries the same facts plus `captured_at`, the
capture's timestamp. `RunSummary.sources_reused` and `RunSummary.fresh` say what
the run did with the cache. A reused source's `fetched_at` is the **capture's**
time, never the run's.

**A follow-up is visible on the wire (phase 32).** `GET /runs`'s summary and
`GET /runs/{id}`'s `state` carry `follow_up_of`; the summary also carries
`follow_up`, the report's counts plus its one-line `line`. Selecting the child
is an ordinary `GET /runs/{id}`: no endpoint is follow-up-specific, and the
dashboard loads the parent with that same route.

**A saved answer is visible on the wire (phase 33).** Every run summary carries
`saved`, `saved_title` and `saved_at`; `GET /saved` returns the same rows for
the saved answers newest first, from the index's `saved` table rather than from
the recent-runs window, so a link to an old saved answer still resolves.
`GET /runs/{id}/export.html` serves the file as `text/html` with
`Content-Disposition: attachment`, `Cache-Control: no-store` and the same CSP the
document carries in its own meta.

**Local-first.** The server binds `127.0.0.1:8766` by default. A non-loopback
host requires `MAS_API_TOKEN` and then a bearer token on every route except
`/health`; the process refuses to start without it. No CORS unless
`MAS_API_CORS_ORIGINS` names origins, a 1 MB request-body cap, and per-endpoint
timeouts (the stream is exempt by design).

## 16. The phase-5 dashboard

One page, `GET /`, served by the same process that serves the API: plain ES
modules and one stylesheet in `mas/dashboard/static/`, no build step, no
package manager, no CDN. It reads only the endpoints in §15; the client's whole
configuration surface is `GET /health`, which is why that route never carries
the key, its masked form, or a credential.

**The page is three regions and one sheet.** Runs on the left, the composer and
the answer in the middle, and an evidence panel that opens from a citation chip.
Above 1180 px the panel is a third column, so the claim and its quote are on
screen together; below that it is an overlay, and below 860 px it is a
full-screen sheet. The answer is set in a reading serif at a 52ch measure, with
the citation as a footnote numeral after the sentence's punctuation.

**The stream is the only thing that changes a live run.** `stream.js` opens an
`EventSource` on `/runs/{id}/stream`, registers one listener per kind (a named
SSE event never reaches `onmessage`), and applies a frame only when its `seq`
is greater than the last applied one. That makes the server's inclusive replay
idempotent. A `seq` that is not `last + 1` is a gap, not a new event: the page
reloads the run's recorded state rather than pretending the missing events did
not happen. The terminal event closes the source; a stream that closes without
one is resolved by asking `GET /runs/{id}` for the status, and an `interrupted`
run is rendered as interrupted.

**A finished run is read, never re-run.** Selecting it loads `GET /runs/{id}`
and `/claims`, and reads the trace only to find its terminal event (`kind` for a
failure, `by` for a cancellation). Loading the same run again makes no model
call and appends no event; the browser test asserts both.

**Draft and validated are different states, not different shades.** A claim with
no verdict renders as *checking* (a dashed, muted chip; "checking…" in the
evidence list) and never as support. `unvalidated` is the store's value, not a
verdict. The answer's chips use the same claim states, and a chip naming a
claim that is not `supported` is struck through and labelled as not evidence;
the writer strips those markers, so the renderer is the second line of defence.

**A follow-up shows both answers (phase 32).** On a finished research run the
answer's meta row offers *Ask a follow-up*; the composer then says what it is
following up on and sends `follow_up_of`. The child's page renders the
parent's question and answer above its own, with the parent's citation chips
opening the parent's evidence and the child's chips the child's; the parent
block names its status, and the run's own answer is unchanged below it. The
runs rail nests a follow-up under its parent (an indented row), never
presenting it as an unrelated run, and a follow-up of a follow-up nests one
level deeper so the whole chain stays visible. Both the banner and the parent
block are hidden by their `hidden` attribute, so an ordinary run shows neither.
This is the existing run view, not a chat: one finished run at a time, and the
pair is the two runs' recorded answers.

**A saved answer has a star and a file (phase 33).** Under a finished research
run's answer, a star names it (`window.prompt` with the question as the default,
so nothing is unnamed by accident) and a link downloads the export. A saved
answer's row in the rail shows the name it was given under the question it
answered, and the rail separates saved answers into their own *Saved* group fed
by `GET /saved` rather than by the thirty recent runs, so an old saved answer
stays reachable. A whole follow-up chain moves with the answer it stands on, so
a child is never separated from its parent by a rail heading. The page opens
any run id in the URL even when that run is not in the rail, which is what makes
a saved answer a link. Un-starring says the name was removed and leaves the
answer on screen.

**A reused capture says when it was captured.** A source the run did not fetch
is rendered as `reused, captured 2 days ago` in the panel's Source section (a
fresh one as `captured now`), with the capture's absolute timestamp on the
element's title, and a claim resting on such a capture carries a quiet
`panel__reuse` line saying so. The panel never says "fetched" about a page this
run did not fetch (phase 15).

**A challenge appends.** The panel's Challenge button posts to
`/runs/{id}/claims/{claim_id}/challenge`, then re-reads the claim and renders
whatever history exists: the new version first, every older version below it,
with its own reason, quote, validator model and timestamp. The old versions are
never edited in the page or on disk.

**States, not fallbacks.** Empty (no runs yet: the composer with three example
questions), live (phase, elapsed, sources, claims, verdict tally, cancel),
failed (`run.failed.kind` mapped to a sentence, the raw message below it, and
"Ask this question again"), cancelled ("Cancelled at <phase>", no answer,
partial evidence still marked unvalidated), interrupted (the resume command,
never a spinner), and a successful run with no supported claims ("the run did
not guess"). A run that is green but `degraded` says how many sentences carry no
citation, next to the answer.

**Stub mode.** `MAS_PROVIDER=stub` resolves every role to `mas.providers.stub`,
a scripted provider with a three-source corpus, and swaps the research graph's
`search` and `fetch` tools for the same fixture corpus. The runtime is the real
one - engine, trace, ledger, quote guard, citation check, SSE - so a run works
with no gateway, no key and no network. The corpus is a result with a catch:
three supported claims and one the source appears to state and corrects in the
same page. Two demo hooks, both local to that module: a question starting with
`[fail]` makes the writing call fail with `auth`, and `MAS_STUB__DELAY_S` slows
every answer so a live run can be watched or cancelled.

**One deliberate limitation.** With `MAS_API_TOKEN` set, every route but
`/health` requires a bearer token, and the page cannot send one on navigation or
on an `EventSource`. The dashboard is therefore a loopback, no-token surface in
this phase; a token-protected deployment answers `401` until a later phase adds
a prompt and a stream that can carry a credential. Nothing is exposed by the
page itself: it has no embedded configuration and no key.

## 17. Build mode

Phase 6 puts a second graph on the same runtime. A person asks for a page with a
`brief`; the run plans its sections, writes them, assembles one HTML file,
checks it deterministically, reviews it, fixes what the review can point at, and
finishes. `mode="build"` is the trace's and the state's word for it.

**The graph.** `plan` -> `draft_sections` -> `assemble` -> `checks` -> `review`
-> `fix` -> `finish`. Planning is one `classify` call returning
`{title, sections:[{heading, brief}]}`; the cap of eight is applied in code, and
a plan with no usable section fails the run (there is no page to build). Drafting
is one `write` call per missing section, in plan order, each recorded as a
`build.file` under `sections/`. `assemble` writes `page.html`. `checks` records
one `build.check` per deterministic rule. `review` is one `validate` call (a
different family from the writer) returning typed findings. `fix` applies only
the blocking findings whose section exists, then re-runs the checks; it performs
a second review round at most, and never a third. `finish` reports the remaining
blocking findings, whether every check ran and passed, and what it could not
check; it sets `degraded` when anything is non-clean, and lets the engine write
the terminal event.

**The change record.** A `build.file` event says which file was written, whether
it was created or replaced, and how many bytes it now holds. That is not enough
to read a rewrite: the bytes before it are gone. Every replacement of an
existing file therefore appends a unified diff to `<build_dir>/<run_id>/changes.diff`
(`--- a/<path>` / `+++ b/<path>`), and the event's `diff` field names that
receipt. A created file has no before and no diff entry; the file is its own new
content. The receipt is listed by `GET /runs/<id>/files` like any other
workspace file, so the dashboard can open it as text. A fix that rewrites a
section and splices the page appends two entries (the fragment and `page.html`);
a section rebuild appends the same two.

**The workspace.** `<build_dir>/<run_id>/` holds `page.html` and
`sections/<name>.html`; a build never writes outside it. A section name is a
slug (`^[a-z0-9][a-z0-9-]{0,63}$`). A path is a POSIX relative path whose
resolved target is inside the workspace; an absolute path, a drive letter, a
backslash, or a `.`/`..` component is refused before any read. Two builds never
share a directory, which is what makes "two builds do not contaminate each
other" a property instead of a hope.

**Section replacement.** A fragment and its wrapper are separated by marker
comments, `<!-- build:section:<name>:start -->` and `...:end -->`.
`mas.runtime.cli build --run-id <id> --section <name>` (the run id defaults to
the most recent build with a page) rewrites that fragment and splices only the
bytes between its markers; every other section and the page's scaffold stay
byte-identical. The rebuilt page is run through the six built-in checks before
anything is written: a replacement that would fail one is refused, named in the
error, and leaves the fragment, the page and the receipt byte-identical. (The
operator's `check-command` is not re-run; it may depend on a workspace context
this post-run edit no longer has.) It is a post-run file edit: the run is
terminal, and §2 forbids an event after the terminal one, so no event is
appended, the supervisor for the rewrite is built without a trace, and the
before/after goes into the workspace's `changes.diff` instead.

**Checks, all deterministic.** `html-parses` (every non-void tag closes in
order), `no-duplicate-ids`, `internal-anchors-resolve` (every `href="#id"` has
a target), `no-template-syntax` (none of `{{`, `{%`, `${` — RIS-36's class),
`utf-8` (the bytes decode as UTF-8), `title-non-empty`, and optionally
`check-command`, a trusted operator-supplied shell command run in the
workspace with a timeout, whose exit code and last twenty output lines are
recorded (the local CLI sets it; the HTTP API never accepts it from a request). A check that
cannot run is `skipped` with its reason and is never `passed`. A failed check
does not fail the run; it marks it `degraded`, because the page is still
delivered and the report has to say what a reader must not trust. A skipped
check is the same kind of fact and gets the same treatment: the run is
`degraded`, `build.finish.checks_ok` is false, and `build.finish.not_checked`
names it, so "everything passed" can never be read over a check that never ran.

**A planner that could not plan.** A planner answer that needed the supervisor's
one repair and still carried no sections fails the run naming that cause (the
answer was not the agreed JSON), not as an empty plan it never received. A
planner that returned the agreed JSON with no sections fails with the plain
"no sections" sentence. Either way nothing is written: the plan node precedes
the workspace's creation, so a failed build leaves no page, no fragment and no
directory behind.

**Findings.** A finding is `{section, line?, severity, issue, suggested_fix}`.
`line` is a 1-based line in the assembled, numbered page and is used to point
the rewrite; a finding without a line is still applied when its section exists.
A finding naming a section that is not in the plan is recorded with
`build.fix` with `ok:false` and reported in `build.finish.remaining`; it is never
invented into a section. Two review rounds are the ceiling. A build with
remaining blocking findings, a failed check or a skipped check still succeeds
and is marked `degraded`.

**Resume.** A build killed while drafting resumes at `draft_sections`; a
non-empty fragment already on disk is treated as written and skipped. The
resumed run does not emit a second `build.file` for it and does not call the
model for it, so a section cannot be duplicated by a resume. The real crash is
exercised in `mas/evals/build.py` with a child process killed by `os._exit`.

**Mode registration.** A mode is named in four places, and adding one means all
four: `mas.runtime.cli.MODES` (the `run --mode` choice), the API's
`SubmitRunRequest.mode` literal, `RunManager._build_graph`'s per-mode factory,
and the dashboard's composer `<select id="mode">`. The state's `mode` is the
trace's word and is what `resume` reads to pick a graph. `build` is
`build_graph`; `research` is `research_graph`; `replay` is research-only and
refuses a build.

## 18. Computer use, the cursor overlay and voice

Phase 7 lets a run drive the machine it runs on. That is a different risk class
from a fetch: a fetched page can be wrong, a click on a person's PC can do
something that cannot be undone by deleting a file. The design is therefore
permission first, an event for every action, and a stated reason for every stop.

**The permission is the run's, recorded twice, and says one sentence.** Every
computer tool is ``effect="external"``, so the registry's default policy refuses
it before validation and leaves no event. A run may only use them when it was
created with computer use allowed: ``--allow-computer`` on the CLI,
``allow_computer: true`` on ``POST /runs``. Both are off by default, and the
permission is written to ``run.started.allow_computer`` and to
``state.allow_computer``; a graph built without it raises
``ComputerNotAllowed`` before the first observation. The registry's
``Permissions`` policy is the enforcement point (phase 7 uses
``ComputerPermissions``, which allows ``external`` only when the flag is set);
the node does not carry a second policy of its own. The refusal is one sentence
defined once (``COMPUTER_NOT_ALLOWED_MESSAGE``): the API's 403, the manager, the
CLI's exit 2, ``run_computer`` and every one of the eight tools (through the
policy's ``deny_reason``) say the same words, and a denied tool leaves the
backend untouched.

**Every action is an audit pair.** ``action.requested`` is written immediately
before the callable runs, ``action.completed`` immediately after, with
``outcome`` in ``ok``, ``refused``, ``unsupported`` or ``failed``. A requested
action always has exactly one completed event, including when it was refused or
the tool raised, so ``GET /runs/{id}/actions`` can pair by ``index`` and a
requested event with no completion is visibly an interrupted run rather than a
silent gap. The event never carries a key or a document, only the action, the
target label and the normalised point.

**Coordinates are normalised over the whole desktop and a resolution change is
a refusal.** A coordinate-bearing tool takes ``x``/``y`` in 0..1 plus the
``capture_width`` and ``capture_height`` the pair was computed against. The
capture is the virtual desktop - every monitor, via
``ImageGrab.grab(all_screens=True)`` - and its origin is part of the mapping:
on a layout with a screen left of the primary, 0.25 is -960 px from the primary,
not 0.25 of it. ``PyAutoGuiBackend.screen_bounds()`` answers
``GetSystemMetrics(76..79)``; a backend without it keeps the old single-screen
answer. The focused window's controls are normalised against the same rectangle.
Before converting, the tool asks for the current bounds and compares them with
the bounds the capture recorded; if the size *or the origin* differs, the result
is ``status="refused"`` with ``reason="resolution_changed"`` and no click, move
or scroll is sent to the backend. Clamping the point into the new space would
turn a safe refusal into a click on an unknown control. ``computer.capture``
records the same origin (`left`/`top`, additive) so a reader can map an
`action.requested` point back to its monitor without guessing.
``tests_v2/test_computer_tools.py`` maps a fake ``(-1920, 0, 3840, 1080)``
layout, including a monitor added on the right that leaves the primary's size
unchanged; `test_computer_runtime.py` round-trips a click through the recorded
event.

**The model never invents a coordinate it did not see.** The decision is one
typed call: ``{done, summary, elements:[{name,x,y}], actions:[...]}``. Code
validates it before anything runs. ``done`` and ``actions`` together are
ambiguous (``done_with_actions``); a click/move/scroll target must be an element
described in the same response (``unknown_target``); that element must match a
window or control in the observation (``unknown_element``); a type needs text, a
key needs a key, and a focus needs a window that was observed. The action list
is refused, not truncated, when a response carries more than three actions. A
refusal writes ``computer.decision{ok:false,reason}`` and fails the run with kind
``invalid_decision``; no ``action.requested`` follows, so nothing touched the
desktop.

**The budget is stated, never silent.** ``--max-actions`` defaults to 40 and the
hard cap is 50. The loop stops at the limit with
``computer.finish{reason:"budget", actions, budget, detail}``, where ``detail``
says how many of the limit were used and how to raise it,
``state.degraded=true`` and the same sentence in the state's note; the run still
succeeds, because a bounded partial task is not a crash. The report names the
model (``provider:model``) that answered each decide call. ``done``, ``budget``, ``cancelled``, ``empty_decision`` and
``observation_limit`` are clean stops; anything else (a resolution change, an
unsupported backend, a failed action) is a typed failure, and ``run.failed.kind``
is the action's own reason (``resolution_changed``, ``unsupported``, ...), not
the exception class name.

**Escape is the hatch.** The overlay hides on Escape only after it has armed
(shown at least once) and calls ``RunStore.request_cancel(by="escape")`` once.
The action loop checks the cancel flag before every action and before every
observation, so at most the in-flight action completes; the terminal event is
``run.cancelled{by:"escape"}``. Escape is never a keyboard shortcut sent to the
run; it is a local read of the key state by the overlay process.

**The overlay is driven by the trace, not by the agent.** The agent code has no
UI: it emits the same ``action.*`` events every other step emits. A small
observer tails the run's trace file, aims the pointer on ``action.requested`` and
pulses on ``action.completed``. Geometry and timing are pure
(``mas/overlay/geometry.py``) and the window is a renderer
(``mas/overlay/window.py``), so the glide, the clamping to three screen sizes,
the settle and glide durations from settings, and "a disabled overlay constructs
nothing" are all testable without a display. The Windows layered-window ordering
is kept from the old overlay: ``WS_EX_TRANSPARENT`` is written **after** the
window is mapped, because writing it first stops a layered window from
compositing at all. The same root must not keep the foreground: Tk activates a
new root as it is created, so the overlay records the window that had focus and
puts it back at once and on every frame it is stolen
(``tests_v2/test_overlay_live.py``); its own window is filtered out of every
observation, because reading a layered, always-on-top Tk window's accessibility
tree is what made ``window.list`` time out. The canvas covers the virtual
desktop and its panels are placed at canvas point plus the desktop origin, since
Tk's ``+x+y`` geometry cannot express a negative absolute position.
``--no-cursor`` / ``MAS_CURSOR=0`` builds no window, no thread and no Tk
interpreter.

**One node, because a desktop is not resumable.** The engine's resume contract
re-runs the first node with no completed row. Re-running an observe/act node
after a crash would repeat an action whose completion may not have been written,
against a screen that has changed. The observe -> decide -> act loop therefore
runs inside the single ``computer`` node (each iteration still writes its own
``computer.capture``, ``computer.decision`` and ``action.*`` events), followed by
a named ``finish`` node. ``mas.runtime.cli resume`` refuses a computer run with
that reason; starting a new one is the honest recovery.

**Captures are files under the run, served by name.** ``screen.capture`` writes
``<capture_dir>/<run_id>/capture-NNNN.png`` and the trace records the name, size,
digest and the window titles seen. ``GET /runs/{id}/captures/{name}`` accepts a
plain PNG file name only, and only after a ``computer.capture`` event in that
run's trace names it; a name the trace does not know is a 404, and a path is a
400/422. The dashboard's computer tab shows the latest capture, every action with
its outcome, the actions left, and a red "driving this PC" banner while the run
is live.

**Voice is an optional extra, never a core dependency.**
``POST /voice/transcribe`` accepts multipart audio and answers text through
``faster-whisper``; ``POST /voice/speak`` answers a WAV through ``pyttsx3``
(SAPI on Windows). Both imports are guarded inside the functions that need them,
both endpoints answer ``501 voice_unavailable`` with a message naming
``[voice]`` when the extra is absent, and the API starts and serves every other
route without it. A clip that cannot be decoded, contains no words, or is over
the module's cap is a request problem on a working service, and answers
``422 invalid_request`` with the reason instead of claiming speech is missing.
The multipart body is parsed with the standard library's
``email`` parser on purpose: ``python-multipart`` is a FastAPI extra, and adding
it to core to accept an upload would be a dependency the voice feature was not
allowed to add. Audio is bounded by the API's body cap as well as the module's
own limit.

**Mode registration.** ``computer`` is named in the same four places as
``build``: ``mas.runtime.cli.MODES``, ``SubmitRunRequest.mode``,
``RunManager._build_graph`` and the dashboard's composer ``<select>``. The
``computer`` model role is a heavy-chain role in ``settings.roles``; stub mode
resolves it to the scripted provider, whose computer branch is a three-
observation demo task.

**Lineage.** This is a port of ``src/computer.py``, ``src/overlay.py``,
``src/cursor_anim.py`` and ``src/voice.py``: the old behaviour (action budget,
per-action labels, a transient overlay, Whisper's noise-tag cleanup, CUDA-to-CPU
fallback) without their coupling to the v1 settings, LangChain tools, the
``src.activity`` bus or a module-level action counter. The old global counter is
now the run's ``state.computer_actions`` and the per-run budget; the old bus is
now the trace; the old agent-owned overlay calls are now an observer.

## 19. The run status word: `degraded` means a failed step (phase 22)

For a research run, `degraded` is not "the answer has a finding". It is one
thing: **the run produced an answer and a step it needed failed and was worked
around.** The
definition lives in code (`mas/runtime/degraded.py`) and each cause is a record
on `RunState.degraded_causes`, with a stable code and the sentence a person
reads.

| code | means |
| --- | --- |
| `search_rotated` | a search provider was challenged and another served the query |
| `search_unavailable` | a planned search no provider could serve |
| `source_unanalysed` | a captured source the answer needed could not be analysed |
| `validation_failed` | a claim validation call failed and the claim was dropped |
| `consistency_check_failed` | an ambiguity or qualitative label call failed and fell back |
| `numeric_repaired` | a figure the evidence did not state was repaired |
| `numeric_citation_stripped` | the repair failed, so the sentence lost its citation |
| `relation_repaired` | a temporal relation the quote did not state was repaired (phase 31) |
| `relation_citation_stripped` | the relation repair failed, so the sentence lost its citation (phase 31) |
| `evidence_one_sided` | a contested question's contrary search ran and its pages could not be read (phase 30) |

A run with an empty answer is never degraded: the answer's `reason` is the honest
signal, and the definition requires an answer to have been produced.

What is **not** a cause: a period flag, a conflict, a single-source figure, an
uncited connective sentence, a stripped unsupported marker, a page that refused
the fetch, a search that legitimately found nothing, a contested question whose
contrary search found nothing to read (phase 30), a capture no claim was drawn
from (an *unused capture*, phase 31), and a verdict of `contradicted` or
`insufficient_evidence`. Those are findings, and they are already on the record
and in the answer's own lines. The round-2 audit found the
word doing both jobs: Q2/Q6/Q7 were degraded for an honest limitation sentence,
while Q3/Q8 were not degraded although a provider was challenged and another
served. Phase 22 inverts both.

The CLI status row names every cause and never prints a bare `degraded`,
`FinishNode` writes a note naming them, and `run.finished` carries the codes in
its `degraded_causes` payload.

A model call that answered through a later link is **not** a degraded cause
(phase 23). It is a worked-around step, but branding a complete answer degraded
because the gateway throttled link 1 would take the word back to meaning "the
gateway was busy". The fallback lives on `RunState.model_calls`, the CLI's
`MODEL CHAINS` section and the terminal event's `model_calls` payload.
