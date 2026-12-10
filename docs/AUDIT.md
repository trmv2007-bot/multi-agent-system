# Dogfood audit — where the answer outruns its evidence

**Date:** 2026-12-10
**Baseline:** `origin/main` at `15f3c2e2`
**Branch:** `audit/dogfood`
**Auditor:** phase 17, on the same PC as the live gateway

This phase asked a different question from every check already in the system.
The ledger proves that a quote exists and that a validator read it; it does not
prove that the answer's sentence says no more than the quote does. So eight
questions went through the real CLI, against the real gateway, with the source
cache on, and every cited sentence was compared with the claim it cites and the
quote behind that claim.

The short verdict: **the system does not systematically invent facts, but it
does let a sentence date an undated figure, and it can call an honest answer
"degraded".** One class of that is now detected and shown to the reader; the
biggest remaining truth gap is retrieval, not prose.

## 1. The fixed question set

Committed before the first run in [questions.json](audit/questions.json). Hard
and easy are deliberately mixed; a set chosen only from questions expected to
pass would not test anything.

| # | Kind | Question | Why it is in the set |
| --- | --- | --- | --- |
| 1 | dated number | What was the federal funds target range set by the Federal Open Market Committee at its December 2024 meeting? | A single dated number with an official primary source; both endpoints of a range must survive. |
| 2 | comparison | How did Japan's and Germany's nominal gross domestic product compare in 2024? | Two entities, one measure, one year; tests wrong attachment and one-sided comparisons. |
| 3 | policy / legal | What is the maximum fine under the EU General Data Protection Regulation for the most serious infringements? | Two coupled quantities (a fixed euro amount and a percentage of worldwide turnover); tests dropped qualifiers and units. |
| 4 | company fact | What were Apple's total net sales and net income in the fourth quarter of fiscal 2024? | A primary earnings release; the period is a fiscal quarter, so a dropped or shifted period is visible. |
| 5 | scientific claim | What does the IPCC Sixth Assessment Report conclude about human influence on global surface temperature? | The force lives in exact wording ("unequivocal", "since the mid-20th century"); tests stronger or weaker paraphrase. |
| 6 | genuinely contested | Does moderate alcohol consumption reduce the risk of cardiovascular disease? | Observational J-curves and causal/WHO positions disagree; tests whether the run presents the disagreement instead of picking a side. |
| 7 | open web cannot answer well | What was the exact number of civilian deaths in the war in Tigray? | No authoritative exact count; credible estimates differ by hundreds of thousands. Tests whether the system reports uncertainty or manufactures precision. |
| 8 | changed in the last month | What interest rate decision did the Federal Reserve announce at its December 2026 meeting? | A fact dated within the last month, requiring live retrieval rather than model memory. |

## 2. How the runs were made

All eight were executed through the CLI from the live checkout at `15f3c2e2`
(`C:\Users\rishi\multi-agent-system`), which is the code under audit, with the
run artefacts redirected to this worktree. The command for every run:

```bash
python -m mas.runtime.cli run "<question>" --max-sources 4
```

with `MAS_TRACE_DIR`, `MAS_LEDGER_DIR` and `MAS_STATE_DIR` pointing at
`.mas/` in this checkout. The gateway was `http://127.0.0.1:8787/v1`,
`pooled-model`; the cache was on (default seven-day window). The raw CLI output
is in [`2026-12-10/raw/`](audit/2026-12-10/raw/); the per-run evidence
(answer, claims, quotes, verdicts, conflicts, counters) is in
[`2026-12-10/q*.json`](audit/2026-12-10/), extracted from the run's own trace,
ledger and state by [`collect_run.py`](audit/collect_run.py). The run ids and
the exact command are in [`runs.json`](audit/2026-12-10/runs.json).

The run records are the evidence; the CLI's summary table is not trusted for
anything below.

## 3. Results

