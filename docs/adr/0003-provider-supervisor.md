# ADR 0003 — The provider supervisor: transient-only retries, quality faults never trip the breaker

Status: accepted, 2026-12-05.

## Context

Every model call in v2 goes to a gateway (or an optional local Ollama) that can
fail in different ways: a rate limit, a timeout, a dropped connection, a 5xx, a
bad key, a context overflow, an empty completion, a reasoning-only completion,
invalid JSON, a truncated answer. Treating them all as "retry" turns a broken
answer into a slower broken answer; treating them all as "fail" throws away a
run over a momentary rate limit.

The product also needs a hard ceiling. A run has a wall-clock deadline, and no
retry loop may outlive it. And a failure has to be *typed*: a run that ends must
say why in one word the API, the dashboard and a person can read.

## Decision

One supervisor (`mas/supervisor.py`) owns every model call.

- **One budget object per run.** `RunBudget` carries the deadline, the attempt
  caps, the backoff base and jitter. Every sleep and every request timeout is
  clamped by `remaining_s()`, so no policy can outlast the deadline.
- **Role chains, not one model.** A role resolves to an ordered list of
  `(provider, model)` links. `pooled-model` leads the heavy roles;
  `pooled-deepseek` leads validation, repair and classification, and is also the
  second link elsewhere. Extraction and validation deliberately lead with
  different model families.
- **Transient faults retry the same link.** `rate_limit`, `timeout`, `network`
  and `server_error` back off 0.5 s doubling with 0–25 % jitter, capped by the
  provider's `Retry-After` and by the deadline.
- **Terminal faults move on after one call.** `auth` and `context_overflow` are
  not retried on that link; a 404 for a model id is in this class.
- **Quality faults are repaired once, not retried.** `empty`,
  `reasoning_only`, `invalid_json` and `truncated` spend at most one call with
  the `repair` role, the original prompt, the parse error and the schema.
  Deterministic cleanup happens first and is recorded as `ok`.
- **The breaker counts availability only.** Three consecutive transient
  failures open a `(provider, model)` link for a cooldown; one half-open probe
  closes it. A quality fault is proof the provider is up and resets the count.
- **Skipped links emit no `model.*` event.** No attempt was made, so no
  `model.request` is written; `Supervisor.health().skipped_open` counts skips.
- **Exhaustion is a typed failure.** The supervisor raises `SupervisorError`
  with a `kind`, the attempts made and the last link; the engine writes
  `run.failed` with that kind. There is no fabricated completion and no
  "degraded" prose standing in for an answer.

## Consequences

- **Good:** a dead gateway produces a fast, typed failure instead of a run that
  burns its whole budget; a rate limit is survived; a malformed completion gets
  one repair attempt and then fails honestly; one flaky provider does not take
  out every role because the breaker is per `(provider, model)`.
- **Cost:** a quality fault costs one extra call. A retry can double the latency
  of a call that would have failed anyway. The supervisor is the only caller of
  providers, so a new adapter has to fit its protocol.
- **Observable:** every attempt, retry and failure is an event. The `providers`
  eval suite scripts each class and asserts the trace rather than the prose.

## Alternatives considered

- Retry everything with exponential backoff: rejected. A 401 retried three
  times is three wasted calls and a slower failure; invalid JSON retried is the
  same invalid answer twice.
- Fail over on the first fault: rejected. A single rate limit would move the
  run to a different model family mid-answer and make replay and comparison
  meaningless.
- A degraded answer when every link is exhausted: rejected. It is exactly the
  failure mode the evidence model exists to prevent.
