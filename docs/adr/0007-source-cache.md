# ADR 0007 — Reuse a capture while it is fresh, and say how old it is

Status: accepted, 2026-12-08. Adds phase 15 to v2. Extends ADR 0002.

## Context

Every research run costs 300–600 seconds and tens of thousands of tokens, and a
good part of that is paid for pages the ledger already holds. The snapshot store
has kept the exact extracted text since phase 2a: the bytes a verdict is checked
against are on disk, addressed by their SHA-256, re-hashed on read. Refetching
the same URL buys nothing except latency, tokens, and a chance for the page to
change between the claim and the answer.

The same store is also unbounded. Every capture is kept for ever, including the
ones no claim ever cited, and nothing in the system says how much disk a year of
runs is using.

Two failure modes have to be designed out, and they pull in opposite directions:

- **A stale page silently passing as fresh.** If a run reuses a capture, an
  answer that cites it is resting on evidence from some earlier moment. If that
  is invisible, the answer claims a currency it does not have.
- **A cache that remembers failures.** A 403 cached for a week turns one bad
  minute at a publisher into a week of missing evidence.

## Decision

1. **An index written by the capture path, never beside it.** `cache.jsonl` gets
   one line per capture from `SnapshotStore.put`, under the same lock as
   `sources.jsonl`. The index cannot drift from the capture record because the
   same call writes both. A separate indexer was rejected: it would be a second
   writer that can crash between the two files.
2. **The key is the normalised URL.** Case in scheme and host, `www.`, a default
   port, a trailing slash, a fragment, `utm_*` and the other tracking parameters
   are not page identity; a meaningful query parameter is. This is the same
   `normalise_url` the wider search already dedupes with, moved into the cache so
   there is one rule instead of two.
3. **Freshness is a setting, and the bypass is a fact about a run.** The window
   defaults to seven days (`MAS_CACHE__MAX_AGE_S`); `--fresh` and
   `{"fresh": true}` refuse the cache for one run and are written into
   `RunState.fresh` before the run starts, so a resume cannot quietly change the
   experiment.
4. **A hit is a capture, not a copy.** A reused page keeps the earlier capture's
   `source_id`, object and timestamp, and the run reads it again — extract and
   validate are not reused, because a claim is a fact about this run and a
   verdict is never inherited. The alternative (re-put the text with a new
   timestamp) would create a capture that never happened and make the evidence
   cite the run's clock.
5. **A hit that cannot be verified is a miss.** `lookup` re-hashes the object.
   Missing or mismatched bytes are a miss with a reason in the trace, never a
   hit. `put` also repairs an object that no longer hashes to its address,
   because otherwise disk damage is permanent: a refetch of the same page
   produces the same address, the file is never replaced, and every later read
   fails while the run that fetched it again looks healthy.
6. **Never cache a failure.** Non-2xx, empty text and a failed extractor are
   refused by the index (and by the capture path before it). A 403 is retried
   next run.
7. **Age is shown wherever the evidence is.** `SourceRef` carries `reused` and
   `age_s`; the CLI prints a cache row; the API puts `reused`, `age_s` and
   `captured_ago` on every source payload and `captured_at` on a claim's
   evidence; the panel prints `reused, captured 2 days ago` and never
   `fetched` for a page the run did not fetch.
8. **Prune is reference-safe and dry by default.** Only objects whose every
   capture is past the cutoff and that no claim in any run's ledger cites can be
   deleted, and `--yes` is required. `kept_referenced` is reported because it is
   the number a person needs before running the command again.

## Consequences

- A second run over the same URLs makes no HTTP requests and skips the fetch
  path entirely. It still spends its extraction and validation tokens: the
  savings are latency and request count, not the model bill.
- The index grows with captures, not with URLs. `prune` and `stats` are the
  controls, and both are in the CLI rather than in a cron job.
- A capture inside the window can be up to `max_age_s` old. That is now visible
  on the source, in the claim's evidence, and in the run summary, so a reader can
  decide whether it matters.
- `--fresh` exists because "the page changed" is a real reason to re-read it, and
  a run that cannot be told to ignore its own cache would make the operator
  delete files to force a refetch.
- With the cache off the index is still written: turning the cache on later can
  reuse everything captured while it was off, and the setting is not also a
  switch for whether the ledger records what it saw.

## Alternatives rejected

- **Cache the extracted claims and their verdicts too.** The big saving, and the
  wrong one today: a verdict is a judgement about a claim the run made, and
  reusing it would make a run's evidence depend on a previous run's model. A
  later phase can do it with an explicit provenance model; phase 15 does not.
- **Content-address the URL by the page body.** Reuses nothing, because the
  point is to avoid the request that would compute the body.
- **Cache failures with a backoff.** Turns a temporary refusal into a durable
  one and hides the publisher's recovery.
- **Delete on a size budget instead of on age and references.** A size target
  cannot say *which* capture to drop, and dropping a cited one is not an option
  at any budget.