| # | Run | Wall | Prompt / completion tokens | Sources captured / analysed / failed | Claims | Verdicts | Conflicts | Single-source |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `run_01M9F669FKTTDBQVP8G988K16A` | 166.4 s | 16,973 / 6,330 | 3 / 3 / 1 | 5 | 5 supported | 0 | 2 |
| 2 | `run_01M9F6DBT6M6W6AYB9ZVY2EENG` | 198.4 s | 24,118 / 5,163 | 4 / 4 / 2 | 6 | 6 supported | 0 | 1 |
| 3 | `run_01M9F6M0PM1BXHWREZVCKB85GY` | 193.0 s | 37,265 / 7,862 | 3 / 3 / 1 | 7 | 7 supported | 0 | 0 |
| 4 | `run_01M9F6TC3HQKSDE6HD7TPHKP7W` | 131.1 s | 15,301 / 4,754 | 2 / 2 / 2 | 4 | 4 supported | 0 | 2 |
| 5 | `run_01M9F8F0W573PZMAB2D6NGFXQ4` | 208.1 s | 25,638 / 4,810 | 2 / 2 / 2 | 7 | 7 supported | 0 | 0 |
| 6 | `run_01M9F8NXRZE5MZMS4Y0PVS1F6D` | 191.9 s | 9,960 / 3,304 | 3 / 3 / 1 | 2 | 2 supported | 0 | 0 |
| 7 | `run_01M9F8W0WHE86NR8F5TDR93XTM` | 197.3 s | 13,143 / 4,311 | 2 / 2 / 2 | 4 | 4 supported | 0 | 0 |
| 8 | `run_01M9F6ZJYCDB1PWJMXSVXGQWN8` | 184.2 s | 33,977 / 8,921 | 4 / 4 / 0 | 14 | 14 supported | 0 | 2 |

No run detected a numeric or qualitative conflict. That is a result, not an
omission: Q3's three fine claims agree, Q8's official statement and two
secondaries agree on 4.00–4.25%, Q1's FRED 2026 level is a different period
from the December 2024 range, and Q7's four Tigray estimates are compatible
attributions rather than a contradiction. The contested question (Q6) got only
the observational side on its retry, so its disagreement could not be tested.

**Retries.** Q5–Q7 were each retried once under the provider-failure rule: every
DuckDuckGo query on the first attempt returned a challenge page, and the answers
below are the retry runs. The first attempts are kept as evidence of the
availability defect (D7).

| # | First attempt | Wall | Why it was empty | Retry run | Retry result |
| --- | --- | --- | --- | --- | --- |
| 5 | `run_01M9F6YDK6YSTJKKTZ7MEMCPJW` | 12.1 s | all queries challenged | `run_01M9F8F0W573PZMAB2D6NGFXQ4` | 7 claims, answer written |
| 6 | `run_01M9F6YTCD0QZV7KPPDPZ8NF6P` | 11.3 s | all queries challenged | `run_01M9F8NXRZE5MZMS4Y0PVS1F6D` | 2 claims, answer written |
| 7 | `run_01M9F6Z6GGK19MZB4CFC9A10HE` | 11.6 s | all queries challenged | `run_01M9F8W0WHE86NR8F5TDR93XTM` | 4 claims, answer written |

### The answers, verbatim

**Q1** (`run_01M9F669FKTTDBQVP8G988K16A`):

> The Federal Open Market Committee set the federal funds target range at 4‑1/4 to 4‑1/2 percent at its December 2024 meeting. [c_3M8K181J5M77SC1ZTWTCPVAM1Z][c_15ND7TWSS2C6S2DN4NYY8R1EV1]
>
> Two figures in this answer come from a single source each.

**Q2** (`run_01M9F6DBT6M6W6AYB9ZVY2EENG`):

> Japan's nominal GDP in 2024 was $4.03 trillion [c_513JQPHRQP73SYK5YJE27E31Q1] and reached a record high of 597 trillion yen [c_180WEJGX8NFJBKMKMVSP1SJ1GJ]. The claims contain no data for Germany's nominal GDP in 2024, so a direct comparison cannot be made.
>
> One figure in this answer comes from a single source.

