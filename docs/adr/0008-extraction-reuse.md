# ADR 0008 — Reuse an extraction by what produced it, and put a floor under coverage

Status: accepted, 2026-12-08. Adds phase 16 to v2. Extends ADRs 0002 and 0007.

## Context

Phase 15 measured something the system had never measured: the same three page
texts (identical sha256) produced 2-4 claims each in 30-58 s on one run and 1
claim each in 1.8-5.2 s on the next, on the same pooled route, with the same
prompt. Retrieval was deterministic; extraction was not.

That variance is not cosmetic. The claim set is the input to every check that
follows: fewer claims means fewer conflicts, fewer corroborations, a thinner
answer, and a shorter list of things a reader can challenge. A run whose
extraction varies by 4x per page cannot honestly claim to be reproducible, and
re-fetching the page does nothing about it — the expensive, unstable half is
the model call.

ADR 0007 refused to cache claims without a provenance model, because a verdict
is a judgement about a claim *this* run made and inheriting one would make a
run's evidence depend on an earlier run's model. This phase adds the provenance
model, and reuses claims only — never verdicts.

Zero surviving claims is a valid outcome: a page can state nothing checkable.
On a long document it is also suspicious, because the same page produced claims
a moment ago. The honest response is one more attempt with a stricter
instruction, not a threshold that manufactures a claim from nothing.

## Decision

1. **An extraction is keyed by what produced it.** The key is the SHA-256 of
   `(snapshot sha256, extractor prompt hash, model id)`, and the claim set it
   produced is one immutable file at `<ledger_dir>/extractions/<key>.json`.
   The prompt hash covers the rendered prompt — system instruction, question,
   the visible text, the claim cap, the truncation note — plus the extractor's
   policy version, because the claim set also depends on rules that are not in
   the prompt (the quote guard, the dedupe rule). It elides the capture's
   `source_id`: the id names where the text lives, not what it says, and a
   cache miss giving the same bytes a new id must not create a second
   extraction identity.
2. **A changed prompt or model is a different key, by construction.** A stale
   extraction cannot answer for a fresh one because there is no lookup that
   could find it. A record is also re-checked on read: its key fields must match
   the caller's and the file name, its schema and policy must be current, and
   its claims must be present. Anything else is a **miss**, exactly as a
   snapshot whose bytes no longer hash to its address is a miss.
3. **Reuse rebuilds claims for this run, and re-proves every quote.** The
   record stores claim text, quote and offset — never a run id or a source id.
   A later run derives its own claim ids from its own capture, resolves each
   quote against the snapshot again, and records the claims in its own ledger.
   The guard is not relaxed for a reused claim, and a record whose quote or
   offset no longer resolves is not reused at all.
4. **Provenance is on the claim, in the payload and on the panel.** A claim
   carries `extracted_at` (when the extraction actually ran) and `reused`; the
   API's evidence carries `extracted_at`, `extracted_by`, `extracted_ago` and
   `claim_reused`; the panel prints "Extracted 3 days ago by pooled-model, not
   by this run" beside the source's "reused, captured 3 days ago". A person can
   tell a reused claim from a fresh one without reading the trace.
5. **A verdict is never reused.** A reused claim is validated again by this
   run's validator. The phase reuses the model's reading of a text, not the
   system's judgement about it.
6. **Only a non-empty extraction is stored.** A zero-claim extraction is an
   absence, not a fact; caching it would freeze a thin answer for as long as
   the record lived. Nothing is stored when the guard keeps nothing.
7. **The coverage floor is one retry, bounded.** A fresh extraction that keeps
   zero claims from a document longer than 500 characters is retried once with
   the instruction "return at least one claim if the text states any factual
   sentence; quote it exactly". The retry is recorded as `extraction.retried`
   with the reason, both attempts are recorded in the ledger, and the result —
   empty or not — is accepted. There is no second retry, and the reverse (a
   request for fewer claims) is never made: coverage is the point.
8. **Temperature is asked for, not assumed.** Extraction requests
   `temperature=0.0` (the lowest a provider accepts). Whether the provider
   honours it is measured by the `extraction` suite, which runs three fixtures
   three times each and records the claim counts, the pairwise Jaccard overlap
   and the wall clock. It asserts no variance threshold it cannot meet; the
   stub provider's exact stability (Jaccard 1.0) is pinned offline by a test.

## Consequences

- A second run over the same text, question and model makes **zero extract
  calls** and records the claims from the first extraction, with the first
  extraction's timestamp and model. It still validates every claim:
  the saving is extraction tokens and latency, not validation.
- A run that changes its question, its claim cap or its extract model pays for
  a fresh extraction, and a run whose first extraction was thin keeps that
  thinness until the record is invalidated. The record is visible (count, age,
  raw count, `retried`) in the run summary, the claim and the trace, so a thin
  one is inspectable rather than silent.
- The record set grows one file per (snapshot, prompt, model). There is no
  automatic prune in this phase; the directory is plain JSON and an operator
  can delete a record to force a fresh extraction, which is the documented
  way to invalidate one.
- A page that needed the coverage floor is stored under the run's normal
  extraction key, with `retried: true` and the strict prompt's hash recorded.
  The alternative — storing it only under the strict key — would miss on the
  next normal run and retry the floor every time, on exactly the pages that
  already varied. The record keeps the difference visible, and the policy
  version in the key means a change to the floor invalidates it.

## Alternatives rejected

- **Cache verdicts too.** The big saving and the wrong one: a verdict is a
  judgement about a claim this run made. Reusing it would make a run's evidence
  depend on a previous run's validator, which is the thing the two-model
  design exists to prevent.
- **Key by URL, like the source cache.** A URL can serve different bytes; the
  snapshot hash is what the claim's quote is checked against. The capture cache
  already turns a URL into a capture; the extraction cache keys on the text.
- **Key by question only.** The prompt is the unit of work: the system
  instruction, the cap and the visible text all change what the model returns.
- **Store a zero-claim extraction and reuse it.** It would make one empty
  answer permanent on a page that stated something, which is the failure this
  phase exists to reduce.
- **A config switch for extraction reuse.** The model id and the prompt are the
  switch: changing either is a different extraction. A separate on/off would
  let two runs with the same key disagree, which is the variance the phase is
  meant to remove.
- **Ask the model for more claims on the first pass.** A "be exhaustive"
  instruction raises the fabricated-quote rate, and the guard would drop more
  claims, not keep more. The floor is a second chance for a long document, not
  a target.
