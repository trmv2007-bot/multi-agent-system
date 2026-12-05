# ADR 0002 — The evidence ledger: a hash is not evidence, a verdict needs a quote

Status: accepted, 2026-12-05.

## Context

The failure this system exists to prevent is a fluent answer that looks
sourced. Hashing a page proves only that we can identify the bytes we stored; it
does not prove that the page says what the answer claims. v1 "verified" claims
by grepping for four phrases and by stamping a source name, which is a check
that cannot fail.

v2 needs a record in which:

- a source is immutable and addressable;
- a claim names the exact sentence it came from, and that sentence can be
  re-found in the stored text;
- a verdict is a value with a reason, and a positive verdict cannot exist
  without a quote that resolves;
- a later judgement can be appended without rewriting history.

## Decision

The ledger is append-only, one `ledger.jsonl` per run, plus content-addressed
snapshots.

1. **Snapshot = the stored extracted text, addressed by its SHA-256.** The
   address is the text; `get()` re-hashes and refuses a mismatch. A response
   body that extracted differently is a different snapshot.
2. **Claim = text + quote + offset + source.** `find_quote` normalises
   whitespace, typographic quotes, dashes and zero-width characters, maps the
   match back to an offset in the original text, and refuses a quote under 12
   characters.
3. **Verdict = one of four values + reason + evidence quote + offset + method.**
   `finalise_verdict` is the only place a `supported` or `contradicted` verdict
   can be produced. It resolves the validator's quote, recomputes the offset,
   refuses a wrong caller-supplied offset and refuses evidence outside the
   window the validator was shown. Everything else becomes
   `insufficient_evidence` with `guard:quote_not_found`, `guard:invalid_output`
   or `guard:window`, and a reason naming what failed.
4. **Versions, not edits.** A challenge appends version N+1. The latest version
   is the state; earlier versions stay readable. A claim with no verdict is
   `unvalidated`, never a silent pass.
5. **No confidence scores.** Four values are the whole vocabulary. A score
   invites trust in the number instead of the evidence.

## Consequences

- **Good:** a `supported` verdict with no real quote is not constructible. The
  API can show the quote and its offset for every citation, and the dashboard
  does. Replay can re-derive the same verdicts offline. A challenge is durable
  without touching the trace, which is terminal by then.
- **Cost:** extraction and validation each need a quote, so a terse or
  paraphrase-only source yields no claim — an honest empty answer rather than a
  weaker one. The normaliser can map a quote to a different offset than the
  model saw; that is recorded, not hidden.
- **Limit that remains:** a quote can be locally true and still be the wrong
  basis for an answer. Nothing here checks that the source is authoritative,
  current or representative, nor that two supported sources agree. That is a
  product limit and is stated in the README.

## Alternatives considered

- Store the whole page body and the claim text, and validate by asking the
  model again with the page: rejected because it makes "supported" unverifiable
  after the fact.
- A float confidence per claim: rejected. It is the number people would read
  instead of the quote, and it would need calibration the system does not have.