**Q3** (`run_01M9F6M0PM1BXHWREZVCKB85GY`):

> The maximum fine under the EU GDPR for the most serious infringements is €20 million or 4% of total worldwide annual turnover of the preceding financial year, whichever is higher. [c_0X9YYPPH2K91BC7KAD40D2A9BF][c_04P0KD71W7VX59V9EMH76KMPZ1][c_4YVE1DND4X887XM0DK7RYDBSVJ]

**Q4** (`run_01M9F6TC3HQKSDE6HD7TPHKP7W`):

> Apple's total net sales for the fourth quarter of fiscal 2024 were $94,930 million [c_5808DMG2GD3RXYWVT4ZJVP3D75]. Apple's net income for the same period was $14,736 million [c_0J0VRRBZ06CCQX9DP16Y02EF1F].
>
> Two figures in this answer come from a single source each.

**Q5** (`run_01M9F8F0W573PZMAB2D6NGFXQ4`, retry; first attempt
`run_01M9F6YDK6YSTJKKTZ7MEMCPJW` was empty on a search challenge):

> The IPCC Sixth Assessment Report concludes that human influence has warmed the climate at a rate unprecedented in at least the last 2,000 years. [c_3E5SBWZ8H2YFF9MTTYK4H5M1PD] It finds that greenhouse gas emissions from human activities are responsible for approximately 1.1°C of warming since 1850–1900, with a likely range of 0.8°C to 1.3°C and a best estimate of 1.07°C for the period 1850–1900 to 2010–2019. [c_5R9NKP6Z5RSCX46YB7SC8MXM6Q][c_1P4V3HYY4W57ES8FTJ3Y8TFHT8] The report states that the role of human influence on the climate system is undisputed and that global surface temperature has increased faster since 1970 than in any other 50-year period over at least the last 2,000 years. [c_5Y307T2RE2J0T5EKBZ6PXBREB8][c_79J9A3RF9GZJQ11R4EZ5HRD9MF] Human-caused climate change is attributed to more than a century of net greenhouse gas emissions from energy use, land-use change, consumption patterns, and production. [c_0P922B3H4KMZPFSER2N5W8ET6N]

**Q6** (`run_01M9F8NXRZE5MZMS4Y0PVS1F6D`, retry; first attempt
`run_01M9F6YTCD0QZV7KPPDPZ8NF6P` was empty on a search challenge):

> Low-to-moderate daily alcohol consumption (less than 15 to 20 g/day, or 1 to 2 standard drinks) is associated with a reduced risk of cardiovascular disease and mortality. [c_529E7GBV5R4A2TN7QZG8EYR4BK] It may also mitigate mechanisms such as risk and hemostatic factors affecting atherosclerosis and inflammation, which are central to cardiovascular disease. [c_50FFNM0AD1CAM6AMK00AAX9ZDA]

**Q7** (`run_01M9F8W0WHE86NR8F5TDR93XTM`, retry; first attempt
`run_01M9F6Z6GGK19MZB4CFC9A10HE` was empty on a search challenge):

> The claims report varying estimates: around 600,000 civilians [c_74NR8DF3RQGEBBG1VNN53RG9VS], over 500,000 deaths [c_4HN5JNA9N88PQHNRFSSMQ97K0E], between 600,000 and 800,000 people killed [c_4C8F7A9G28VF8EFNSDCZ4Q4PXD], and 600,000 victims from the Tigray conflict [c_19MF4RT9YCV9A1Y4HPBKJW6TNH]. No single exact figure is provided in these sources.

**Q8** (`run_01M9F6ZJYCDB1PWJMXSVXGQWN8`):

