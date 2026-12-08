# ADR 0005 — Detect cross-claim conflicts, never resolve them

Status: accepted, 2026-12-08. Adds phase 9 to v2; extended by phase 10.

## Context

A verdict is a statement about one claim and one snapshot. It cannot see that
another source supports a different number for the same quantity, and the
answer used to repeat both as if they agreed. On 2026-12-05 a real run on US
electric vehicle sales cited 7.1% (ICCT) and 7.4% (EIA) for the battery-electric
share of the same Q2 2024 market. Both quotes existed, both verdicts were
`supported`, and the answer was still incoherent.

The obvious fixes are all worse than the problem. Picking the newer source
assumes recency means truth. Averaging invents a number no source states.
Dropping both claims silently hides evidence. A model asked "which is right"
turns an evidence question into a vote.

## Decision

1. **Detect, do not resolve.** Supported claims are reduced to a deterministic
   signature (subject, metric, value with unit and scale, period). Claims with
   the same normalised signature and values more than 1% apart are a conflict
   record with both sides, their quotes and their sources. There is no winner,
   no score, no averaged value, and no ordering by date or authority.
2. **Incomplete signatures never group.** A claim the parser cannot read is
   left out. A missed conflict is a gap; a fabricated one asks the writer to
   present a disagreement that does not exist, which is worse.
3. **One model call only for ambiguity.** When two claims describe their
   measure with different scope words (a share of a market against a share of
   sales), one typed call may label them `same_quantity` or
   `different_measure`. It may not choose a value. A failed call degrades to
   `same_quantity` with the reason on the record, never to silence.
4. **The writer must present or omit.** For each group the answer cites every
   claim or none. Code strips a one-sided citation, counts the violation and
   retries once with an explicit instruction; if the retry repeats it, both
   citations are removed and the group is recorded as `violated`.
5. **A conflicted run says so.** The answer carries a `conflicts` list, the run
   state carries the records, `claim.conflict` events are appended, the API
   exposes the groups, and the run is `succeeded (conflicted)` rather than a
   plain success. The terminal status vocabulary does not change.

## Consequences

* The detector only sees what its parser can read. Prose contradictions with no
  comparable number — the resignation and reinstatement pair from the phase-8
  sweep — remain invisible, and the README says so.
* Scope differences are the one place a model is asked for a judgement. That is
  bounded (one call per group, at most four per run) and degrades conservatively.
* A conflict costs the answer some words: it must name both values and both
  sources in one sentence. That is the price of not lying by omission.
* The existing answer text for a run with no conflict is unchanged: the prompt
  and the citation checks are byte-identical to phase 3 when `conflicts` is
  empty.

## Phase 10 addendum — qualitative contradictions (2026-12-08)

The phase-8 sweep produced a contradiction the signature parser cannot see: one
source reported a resignation, another reported the same person still in the
job. Neither claim carries a comparable number, so phase 9 had nothing to group.
Phase 10 adds a second, bounded pass rather than widening the numeric parser.

1. **Deterministic candidates first.** The pass pairs supported claims from
   different sources by a shared signature subject, or by a tested content-word
   overlap (0.6, two shared words) when neither has a signature. Same-source
   pairs, pairs the numeric detector already groups, and pairs whose only
   difference is a number are excluded; the cap is 24 ordered pairs, and what
   did not fit is counted.
2. **One judgment, quote-guarded.** One call on the validator's family answers
   `contradicts`/`consistent`/`unrelated` per pair. A `contradicts` survives
   only with two quotes that `find_quote` locates in their own snapshots; a
   verdict without them is downgraded to `unrelated` with
   `method="guard:quote_not_found"`. A failed call records `judgement_failed`
   and adds nothing; a low budget records `skipped: budget`.
3. **Downstream is phase 9's policy, unchanged.** A kept contradiction is a
   `ConflictRecord` with `kind="qualitative_contradiction"`, the same
   all-or-nothing citation rule in the writer, the same `succeeded
   (conflicted)` outcome, API field and dashboard badge. It still has no winner:
   recency, authority and tie-breaks are not evidence for either kind.

The cost is one extra model call per run that has at least one candidate pair,
bounded by the pair cap and the 30-second budget floor. The failure mode is
unchanged from phase 9: a missed conflict, never an invented one.
