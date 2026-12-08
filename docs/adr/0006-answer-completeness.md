# ADR 0006 — Say what the answer could not establish, in code

Status: accepted, 2026-12-08. Adds phase 14 to v2. Extends ADR 0005.

## Context

Phases 9–13 fixed the run's evidence: disagreements are detected and never
resolved (0005), qualitative contradictions are judged with a quote guard, and a
bounded wider search captures the second page when retrieval allows. The answer
text did not follow. Two sentences that look identical to a reader could be
very different evidence:

1. "Battery-electric vehicles were 7.1% of US light-duty sales in Q2 2024." —
   one captured page, nothing else says it.
2. "Battery-electric vehicles were 7.1% of US light-duty sales in Q2 2024." —
   two captured pages independently report it.

And an answer that dropped one side of a detected disagreement looked exactly
like an answer that never had one: phase 9 allowed a group to be omitted, and
"omitted" was recorded only in the writer's outcome list, not in the text.

The failure this phase exists to prevent is the answer that reads as settled
when the run knows it is not. The temptation is to fix it with prose: ask the
writer to hedge, or add a "confidence" sentence the model composes. Both fail
the same way — a model asked to describe its own uncertainty produces fluent
sentences that may or may not be true, and the reader cannot tell which.

## Decision

1. **Classify every sentence in code.** `cited`, `uncited` or `conflict`, with
   the sentence's position, a hash of its text and the markers it carries.
   Replaces the bare uncited count. Nothing is deleted; the record says *which*
   sentence is unsourced, not just how many.
2. **Label every figure's corroboration from the supported evidence, never from
   effort.** `corroborated` (a second source supports the same signature group),
   `single_source`, or `conflict`. The classification is computed from the final
   supported claim set, so a claim the wider search never inspected is not
   silently treated as corroborated. The narrower "we looked and found nothing"
   fact is recorded separately, per claim, on the breadth report.
3. **Never assess what cannot be checked.** A claim with no comparable number
   carries no corroboration value. "Nobody else says this" is checkable for a
   figure and is not checkable for prose; a guessed label would be worse than no
   label, because it would look like a measurement.
4. **Code writes the lines, not the model.** One sentence names the number of
   cited single-source figures; one names the unresolved claims. They are
   appended after the word cap, excluded from the count, and idempotent.
5. **Omission is not resolution.** If a detected group is not fully cited — one
   side shown, none shown, or a citation lost to the phase-9 strip rule — the
   run records `conclusion = unresolved` and the answer's final line names the
   claims. The run still never picks a winner: there is no code path here that
   returns which side is right.
6. **No new model call.** The writer is called once, as in phase 3. Everything
   here is deterministic post-processing of its output plus records the run
   already has. A run with no single-source figure and no conflict produces a
   byte-identical answer, pinned by an eval.

## Consequences

- A reader can now tell apart a figure two sources support from a figure one
  source states, and a disagreement the answer showed from one it dropped —
  without reading the evidence panel.
- Answers get one or two sentences longer in exactly the cases where they used
  to overclaim, and not otherwise.
- The assessment is bounded by the captured evidence, not by the world: two
  pages quoting one press release are corroboration by this definition. That is
  stated in the README limits rather than papered over.
- Prose claims remain unassessed. A qualitative sentence can still read as fact
  with one source behind it; only its citation class says anything about it.
- The word "single source" is now a defined term in the contract, with three
  values and a checkable rule. A future phase that wants a fourth value has to
  say what it means and why the existing three are wrong.

## Alternatives rejected

- **Ask the model to hedge in the draft.** Unverifiable, unstable across
  providers, and it makes the sentence part of the prose the word cap trims.
- **Refuse to answer when a figure is single-source.** Worse than the problem:
  most figures in a small evidence set are single-source, and the run's job is
  to answer from what it has, honestly.
- **Mark every claim single-source, prose included.** The label would have to be
  guessed for prose; a fields that is right for numbers and guessed for words
  teaches the reader to ignore it.
- **Let an omitted group stay silent because the answer "does not discuss it".**
  That is the behaviour phase 14 exists to end: the group exists in the
  evidence and the answer's silence about it is a fact the reader is entitled
  to.