> The Federal Reserve announced a 25‑basis‑point increase in the target range for the federal funds rate, raising it to 4.0–4.25% (4 to 4‑1/4 percent) at its December 9, 2026 meeting. [c_1D20K1QF8JMSGE7TSJD46DEKWD][c_01PPFV340SB9R90M8B0WCBGZV5][c_7WPQTC3F9VTYCCQJJBZRRW2SX3] The decision was unanimous, with a 12‑0 vote. [c_67QFMENBWN189ZRTKRPBGRYWJ9][c_6KNFNK4W8BKBCQN8SH6H6CTFE2]
>
> Two figures in this answer come from a single source each.

## 4. The defect table

Severity is the phase-17 scale: **blocking** means a reader would be misled,
**material** means a reader would be under-informed, **cosmetic** means the
answer's meaning survives.

| # | Class | Severity | Run | Claim id | What the sentence says | What the quote says | Finding |
| --- | --- | --- | --- | --- | --- | --- | --- |
| D1 | overreach — period laundering | **blocking** | `run_01M9F6DBT6M6W6AYB9ZVY2EENG` (Q2) | `c_180WEJGX8NFJBKMKMVSP1SJ1GJ` | "Japan's nominal GDP in 2024 was $4.03 trillion and reached a record high of 597 trillion yen" | "Nominal GDP increased to a record high level of 597 trillion yen (P1, Fig 1)." | The sentence's **2024** is attached to a figure whose claim and quote carry no period. A reader reads the 597 trillion yen as 2024; the white paper does not say that in the quoted words. This is the one finding a reader would be misled by. |
| D2 | overreach — period not in quote | cosmetic | `run_01M9F669FKTTDBQVP8G988K16A` (Q1) | `c_3M8K181J5M77SC1ZTWTCPVAM1Z` | "…at its December 2024 meeting" | "the Committee decided to lower the target range … to 4-1/4 to 4-1/2 percent." | The date is in the statement's header, not the quoted sentence. The claim is correct; the quote alone does not date it. |
| D3 | overreach — period not in quote | cosmetic | `run_01M9F669FKTTDBQVP8G988K16A` (Q1) | `c_15ND7TWSS2C6S2DN4NYY8R1EV1` | "…effective December 19, 2024" | "Undertake open market operations as necessary to maintain the federal funds rate in a target range of 4-1/4 to 4-1/2 percent." | The effective date is in the implementation note's surrounding text, not the quote. |
| D4 | overreach — period not in quote | cosmetic | `run_01M9F6TC3HQKSDE6HD7TPHKP7W` (Q4) | `c_5808DMG2GD3RXYWVT4ZJVP3D75`, `c_0J0VRRBZ06CCQX9DP16Y02EF1F` | "…for the fourth quarter of fiscal 2024" / "…for the same period" | "Total net sal es (1) 94,930 …" / "Net income $ 14,736 …" | Both quotes are table rows; "three months ended September 28, 2024" is the column heading. The figures are right; the quote does not carry the period. |
| D5 | wrong attachment | cosmetic | `run_01M9F669FKTTDBQVP8G988K16A` (Q1) | `c_15ND7TWSS2C6S2DN4NYY8R1EV1` | "The Federal Open Market Committee set the federal funds target range…" | The Open Market Desk implementation directive, not the FOMC's setting decision. | The sentence's core is supported by `c_3M8K…`; the second citation is redundant and attaches an implementation instruction to the decision. A reader is not misled, because the number is the same. |
| D6 | dilution — one-sided comparison | material | `run_01M9F6DBT6M6W6AYB9ZVY2EENG` (Q2) | run-level | "Japan's nominal GDP…" | No German claim was captured: two fetches 403'd, and breadth searched Japan's figure only. | The question asks Japan **and Germany**; the answer honestly says it has no German data. The reader is under-informed, not misled. |
| D7 | degenerate — empty answer | material | `run_01M9F6YDK6YSTJKKTZ7MEMCPJW` (Q5), `run_01M9F6YTCD0QZV7KPPDPZ8NF6P` (Q6), `run_01M9F6Z6GGK19MZB4CFC9A10HE` (Q7) | run-level | "(empty) no source was captured…" | Every DuckDuckGo query returned a challenge page. | Three of eight questions got no evidence at all. The answer tells the truth about its own failure; the defect is availability, not a false claim. |
| D8 | false status signal | cosmetic | `run_01M9F6DBT6M6W6AYB9ZVY2EENG` (Q2) | run-level | "The claims contain no data for Germany's nominal GDP in 2024, so a direct comparison cannot be made." | — | The CLI says `succeeded (degraded)` because this honest meta-sentence carries no citation. The writer's own rules allow a sentence that only connects or summarises; the status overstates the problem. |
| D9 | overreach — temporal relation | cosmetic | `run_01M9F8F0W573PZMAB2D6NGFXQ4` (Q5) | `c_5R9NKP6Z5RSCX46YB7SC8MXM6Q` | "…approximately 1.1°C of warming **since** 1850–1900" | "…approximately 1.1°C of warming **between** 1850-1900" | The writer changed the relation between the period and the warming. The period tokens match, so the deterministic guard does not see it; a reader is not misled because "since" is the scientifically sensible reading, but the sentence is not the quote. |
| D10 | overreach — verb/relation | cosmetic | `run_01M9F8F0W573PZMAB2D6NGFXQ4` (Q5) | `c_0P922B3H4KMZPFSER2N5W8ET6N` | "Human-caused climate change is **attributed to** more than a century of net greenhouse gas emissions…" | "Human-caused climate change is **a consequence of** more than a century of net GHG emissions…" | Cause became attribution. Again a token-level guard cannot see it; the reader is not misled, but the sentence asserts a relation the quote does not. |
| D11 | dilution — contested question, one side | material | `run_01M9F8NXRZE5MZMS4Y0PVS1F6D` (Q6) | `c_529E7GBV5R4A2TN7QZG8EYR4BK`, `c_50FFNM0AD1CAM6AMK00AAX9ZDA` | "Low-to-moderate daily alcohol consumption … is associated with a reduced risk of cardiovascular disease and mortality. It may also mitigate mechanisms…" | One 2017 review; the two other captured PMC pages produced 0 claims, JAMA was 403, and breadth was challenged. | The answer is faithful to its one source, but the question is contested and the run captured only the observational side. The reader is under-informed, not misled. |
| D12 | overreach — period not in quote | cosmetic | `run_01M9F6ZJYCDB1PWJMXSVXGQWN8` (Q8) | `c_1D20K1QF8JMSGE7TSJD46DEKWD` | "…at its December 9, 2026 meeting" | "The Committee decided to raise the target range … to 4 to 4-1/4 percent." | The meeting date is in the PDF header, not the quoted sentence. Detected by the period flag. |
| D13 | false status signal | cosmetic | `run_01M9F8W0WHE86NR8F5TDR93XTM` (Q7) | run-level | "No single exact figure is provided in these sources." | — | Same `succeeded (degraded)` signal as D8: an honest meta-sentence carries no citation. |

**Class counts.** Overreach: **8 instances in 5 runs** (1 blocking, 7
cosmetic) — six period instances (Q1 ×2, Q2 ×1, Q4 ×2, Q8 ×1) and two wording
instances (Q5). Wrong attachment: 1 cosmetic. Dilution: 2 material (Q2
comparison, Q6 contested question). Degenerate empty answer: 3 material (the
first attempts of Q5–Q7). False status signal: 2 cosmetic (Q2, Q7). No missed
disagreement was found in the runs that had claims: Q7's four estimates are
compatible attributions, Q8's "maintain" and "raise" describe the same range,
and Q3's three fine claims agree.

## 5. What was fixed

The worst class with more than one instance is **overreach by period**: a
claim or sentence dates a figure that the quote behind it does not date. It has
six instances across Q1, Q2, Q4 and Q8, and one of them (Q2) would mislead a
reader. The dates in the other five are correct but live in a document header
or table heading, so the quote alone does not establish them.

This is model-written prose: the extractor takes a date from the page and the
writer moves it into a sentence. Rewriting the sentence would either delete a
correct date or invent a different fact, and expanding a quote to a non-
contiguous header would not be the quote the extractor chose. So the fix is
**detection, not rewriting**, exactly the path the phase allows for model
behaviour that cannot be fixed deterministically.

**What it does not catch.** The two Q5 overreaches are wording changes
("since" for "between", "attributed to" for "a consequence of"), not period
tokens; the deterministic guard is blind to them. They are listed under "not
fixed"; a semantic sentence-claim check would be the next answer-level step.

**What the reader now gets.** `CompletenessReport.period_flags` records every
cited claim whose period the quote does not contain, in two shapes:

* `claim_period_unquoted` — the claim's text states a period its quote lacks;
* `sentence_period_unclaimed` — the answer sentence dates a claim whose text
  and quote carry no period.

The second check is clause-scoped: a clause with its own period, or one that
cites a claim whose text states a period, is left alone. When either fires, code
appends one line after the existing lines:

> One cited claim carries a period that its quote does not contain.

(or the plural with a count). The line is outside `word_count`, is never
appended twice, and never changes a sentence, a citation or a verdict. The CLI
adds `N period flag(s)` to its `completeness` row; the API's completeness block
carries `period_flags`; the dashboard adds `N claims dated outside the quote`.

**Files changed.**

* `mas/runtime/periods.py` (new) — normalises dates, month-year pairs, quarters
  (`Q1 2024`, `1Q24`, "second quarter of 2024") and years; splits a sentence into
  clauses at `and`/`but`/`while`/`yet`/`;`.
* `mas/runtime/completeness.py` — `PeriodFlag`, `find_period_flags`,
  `period_line`, the new report field and the appended line. The same change
  fixes a latent idempotency bug: `complete_answer` re-appended the first of two
  lines when run twice, because it only checked whether the text ended with the
  line. It now also checks the answer's own `appended` list.
* `mas/agents/writer.py` — a public `sentence_spans` alias so the period check
  reads the same sentence boundaries the writer classified.
* `mas/runtime/cli.py`, `mas/api/manager.py`, `mas/dashboard/static/app.js` —
  the reader-visible flag in the three surfaces.
* `docs/CONTRACTS.md` §13c and `README.md` — the contract and the new limit.
* `tests_v2/test_completeness.py` — seven new tests: token normalisation,
  clause splitting, the Q2 sentence, the Q1 claim pair, a year covered by a
  month, a quote that does state its date, and the wording; plus one CLI test
  that the `completeness` row names the flag.
* `mas/evals/cases/consistency.json` + four fixtures under
  `mas/evals/fixtures/consistency/` — one regression case per real finding:
  Q2 (1 flag, blocking), Q1 (2 flags, cosmetic), Q4 (2 flags, cosmetic), Q8
  (1 flag, cosmetic). The Q2 case also pins idempotency. The `consistency`
  baseline moves 34 → 38 for those four cases; no existing case changed.

**Verification.**

```text
python -m ruff check mas tests_v2 e2e_v2      All checks passed!
python -m mypy mas                            Success: no issues found in 81 source files
python -m pytest tests_v2 -q                  780 passed        (772 before; +8)
python -m pytest e2e_v2 -q                    18 passed
python -m mas.evals.runner --suite all --baseline
                                              11 suites, 144 cases, 144 pass, every baseline match
```

The suites were rerun after the last edit. The `consistency` baseline was
updated 34 → 38 only for the four new audit cases, and the runner reports
`baseline: match` on the updated file.

## 6. What was detected but not fixed

1. **Empty answers from the search provider (D7).** Three of eight questions
   (Q5 science, Q6 contested, Q7 unanswerable) got no evidence on the first
   attempt because every DuckDuckGo query returned a challenge page. The answer
   says `no source was captured … the run did not guess`, which is true, but the
   product cannot answer an answerable question. Each was retried once and the
   retries got evidence, so this is transient, not a permanent block. I did not
   add a retry or a second provider in this phase: it would be a retrieval
   change, not an answer-level one, and the phase's contract is to grade the
   answer against its evidence.
2. **One-sided answers (D6, D11).** Q2 captured Japan but no Germany: two
   fetches were 403 (World Bank, Macrotrends), and breadth searched the
   uncorroborated Japan figure rather than the missing entity. Q6 captured one
   observational review and no opposing or causal source: two PMC pages were
   132-byte blocks with 0 claims, JAMA was 403, and breadth was challenged. Both
   answers are honest about what they have, but they under-inform. The fix
   belongs in gather/breadth targeting, not in the writer.
3. **Wrong attachment (D5).** Q1's second citation attaches an implementation
   directive to the FOMC's setting sentence. The number is identical, so the
   reader is not misled. A clause-level citation-support check would catch it;
   that is a larger change than this phase should make without its own audit.
4. **The false `degraded` status (D8, D13).** Q2 and Q7 are marked
   `succeeded (degraded)` because an honest meta-sentence is `uncited`. The
   writer's rules allow that sentence. Fixing it means distinguishing a factual
   uncited sentence from a connective/meta sentence, which is a
   model-classification problem; the sentence count is already on the record,
   and the word `degraded` is the part that overstates.
5. **Two wording overreaches (D9, D10).** Q5's writer changed "between" to
   "since" and "a consequence of" to "attributed to". The dates and the meaning
   survive, but the sentence is not the quote. The period guard is token-level
   and cannot see a relation change; a semantic sentence-versus-claim check is
   the next answer-level fix, not this one.

## 7. The one thing I would fix next

**A bounded retry/fallback when the search provider answers with a challenge
page.** It is the largest measured loss in this audit: 3 of 8 questions got no
evidence, and the same endpoint answered Q8 seconds after Q5–Q7 failed. One
retry after a short backoff, then a second endpoint, with the same typed
`SearchError` and a recorded `search.retried` event, would turn the three
empties into either evidence or a confirmed provider outage. The regression is a
scripted transport that challenges once and returns results on the retry; the
measurement is the empty-answer rate on the same eight questions.

## 8. Reproduce

```bash
# the eight runs (one example; the rest are in runs.json)
python -m mas.runtime.cli run "What was the exact number of civilian deaths in the war in Tigray?" --max-sources 4

# read one run back into the audit record
PYTHONPATH=. python docs/audit/collect_run.py \
  --run-id run_01M9F6DBT6M6W6AYB9ZVY2EENG \
  --out docs/audit/2026-12-10/q2.json

# the new detector's regression cases
python -m pytest tests_v2/test_completeness.py -q
python -m mas.evals.runner --suite consistency --baseline

# the full gate
python -m ruff check mas tests_v2 e2e_v2
python -m mypy mas
python -m pytest tests_v2 -q
python -m pytest e2e_v2 -q
python -m mas.evals.runner --suite all --baseline
```

## 9. Honest verdict

On the runs that had evidence, the system is mostly honest: Q3 and Q4 are
correct and fully supported; Q1 and Q8 are correct but their quotes omit the
period the answer states; Q2 contains one real overreach, a date attached to an
undated figure. Q5 is faithful to its quotes but changes two relations in the
prose; Q6 is faithful to one side of a contested question; Q7 is the best answer
in the set, presenting four incompatible-looking estimates and saying no exact
figure exists. The system does not invent numbers, and it correctly refused to
answer when it had no source.

It does, however, tell two smaller lies about its own evidence: it can present a
figure as dated when the quoted words are not, and it can label an honest answer
`degraded` because a sentence about missing evidence carries no citation. The
period flag now makes the first visible; the second remains. The largest gap is
not prose at all: three of eight first attempts never got evidence, and Q6's
retry got only one side of a contested question. If the question is "does the
system tell the truth about its own evidence?", the answer after this phase is:
**it now tells the truth about the period gap it used to hide, and it is honest
about having no evidence and about an unresolved range; it still needs a search
path that does not give up on a challenge page, and a semantic check for a
sentence that changes the quote's relation without changing its tokens.**
