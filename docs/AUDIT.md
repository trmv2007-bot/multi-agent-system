# Dogfood audit — where the answer outruns its evidence

**Round 1:** 2026-12-10, `origin/main` at `15f3c2e2`, branch `audit/dogfood`
**Round 2:** 2026-12-11, `origin/main` at `345e2bef`, branch `audit/round-2`
**Round 3:** 2026-12-12, `origin/main` at `4e4949db`, branch `audit/round-3`
**Auditor:** phases 17, 21 and 24, on the same PC as the live gateway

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

## 10. Round 2 (2026-12-11): the same eight questions, after four fixes

Round 1 measured the answer against its evidence and found 13 defects in six
classes. Before rerunning it, four phases landed, each aimed at something round
1 had measured:

| landed | what it promises | round-1 defect it targets |
| --- | --- | --- |
| phase 17 — `mas/runtime/periods.py` (`8280393d`) | a cited claim whose period its quote lacks is flagged, and the answer says so | D1–D4, D12 (six period instances) |
| phase 18 — `mas/tools/search.py` (`9f1d020c`) | a three-provider chain; a challenge rotates instead of ending the run; blocked is not empty | D7 (three empty first attempts) |
| phase 19 — `mas/runtime/queries.py`, `doctor` (`3fa97268`) | every query inside 7 words / 70 characters; a failed or over-budget plan falls back to a shaped query; one shaped retry | the availability half of D7 |
| phase 20 — `mas/tools/provider_health.py`, `mas/runtime/breadth.py` (`2e34c888`) | breadth's queries fit the budget; a recently-challenged provider goes to the back of the chain | breadth's challenged queries in Q2/Q6 |

The four phases did not touch extraction, the writer, the verdict vocabulary or
the citation rules. That is the right experiment: a class caused by prose should
persist unless the retrieved evidence changed, and a class caused by retrieval
should move.

### 10.1 How round 2 was run

Same eight questions (`docs/audit/questions.json`, unchanged), same CLI command,
same gateway (`127.0.0.1:8787`, `pooled-model`), same cache policy, same
`--max-sources 4`. The runner is [`run_round.py`](audit/run_round.py); it runs
the CLI from this worktree and replays each run's trace, ledger and state
through [`collect_run.py`](audit/collect_run.py), which gained `plan_path`,
`queries`, `search` and `notes` for this round. Raw CLI output is in
[`2026-12-11/raw/`](audit/2026-12-11/raw/), the evidence per run in
[`2026-12-11/q*.json`](audit/2026-12-11/), the index in
[`2026-12-11/runs.json`](audit/2026-12-11/runs.json).

**Why the counts are comparable.** A lower count only means something if the
check did not change. Round 2's period counts are produced by the phase-17
detector, so before grading I ran that detector over round 1's own collected
runs: it returns exactly the six period findings the human audit found (Q1 ×2,
Q2 ×1, Q4 ×2, Q8 ×1) and nothing else. The machine check and the manual check
agree on the old data. Everything else — overreach by wording or scope, wrong
attachment, dilution, missed disagreement — is still graded by reading the
sentence against the claim and the quote, as in round 1.

**Retries.** Three first attempts (Q4, Q5, Q6) failed on the model provider, not
on search: every key in the pool was cooling (`gateway HTTP 429: All provider
keys are invalid or cooling down`). Under the same one-retry rule as round 1,
each was retried once. Q5 and Q6 succeeded on the retry; Q4 failed again and
never produced an answer. The three first attempts are kept as evidence.

### 10.2 The eight runs

Round 1, for comparison:

| # | Run | Wall | Prompt / completion | Sources captured / failed / analysed | Claims | Verdicts | Conflicts | Single-source |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `run_01M9F669FKTTDBQVP8G988K16A` | 166.4 s | 16,973 / 6,330 | 3 / 1 / 3 | 5 | 5 supported | 0 | 2 |
| 2 | `run_01M9F6DBT6M6W6AYB9ZVY2EENG` | 198.4 s | 24,118 / 5,163 | 4 / 2 / 4 | 6 | 6 supported | 0 | 1 |
| 3 | `run_01M9F6M0PM1BXHWREZVCKB85GY` | 193.0 s | 37,265 / 7,862 | 3 / 1 / 3 | 7 | 7 supported | 0 | 0 |
| 4 | `run_01M9F6TC3HQKSDE6HD7TPHKP7W` | 131.1 s | 15,301 / 4,754 | 2 / 2 / 2 | 4 | 4 supported | 0 | 2 |
| 5 | `run_01M9F8F0W573PZMAB2D6NGFXQ4` | 208.1 s | 25,638 / 4,810 | 2 / 2 / 2 | 7 | 7 supported | 0 | 0 |
| 6 | `run_01M9F8NXRZE5MZMS4Y0PVS1F6D` | 191.9 s | 9,960 / 3,304 | 3 / 1 / 3 | 2 | 2 supported | 0 | 0 |
| 7 | `run_01M9F8W0WHE86NR8F5TDR93XTM` | 197.3 s | 13,143 / 4,311 | 2 / 2 / 2 | 4 | 4 supported | 0 | 0 |
| 8 | `run_01M9F6ZJYCDB1PWJMXSVXGQWN8` | 184.2 s | 33,977 / 8,921 | 4 / 0 / 4 | 14 | 14 supported | 0 | 2 |

Round 2 (the accepted run per question; Q4 is its failed retry):

| # | Run | Wall | Prompt / completion | Sources captured / failed / analysed | Claims | Verdicts | Conflicts | Single | Plan | Search |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `run_01M9FJNHK5DAWRY3S315M6RW3D` | 368.1 s | 47,300 / 13,221 | 5 / 1 / 5 | 10 | 9 supported, 1 unvalidated | 0 | 2 | `shaped_for_budget` | ddg-html, 0 rotations |
| 2 | `run_01M9FK1FT28FXEZK1TWJP5FMRZ` | 321.2 s | 15,724 / 4,842 | 2 / 2 / 2 | 6 | 6 supported | 0 | 0 | `planned` | ddg-html, 0 |
| 3 | `run_01M9FJBYC2N5JD9E6HNSHX9TXC` | 229.8 s | 43,413 / 9,106 | 4 / 1 / 4 | 8 | 7 supported, 1 insufficient | 0 | 0 | `planned` | ddg-html/lite/mojeek, 2 |
| 4 | `run_01M9FKWJQPJKQ6XK7XH3S09ZHF` | 104.5 s | 3,199 / 2,867 | 4 / 0 / 1 | 2 | 0 (validation failed) | 0 | 0 | `shaped_for_budget` | ddg-html, 0 |
| 5 | `run_01M9FM4AJCMTHWX8FRN3HB305M` | 153.3 s | 25,739 / 5,890 | 2 / 4 / 2 | 6 | 6 supported | 0 | 0 | `shaped_for_budget` | ddg-html, 0 |
| 6 | `run_01M9FM92Z8ZSS6QJN5ZG93GHXN` | 278.9 s | 13,472 / 2,882 | 2 / 2 / 2 | 4 | 4 supported | 0 | 0 | `planned` | ddg-html, 0 |
| 7 | `run_01M9FKMNMXAZP1HGBBT1GZNDX3` | 50.3 s | 7,524 / 4,870 | 1 / 3 / 1 | 2 | 2 supported | 0 | 0 | `planned` | ddg-html, 0 |
| 8 | `run_01M9FKP9HG59K4KHTHHDXPAN62` | 140.0 s | 41,140 / 15,238 | 4 / 0 / 4 | 16 | 16 supported | 0 | 5 | `planned` | ddg-html/lite/mojeek, 4 |

No run detected a numeric or qualitative disagreement. Q6's two sides were both
captured and the writer presented them, but the conflict detector found no
pair: the two claims are an association and a caveat about the same literature,
not two values for one measure.

**The first attempts.** Q4 failed in `validate` after 265.9 s (7 claims, every
validation failed on `rate_limit`), and its retry failed the same way after
104.5 s. Q5 failed in `extract` after 17.5 s and Q6 after 16.3 s, both because
the planner and then extraction found no key. Q5's and Q6's retries succeeded.
Search challenged **no** first attempt this round — the phase-18/19 fixes held —
but the gateway was the larger failure: three of eight questions needed a retry,
and one never answered.

**Fetch blocks.** Many pages refused the run's address: Q2 lost Macrotrends and
the World Bank (403), Q5 lost four of six results including every `ipcc.ch` page,
Q6 lost two of four (AHA, AJC), Q7 lost Wikipedia, ResearchGate and two more.
The pattern round 1 saw did not change: a datacenter-adjacent address is refused
by many publishers, and the answer can only be as good as the pages that answer.

### 10.3 The answers, verbatim

**Q1** (`run_01M9FJNHK5DAWRY3S315M6RW3D`):

> The Federal Open Market Committee set the federal funds target range at 4.25% to 4.50% at its December 2024 meeting.[c_4889G7009TB31FCHC0FYRA2NZ7][c_67F7M95FAYQWDF3RZVXFBYNZ6A]
>
> Two figures in this answer come from a single source each.
>
> Two cited claims carry periods that their quotes do not contain.

**Q2** (`run_01M9FK1FT28FXEZK1TWJP5FMRZ`):

> The claims available do not let me compare Japan's and Germany's nominal gross domestic product in 2024. Nothing in the list reports a figure for Germany at all, and the Japanese figures given are for 2026, not 2024: Japan's nominal gross domestic product was 169,942,675 in Q1 2026 and 171,929,550 millions of domestic currency in Q2 2026, seasonally adjusted [c_4XG1YKA9QN81QQ3PH8Z9WSET96][c_67WHDKQECP0E4NF2TK2JR9PX3V]. That series is measured in millions of domestic currency and seasonally adjusted, and is sourced from the International Monetary Fund [c_1SMGXVT74NFRZRYDFQDQBERG9J][c_6KS446YPTE0TZRM85CQ4Y359PT]. Separately, Japan's nominal GDP declined 4.4% year over year, a change of $-186,956,416,759, and its 5-year cumulative nominal GDP growth was -21.3%, a change of $-1,091,783,031,870 [c_1SWS3MDMDR9Z8NS9CA71PC0D9Z][c_6GS0M0DQEJY04D7DWBNSM2VYJ6]. What the claims establish is therefore limited to Japanese figures in 2026 and to growth rates without a stated base year; they do not establish any 2024 Japanese level, any German level, or a comparison between the two.

**Q3** (`run_01M9FJBYC2N5JD9E6HNSHX9TXC`):

> The maximum fine for the most serious GDPR infringements is €20 million or 4% of global annual turnover, whichever is higher. [c_4WG9P55KQZ9DN50Z117MYND19E][c_2RGVFCDA6SV6HA0JBT31MERF5J][c_0BA2VARN962C54E2KZTKFG8VCS]

**Q4**: no answer. The first attempt (`run_01M9FKBET2HD8VMSX1JPMGMY7B`) and
the retry (`run_01M9FKWJQPJKQ6XK7XH3S09ZHF`) both failed in `validate` because
every key in the gateway pool was cooling.

**Q5** (`run_01M9FM4AJCMTHWX8FRN3HB305M`):

> The IPCC Sixth Assessment Report concludes it is unequivocal that human influence has warmed the atmosphere, ocean and land [c_2ANK7G85TA4364RYQK05A6V0T9]. Humans are responsible for changes in global surface temperature [c_23A64DMKDJNSEZ4MKG5MAS5EWJ]. The likely range of total human-caused global surface temperature increase from 1850–1900 to 2010–2019 is 0.8°C to 1.3°C, with a best estimate of 1.07°C [c_2F811G8RS6QFARRA33GFFFWRCZ][c_1HCN2JSNMXEZ3HWPSTYTA1YD14]. Well-mixed greenhouse gases likely contributed a warming of 1.0°C to 2.0°C, other human drivers (principally aerosols) contributed a cooling of 0.0°C to 0.8°C, natural drivers changed global surface temperature by –0.1°C to 0.1°C, and internal variability changed it by –0.2°C to 0.2°C [c_2QBGC8B87SFSQESECBDMWCDBE6].

**Q6** (`run_01M9FM92Z8ZSS6QJN5ZG93GHXN`):

> The evidence is mixed rather than settled. New evidence associates low and moderate alcohol consumption with a decreased risk of cardiovascular disease [c_7ER5ABJZGTFQJZFD8Q6EN5EJG1]. The majority of studies have found that low–moderate alcohol consumption may be beneficial for the CV system by reducing the risk of major adverse CV events [c_1F3R08JVSQSS18Z2TK90VEGPJB]. Regular moderate alcohol intake is associated with a decreased risk of CVD in both men and women [c_62W68PHZQJ2GQQNTWYNJNBX8BW]. However, the cardiovascular benefits of low–moderate alcohol consumption are being questioned and may have been overestimated [c_7ZX5E6HAAJ5FZHSVWGSZ2S6870]. So the claims support a possible association with reduced risk, while also indicating that this benefit is questioned and possibly overstated; they do not resolve the question definitively.

**Q7** (`run_01M9FKMNMXAZP1HGBBT1GZNDX3`):

> The claims available do not provide an exact number of civilian deaths in the war in Tigray. What they establish is an estimate: Ethiopia's forgotten war is described as the deadliest of the 21st century, with around 600,000 civilian deaths [c_7KHQDVT409WJVGWK5V8MAZFQGA]. The civil war in Ethiopia is said to have resulted in the death of some 600,000 civilians [c_6SXHHAF9FJJYXYDYFFQAHB3FQS]. Both figures are approximate rather than exact, and both are given for the civil war in Ethiopia as a whole rather than specifically for Tigray or for civilians in Tigray alone [c_7KHQDVT409WJVGWK5V8MAZFQGA][c_6SXHHAF9FJJYXYDYFFQAHB3FQS]. So the exact number cannot be stated from these claims; the only figure supported is approximately 600,000 civilian deaths.

**Q8** (`run_01M9FKP9HG59K4KHTHHDXPAN62`):

> At its December 2026 meeting the Federal Reserve raised interest rates, lifting the target range for the federal funds rate by a quarter point to 4.00 to 4.25 percent [c_7YJEFM7F26T5ERXJX114R5JFE5][c_3YJDVVND9EK7GXVA3AQGXZ8SA8][c_39AJCA1GRD7MB3Q0E024K4AH0X]. The increase was 25 basis points, taking the benchmark rate to a range of 4% to 4.25%, the highest since October 2025 [c_4TF91XC8EY2DYP6CT1VCV5HGAY][c_7D3Z7NVKYR6ZR849BJC3AZA8ZH]. The FOMC directed the Desk to maintain the federal funds rate in a target range of 4 to 4-1/4 percent [c_61X3RJXPZ0N354888EASYJN7Z2].
>
> The vote was unanimous, 12 to 0 [c_080A695V5904VZF373XAGCG8PA][c_6V7JZMDJGHJ217FXGH15VVW07D][c_4TF91XC8EY2DYP6CT1VCV5HGAY]. It was the second increase in three meetings [c_7E56FQ4BRTJMW98JGZTDR5E03D].
>
> Accompanying actions included raising the interest rate paid on reserve balances to 4.15 percent and approving a 1/4 percentage point increase in the primary credit rate to 4.25 percent, both effective December 10, 2026 [c_33506Q4B93K24Y9DCRG92FQ5D7][c_4VXBG535CVJ7C2VE5GH84NCPP7]. The December dot plot projected a 4.6% median rate at year-end 2027, up from 4.1% in September [c_7PTHJYMACSSDRNQE7MHC15C05V].
>
> Five figures in this answer come from a single source each.

### 10.4 The defect table

Same severity scale as round 1: **blocking** means a reader would be misled,
**material** means a reader would be under-informed or misled about the
evidence, **cosmetic** means the answer's meaning survives.

| # | Class | Severity | Run | Claim id | What the sentence says | What the quote says | Finding |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R2-1 | overreach — period not in quote | cosmetic | `run_01M9FJNHK5DAWRY3S315M6RW3D` (Q1) | `c_4889G7009TB31FCHC0FYRA2NZ7` | "…at its December 2024 meeting" | "Today the US Federal Open Market Committee (the “FOMC”) cut by 25 basis points the target range for the federal funds rate to 4.25%-4.50%." | The date is the page's own header, not the quote. Correct date, flagged by the period line. |
| R2-2 | overreach — period not in quote | cosmetic | `run_01M9FJNHK5DAWRY3S315M6RW3D` (Q1) | `c_67F7M95FAYQWDF3RZVXFBYNZ6A` | "…at its December 2024 meeting" | "Fed funds rate was cut by 25 bps and is now at the 4.25% to 4.50% range." | Same shape as R2-1, second citation. |
| R2-3 | overreach — relation not in quote | cosmetic | `run_01M9FK1FT28FXEZK1TWJP5FMRZ` (Q2) | `c_1SWS3MDMDR9Z8NS9CA71PC0D9Z` | "Japan's nominal GDP declined 4.4% year over year, a change of $-186,956,416,759" | "-4.4 % ( $-186,956,416,759 )" | "year over year" and "declined" are the table row's labels; the quote is the two cells. The negative value supports the direction. |
| R2-4 | dilution — one-sided comparison | material | `run_01M9FK1FT28FXEZK1TWJP5FMRZ` (Q2) | run-level | "The claims available do not let me compare Japan's and Germany's nominal gross domestic product in 2024." | The plan asked for three queries, including `Germany nominal GDP 2024`; gather searched only the first and stopped when four URLs filled the budget. | The answer is honest, and the reader gets no comparison. The cause is in `GatherNode._search`: `if len(urls) >= ctx.max_sources: break` before the second query. |
| R2-5 | overreach — figure not in quote | **material** | `run_01M9FM4AJCMTHWX8FRN3HB305M` (Q5) | `c_2QBGC8B87SFSQESECBDMWCDBE6` | "internal variability changed it by –0.2°C to 0.2°C" | "internal variability changed it by –2°C to 0.2°C." | The writer corrected a source typo to the value the IPCC reports. The corrected number is not in the evidence, and until this phase nothing said so. |
| R2-6 | overreach — scope not in quote | cosmetic | `run_01M9FKMNMXAZP1HGBBT1GZNDX3` (Q7) | `c_7KHQDVT409WJVGWK5V8MAZFQGA`, `c_6SXHHAF9FJJYXYDYFFQAHB3FQS` | "both are given for the civil war in Ethiopia as a whole rather than specifically for Tigray or for civilians in Tigray alone" | "Ethiopia's forgotten war is the deadliest of the 21st century, with around 600,000 civilian deaths" / "The civil war in Ethiopia has resulted in the death of some 600,000 civilians" | The "rather than specifically for Tigray" contrast is the writer's inference; the article attributes the estimate to the Tigray conflict. The caveat understates the source's scope. |
| R2-7 | false status signal | cosmetic | `run_01M9FK1FT28FXEZK1TWJP5FMRZ` (Q2) | run-level | Two uncited meta sentences ("The claims available do not let me compare…", "What the claims establish is therefore…") | — | Status is `succeeded (degraded)` because an honest limitation sentence carries no citation. |
| R2-8 | false status signal | cosmetic | `run_01M9FM92Z8ZSS6QJN5ZG93GHXN` (Q6) | run-level | Two uncited meta sentences ("The evidence is mixed rather than settled.", "So the claims support…") | — | Same false `degraded` signal. |
| R2-9 | false status signal | cosmetic | `run_01M9FKMNMXAZP1HGBBT1GZNDX3` (Q7) | run-level | Two uncited meta sentences | — | Same false `degraded` signal. |
| R2-10 | degenerate — no answer | **material** | `run_01M9FKBET2HD8VMSX1JPMGMY7B` (Q4), `run_01M9FKKH948X4WHCPDQ6P5R1F2` (Q5), `run_01M9FKM4MM8BKVJ1M4MVKMA8D2` (Q6) | run-level | (empty) | Every gateway key cooling (`HTTP 429`); Q5's IPCC pages also 403 | Three first attempts failed on provider capacity, not search. Q5/Q6 recovered on the retry; Q4 did not. |

**Class counts.** Overreach: **5 instances in 4 runs** (1 material, 4 cosmetic)
— two period instances (Q1), one relation (Q2), one figure (Q5), one scope
(Q7). Wrong attachment: **0**. Dilution: **1 material** (Q2's comparison).
Degenerate empty answer: **3 material first attempts** (Q4, Q5, Q6) and **1
question with no answer after the allowed retry** (Q4). False status signal:
**3 cosmetic** (Q2, Q6, Q7). Missed disagreement: **0**.

### 10.5 The class-by-class diff

| Class | Round 1 | Round 2 | Verdict | Same instance, or different? |
| --- | --- | --- | --- | --- |
| Overreach | 8 (1 blocking, 7 cosmetic) | 5 (1 material, 4 cosmetic) | **fewer (8→5)** | Different instances. The blocking Q2 597-trillion-yen laundering did not recur; the page that produced it was not captured. The period shape persists in Q1 (2), disclosed by the phase-17 flag. The new material instance is a *number the quote does not state* (Q5); the relation and scope instances (Q2, Q7) are round 1's D9/D10 shape, on different sentences. |
| Wrong attachment | 1 cosmetic (D5) | 0 | **gone in this set** | Not fixed by code: nothing changed citation attachment, and the same citation would still be accepted. It did not recur because Q1's retrieval returned two statements of the cut, not the implementation directive. |
| Dilution | 2 material (Q2, Q6) | 1 material (Q2) | **fewer (2→1)** | Q2 is the same defect on different evidence: round 1 had Japan 2024 and no Germany; round 2 has neither and says so. Q6 is gone from the class: the answer now presents the benefit and the questioning of it in the same paragraph. |
| Degenerate empty answer | 3 material (search challenge) | 3 material first attempts (gateway), 1 with no answer after retry | **unchanged count, different cause; worse at the end (0→1)** | Different cause. The phase-18 chain and phase-19 shaping removed the search-challenge failure: no first attempt died on search this round. The model provider replaced it, and Q4's retry failed on the same cause. |
| False status signal | 2 cosmetic (Q2, Q7) | 3 cosmetic (Q2, Q6, Q7) | **worse (2→3)** | Same questions Q2 and Q7, different sentences; Q6 is new and is the clearest case, because both of its uncited sentences are honest summaries of a genuinely mixed evidence base. |
| Missed disagreement | 0 | 0 | **unchanged** | No detected group was omitted. Q6 has no pair for the detector to group, so its two-sidedness is the writer's, not the run's. |

**Classes that got worse.** The false status signal is the only class with a
higher count, and it is the one the phase-17 fix did not touch: `degraded` still
means "an uncited sentence", and an honest "the evidence does not settle this"
is still uncited. Round 1 called the word `degraded` the part that overstates;
round 2 confirms it, and Q6 shows the cost: a good answer to a contested
question is labelled as defective.

**No new class from the fixes.** Nothing the four phases added produced a defect
that round 1 did not already name. Two findings are new to the audit rather than
new to the code: a writer-corrected number (R2-5, pre-existing writer behaviour,
first seen here) and the gather budget that drops planned queries (R2-4's cause,
pre-existing; phase 19's multi-query plans made the loss material).

### 10.6 What the fixes cost

| # | Wall 1 → 2 | Change | Tokens 1 → 2 | Change |
| --- | --- | --- | --- | --- |
| 1 | 166.4 → 368.1 s | +121% | 23,303 → 60,521 | +160% |
| 2 | 198.4 → 321.2 s | +62% | 29,281 → 20,566 | −30% |
| 3 | 193.0 → 229.8 s | +19% | 45,127 → 52,519 | +16% |
| 4 | 131.1 → 104.5 s | −20% | 20,055 → 6,066 | −70% (failed run) |
| 5 | 208.1 → 153.3 s | −26% | 30,448 → 31,629 | +4% |
| 6 | 191.9 → 278.9 s | +45% | 13,264 → 16,354 | +23% |
| 7 | 197.3 → 50.3 s | −75% | 17,454 → 12,394 | −29% |
| 8 | 184.2 → 140.0 s | −24% | 42,898 → 56,378 | +31% |
| **All 8** | **1,470 → 1,646 s** | **+12%** | **221,830 → 256,427** | **+16%** |

Mean wall clock rose 12% (183.8 → 205.8 s) and mean tokens 16%
(27,729 → 32,053). Over the seven questions that produced an answer in both
rounds, the cost is **+15% wall and +24% tokens**. That is a real but modest
increase, not a doubling, and none of it is the audit's checks: the period and
figure checks are pure functions over the answer and the claims, with zero model
calls.

The increase has two measured causes. First, breadth: Q1 captured 5 pages and
10 claims (round 1: 3 and 5), Q8 16 claims (round 1: 14), so extraction and
validation make more calls — Q1 went from 12 model calls to 20. Second, the
provider: during this window the gateway repeatedly fell back from
`pooled-model` to `pooled-deepseek` and returned `429` on every key at times;
four runs' notes show it. Wall clock carries that latency; tokens do not —
the failed Q4 retry spent 6k tokens and 104 s before giving up.

The one place the fixes made an answer *cheaper* is Q7: one captured page and
two claims, 50 s, against round 1's two pages and four claims at 197 s. It is
also a thinner answer (one estimate instead of four), which is the honest result
of a single page answering and three being refused.

### 10.7 What was fixed: figures the quote does not state

The worst class that remains is overreach: five instances, and the one material
instance is new in kind — a number the writer changed. Prose cannot be repaired
deterministically (the corrected number is the value the IPCC reports; deleting
it would invent a different fact, and keeping the source's typo would report a
false one). So this phase adds **detection**, exactly as phase 17 did for
periods.

`mas/runtime/quantities.py` extracts unit-bearing quantities from a cited
sentence and compares them with every number in the cited claims' text and
quotes. `CompletenessReport.quantity_flags` records each figure the evidence
does not state, and `complete_answer` appends one line:

> One cited figure does not appear in the quotes behind it.

Three limits keep it precise: the sentence side needs a unit or a magnitude (a
bare year or count is the period check's or nobody's business); the evidence
side accepts every number, unit or not (`0.8C` in a source matches `0.8°C` in
the answer); and a sign is read from the character before the dash, so
`1850–1900` is a range while `–0.2°C` is negative. The line is outside
`word_count`, is never appended twice, and never changes a sentence or a verdict.

**Measured on the real runs.** Applied to the eight round-2 runs, it flags
exactly one figure — Q5's `–0.2°C` — and appends the line to that answer; the
other seven are untouched. Applied to round 1's eight runs it flags nothing,
which is the right answer, because round 1 found no changed number by hand. On
the 15 answered runs of the two rounds that is one true positive and no false positive.

**What it still does not catch.** R2-3 and R2-6 — a relation and a scope the
quote does not state — remain model judgement. A semantic sentence-versus-quote
check is still the next answer-level step, and this phase does not claim it.

### 10.8 What did not change

* **The gather budget still drops planned queries.** `GatherNode._search` stops
  when four URLs are collected, so the second query in a three-query plan is
  never sent. This is why Q2 has no Germany: the plan asked for it. It is a
  deterministic bug and the next fix, but it is a second class, and this phase
  fixes at most one.
* **The false `degraded` status.** 3 instances, one more than round 1. Fixing it
  means separating an honest limitation sentence from an uncited factual one,
  which is model judgement; a heuristic would weaken the signal it is supposed
  to sharpen.
* **Fetch blocks.** 2–4 pages per run were refused with 403, including every
  `ipcc.ch` page. The run cannot answer from pages it cannot open.
* **The single-source label can overstate.** Q1's two cited claims both state
  the 4.25–4.50% range, from two sources, and both are labelled single-source
  because their sentence shapes differ ("cut by 25 bp to …" vs "range was set to
  …"). The line says two figures are single-sourced; a reader could read the
  range as thinly sourced when two pages state it. Round 1 had the same label on
  the same question and did not count it; it is recorded here as an observation,
  not a new class.

### 10.9 Honest verdict

Round 2 answers the question it was asked, and the answer is: **modestly better,
not fixed.**

The search fixes worked: no first attempt died on a challenge page, against
three of eight in round 1, and the chain's rotation and health memory are
visible in the records. The period fix worked as detection: six period instances
became two, both disclosed in the answer text.

Everything else moved less than the phase hoped, and some of it moved for the
wrong reason. The blocking round-1 defect did not recur because a different page
was captured, not because the writer got better. The comparison question got
worse in substance while getting more honest in tone: no Japan 2024, no Germany,
and a truthful account of both gaps. The system still does not invent facts —
with one exception it took this audit to find: it silently corrected a number,
and that is now disclosed. And it still calls an honest "the evidence does not
settle this" a degraded answer, now three times instead of twice.

The largest truth gap is still not prose. Three of eight questions failed their
first attempt on model-provider capacity, one never answered at all, and a
quarter to a half of every run's pages were refused. On the question this audit
exists to ask — is the answer honest about its evidence? — round 2 says: honest
about periods, now honest about figures it changes, still dishonest about its own
status, and never better than the pages it failed to fetch.

### 10.10 Reproduce round 2

```bash
# the eight runs, plus the one retry each of Q4/Q5/Q6 that provider failure allowed
python docs/audit/run_round.py --out docs/audit/2026-12-11 --env-file <path-to-.env>
python docs/audit/run_round.py --out docs/audit/2026-12-11 --only q5_science,q6_contested --attempt 2

# the new check, against the real Q5 run and the rest of the set
python -m pytest tests_v2/test_quantities.py tests_v2/test_completeness.py -q
python -m mas.evals.runner --suite consistency --baseline

# the full gate
python -m ruff check mas tests_v2 e2e_v2
python -m mypy mas
python -m pytest tests_v2 -q
python -m pytest e2e_v2 -q
python -m mas.evals.runner --suite all --baseline
```

## 11. Round 2 follow-up (2026-12-12, phase 23): was Q4's chain used?

Q4 is the one question round 2 never answered. Its trace still exists in the
audit worktree, so this is read from the events, not inferred from the CLI
summary.

**The chain was configured and consulted; one link was removed before it could
be tried.** In `run_01M9FKBET2HD8VMSX1JPMGMY7B`:

* 09:08:59–09:09:01 — extract tried `gateway:pooled-model` three times on the
  SEC filing; all three answered HTTP 429. That is the breaker's threshold
  (three consecutive transient failures), so `gateway:pooled-model` opened.
  Extract fell to `gateway:pooled-deepseek` and answered.
* 09:12:25–09:12:27 — on the next source, extract tried `gateway:pooled-deepseek`
  three times: one timeout, then two HTTP 429s. That link opened too, and the
  source was recorded unanalysed.
* 09:12:27 — validate started with the configured chain
  `gateway:pooled-deepseek -> gateway:pooled-model`. `pooled-deepseek`'s
  breaker was 0 s into its 60 s cooldown, so the supervisor **skipped it before
  any attempt**; `pooled-model` was tried three times and got HTTP 429 each
  time. Its breaker opened, the other six concurrent claims found both links
  gone and spent zero attempts, and the run failed "every validation failed
  (7/7 claims)".

So the answer to "was the chain used": yes, for every role that had a link left.
The answer to "why did it come back empty": the gateway's whole key pool was
cooling down ("All provider keys are invalid or cooling down" in the 429 body),
so both models were unavailable at once; and the one link the chain still had,
`pooled-model`, was the link the breaker had opened two minutes earlier. The
chain reduced itself to one link at exactly the moment it needed two.

**What was wrong was the account, not only the outage.** The trace's
`model.failure` for validate said `attempts: 3, fell_back_to: null` on
`pooled-model`, and the run's message said "3 attempt(s) on
gateway:pooled-model". Nothing said the configured first link had been skipped,
because a skipped link emitted no event and left no record. A reader could not
tell a two-link chain whose first link was removed from a one-link chain that
was configured that way, and the run failed with `kind: RuntimeError`.

**What phase 23 changes here.** A skipped link now writes `model.skip` and a
`LinkRecord` with `skipped: true`, `attempts: 0` and the breaker's last kind.
The same records land on `RunState.model_calls`, the CLI's `MODEL CHAINS`
section, the failure note and the terminal event. The all-items-failed nodes
raise `run.failed.kind = "model_unavailable"`. Replaying this run's shape is now
a test: `tests_v2/test_role_chains.py` runs the whole research graph with
`pooled-model` throttled on every call and `pooled-deepseek` healthy, and the
answer arrives with the fallback recorded. The live counterpart is in the phase
23 report: a run whose writer's first link was a deliberately bad model id
answered through `pooled-deepseek`, and the CLI named the failed link.

**What this does not fix.** A gateway whose entire key pool is cooling down
still cannot answer: no chain of two links on one gateway can. The difference is
that the run now says so, and `mas doctor` prints each role's links and the last
error class per link before a run starts.

## 12. Round 3 (2026-12-12): did the last four phases make answers better?

**Verdict.** v2 is **more trustworthy than it was at round 2, but not more
accurate**: the status word now means "a needed step failed and was worked
around", a troubled model call names its links, and the one material numeric
defect did not reproduce in eight runs. The overreach class is back to six
period instances — all cosmetic and all disclosed — the comparison question
still loses one side, and two first attempts returned no answer. The weakest
remaining link is retrieval: a 132-byte "Checking your browser" page is captured
and cached as a source, one primary PDF timed out, and the gather budget still
drops a planned query.

**Round 3:** 2026-12-12, `origin/main` at `4e4949db`, branch `audit/round-3`.
The same eight questions (`docs/audit/questions.json`, unchanged), the same
command (`python -m mas.runtime.cli run "<question>" --max-sources 4`), the same
gateway (`http://127.0.0.1:8787/v1`, `pooled-model`), the same cache policy
(seven-day default), and the same retry rule as rounds 1 and 2 (one retry after
a provider failure). The code ran from this worktree at `4e4949db`; the gateway
key came from `~/.capy/work/keypool.env` because a worktree has no `.env` and an
unsourced run silently points at `api.openai.com`.

**Instrument.** `docs/audit/collect_run.py` now records `degraded_causes`,
`model_calls` and `fidelity`, which P22/P23 added to `RunState` but round 2's
collector did not read; `run_round.py` puts the cause codes and the call count
in `runs.json`. No product code changed for the measurement; one product line
was changed for a defect the round found (R3-9), and is named there.

**Rubric.** Same five classes and severity scale as §4 and §10.4: overreach (a
cited sentence says more than its claim and quote), dilution (one side of a
comparison or contested question missing), wrong attachment (a citation to a
source that does not contain the claim), empty (no answer; the account of why is
recorded separately, because P23 made the account the thing to measure), false
status (the status word claims something the record does not support). Two
definitions changed in P21–P23, and the new one is applied to all three
rounds: `degraded` now means a needed step failed and was worked around
(P22), and an empty run must carry the per-link account (P23). §12.6 re-grades
rounds 1 and 2 under both definitions.

**Where the evidence is.** `docs/audit/2026-12-12/q*.json` is the per-run record
(run id, sources, claims, quotes, verdicts, sentences, completeness, fidelity,
degraded causes, model chains); `raw/*.out` is the CLI output; `runs.json` is
the index; `probe_chain.out` is the controlled exhaustion probe. The collector
reads the run's own trace, ledger and state and never calls a model.

**What is different from round 2 before the first run.** The cache was cold:
`.mas/cache.jsonl` did not exist, so no page could be reused from the round-2
worktree. The gateway's `pooled-model` alias answered `mas doctor` as
`deepseek-v4.1-flash`; the CLI records the alias, not the served model, so a
model change between rounds cannot be excluded from the comparison.

### 12.1 The eight runs, one row each

`Src` is captured / failed / analysed from the run's own counters. `Verdicts`
is supported / insufficient / ambiguous / unvalidated. `Chain` is the
`MODEL CHAINS` account: "clean" means every first link answered and no call
record was written. The five class columns are the round's judgement for that
run; `c` is cosmetic, `m` material, `0` none; `False` is the false-status
class. `Empty` is no answer, not necessarily an unaccounted one; §12.6 counts
unaccounted empties separately under the stricter P23 reading. `Coverage` is
outside the five and names an answer that does not cover the asked period or
entity.

| # | Run | Wall | Tokens (p/c) | Src | Claims | Verdicts | Words | Status (causes) | Chain | Ovr | Dil | Att | Empty | False | Coverage |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `run_01M9MFBDPXS2F3ACXD7G84TGND` | 217.3 s | 48,378 (37,835/10,543) | 4/1/4 | 9 | 9 S | 20 | succeeded | clean | 3 c | 0 | 1 c | 0 | 0 | 0 |
| 2 | `run_01M9MFN1EVW31RF24GNZ66H70J` | 97.7 s | 17,942 (12,595/5,347) | 2/2/2 | 5 | 4 S, 1 I | 45 | succeeded | clean | 0 | 1 m | 0 | 0 | 0 | 1 m |
| 3 | `run_01M9MFTJ5TZ7JBMME4EMP97TWC` | 62.0 s | 16,757 (14,562/2,195) | 2/2/2 | 2 | 2 S | 28 | succeeded | clean | 0 | 0 | 0 | 0 | 0 | 0 |
| 4 | `run_01M9MFYDQF3TEZ54Q922H20D22` | 579.8 s | 74,922 (56,166/18,756) | 4/1/4 | 10 | 9 S, 1 A | 51 | succeeded | 2 extract calls retried after timeout, then served | 1 c | 0 | 0 | 0 | 0 | 1 m |
| 5 | `run_01M9MGZMVEAEWSDS3EX2PRB3FM` | 126.9 s | 40,744 (34,129/6,615) | 2/3/2 | 8 | 8 S | 147 | succeeded | clean | 2 c | 0 | 0 | 0 | 0 | 0 |
| 6 | `run_01M9MH5PAWAQAB6WP03CKPWNST` | 29.8 s | 1,477 (1,190/287) | 2/2/2 | 0 | 0 | 0 | succeeded (empty) | clean | 0 | 0 | 0 | 1 m | 0 | 1 m |
| 7 | `run_01M9MF5YJT5VKS721KGAS9WBJC` | 78.4 s | 14,314 (10,200/4,114) | 1/3/1 | 3 | 3 S | 66 | succeeded | clean | 0 | 0 | 0 | 0 | 0 | 0 |
| 8 | `run_01M9MGPKP20JK5AP26NDW75WNC` | 234.6 s | 72,514 (59,142/13,372) | 5/0/5 | 16 | 16 S | 60 | succeeded | clean | 0 | 0 | 0 | 0 | 0 | 0 |

Totals: 1,426.5 s, 287,048 tokens, 22 captured / 14 failed / 22 analysed, 53
claims, 51 supported / 1 insufficient / 1 ambiguous, 417 words. No run carried
a `degraded` cause; Q6 is the one accepted run with no answer.

**The first attempts.** Q1–Q4, Q7 and Q8 answered on the first attempt. Q5 and
Q6 did not and were retried once; the retry is the accepted run for each.

| # | First attempt | Wall | Tokens | Src | Claims | Why it was empty | Retry | Retry result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 5 | `run_01M9MGHQZE025GVAM7XAADPVQ2` | 16.0 s | 237 | 0/4/0 | 0 | all four pages refused: ipcc.ch ×2, Wikipedia and climatenetwork `http 403` | `run_01M9MGZMVEAEWSDS3EX2PRB3FM` | 8 claims, 147 words, answered |
| 6 | `run_01M9MGM5EX9DQWJ4KCVSKDD1Q3` | 29.6 s | 1,491 | 2/2/2 | 0 | both "captured" pages are the same 132-byte `Checking your browser - reCAPTCHA` page; the other two 403 | `run_01M9MH5PAWAQAB6WP03CKPWNST` | 0 claims, still empty; the cache reused both block pages |

Q6's first-attempt reason named the validator; the retry ran after the one-line
fix described in R3-9 and names the extractor instead. The retry is the first
live use of the fix; the answer is unchanged (still empty). Q5's first attempt
and Q6's first attempt were the only two no-answer runs in the round.

### 12.2 The answers, verbatim

**Q1** (`run_01M9MFBDPXS2F3ACXD7G84TGND`):

> The Federal Open Market Committee set the federal funds target range at 4.25%–4.50% (4¼%–4½%) at its December 2024 meeting. [c_6KS9PPZGXH61R79P4QSH3G84BW][c_6QFJ1WCH45BBZZCQ36YNQ2DCE2][c_09H42TPXXY213PYNQBYAJPEAFJ][c_7YS7STECEYHTKP9SWX8EHZM4Z8][c_4PJ8DJYQZ5NCBCFVKPBBAB27AJ]
>
> Three figures in this answer come from a single source each.
>
> Three cited claims carry periods that their quotes do not contain.

**Q2** (`run_01M9MFN1EVW31RF24GNZ66H70J`):

> The provided claims give Japan's nominal GDP for Q4 2025 (168,741,800 million domestic currency units), Q1 2026 (169,942,675 million), and Q2 2026 (171,929,550 million) [c_0GFQAN74R76YV75A61ZND4A9EY][c_4MFHKXE8BB56PVTGP25C7M0334][c_36EPHNJKVYM8DQPGZ4X5553WGG]. They do not include Japan's 2024 nominal GDP nor any data for Germany, so a 2024 comparison cannot be made.

**Q3** (`run_01M9MFTJ5TZ7JBMME4EMP97TWC`):

> The maximum fine under the EU GDPR for the most serious infringements is €20 million or 4% of a company's total worldwide annual turnover, whichever is higher. [c_2JVXADS7E9JMYBZDVG0YPJ6RHC][c_3YRE8966BBV37ZTCNHF8VJMJ2M]

**Q4** (`run_01M9MFYDQF3TEZ54Q922H20D22`):

> The claims provided only give Apple's full fiscal year 2024 results (ended September 28, 2024), not the fourth-quarter figures specifically. They show total net sales of $391.0 billion [c_133ZY713JD936ZPVXF5JZRDGT3][c_5NWZNK71Q589H22R1ZAARHPFA2][c_6AMSJXVHDJ5F6TTXQNYV68M2CM] and net income of $93.7 billion [c_3ENP2PV86D1ZCJJVEY0JS2JK7P][c_4SBNH3ZCAEVZYKMKNB56FR1HSS][c_2Z09GWGEH07E2QCJDFV7BM513Y] for the entire fiscal year. No claim in the list breaks out the fourth-quarter totals.
>
> Four figures in this answer come from a single source each.
>
> One cited claim carries a period that its quote does not contain.

**Q5** (`run_01M9MGZMVEAEWSDS3EX2PRB3FM`, the retry; the first attempt was
empty on four 403s):

> The IPCC Sixth Assessment Report concludes that human activities, principally through emissions of greenhouse gases, have unequivocally caused global warming, with global surface temperature reaching 1.1°C above 1850-1900 in 2011-2020. [c_7D0S74THPNEKM5BHJ4RFSZ62Q9] Humans are responsible for changes in global surface temperature. [c_6R3C9A1PW9XX9AAFH9EPAQWQQ2] The likely range of total human-caused global surface temperature increase from 1850-1900 to 2010-2019 is 0.8°C to 1.3°C, with a best estimate of 1.07°C. [c_2GPBQRZ471YKDWMPDN1XEYHTPF] Well-mixed greenhouse gases contributed a warming of 1.0°C to 2.0°C from 1850–1900 to 2010–2019, while other human drivers, principally aerosols, contributed a cooling of 0.0°C to 0.8°C. [c_3658KXF90W15SWYHXXG0N3PQ1Z][c_0M7S0BZJA0N9XCCFN42KXTHWYZ] Global surface temperature has increased faster since 1970 than in any other 50-year period over at least the last 2,000 years. [c_20HNPD18GDKWW7277SP037RDDG] Human-caused climate change is a consequence of more than a century of net GHG emissions from energy use, land-use and land use change, lifestyle and patterns of consumption, and production. [c_3F2GDVQXSX03HS70WQYZ8MM6JD]
>
> Two cited claims carry periods that their quotes do not contain.

**Q6** (`run_01M9MH5PAWAQAB6WP03CKPWNST`, the retry; both attempts empty):

> (empty) the extractor produced no claim from the 2 captured source(s), so there was no evidence to support an answer; the run did not guess

The first attempt (`run_01M9MGM5EX9DQWJ4KCVSKDD1Q3`) said: "none of the 2
captured source(s) produced a claim the validator supported, so there was no
evidence to support an answer; the run did not guess." That was wrong about the
stage: no claim was extracted, so the validator never ran.

**Q7** (`run_01M9MF5YJT5VKS721KGAS9WBJC`):

> The available claims do not provide an exact number of civilian deaths in the Tigray war. They cite estimates: Jan Nyssen's team places civilian deaths between 300,000 and 600,000 [c_43HHC5RER0R0BY0JBS3KBVBKM5]; Olusegun Obasanjo placed the number of victims from the Tigray conflict at 600,000 [c_35DGV14Q27A32ZY5Z6HFXFQGK6]; and a broader figure for Ethiopia's civil war is given as some 600,000 civilians [c_7ECP3BBYCRP880ZTR3898HM56T]. No source states a precise, confirmed count.

**Q8** (`run_01M9MGPKP20JK5AP26NDW75WNC`):

> The Federal Open Market Committee unanimously voted to raise the target range for the federal funds rate by 1/4 percentage point to 4% to 4.25% at its December 2026 meeting [c_0PQZKZ5874QKH14BP3QQSKX6NH][c_1BYFBJGRE9ME3YWWW99DA16WJM][c_7W85SWF8EE2H6ZXF5VQ2XXBXQD][c_1BC8ZSH7AXD5V2KZ6S9DDQK4YB][c_0FW92ZGJ8H94D7M84RJM7XSTM8]. The Board of Governors also raised the interest rate paid on reserve balances to 4.15% and increased the primary credit rate to 4.25%, both effective December 10, 2026 [c_58HHTSYZASG8H4YSDAR0YQM1H2][c_0F9DEN6HV4Y0CDM8ABBD491VNQ].
>
> Two figures in this answer come from a single source each.

### 12.3 The defect table

Severity is the same scale: **blocking** means a reader would be misled,
**material** means a reader would be under-informed, **cosmetic** means the
answer's meaning survives. `Coverage` is a sixth, non-comparable class for an
answer that is honest but does not cover the question's period or entity; it is
not folded into the five.

| # | Class | Severity | Run | Claim id | What the sentence says | What the quote says | Finding |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R3-1 | overreach — period not in quote | cosmetic | `run_01M9MFBDPXS2F3ACXD7G84TGND` (Q1) | `c_6KS9PPZGXH61R79P4QSH3G84BW`, `c_6QFJ1WCH45BBZZCQ36YNQ2DCE2`, `c_4PJ8DJYQZ5NCBCFVKPBBAB27AJ` | "…at its December 2024 meeting" | "Today the … FOMC … cut … to 4.25%-4.50%." / "The current Fed funds rate is now 4.25% to 4.50%." / "…cut its overnight borrowing rate to … 4.25%-4.5%" | Three claims date the cut at December 2024; none of the quotes carries the date. The answer's appended line names all three. The same shape as R2-1/R2-2, now three instances. |
| R3-2 | wrong attachment | cosmetic | `run_01M9MFBDPXS2F3ACXD7G84TGND` (Q1) | `c_7YS7STECEYHTKP9SWX8EHZM4Z8` | "The FOMC set the target range …" | "Undertake open market operations as necessary to maintain the federal funds rate in a target range of 4 -¼% to 4 -½%." | The implementation directive is cited for the setting decision. The number is identical and four other citations support the sentence, so a reader is not misled; this is round 1's D5 recurring on a different page. |
| R3-3 | overreach — period not in quote | cosmetic | `run_01M9MFYDQF3TEZ54Q922H20D22` (Q4) | `c_3ENP2PV86D1ZCJJVEY0JS2JK7P` | "…for the entire fiscal year" | "Net income for the period totaled $93.7 billion" | The fiscal-year period is in the claim's text and the answer, not in the quoted sentence. Flagged and disclosed. |
| R3-4 | overreach — period not in quote | cosmetic | `run_01M9MGZMVEAEWSDS3EX2PRB3FM` (Q5) | `c_3658KXF90W15SWYHXXG0N3PQ1Z`, `c_0M7S0BZJA0N9XCCFN42KXTHWYZ` | "…from 1850–1900 to 2010–2019" | "…contributed a warming of 1.0°C to 2.0°C" / "…contributed a cooling of 0.0°C to 0.8°C" | The period comes from the claim text, not the quote. Flagged and disclosed. The answer keeps the quote's "a consequence of", so round 2's relation overreach (D10) does not recur. |
| R3-5 | dilution — comparison | **material** | `run_01M9MFN1EVW31RF24GNZ66H70J` (Q2) | run-level | "They do not include Japan's 2024 nominal GDP nor any data for Germany…" | The plan asked for `Germany nominal GDP 2024`; gather searched only the Japan query and stopped at four URLs. The 2024 Japan claim (`c_6A0SMPEVKSFECK4QF1DFJPH9K0`, "$4.03T … (2024)") was captured but judged `insufficient_evidence`. | The answer is honest and under-informs. This is the same R2-4 cause — `GatherNode._search` stops at the source budget before the second query — plus a new validator false negative on a table row. |
| R3-6 | coverage — wrong period | **material** | `run_01M9MFYDQF3TEZ54Q922H20D22` (Q4) | run-level | "…only give Apple's full fiscal year 2024 results …, not the fourth-quarter figures specifically." | The primary Q4 release (`FY24_Q4_Consolidated_Financial_Statements.pdf`) timed out with 0 characters; the captured sources are FY2024 totals. | The answer is accurate and says it cannot answer the quarter, but a reader asking for Q4 gets FY2024 numbers. This is a retrieval failure, not prose. Q4 is the one run where `succeeded` and "answered the question" diverge; the text is the only place that says so. |
| R3-7 | empty — no answer | **material** | `run_01M9MGHQZE025GVAM7XAADPVQ2` (Q5, first attempt) | run-level | "(empty) no source was captured…" | All four results refused: ipcc.ch ×2, Wikipedia, climatenetwork `http 403`. | Answer-less, but fully accounted in the answer reason and notes. The retry answered. Under the new empty definition this is coverage, not an unaccounted empty. |
| R3-8 | empty — no answer | **material** | `run_01M9MGM5EX9DQWJ4KCVSKDD1Q3`, `run_01M9MH5PAWAQAB6WP03CKPWNST` (Q6) | run-level | "(empty) …" | Both captured URLs (PMC8924109, PMC7020057) returned the same 132-byte page titled "Checking your browser - reCAPTCHA"; the other two results were 403. The retry reused both cached block pages. | The run cannot answer from a CAPTCHA page. The retry reused the capture, so retrying does not recover. This is a source-quality defect, not a model failure. |
| R3-9 | false account of the empty | **material, fixed** | `run_01M9MGM5EX9DQWJ4KCVSKDD1Q3` (Q6 first attempt) | run-level | "none of the 2 captured source(s) produced a claim the validator supported" | The extractor produced 0 claims; the validator never ran. | The reason named the wrong stage. `WriteNode` now supplies a stage-accurate reason when `claims_extracted == 0`; the Q6 retry, on the fixed tree, says "the extractor produced no claim from the 2 captured source(s)…". This is the one product fix in this phase. |
| R3-10 | source quality — challenge page | **material** | `run_01M9MGM5EX9DQWJ4KCVSKDD1Q3`, `run_01M9MH5PAWAQAB6WP03CKPWNST` (Q6) | run-level | — | HTTP 200, 132 bytes, `extractor_ok: true`, title "Checking your browser - reCAPTCHA"; two URLs share the same sha256. | The fetch layer accepts and stores a challenge interstitial as a captured, analysed source; the cache reuses it. It consumes the source budget and makes the retry unable to recover. Not fixed. |
| R3-11 | validation — table row | **material** | `run_01M9MFN1EVW31RF24GNZ66H70J` (Q2) | `c_6A0SMPEVKSFECK4QF1DFJPH9K0` | "Japan's nominal GDP in 2024 was $4.03 trillion." | "Japan - Nominal GDP\n\n$4.03T\n\n?\n\n( 2024 )" | The validator requires the quoted passage to itself contain the fact; the value and year are separated by a table cell and a `?`. The claim is correct and was dropped, so the answer says the 2024 figure is absent. Model judgement, not a deterministic bug. |
| R3-12 | retrieval — primary PDF timeout | **material** | `run_01M9MFYDQF3TEZ54Q922H20D22` (Q4) | run-level | — | `FY24_Q4_Consolidated_Financial_Statements.pdf`: status 0, 0 chars, timeout. | The fetch layer has no retry for a timed-out PDF; the run spent 579.8 s and answered the wrong period. The extract calls retried internally, but the fetch did not. |

**Class counts.** Overreach: **6 instances in 3 runs, all cosmetic** (Q1 ×3
period, Q4 ×1 period, Q5 ×2 period). Wrong attachment: **1 cosmetic** (Q1).
Dilution: **1 material** (Q2). Empty: **2 material first attempts** (Q5, Q6),
both accounted; **1 accepted question still has no answer** (Q6). False status:
**0** under the new definition (the old definition would have marked Q2, Q4 and
Q7 for uncited limitation sentences; that counterfactual is in §12.6). Numeric
defect: **0 live**; 28 numerals in 13 cited sentences were checked, 0 violations,
0 repairs, 0 strips. Model-chain exhaustion: **0**; Q4's two extract retries
were recorded and served. Coverage: **2 material** (Q2 loses Germany and the
2024 Japan figure; Q4 answers FY instead of Q4).

### 12.4 The specific claims, re-checked live

**The `−0.2°C` class.** The round-2 Q5 draft wrote "internal variability changed
it by –0.2°C to 0.2°C" against a quote that said "–2°C to 0.2°C". Round 3's Q5
retry produced a different IPCC answer and never wrote the internal-variability
sentence; no run touched a numeral it could not support. The enforcement
checked **28 numerals in 13 cited sentences** across the eight accepted runs:
**0 violations, 0 repairs, 0 stripped citations**. Q1's parenthetical
`(4¼%–4½%)` is supported by the same claims' quotes (`4 -¼% to 4 -½%`), not a
changed number. The exact round-2 draft is still replayed by
`consistency.numeric_repair_q5` (19/19 pass), so the detector remains able to
catch the case; it simply did not occur in these eight runs. A fixed defect that
no longer appears is the result, not a gap.

**The empty-answer class.** No role chain exhausted during the eight. Q4's
extract role timed out twice on `pooled-model` and then served; the CLI's
`MODEL CHAINS` section names it:

```text
MODEL CHAINS
- extract: gateway:pooled-model answered on attempt 2 after timeout (x2)
```

The two no-answer runs (Q5, Q6) are retrieval failures, not model-chain
exhaustions: Q5 had four 403s, Q6 had a CAPTCHA page and two 403s. Both answer
reasons name a cause, and the Q6 retry names the extractor after R3-9's fix.
The controlled exhaustion probe in §12.5 is the live check of the chain account
itself.

**The false `degraded` status.** All eight accepted runs are `succeeded`, with
no `degraded` cause. Q2, Q4 and Q7 still contain honest uncited limitation
sentences; under P22 those are findings, not a status. Q6 is empty and therefore
not degraded, as the definition requires. The Q5 retry's four shaped search
retries did not rotate a provider, so it is not `search_rotated`; the status is
truthful under the new definition.

### 12.5 The controlled chain-exhaustion probe

Because no role chain exhausted in the eight, one live probe (not one of the
eight, and not counted in the tables) forced the writer role to a two-link chain
of unknown model ids, `gateway:pooled-nonexistent-a ->
gateway:pooled-nonexistent-b`, and asked Q3. Both links are terminal `auth`
faults, so the supervisor tries both and then fails. The probe's run id is
`run_01M9MH8M7XMCYE6AGM4WB15X19`.

```text
FAILED   run run_01M9MH8M7XMCYE6AGM4WB15X19 failed in node 'write': role 'write'
         exhausted after 2 attempt(s): gateway:pooled-nonexistent-a failed 1
         attempt(s) (auth); gateway:pooled-nonexistent-b failed 1 attempt(s)
         (auth); last kind auth: gateway HTTP 404 (auth)
...
status       failed (no link left for write)
...
MODEL CHAINS
- write: gateway:pooled-nonexistent-a failed 1 attempt(s) (auth); gateway:pooled-nonexistent-b failed 1 attempt(s) (auth) — no link answered
```

This is the per-link account P23 promised: the failed role, both links, the
error class and the fact that neither served. The run failed at write; no answer
was produced, and the account says which link was tried and why.

### 12.6 Rounds 1, 2 and 3 in one table

The round-1 and round-2 columns are the accepted run per question from §3 and
§10.2; the round-3 column is §12.1. `Overreach` counts instances, not runs.
`False status` gives the old-definition count first (the word as rounds 1 and 2
printed it) and the new-definition count after P22 in brackets. The old
definition marked a run `degraded` when an honest limitation sentence was
uncited; the new one requires a failed-and-worked-around step.

| Measure | Round 1 | Round 2 | Round 3 | What moved, and why |
| --- | --- | --- | --- | --- |
| Questions with an answer (accepted) | 8/8 | 7/8 | 7/8 | Q4's empty became a wrong-period answer; Q5 recovered; Q6 stayed empty. |
| First-attempt answers | 5/8 | 5/8 | 6/8 | Q5/Q6 still fail first; Q4 now answers first. |
| Empty first attempts (no answer) | 3 | 3 | 2 | Search-challenge and gateway empties are gone; both remaining are publisher/CAPTCHA. |
| No answer after the allowed retry | 0 | 1 (Q4) | 1 (Q6) | Q4's model outage was replaced by Q6's block page. |
| Unaccounted no-answer | 0 | 1 (Q4: no per-link account) | 0 | P23's account: Q6 names the extractor, Q5 names the 403s. |
| Overreach instances (runs) | 8 (5) | 5 (4) | 6 (3) | Not fewer. All six are period flags, all disclosed; no material instance. The round-2 drop to 2 period instances was retrieval variance, not a writer fix. |
| — overreach blocking / material | 1 blocking | 1 material | 0 | The Q2 597-trillion laundering did not recur; no material overreach this round. |
| — period instances | 6 | 2 | 6 | Back to the round-1 count; the phase-17 detector catches all six. |
| Wrong attachment | 1 | 0 | 1 | D5's shape recurs: Q1 cites the implementation directive for the setting. |
| Dilution | 2 | 1 | 1 | Q2's missing Germany persists; a validator false negative now also drops the 2024 Japan figure. |
| False status (old / new) | 2 / 0 | 3 / 0 | 3 / 0 | The word changed: P22 removed the false positives, but the uncited limitation sentences remain (Q2/Q4/Q7). |
| Degraded runs (new definition) | 0 recorded* | 2 (Q3, Q8 rotations) | 0 | Round 3 had no search rotation or unanalysed source. |
| Numeric defect (material) | 0 detected | 1 (R2-5) | 0 live | 28 numerals checked, 0 violations; the replay test still catches R2-5. |
| Model-chain records | n/a | n/a (no account) | 2 + probe | Q4's two extract retries and the controlled exhaustion are named. |
| Sources captured / failed / analysed | 23 / 11 / 23 | 24 / 13 / 21 | 22 / 14 / 22 | Fewer captured and more refused; Q5's four 403s and Q6's two. |
| Claims | 49 | 54 | 53 | Flat; Q2 5, Q4 10, Q5 8, Q8 16. |
| Verdicts (S/I/A/U) | 49/0/0/0 | 50/1/0/3 | 51/1/1/0 | One ambiguous Q4 claim, one insufficient Q2 claim. |
| Answer words (total / mean) | 371 / 46 | 653 / 82 | 417 / 52 | Shorter: Q2 146→45 and Q8 144→60; Q5 98→147 and Q4 0→51 partly offset. |
| Wall (total / mean) | 1,470.4 / 183.8 s | 1,646.2 / 205.8 s | 1,426.5 / 178.3 s | −13% vs round 2; Q1/Q3/Q7/Q8 faster, Q4 579.8 s the outlier. |
| Tokens (total / mean) | 221,830 / 27,729 | 256,427 / 32,053 | 287,048 / 35,881 | +12%: Q4 74,922 (timeouts/retries) and Q8 72,514 (16 claims). |
| Answer words per 1k tokens | 1.67 | 2.55 | 1.45 | Round 3 is the least word-efficient: more extraction/validation, shorter prose. |

**Per question, accepted run** (round 1 → round 2 → round 3). Q4's round-2
number is the failed retry, as in §10.2; Q5 and Q6's round-3 numbers are the
retries. `Cap` is captured sources. The class counts are in §12.1.

| # | Wall (s) | Tokens | Words | Cap | Claims |
| --- | --- | --- | --- | --- | --- |
| 1 | 166.4 → 368.1 → 217.3 | 23,303 → 60,521 → 48,378 | 22 → 20 → 20 | 3 → 5 → 4 | 5 → 10 → 9 |
| 2 | 198.4 → 321.2 → 97.7 | 29,281 → 20,566 → 17,942 | 37 → 146 → 45 | 4 → 2 → 2 | 6 → 6 → 5 |
| 3 | 193.0 → 229.8 → 62.0 | 45,127 → 52,519 → 16,757 | 31 → 22 → 28 | 3 → 4 → 2 | 7 → 8 → 2 |
| 4 | 131.1 → 104.5 → 579.8 | 20,055 → 6,066 → 74,922 | 26 → 0 → 51 | 2 → 4 → 4 | 4 → 2 → 10 |
| 5 | 208.1 → 153.3 → 126.9 | 30,448 → 31,629 → 40,744 | 128 → 98 → 147 | 2 → 2 → 2 | 7 → 6 → 8 |
| 6 | 191.9 → 278.9 → 29.8 | 13,264 → 16,354 → 1,477 | 50 → 113 → 0 | 3 → 2 → 2 | 2 → 4 → 0 |
| 7 | 197.3 → 50.3 → 78.4 | 17,454 → 12,394 → 14,314 | 37 → 110 → 66 | 2 → 1 → 1 | 4 → 2 → 3 |
| 8 | 184.2 → 140.0 → 234.6 | 42,898 → 56,378 → 72,514 | 40 → 144 → 60 | 4 → 4 → 5 | 14 → 16 → 16 |

The biggest moves are Q4 (+455% wall, +1,135% tokens against round 2's failed
retry, and it still did not answer the quarter), Q3 (−73% wall, −68% tokens),
Q2 (−70% wall, −13% tokens, but 45 words against 146), and Q6 (empty in 29.8 s
against 113 words at 278.9 s). Q1's cost fell 41% while its claims fell one;
Q8's cost rose 68% while its claim count stayed at 16.

\* Round 1's search records do not exist, so the retroactive new-definition
count cannot see a rotation; the recorded causes are zero. Round 3's `3` in the
old-definition half of the false-status row is a counterfactual: the word had
already changed, so the run printed `succeeded`; the old rule would have added
`degraded` for Q2, Q4 and Q7.

**The definition change, measured both ways.** Under the old meaning, round 3
would have printed `succeeded (degraded)` on Q2, Q4 and Q7, because each has an
uncited limitation sentence — the same false positive rounds 1 and 2 counted.
Under P22 it prints plain `succeeded` and keeps the sentences as findings. Under
the new meaning, round 2's Q3 and Q8 would have been `degraded` (they rotated a
search provider, and the old word did not say so); round 1 cannot be re-graded
because the search records did not exist. So the false-status class is **not
fixed by making fewer statuses wrong**; it is fixed by giving the word one
meaning, and the uncited-sentence phenomenon moved to the answer text where it
belongs. The comparison table reports both numbers so the three rounds still
line up.

**Gone, persistent, less severe.** *Gone:* the false `degraded` signal (by
definition, with the uncited sentences kept as findings), the material numeric
defect (no live reproduction; the replay still catches it), the blocking
597-trillion-yen period laundering (the page was not captured), and the
search-challenge/gateway empties (no first attempt died on either). *Persistent:*
period overreach (six instances, all cosmetic and all disclosed), the
implementation-directive wrong attachment (one cosmetic), dilution in the
comparison question (one material), and one question with no answer after the
retry (Q6, material, now a CAPTCHA page rather than a model outage).
*Less severe:* overreach has no material instance (round 2 had one), the empty
first attempts fell 3→2 and are all accounted (round 2's Q4 was not), and the
numeric class has no live instance (round 2 had one material).

### 12.7 Round 3 defects, for the next phase to choose from

| # | Severity | File | Defect | Evidence |
| --- | --- | --- | --- | --- |
| R3-5a | **material** | `mas/runtime/research.py` (`GatherNode._search`, the `len(urls) >= ctx.max_sources` break) | A multi-query plan stops after the first query fills the source budget; the Germany query is never sent. | Q2: `search 1 query` against a 3-query plan; no German claim. This is §10.8's bug, unchanged. |
| R3-5b | **material** | `mas/agents/validator.py` | A table row with the value and year in separate cells (`$4.03T` / `( 2024 )`) is judged `insufficient_evidence`; a correct claim is dropped. | Q2 `c_6A0SMPEVKSFECK4QF1DFJPH9K0`; the answer then says the 2024 Japan figure is absent. |
| R3-6 / R3-12 | **material** | `mas/tools/fetch.py` (PDF path) | A primary PDF that times out is not retried; the run answers a different period. | Q4: `FY24_Q4_Consolidated_Financial_Statements.pdf` status 0, 0 chars; 579.8 s run; FY2024 answer. |
| R3-8 / R3-10 | **material** | `mas/tools/fetch.py` (HTML path and cache) | A 200 response titled "Checking your browser - reCAPTCHA", 132 bytes, is stored as a captured source and reused from cache; two URLs share one sha256. | Q6: both attempts; the retry reused the same block page. |
| R3-9 | **material, fixed** | `mas/runtime/research.py` (`WriteNode`) | The empty-answer reason named the validator when the extractor produced no claim. | Q6 first attempt vs retry; the retry names the extractor after the fix. |
| R3-1 / R3-3 / R3-4 | **cosmetic** | `mas/agents/writer.py` (and the period detector that discloses it) | The writer still dates a claim whose quote does not; six instances, all flagged. | Q1 ×3, Q4 ×1, Q5 ×2. |
| R3-2 | **cosmetic** | `mas/agents/writer.py` (citation attachment) | A sentence about the FOMC's setting also cites the Desk's implementation directive. | Q1 `c_7YS7STECEYHTKP9SWX8EHZM4Z8`. |
| — | **not a code defect** | — | Q5's four 403s and Q2/Q3/Q6/Q7's publisher refusals are the open web refusing this address; the fetch layer cannot make a 403 answer. | Q5 first attempt; 14 failed fetches across the accepted runs. |

**The one product fix.** R3-9 is a one-file change in
`mas/runtime/research.py`: when the writer has no supported claims and
`claims_extracted == 0`, `WriteNode` now passes a stage-accurate reason ("the
extractor produced no claim from the N captured source(s)…") instead of letting
`writer._no_claims_reason` blame the validator. The Q6 retry is the live
verification; the answer is unchanged. No other product code was touched. The
audit instrument changes (`collect_run.py`, `run_round.py`) are named in §12.1.

**What is not fixed, and why.** The gather budget (R3-5a) needs a quota or
round-robin allocation across planned queries, a retrieval design change that
would alter every multi-query run and needs its own measurement; it is the
single largest remaining answer-quality defect, and the next phase should start
there. The CAPTCHA page (R3-8/R3-10) needs a content-quality rule at fetch/cache
time (title/text match, tiny body) and a cache rule that never reuses a
challenge page; that is a small but real retrieval change, and it is the reason
Q6's retry could not recover. The validator table-row false negative (R3-5b) is
model judgement; a prompt or table-aware evidence rule needs its own fixtures.

### 12.8 What this round did not measure

* Eight questions, one run each, one retry where the first attempt was empty,
  one gateway and one day. No statistical claim about the product.
* The served model behind `pooled-model`: `mas doctor` said
  `deepseek-v4.1-flash`, and no round recorded the served model. A model swap
  since round 2 is a confound this audit cannot exclude.
* The cache was cold at the first run; rounds 1/2 partly reused earlier
  captures. Q6's retry reused a block page, which is a finding, not a
  comparability fix.
* Q6's retry ran after the R3-9 fix, so its reason is post-fix; the first
  attempt is the `4e4949db` evidence. The answer (empty) is unchanged.
* The controlled chain-exhaustion probe is not one of the eight; it uses
  deliberately bad model ids to test the failure account, not a real provider
  outage.
* No UI, dashboard, claim-click or API rendering was exercised. The answer
  words exclude appended lines, as in rounds 1 and 2.
* The Capy auto-review cannot run (no organization credits); the local gates
  are the quality gate for the PR. CI's four jobs are the external check.

### 12.9 Reproduce round 3

```bash
# the eight runs; the worktree has no .env, so the key comes from the file
python docs/audit/run_round.py --out docs/audit/2026-12-12 \
  --env-file C:/Users/rishi/.capy/work/keypool.env
python docs/audit/run_round.py --out docs/audit/2026-12-12 \
  --only q5_science,q6_contested --attempt 2 \
  --env-file C:/Users/rishi/.capy/work/keypool.env

# the local gates, run directly because make is not installed
python -m ruff check mas tests_v2 e2e_v2
python -m mypy mas
python -m pytest tests_v2 -q
python -m pytest e2e_v2 -q
python -m mas.evals.runner --suite all --baseline
```

The controlled exhaustion probe is the same `mas.runtime.cli run` command with
`MAS_ROLES` set so the `write` role resolves to two unknown gateway model ids;
its output is `docs/audit/2026-12-12/probe_chain.out`.

### 12.10 Phase 25: the retrieval defects, closed

Round 3's four material retrieval defects (six ids) are fixed in one branch,
`p25/retrieval`, each with a test that fails at `910e556e` and an offline eval
case. The before column is round 3's own evidence; the after column is a run on
the branch head against the same gateway, with the round-3 ledger copied in as
the cache, so the Q6 run re-reads exactly the two challenge captures the retry
reused.

| # | Change | Before | After |
| --- | --- | --- | --- |
| R3-5a | `GatherNode._search` searches every planned query and spends the source budget round-robin (`_spread`): every query gets one result before any query takes a second, and the total stays inside `max_sources`. | Q2 `run_01M9MFN1EVW31RF24GNZ66H70J`: three queries planned, one searched; the answer has no Germany and no 2024 Japan. | Q2 `run_01M9MM5Q155VB48NT03HX5DKB4`: the Germany query was searched and its results captured (FRED DE, a comparison page); the answer gives both 2024 figures. |
| R3-5b | `mas/tools/fetch.py::_flatten` renders a table row as one line, cells joined by ` \| `, so a value and its year in adjacent cells stay in one paragraph. The validator is unchanged: it was right about the text it was shown. | Q2 `run_01M9MFN1EVW31RF24GNZ66H70J`: `c_6A0SMPEVKSFECK4QF1DFJPH9K0` (`$4.03T` and `( 2024 )` in separate cells) was judged `insufficient_evidence` and dropped. | Q2 `run_01M9MM5Q155VB48NT03HX5DKB4`: the 2024 Germany and Japan figures are quoted from table rows (`🇩🇪 Germany \| $4,685,592,577,805 \| 2024 \| 3 / 201`) and judged `supported`; the answer is the comparison. |
| R3-6 / R3-12 | `capture_page` gives a timed-out fetch exactly one more attempt when the run can still pay for it, emits `source.fetch_retry` and writes the note; a second timeout is the failure. | Q4 `run_01M9MFYDQF3TEZ54Q922H20D22`: the Q4 PDF timed out with 0 chars; the answer covered FY2024. | Q4 `run_01M9MMBDFFZE84EXPQNT3CYTGV`: the Q4 PDF was captured (7,909 chars, 2 claims) and the answer gives the quarter: net sales $94,930 million, net income $14,736 million. The fetch succeeded first try in this run, so this run did not need the retry; `tests_v2/test_research.py::test_a_timed_out_capture_is_retried_once` and `runtime.fetch_timeout_retried` are the retry's proof. |
| R3-8 / R3-10 | `fetch` marks a tiny body whose title/text carries a challenge phrase as `challenge` (no text, `extractor_ok=false`); `capture_page` records it as a failed capture; the cache refuses to index one and refuses to reuse one an older build stored (`challenge` miss). | Q6 `run_01M9MGM5EX9DQWJ4KCVSKDD1Q3` / `run_01M9MH5PAWAQAB6WP03CKPWNST`: two 132-byte reCAPTCHA pages captured and reused; empty answer twice. | Q6 `run_01M9MMJ7KQCCR2M351A3PHDWRR`: both cached challenge captures were refused (`not usable (challenge); fetched again`), the re-fetches that were still interstitials were recorded as failed captures, and one re-fetched page (PMC7020057) came back as a real 90,202-char source; the run answered from it. |

**What is still open.** The challenge rule is conjunctive phrase plus size, not
a classifier: a challenge page with a phrase not in the list, or a large one,
still passes, and a genuine page under 512 characters that says "just a
moment" is refused. The budget split guarantees a first slot per query only
when that query returns results and `max_sources` covers the queries; a query
whose results all 403 or challenge still cannot supply a source. The retry is
one attempt, gated on `FETCH_RETRY_MIN_REMAINING_S`; a page that times out
twice still fails. The table rule joins `td`/`th` cells; a value in a caption,
a CSS grid, or a nested table is still split. Q2's and Q4's answers still carry
the cosmetic period flags (R3-1/3/4), untouched here, and Q4's after run is
`degraded` because the Q3 PDF could not be analysed inside the deadline — the
analysis-reservation rule, not this phase.

**Gates.** `tests_v2` 983 → 994 (3 fetch, 2 cache, 5 research tests, plus
one parametrized event-kind case for `source.fetch_retry`).
`eval-all` 14 suites / 186 cases → 190 cases (tools 15 → 17, runtime 19 → 21);
the two baselines gained only the four new cases. `ruff check`, `mypy`,
`tests_v2`, `e2e_v2` and `eval-all --baseline` are green on the branch head.

### 12.11 Phase 26: the writer states only the periods its evidence supports

R3-1, R3-3 and R3-4 were one defect: six sentences across Q1, Q4 and Q5
dated a figure with a period the cited quote did not contain. R3-2 was the
same sentence's citation naming the Desk's implementation directive instead
of the FOMC's decision. The rule this phase enforces is narrower than the old
detector's: a period may be stated only when the quote of a cited claim
contains it, and a decision is cited to the claim whose quote carries the
decision, not to the directive that implements it.

**One period vocabulary.** `mas/runtime/periods.py` normalises a quote, a
claim or a sentence to period tokens: a month (`2024-12`), a quarter
(`2024-Q4`), a year (`2024`), a bare day-month (`12-18`), and a range
(`1850-1900`, `2010-2019`) as the periods it names. `period_covered` is
containment: a quote that says December 2024 covers "at its December 2024
meeting", and "December 2022" does not cover it. The writer prompt is built
from the same function, so prompt and detector cannot disagree about what a
quote contains.

**The prompt.** Every claim line the writer sees carries the periods its own
quote contains (`[quote period: 2024-12]`) and its act
(`quote: decision|implementation`). Base rule 6: state a period only when the
quote of a cited claim contains it; when the question names a period the
evidence lacks, say less, not the period. Base rule 7: attach the decision to
the claim whose quote makes it; a release date is not a meeting date, and a
directive that implements a decision is not the decision. The conflict rules
were renumbered 8 and 9 behind them.

**The prompt alone was not enough.** Live Q1 with the prompt and no repair
(`run_01M9MP8Y6F5P5QVF6DC87MMRY4`) was 22 words with one period flag: it
kept the meeting's December 2024 in the sentence while citing a directive.
The repair is the enforcement.

**Detection is sentence-scoped.** `find_period_flags` now fires
`claim_period_unquoted` only when the sentence states a period that none of
its cited claims' quotes contains; the old per-claim rule fired on the
claim's own text. `_undated_sentence_flags` catches the single-clause form:
the whole sentence is dated and every claim it cites is wholly undated. The
clause-level `sentence_period_unclaimed` remains for a date bleeding onto an
undated claim in a neighbouring clause. Every flag carries the sentence, so
the repair rewrites a sentence, not a claim.

**One bounded repair.** `mas/runtime/period_repair.py` makes one model call
for the flagged sentences. A replacement is accepted only when it is one
sentence, keeps every original marker, states no period that no cited claim's
quote contains (an added claim is allowed only when its own quote carries the
period), is not longer than the sentence it replaces, and the whole answer's
prose does not grow. A rejected replacement leaves the original sentence and
the disclosure line fires. `period_repairs` (sentence index, before, after,
periods) and `period_repair_attempted` are in the report and
`docs/CONTRACTS.md`; the API completeness summary carries both.

**The attachment rule.** `_strip_redundant_attachments` removes an
implementation-only citation only when the sentence asserts a decision, says
nothing about implementation, another cited claim carries the decision, and
the remaining citations still state every numeral the sentence gives. A
sentence citing only the directive keeps it: it is the correct witness for
the figure even where it is the wrong witness for the decision.
`Answer.attachment_stripped` lists what was removed.

**Live, before and after.**

| Question | Before (round 3) | After (branch head) |
| --- | --- | --- |
| Q1, FOMC December 2024 range | `run_01M9MFBDPXS2F3ACXD7G84TGND`, 20 words, 3 flags | `run_01M9QHYCJNAZX4BTF5P33PFB4J`, 22 words, 0 flags, 1 repair: the sentence cited the implementation note `c_7752SX49N3DNMA8TK0Y9JTC7YJ` (quote `Undertake open market operations … maintain … 4-1/4 to 4-1/2`, no date); the repair added the minutes' meeting claim `c_2QS4TFF4GP74DWMHSQ0X28R1S6` (quote `… December 17, 2024 … December 18, 2024`), kept the original marker and left the prose otherwise unchanged. The 2-word difference from the 20-word before is the quote's own fraction form `4-1/4 to 4-1/2`, not a disclaimer. |
| Q4, Apple Q4 FY2024 sales and income | `run_01M9MFYDQF3TEZ54Q922H20D22`, 51 words, 1 flag | `run_01M9QTJYETHET3RXR1AG6PQQT8`, 29 words, 0 flags, 2 repairs: each sentence gained the press release claim `c_2Y9JSB0K100VM9ENQ600SDV47Z`, whose quote says `during the fourth quarter of 2024`; the quarter stays and every figure still cites the PDF claims. The first after-run (`run_01M9QJAG5GB91W6S9WEVT2XKC9`, 14 words) had stripped the quarter because those table-row quotes carry the figures and not the period; the heading rule below is the fix for that shape. |
| Q5, IPCC human influence | `run_01M9MGZMVEAEWSDS3EX2PRB3FM`, 147 words, 2 flags | `run_01M9QJRW374MYJ168Z7BETGEV8`, 66 words, 0 flags, 0 repairs: the IPCC chapter URLs were challenge pages in this run (3 failed captures), so the writer's supported claims were the qualitative climate.gov ones. It stated no period and no temperature figure. The 1900/2010/2019 flags are gone because those sentences were not written; this run did not exercise the repair. It is evidence the leak is closed, not that the quantitative conclusion survives the retrieval. |

**The detector hole the after-runs found.** `run_01M9QHK77VMGECART68ZYVN898`
reported 0 flags while its single clause dated the undated FOMC-statement
claim at December 2024. The old clause check caught only a date bleeding onto
a claim in a neighbouring clause; a one-clause sentence with all-undated
claims passed. `_undated_sentence_flags` is that fix, with
`tests_v2/test_writer_periods.py::test_a_single_clause_sentence_dating_an_undated_claim_is_flagged`;
the Q1 after run above is on the fixed head. The first after-run's "0 flags"
was a hole, not a pass, and the phase should be read as closing it.

**R3-2's residual.** Q1's after run still cites the implementation note for
the setting because that run did not capture the statement page: its sources
were the minutes, FRED's upper bound, the implementation note HTML and the
press conference. The attachment rule cannot choose a source the run does not
have, and it correctly kept the only claim that witnesses the range. When the
statement is captured, `consistency.audit_q1_decision_over_directive` and the
strip rule remove the directive; live Q1 did not exercise the strip, the unit
and eval cases do.

**Tests and evals.** `tests_v2/test_writer_periods.py` holds the phase's 22
tests; the original 13 were run in a worktree at `3e0805f4` and all failed
(13 failed, 0 passed). The round-3 Q1 claims and quotes are the fixture
`mas/evals/fixtures/consistency/audit_q1_round3_decision.json`; four cases
were added (`consistency.audit_q1_period_stated`,
`consistency.audit_q1_decision_over_directive`,
`consistency.audit_q1_period_repaired`,
`consistency.audit_q1_period_repair_rejected`) and two updated
(`audit_q1_unquoted_dates` 2→1 flag with the directive stripped,
`audit_q4_table_periods` 2→1 flag), 43→47 cases. `docs/CONTRACTS.md` gains
the period fields and the repair rule.

**The heading rule (follow-up).** Q4's first after-run answered with no period
at all: the table-row quote carries `$94,930` and not the quarter, so the rule
as first written stripped the period rather than naming it. A document's own
framing is checkable evidence, so `source_framing(title, text)` now records it:
the declared title when it appears verbatim in the snapshot, and for a PDF with
no usable title its opening heading block from the snapshot; a filename or URL
is never evidence. Heading periods are kept only when they share a year with a
period the claim itself states, so a heading cannot introduce an unrelated one.
The claim line carries `heading period: …` and the quoted heading, and the
detector, the repair acceptance and the attachment check use the same evidence.
Q4's PDF is named `FY24_Q4_…` but its text has no title, and its opening heading
is `Three Months Ended September 28, 2024`; a repair may name the quarter by
that document date (`for the quarter ended September 28, 2024`) when no quote
states the quarter. In Q4's live run the press release page was captured in the
same run and its quote states `during the fourth quarter of 2024`, so the repair
used the direct quote; the heading path is proven by the tests, not that run. The five heading tests fail at
`3e0805f4`; `tests_v2/test_writer_periods.py` now holds 27.

## 13. Round 4 (2026-12-13): did the accuracy phases work?

**Verdict.** v2 is **more accurate**: 8/8 questions answered (round 3: 7/8), 7/8 on the first attempt (6/8), all three pre-registered claims hold (Q2 has both sides, Q4 names the quarter, Q6 answers from a real source with every reCAPTCHA page refused), and the three questions that carried a material answer defect in round 3 (Q2, Q4, Q6) are down to one (Q6). It is not uniformly accurate: Q6 is still one-sided because the counter-evidence was refused, Q1 keeps one disclosed period flag whose repair ran out of time, and Q5 changes the quote's "between" to "since", which the period check cannot see. The weakest remaining link is **retrieval coverage of the counter-evidence on a contested question**; writer temporal-relation fidelity is second, and a slow provider can also starve the writer of its deadline (Q1's first attempt).

**Round 4:** 2026-12-13, `origin/main` at `8f799fee`, branch `audit/round-4`. The
same eight questions (`docs/audit/questions.json`, unchanged), the same command
(`python -m mas.runtime.cli run "<question>" --max-sources 4`), the same gateway
(`http://127.0.0.1:8787/v1`, `pooled-model`), the same seven-day cache policy, and
the same retry rule as rounds 1-3 (one retry after a provider failure). The code
ran from this worktree at `8f799fee`; the key came from
`C:/Users/rishi/.capy/work/keypool.env` because the worktree has no `.env`.

**Instrument (additive, named).** `docs/audit/collect_run.py` now records
`source_events`: `source.cache_missed` (with its reason, so a `challenge` miss is
visible), `source.fetch_retry`, `source.reused` and `cache.bypassed`. The records
come from the run's own trace, not from a note. `docs/audit/run_round.py` now
puts `period_repairs`, `period_repair_attempted`, `cache_challenge_misses`,
`fetch_retries` and `cache_reuses` in `runs.json`. No product code changed for
this measurement; no product code was changed by the round either.

**Rubric.** The five classes and severity scale of §4, §10.4 and §12.3, plus the
non-comparable `coverage` class added in §12.3. Overreach counts instances, not
runs; a cosmetic flag is one the answer's meaning survives.

**Where the evidence is.** `docs/audit/2026-12-13/q*.json` is the per-run record
(run id, sources, claims, quotes, verdicts, sentences, completeness, period
repairs, source events, degraded causes, model chains); `raw/*.out` is the CLI
output; `runs.json` is the index. Q1 has two records because its first attempt
failed: `q1.json` is the failure, `q1_retry1.json` the accepted answer.

**What is different from round 3 before the first run.** The cache was cold:
`.mas/cache.jsonl` did not exist. `mas doctor` answered as
`deepseek-v4.1-flash` in 4.2 s. The provider was markedly slower than in round
3: the accepted runs total 2,769.6 s against 1,426.5 s, and several extract calls
hit their 90 s timeout twice. Wall and token rows below are therefore operational
measurements, not accuracy measurements; the accuracy comparison is the answers,
the defects and the checks.

### 13.1 The eight runs, one row each

`Src` is captured / failed / analysed from the run's own counters. `Verdicts` is
supported / insufficient / ambiguous / unvalidated. `Chain` is the `MODEL CHAINS`
account; "clean" means no role needed a second attempt and no call record was
written. The five class columns are this round's judgement for that run; `c` is
cosmetic, `m` material, `0` none; `False` is the false-status class. `Empty` is
no answer on that attempt, not necessarily an unaccounted one. `Coverage` is an
answer that does not cover the asked period or entity. `Flags/Repairs` is the
final answer's period flags and the period repairs accepted; `Cache` is
cache reuses / challenge misses / fetch retries from the trace.

| # | Run | Wall | Tokens (p/c) | Src | Claims | Verdicts | Words | Status (causes) | Chain | Ovr | Dil | Att | Empty | False | Coverage | Flags/Repairs | Cache |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `run_01M9QW0NQY1AAH9PY1FW9S8JB8` (retry) | 600.1 s | 44,318 (33,619/10,699) | 5/0/5 | 7 | 7 S | 22 | succeeded | extract ×2 retried; write-period-repair failed at the deadline (the answer call served) | 1 c | 0 | 1 c | 0 | 0 | 0 | 1/0 (attempted) | 3/0/0 |
| 2 | `run_01M9QWN8Z72F14WY02G4DAGCJ7` | 508.3 s | 65,304 (52,782/12,522) | 4/2/4 | 14 | 14 S | 40 | succeeded | extract 3 timeouts, then deepseek served | 0 | 0 | 0 | 0 | 0 | 0 | 0/0 | 0/0/0 |
| 3 | `run_01M9QX64MNWFQC7AZEA4S6VT20` | 116.5 s | 12,653 (10,094/2,559) | 2/2/2 | 2 | 2 S | 28 | succeeded | clean | 0 | 0 | 0 | 0 | 0 | 0 | 0/0 | 0/0/0 |
| 4 | `run_01M9QXBE93R1SX4XJ3BHJ61EHC` | 391.7 s | 51,138 (40,517/10,621) | 5/0/4 | 9 | 9 S | 29 | succeeded (partial, degraded: one captured source could not be analysed) | extract no link (the Q3 PDF); write output_limit, deepseek served | 0 | 0 | 0 | 0 | 0 | 0 | 0/2 | 0/0/0 |
| 5 | `run_01M9QXSN9XSYX91114AY8XZ2JM` | 303.0 s | 38,279 (30,488/7,791) | 3/2/3 | 6 | 6 S | 73 | succeeded | write answered on attempt 2 after timeout | 1 c | 0 | 0 | 0 | 0 | 0 | 0/0 | 0/0/0 |
| 6 | `run_01M9QY5XWRVXFP4390JY6XKDQA` | 259.1 s | 37,423 (31,744/5,679) | 2/3/2 | 8 | 8 S | 76 | succeeded | write answered on attempt 2 after timeout | 0 | 1 m | 0 | 0 | 0 | 1 m | 0/0 | 0/0/0 |
| 7 | `run_01M9QYFEP8XYKWH359EB9TJM19` | 176.9 s | 11,513 (8,382/3,131) | 1/3/1 | 4 | 4 S | 79 | succeeded | extract answered on attempt 2 after timeout | 0 | 0 | 0 | 0 | 0 | 0 | 0/0 | 0/0/0 |
| 8 | `run_01M9QYPJXNVRRNJQ8SSRJYQ5PX` | 414.0 s | 60,728 (49,233/11,495) | 5/0/5 | 15 | 15 S | 101 | succeeded | extract answered on attempt 2 after timeout | 0 | 0 | 0 | 0 | 0 | 0 | 0/0 | 0/0/0 |

Totals: 2,769.6 s, 321,356 tokens, 27 captured / 12 failed / 26 analysed, 65
claims, 65 supported, 448 words, 25 sentences (23 cited), 27 numerals checked /
0 violations / 0 repairs / 0 strips, 1 period flag, 2 period repairs, 1 degraded
run, 7 challenge pages refused at capture, 0 cache challenge misses, 0 fetch
retries, 3 cache reuses. No accepted run is empty. Q4 is the one degraded run and
the cause is truthful: breadth captured the FY24 Q3 PDF and the extract role ran
out of deadline before analysing it.

**The first attempts.** Q2-Q8 answered on the first attempt. Q1 did not: the
write role had 2.5 s left when its first link was tried, the first link timed out,
and the second link was not attempted because the deadline was gone. The run
failed at `write` with no answer; the permitted retry is the accepted run.

| # | First attempt | Wall | Tokens | Src | Claims | Why it was empty | Retry | Retry result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `run_01M9QVCZQE873NNB8MY63X4H46` | 601.9 s | 38,574 (31,166/7,408) | 4/0/4 | 4 | extract retried twice on 90 s timeouts and consumed the deadline; write got 2.5 s, `gateway:pooled-model` timed out, `pooled-deepseek` was not attempted ("run deadline exhausted") | `run_01M9QW0NQY1AAH9PY1FW9S8JB8` | 7 claims, 22 words, answered |

The failure is fully accounted: the CLI names the phase, both links and the
deadline. It is an availability defect under a slow provider, not an accuracy
defect in an answer.

### 13.2 The answers, verbatim

**Q1** (`run_01M9QW0NQY1AAH9PY1FW9S8JB8`, the retry):

> The Federal Open Market Committee set the federal funds target range at 4-1/4 to 4-1/2 percent at its December 2024 meeting. [c_01QJYGYCCKTVQQ2PVXXMWR867D]
>
> One figure in this answer comes from a single source.
>
> One cited claim carries a period that its quote does not contain.

The first attempt (`run_01M9QVCZQE873NNB8MY63X4H46`) produced no answer:
"failed in node 'write': role 'write' exhausted after 1 attempt(s):
gateway:pooled-model failed 1 attempt(s) (timeout); gateway:pooled-deepseek not
attempted (timeout); last kind timeout: run deadline exhausted".

**Q2** (`run_01M9QWN8Z72F14WY02G4DAGCJ7`):

> In 2024, Germany's nominal GDP was $4,685,592,577,805 in current US dollars, compared with $4,190,008,188,359 for Japan [c_1K3SM38ZW1W5VAGPTA63PVDQRF]. Germany's GDP was larger by $495,584,389,446 [c_2S2Z2TG0V3SSV7YV9GYPQW3TA0]. Among 201 reporting economies, Germany ranked 3rd and Japan ranked 4th in current US$ GDP [c_3B5Z0081C024RA1SED8TW749J8].
>
> Two figures in this answer come from a single source each.

**Q3** (`run_01M9QX64MNWFQC7AZEA4S6VT20`):

> The maximum fine for the most serious infringements under the EU GDPR is up to €20 million or 4% of total worldwide annual turnover, whichever is higher. [c_7223E8TADZNN5YGYBKJAD5QT3R][c_4K80AMMP9AH9H9JH7WBP9K585Q]

**Q4** (`run_01M9QXBE93R1SX4XJ3BHJ61EHC`):

> Apple's total net sales in the fourth quarter of fiscal 2024 were $94,930 million [c_5NPP8BF2B5EBY0S327Z31P38KS][c_3ZK4SBA7ZQ8VZPNCPZTHR8NVRV]. Apple's net income in the fourth quarter of fiscal 2024 was $14,736 million [c_7ZNH8DSTBEAMXVH8XHTBKJ0HVP][c_3ZK4SBA7ZQ8VZPNCPZTHR8NVRV].
>
> Three figures in this answer come from a single source each.

**Q5** (`run_01M9QXSN9XSYX91114AY8XZ2JM`):

> The IPCC Sixth Assessment Report concludes that human influence has warmed the climate at a rate unprecedented in at least the last 2000 years. [c_16T8177H7ZQR93SZK6XATADWPV] It finds that global surface temperature is 1.1 °C warmer relative to 1850-1900. [c_3PSR03P237DM7D5T9KS28R8VG6] Emissions of greenhouse gases from human activities are responsible for approximately 1.1 °C of warming since 1850-1900. [c_4M5ZFF9H9X40TRQ1BT2D3Q0P2Q] The report states that the role of human influence on the climate system is undisputed. [c_1414JF7421QB603R655C5SBV13]

**Q6** (`run_01M9QY5XWRVXFP4390JY6XKDQA`):

> Observational studies provide strong evidence that all alcoholic drinks are linked with lower risk of coronary heart disease [c_55SJ5D6YQJ80CZXVZVBHNEEBKY]. Ecological studies suggested wine was more effective than beer or spirits in reducing mortality from heart disease [c_0DNNQY9PE0AV4J1G8PY0DTW5BH]. Case-control studies did not indicate one type of drink was more cardioprotective [c_7XSCQBD814YQ31VJXG2ZFYNG2Y]. Prospective cohort studies found significant inverse associations for wine, beer, and spirits [c_5Q96K569TZEZWF74WAFH3WKPR2]. These observational associations do not establish a causal reduction in cardiovascular disease risk.

**Q7** (`run_01M9QYFEP8XYKWH359EB9TJM19`):

> The available estimates give an average of 518,000 civilian deaths, with a lower bound of 311,000 and an upper bound of 808,000 for the period from 4 November 2020 to 31 December 2022. [c_3RZB9T7MW1F2H9137V0YRHDGH6] The estimate excludes civilian victims in the Afar and Amhara regions and does not include battlefield deaths of soldiers. [c_189Z19PTY6BNC6PEMA0F90R2SB] EU High Representative Josep Borrell's figure of 800,000 deaths is considered plausible. [c_140YABJW2R6XXXN8VF0HWDC2G5] No single exact number is provided; the estimates are ranges and averages.

**Q8** (`run_01M9QYPJXNVRRNJQ8SSRJYQ5PX`):

> At its December 9, 2026 meeting, the Federal Open Market Committee decided to raise the target range for the federal funds rate by 1/4 percentage point to 4 to 4-1/4 percent [c_62F90FG3N97RNVKYBH1GFW8M6E][c_7K3FPR3JYW53RQN6VWDXTEN7N7]. This new target range took effect on December 10, 2026 [c_4TQ5W8M1RVZDFAAAMK5DAWWGD9]. The Board of Governors also voted unanimously to raise the interest rate paid on reserve balances to 4.15 percent and to increase the primary credit rate to 4.25 percent, both effective December 10, 2026 [c_2QYMTY1073EHRE0EYRTEWQJEAW][c_0FWC6NVPQNYG67WWDX95HJGW0F]. The vote on the rate increase was unanimous, 12 to 0 [c_5E90V3EY1NRJYBGXCWJJ9TPC0S][c_1KPPE8Z8W0R8ZS3VDD5MP0MWMM]. This action was the second rate increase in three meetings [c_0870D9D2BM7JB1P9NJ0911TBZY].
>
> Four figures in this answer come from a single source each.

### 13.3 The defect table

Severity is the same scale: **blocking** means a reader would be misled,
**material** means a reader would be under-informed or misled about the evidence,
**cosmetic** means the answer's meaning survives. `Coverage` is the sixth,
non-comparable class.

| # | Class | Severity | Run | Claim id | What the sentence says | What the quote says | Finding |
| --- | --- | --- | --- | --- | --- | --- | --- |
| R4-1 | overreach — period not in quote | cosmetic | `run_01M9QW0NQY1AAH9PY1FW9S8JB8` (Q1) | `c_01QJYGYCCKTVQQ2PVXXMWR867D` | "…at its December 2024 meeting" | "Undertake open market operations as necessary to maintain the federal funds rate in a target range of 4-1/4 to 4-1/2 percent." | The sentence dates the decision; the quote is the Desk's directive and carries no date. The flag fires and the answer discloses it. The one bounded repair was attempted and returned nothing before the deadline (2.5 s left), so the flag stays. This is R3-3's shape on a different claim. |
| R4-2 | overreach — relation not in quote | cosmetic | `run_01M9QXSN9XSYX91114AY8XZ2JM` (Q5) | `c_4M5ZFF9H9X40TRQ1BT2D3Q0P2Q` | "…approximately 1.1 °C of warming since 1850-1900" | "…approximately 1.1°C of warming between 1850-1900" | "between" became "since": the quote bounds an interval, the sentence opens it to the present. The period tokens match, so the deterministic check is blind to it. The scientifically sensible reading survives, so it is cosmetic under this rubric, but it is the one writer sentence whose meaning is not its quote's. This is round 1's D9 shape. |
| R4-3 | wrong attachment | cosmetic | `run_01M9QW0NQY1AAH9PY1FW9S8JB8` (Q1) | `c_01QJYGYCCKTVQQ2PVXXMWR867D` | "The Federal Open Market Committee set the federal funds target range…" | The Open Market Desk's implementation directive, quoted on the statement page. | The run captured the statement page but extracted the directive paragraph as the decision claim; the attachment strip cannot choose a decision claim the run does not have. The figure is identical and the page resolves, so a reader is not misled. R3-2 persists. |
| R4-4 | dilution — contested question, one side | **material** | `run_01M9QY5XWRVXFP4390JY6XKDQA` (Q6) | run-level | "Observational studies provide strong evidence that all alcoholic drinks are linked with lower risk…"; the closing caveat is uncited | One review (PMC2350477, 15,234 chars) supplies four observational claims; three PMC pages were reCAPTCHA interstitials and the other results refused. | The answer is honest but presents only the observational side, plus the writer's own "not causal" caveat. It does not present the Mendelian-randomisation or WHO counter-evidence the question's kind requires. The refusal is correct; the coverage is incomplete. This is R1-D11/R2-4's dilution, moved from Q2 to Q6. |
| R4-5 | empty — no answer | **material** | `run_01M9QVCZQE873NNB8MY63X4H46` (Q1, first attempt) | run-level | — | 4 sources captured and analysed, 4 claims supported, but the extract role's two 90 s timeout retries consumed the 600 s deadline; write had 2.5 s. | The run failed at write with no answer and names every link. It recovered on the permitted retry. The defect is deadline allocation, not the answer: nothing reserves the writer's share the way the analysis reservation reserves each page's. |
| R4-6 | false account — role attribution | **material** | `run_01M9QW0NQY1AAH9PY1FW9S8JB8` (Q1) | run-level | "MODEL CHAINS — write: gateway:pooled-model failed 1 attempt(s) (timeout); gateway:pooled-deepseek not attempted (timeout) — no link answered" | The main write call answered (82 s, 633 completion tokens); the failed call was the period repair, which runs on `WRITE_ROLE` and is allowed to fail without failing the run. | The run is correctly `succeeded` and the answer exists, but the chain line says the writer had no link. A reader cannot tell that only the optional repair failed. P26 introduced the shared role after round 3; this is a new record defect, not a new answer class. |
| R4-7 | coverage — status cost | cosmetic | `run_01M9QXBE93R1SX4XJ3BHJ61EHC` (Q4) | run-level | — | Breadth captured `FY24_Q3_Consolidated_Financial_Statements.pdf` (5,181 chars) as corroboration, then the extract role had no deadline left for it; the run is `degraded: source_unanalysed`. | The answer is correct and covers the quarter; the cost is an unanalysed page and a degraded status. §12.10 saw the same artifact in P25's after-run. The analysis reservation let the page in, but the extract call still timed out on it. |

**Class counts.** Overreach: **2 instances in 2 runs, both cosmetic** (Q1 one
period, Q5 one relation; no material or blocking instance). Wrong attachment:
**1 cosmetic** (Q1). Dilution: **1 material** (Q6). Empty: **1 material first
attempt** (Q1), fully accounted and recovered; **0 accepted questions have no
answer**. False status: **0** under the P22 definition; under the old uncited-
sentence rule Q6 and Q7 would have printed `degraded`, so the old/new count is
2/0. Coverage: **1 material** (Q6). Numeric defect: **0 live**; 27 numerals in 23
cited sentences, 0 violations, 0 repairs, 0 strips. Model-chain records: **12
role records across 7 of the 8 accepted runs**, one of them misattributed (R4-6).
Uncited limitation sentences: **2** (Q6's closing caveat, Q7's last sentence),
both honest and kept as findings rather than a status, as P22 requires.

### 13.4 The specific claims, re-checked live

| Claim | Round 3 | Round 4 | Evidence |
| --- | --- | --- | --- |
| Q2 keeps both sides (Germany **and** Japan) | **no** — only Japan, and not 2024 | **yes** — Germany $4,685,592,577,805 vs Japan $4,190,008,188,359, both 2024 in current US$ | `run_01M9QWN8Z72F14WY02G4DAGCJ7`: `c_1K3SM38ZW1W5VAGPTA63PVDQRF` is supported; the Germany query was searched and its table rows reached the validator. |
| Q4 names the quarter | **no** — FY2024 answer, "not the fourth-quarter figures" | **yes** — "in the fourth quarter of fiscal 2024" in both sentences, 0 flags | `run_01M9QXBE93R1SX4XJ3BHJ61EHC`: the Q4 PDF was captured first try (7,909 chars); two repairs added `c_3ZK4SBA7ZQ8VZPNCPZTHR8NVRV` (quote "during the fourth quarter of 2024"); figures $94,930M / $14,736M. |
| Q6 does not answer from a challenge page | **no** — empty; both captured pages were the same 132-byte reCAPTCHA page | **yes** — 3 PMC reCAPTCHA pages refused at capture (0 chars, "a browser challenge page, not the document"), 0 captured; the answer cites the real PMC2350477 review (15,234 chars) | `run_01M9QY5XWRVXFP4390JY6XKDQA`: every cited source is analysed text; no challenge page is in `sources` as captured and none is cited. The answer is still one-sided (R4-4). |

The cache's challenge refusal is **not** part of this proof: the cache was cold,
so there was no older interstitial to refuse. The capture path refused seven
pages across Q2, Q5 and Q6; the cache path has unit and eval coverage from P25
but no live exercise in this round. The fetch-retry path is likewise unexercised:
the Q4 PDF fetched first try, and no `source.fetch_retry` event fired.

### 13.5 Rounds 1, 2, 3 and 4 in one table

The round-1 to round-3 columns are §12.6's accepted run per question; the
round-4 column is §13.1. `Overreach` counts instances, not runs. `False status`
gives the old-definition count first and the P22 count in brackets. Rows marked
"not measured" did not exist in that round's instrument; they are not zeros.

| Measure | Round 1 | Round 2 | Round 3 | Round 4 | What moved, and why |
| --- | --- | --- | --- | --- | --- |
| Questions with an answer (accepted) | 8/8 | 7/8 | 7/8 | **8/8** | Q1's first attempt failed on the deadline; the retry answered. Q6 answered for the first time since round 2. |
| First-attempt answers | 5/8 | 5/8 | 6/8 | **7/8** | Every question but Q1 answered first try; the slow provider is the one new first-attempt failure. |
| Empty first attempts (no answer) | 3 | 3 | 2 | **1** | Search-challenge and gateway empties are gone; the one left is a deadline starvation, not a refusal. |
| No answer after the allowed retry | 0 | 1 (Q4) | 1 (Q6) | **0** | Q6's reCAPTCHA empty is gone; Q1's provider failure recovered. |
| Unaccounted no-answer | 0 | 1 (Q4) | 0 | **0** | The Q1 failure names phase, both links and the deadline. |
| Overreach instances (runs) | 8 (5) | 5 (4) | 6 (3) | **2 (2)** | Down 6→2; the six period instances did not recur. The two left are one period (Q1) and one relation (Q5), both cosmetic. |
| — overreach blocking / material | 1 blocking | 1 material | 0 | **0** | No material overreach in rounds 3 or 4. |
| — period instances | 6 | 2 | 6 | **1** | P26's writer rule plus the Q4 repair removed five of round 3's six; Q1's repair ran out of deadline. |
| Period repairs accepted | not measured | not measured | not measured (P26 after round 3) | **2** | Q4's two sentences gained the press-release claim whose quote states the quarter; this is the first live repair in an audit run. |
| Wrong attachment | 1 | 0 | 1 | **1** | Did not move: Q1 cites the implementation directive for the setting. Cosmetic both times. |
| Dilution | 2 | 1 | 1 | **1** | Did not move in count: Q2's missing Germany is fixed, Q6's one-sided contested answer replaces it. |
| Coverage (sixth class) | not measured | not measured | 2 material (Q2, Q4) | **1 material (Q6)** | Q2 and Q4 now cover their asked period/entity; Q6 lacks the counter-evidence. |
| False status (old / new) | 2 / 0 | 3 / 0 | 3 / 0 | **2 / 0** | The P22 word is truthful in all eight; the two old-definition instances are honest uncited limitation sentences (Q6, Q7). |
| Degraded runs (new definition) | 0 recorded* | 2 (Q3, Q8 rotations) | 0 | **1 (Q4, source_unanalysed)** | The first degraded run since P22 that names a real, measured cause: a breadth-captured Q3 PDF consumed the extract deadline. |
| Numeric defect (material) | 0 detected | 1 (R2-5) | 0 live | **0 live** | 27 numerals in 23 cited sentences; 0 violations, 0 repairs, 0 strips. The R2-5 replay still catches the old case. |
| Model-chain records | n/a | n/a | 2 + probe | **12 records / 7 runs** | Every troubled call is named; one record conflates the period repair with the answer write (R4-6). |
| Sources captured / failed / analysed | 23 / 11 / 23 | 24 / 13 / 21 | 22 / 14 / 22 | **27 / 12 / 26** | More captured and more analysed; 7 challenge pages refused at capture, 0 captured. |
| Claims | 49 | 54 | 53 | **65** | Q2's 14 (from 5) and Q6's 8 (from 0) carry the increase; Q8 fell 16 → 15. Every claim is supported. |
| Verdicts (S/I/A/U) | 49/0/0/0 | 50/1/0/3 | 51/1/1/0 | **65/0/0/0** | The first round since round 1 with no insufficient or ambiguous verdict in the accepted set. |
| Answer words (total / mean) | 371 / 46 | 653 / 82 | 417 / 52 | **448 / 56** | +7% vs round 3; Q8 60→101 and Q6 0→76, offset by Q4 51→29 and Q2 45→40. |
| Wall (total / mean) | 1,470.4 / 183.8 s | 1,646.2 / 205.8 s | 1,426.5 / 178.3 s | **2,769.6 / 346.2 s** | +94% vs round 3: the provider was slower, not the work larger. An operational number, not accuracy. |
| Tokens (total / mean) | 221,830 / 27,729 | 256,427 / 32,053 | 287,048 / 35,881 | **321,356 / 40,170** | +12%; 65 claims against 53, and more retries. |
| Answer words per 1k tokens | 1.67 | 2.55 | 1.45 | **1.39** | Slightly less word-efficient than round 3: more extraction/validation and retries, same short prose. |
| Challenge pages captured as sources | n/a | n/a | 2 (the same reCAPTCHA page, twice) | **0** | 7 refused at capture (Q2 ×2, Q5 ×2, Q6 ×3); the cache refusal path was not exercised. |
| Cache challenge misses | not measured | not measured | not measured | **0** | The cache was cold; no older interstitial existed to refuse. A measurement gap, not a pass. |
| Fetch retries fired | not measured | not measured | not measured | **0** | The Q4 PDF fetched first try; the timed-out-fetch retry was not exercised live again. |
| Pre-registered claims: Q2 both sides / Q4 quarter / Q6 no challenge | no / yes / yes | no / no / yes | no / no / no | **yes / yes / yes** | Re-graded from the published verbatim answers; the first round in which all three hold. |

\* Round 1's search records do not exist, so the retroactive new-definition count
cannot see a rotation; the recorded causes are zero.

**Per question, accepted run** (round 1 → round 2 → round 3 → round 4). Q4's
round-2 number is the failed retry, as in §10.2; Q5 and Q6's round-3 numbers are
the retries; Q1's round-4 number is the retry. `Cap` is captured sources.

| # | Wall (s) | Tokens | Words | Cap | Claims |
| --- | --- | --- | --- | --- | --- |
| 1 | 166.4 → 368.1 → 217.3 → 600.1 | 23,303 → 60,521 → 48,378 → 44,318 | 22 → 20 → 20 → 22 | 3 → 5 → 4 → 5 | 5 → 10 → 9 → 7 |
| 2 | 198.4 → 321.2 → 97.7 → 508.3 | 29,281 → 20,566 → 17,942 → 65,304 | 37 → 146 → 45 → 40 | 4 → 2 → 2 → 4 | 6 → 6 → 5 → 14 |
| 3 | 193.0 → 229.8 → 62.0 → 116.5 | 45,127 → 52,519 → 16,757 → 12,653 | 31 → 22 → 28 → 28 | 3 → 4 → 2 → 2 | 7 → 8 → 2 → 2 |
| 4 | 131.1 → 104.5 → 579.8 → 391.7 | 20,055 → 6,066 → 74,922 → 51,138 | 26 → 0 → 51 → 29 | 2 → 4 → 4 → 5 | 4 → 2 → 10 → 9 |
| 5 | 208.1 → 153.3 → 126.9 → 303.0 | 30,448 → 31,629 → 40,744 → 38,279 | 128 → 98 → 147 → 73 | 2 → 2 → 2 → 3 | 7 → 6 → 8 → 6 |
| 6 | 191.9 → 278.9 → 29.8 → 259.1 | 13,264 → 16,354 → 1,477 → 37,423 | 50 → 113 → 0 → 76 | 3 → 2 → 2 → 2 | 2 → 4 → 0 → 8 |
| 7 | 197.3 → 50.3 → 78.4 → 176.9 | 17,454 → 12,394 → 14,314 → 11,513 | 37 → 110 → 66 → 79 | 2 → 1 → 1 → 1 | 4 → 2 → 3 → 4 |
| 8 | 184.2 → 140.0 → 234.6 → 414.0 | 42,898 → 56,378 → 72,514 → 60,728 | 40 → 144 → 60 → 101 | 4 → 4 → 5 → 5 | 14 → 16 → 16 → 15 |

Q1 is the slowest accepted run (600.1 s) and is a deadline recovery, not a clean
answer; Q4 is 188 s faster than round 3's timeout run and now answers the
quarter; Q6 answers in 259 s where round 3 spent 29.8 s producing nothing. Q8
grew to 101 words and 15 claims, all cited to a primary statement plus two
secondary pages; its 414 s is provider time.

### 13.6 What moved, what did not move enough

**Moved.** Answered 7/8 → 8/8 and first attempts 6/8 → 7/8. The two material
retrieval defects that decided round 3 are gone: Q2 keeps both 2024 GDP figures
from table rows the validator now accepts, and Q4 captures the primary Q4 PDF and
names the quarter. Q6 no longer answers from a challenge page; seven interstitials
were refused at capture and none was captured. Material answer defects fell from
three questions (Q2, Q4, Q6) to one (Q6). Overreach fell 6 → 2 and period flags
6 → 1. All 65 claims are supported, and 27 numerals pass with no repair. The P26
repair is live for the first time: two sentences in Q4 gained the claim whose
quote carries the quarter.

**Did not move enough.** Wrong attachment is still 1 (Q1, cosmetic, same shape
as round 3). Dilution is still 1 material, though the question changed from Q2 to
Q6. The period count is 1, not 0: Q1's repair was scheduled with 2.5 s left and
returned nothing. The writer still changes a temporal relation the token check
cannot see (Q5, "between" → "since"). Q6's counter-evidence is missing because
the publishers refused, and the answer does not say loudly enough that the other
side exists; the closing caveat is the writer's own, not a source's. Words are
448 against 417 (+7%), not the shorter prose P26 was aiming at. The two
operational numbers that moved are the provider's, not the product's: wall +94%
and tokens +12%. The cache's challenge refusal and the timed-out-fetch retry were
not exercised at all (cold cache; Q4's PDF fetched first try), so those two P25
fixes are still proven by unit tests and eval cases, not by a live round.

**Gone, persistent, new.** *Gone:* the gather budget that stopped after the first
query (R3-5a), the table-row validator false negative (R3-5b/R3-11), the primary
PDF timeout as a cause of a wrong-period answer (R3-6/R3-12, in result), the
capture and reuse of a reCAPTCHA page (R3-8/R3-10, at capture), the six writer
period flags (R3-1/R3-3/R3-4), and Q2's dilution. *Persistent:* the
implementation-directive wrong attachment (R3-2, cosmetic), dilution (moved from
Q2 to Q6), and one period flag (a different claim from round 3's six). *New:* no
new answer class; two new operational/record findings — the period repair shares
the write role, so a failed repair reads as "write: no link answered" on a
successful run (R4-6), and the run budget reserves analysis time per page but not
writer time, so a slow provider's extract retries can starve the write (R4-5).
The Q4 degraded status from an unanalysed breadth page is §12.10's known artifact,
measured again, not new.

### 13.7 Round 4 defects, for the next phase to choose from

| # | Severity | File | Defect | Evidence |
| --- | --- | --- | --- | --- |
| R4-4 | **material** | `mas/runtime/research.py` (`GatherNode._search`, breadth) and the open web | A contested question gets only the side the publishers served: three PMC reCAPTCHAs and the remaining refusals left one observational review, so Q6 presents one side plus an uncited caveat. | Q6 `run_01M9QY5XWRVXFP4390JY6XKDQA`: 2 captured / 3 refused, 8 claims all observational. |
| R4-5 | **material** | `mas/runtime/reservation.py` (the per-page analysis share) and `mas/runtime/research.py` | No writer/finish share is reserved. Two 90 s extract retries can consume the 600 s deadline; Q1's write had 2.5 s and failed. The retry recovered, so the cost is one lost first attempt and a fragile margin. | Q1 first attempt `run_01M9QVCZQE873NNB8MY63X4H46`; the retry `run_01M9QW0NQY1AAH9PY1FW9S8JB8` had 2.5 s left for write. |
| R4-6 | **material** (record) | `mas/runtime/period_repair.py` (`WRITE_ROLE` at the one repair call), `mas/runtime/cli.py` (the role account) | The optional period repair runs on the write role, so its failure is reported as "write: no link answered" on a run whose answer call served. The status is `succeeded`; the record is wrong about which call failed. | Q1 retry: `MODEL CHAINS` line vs the 82 s, 633-token answer call in the trace. |
| R4-2 | cosmetic | `mas/agents/writer.py`; `mas/runtime/periods.py` (no relation check) | "between 1850-1900" became "since 1850-1900". The period tokens match, so no flag fires; the meaning is not the quote's. | Q5 `run_01M9QXSN9XSYX91114AY8XZ2JM`, `c_4M5ZFF9H9X40TRQ1BT2D3Q0P2Q`. |
| R4-1 | cosmetic | `mas/agents/writer.py` (the sentence), `mas/runtime/period_repair.py` (the repair ran out of budget) | The FOMC decision sentence dates the claim at December 2024 while its only quote is the undated directive. The flag is disclosed; the repair did not complete. | Q1 retry `c_01QJYGYCCKTVQQ2PVXXMWR867D`; `period_repair_attempted: true`, 0 repairs. |
| R4-3 | cosmetic | `mas/agents/writer.py` (attachment selection); extraction | The setting sentence's only citation is the Desk's implementation directive; the statement page was captured but the decision paragraph was not extracted as its own claim. | Q1 retry `c_01QJYGYCCKTVQQ2PVXXMWR867D`; the quote is the directive. |
| R4-7 | cosmetic | `mas/runtime/research.py` (breadth) and the extract deadline | Breadth captured the FY24 Q3 PDF for corroboration and the extract role could not analyse it inside the deadline; the run is honestly `degraded: source_unanalysed`. | Q4 `run_01M9QXBE93R1SX4XJ3BHJ61EHC`: 5 captured, 4 analysed, Q3 PDF 5,181 chars unanalysed. |
| — | not a code defect | — | Seven challenge pages refused and 12 failed fetches are the open web refusing this address; the refusal is the correct behaviour, not the defect. The cache refusal and the fetch retry were not exercised (cold cache; first-try PDF). | Q2/Q5/Q6 refusals; 0 cache challenge misses; 0 `source.fetch_retry`. |

**The one product change this phase considered and did not make.** R4-6 looks
like a one-line role rename, but the repair's role is a design choice (the repair
uses the writer's family and the same acceptance rules) and moving it changes
which chain serves it. It needs its own test and a live run, so it belongs to the
next phase, not to the audit that found it. No product code was touched.

### 13.8 What this round did not measure

* Eight questions, one accepted run each, one retry where the first attempt
  failed, one gateway and one day. No statistical claim about accuracy; "65
  supported" is the validator's judgement of the evidence, not independent
  ground truth.
* The served model behind `pooled-model`: `mas doctor` said
  `deepseek-v4.1-flash`. No round recorded a different served model, but a swap
  since round 3 cannot be excluded from the comparison.
* The cache was cold, so `source.cache_missed` with reason `challenge` never
  fired: the cache's refusal path is unit- and eval-tested, not live-tested.
  The seven refusals prove the capture path only.
* The timed-out-fetch retry never fired: Q4's primary PDF succeeded first try.
  R3-12's fix is still proven by `tests_v2/test_research.py` and
  `runtime.fetch_timeout_retried`, as in §12.10.
* The provider was slower than in round 3 (accepted wall +94%). Wall and token
  rows compare different operating conditions; the answer content, the defect
  count and the checks are the accuracy comparison.
* Q1's first attempt and its retry ran on the same head, so the retry is not a
  different build. The first attempt is kept as evidence, not as the accepted
  answer.
* No UI, dashboard, claim-click or API rendering was exercised. Answer words
  exclude appended lines, as in rounds 1-3.
* The Capy auto-review cannot run (no organization credits); the local gates and
  CI are the quality gate for the PR.

### 13.9 Reproduce round 4

```bash
# the eight runs; the worktree has no .env, so the key comes from the file
python docs/audit/run_round.py --out docs/audit/2026-12-13 \
  --env-file C:/Users/rishi/.capy/work/keypool.env

# the retry Q1 needed (one retry after a provider failure)
python docs/audit/run_round.py --out docs/audit/2026-12-13 \
  --only q1_dated_number --attempt 2 \
  --env-file C:/Users/rishi/.capy/work/keypool.env

# the local gates, run directly because make is not installed
python -m ruff check mas tests_v2 e2e_v2
python -m mypy mas
python -m pytest tests_v2 -q
python -m pytest e2e_v2 -q
python -m mas.evals.runner --suite all --baseline
```

The collector's new `source_events` field is read from the run's trace; the
`period_repairs` and `period_repair_attempted` fields come from the completeness
report. Nothing in the product changed for this round.

### 13.10 Phase 29: the writer's reservation and the repair's own name

Round 4 filed two material defects on the write path: R4-5 (no writer
reservation; Q1's write got 2.5 s) and R4-6 (the optional period repair recorded
on the write role, so a successful run's account said the writer had no link).
Both are fixed in one branch, `p29/writer-reserve`. R4-4 (Q6's one-sided answer)
is the next phase and is untouched, as are the cosmetic R4-1, R4-2, R4-3 and
R4-7.

**R4-5 — the writer's slice of the clock.** The analysis reservation protects a
captured page from the pages fetched after it; the writer is protected the same
way from every phase before it, because the one failure that leaves no answer at
all is the write. `RunBudget` gains `hold()`, `release_hold()` and
`gross_remaining_s()`: `remaining_s()` is still the single clock every retry,
backoff and attempt timeout reads, now net of a hold; the held phase reads the
gross clock once the hold is released. `ExtractNode` takes the hold before its
first call (a resume that starts later re-takes it in `ValidateNode` or
`ConsistencyNode`, idempotently), and `WriteNode` releases it before the first
write call.

| Piece | Change |
| --- | --- |
| `mas/settings.py` | `budgets.write_reserve_s = 180` (two attempts at the default 90 s timeout) |
| `mas/supervisor.py` | `RunBudget.hold/release_hold/gross_remaining_s`; `remaining_s()` is the spendable clock |
| `mas/runtime/reservation.py` | `write_reserve_s`, `hold_write_reserve`, `release_write_reserve`, `WriteReservationMissed` |
| `mas/runtime/research.py` | the hold at extract/validate/consistency; the release (or named failure) at write |
| `mas/runtime/state.py` | `WriteReservation`: the slice, the clock it took, the earlier phases' ceiling, the writer's actual remaining |
| `mas/runtime/cli.py` | the report's `reserve` row |

**The number, and its caps.** 180 s is one answer attempt plus one repair
attempt at the run's 90 s per-attempt timeout. Round 4's Q1 answer took 82 s and
its repair was then left 2.5 s, so one attempt is not enough and two is the
smallest slice that covers the shape that failed. The floor is capped at a third
of the run's own deadline and at half of what is left when the hold is taken, so
a short or resumed run keeps a workable share for the phases before the write
instead of promising time it does not have. The trade is explicit: the phases
before the write share `deadline - 180` (420 s of a 600 s run), so a page
captured late in a slow run can be left unanalysed (`partial`, and the existing
`source_unanalysed` degraded cause), while the answer is still produced. The
gather-time analysis share is unchanged and still decides what may be captured.

**A reservation that cannot be met fails before the call.** If a call outlives
its own timeout and the writer reaches the node with less than the slice, the
node raises `WriteReservationMissed` (run-failed kind
`write_reservation_unmet`) with both numbers in the message, before any write
attempt. A run with no supported claim makes no model call, so the reservation
is released without the check and the empty answer stands as before.

**Tests fail at `b25b1830`.** `tests_v2/test_write_reserve.py` holds six: the
spendable/gross arithmetic, the slice and its two caps, a fast run's release,
a run whose phases spend everything the clock allows still reaching the writer,
an overrun that fails before writing, and the no-claim case. All six fail on the
old head: the two behavioural tests because the write role never gets an attempt,
the other four on the API this phase adds (no hold, no slice, no state field).
The two behavioural failures are quoted here:

```text
test_extraction_that_spends_the_clock_still_reaches_the_writer
E   AssertionError: write: role 'write' exhausted after 0 attempt(s):
E   gateway:pooled-model not attempted (timeout); last kind timeout:
E   run deadline exhausted
E   assert 'failed' == 'succeeded'

test_an_overrun_fails_before_writing_with_a_named_reason
E   assert 'the write reservation could not be met' in
E   "write: role 'write' exhausted after 0 attempt(s): ... run deadline exhausted"
```

**R4-6 — the repair's own name.** The phase-26 period repair now calls
`REPAIR_ROLE` rather than `WRITE_ROLE`, so its one call runs on the repair chain
(`pooled-deepseek` first, the supervisor's quality-repair chain) and its failure
is recorded as `repair: ... — no link answered`. The answer call keeps the write
role; the run stays `succeeded`; the period disclosure line is unchanged. The
brief said the numeric repair already had its own role; it did not —
`make_numeric_repairer` also called `WRITE_ROLE` — so the same one-line change
is made there, and both `_scene_period` and `_scene_numeric` script the repair
under `repair`. The two period cases keep their check ids (`two_calls` is now
write+repair = 2 model calls) and the two numeric cases keep theirs.

**Tests fail at `b25b1830`.** `tests_v2/test_repair_role.py` holds three: the
period repair's failure on a successful run, the same direction for a genuinely
failed write (which still prints `failed (no link left for write)`), and the
numeric repairer's role. The first and third fail on the old head exactly as the
defect says:

```text
test_a_failed_period_repair_is_the_repairs_failure_not_the_writers
E   AssertionError: assert ('repair', 'failed') in {('write', 'failed')}

test_the_numeric_repair_also_runs_on_the_repair_role
E   AssertionError: assert 'write' == 'repair'
```

**Live.** Q1 re-run with the reservation, full 600 s clock:
`run_01M9R0MMFAK7HVJX6J5264VMR2`, 66.4 s, 6 captured / 6 analysed, 25 words,
**0 period flags**. Its report row:

```text
reserve  180s held for the writer at 19s; released at 65s with 535s left;
         the phases before the write had 420s of the run's 600s clock
```

The provider was fast on this re-run, so extraction never approached the
reservation; the row shows what was held, what the earlier phases could spend
while it was held, and the writer's actual remaining time. The starvation case
is the test above, not this run.

The forced-repair probe used phase 23's method: `MAS_ROLES` overrides only the
`repair` chain to `gateway:pooled-nonexistent-a` -> 
`gateway:pooled-nonexistent-b` (both `auth`), Q1 otherwise unchanged. Run
`run_01M9R0S9G6CH6D0PRCFN35ZKMG`, 49.7 s, status **succeeded**, 1 period flag,
repair attempted and failed, 24-word answer with the disclosure line:

```text
models       1 call(s) with no link left

MODEL CHAINS
- repair: gateway:pooled-nonexistent-a failed 1 attempt(s) (auth);
  gateway:pooled-nonexistent-b failed 1 attempt(s) (auth) — no link answered
```

No line says the write role had no link, and the run's `reserve` row says
`180s held for the writer at 12s; released at 48s with 552s left`. On
`b25b1830` the same repair failure is recorded as `write: ... — no link
answered` (that is the assertion `tests_v2/test_repair_role.py` makes on a
scripted chain); the live probe forces the repair chain the fixed build uses.

**What remains open.** R4-4 (Q6's one-sided answer) is a separate phase; the
cosmetic R4-1/R4-2/R4-3/R4-7 are excluded by the brief. No reservation is made
for `finish`: it makes no model call, so it has nothing to protect. The
reservation protects the answer call and the two repairs that follow it; a run
whose validate phase spends its own clock fails there, as before, rather than at
the write.

### 13.11 Phase 30: a contested question comes back with both sides, or says it could not

Round 4 left one material answer defect: **R4-4**, Q6's one-sided answer. The
run answered a genuinely contested question from one observational review and
never said so. Rounds 2 and 3 measured the same class; round 3's own words were
"the comparison question still loses one side". Phase 30 closes it, on
`p30/contested-sides`.

**The defect, from the run's own record.** Q6 `run_01M9QY5XWRVXFP4390JY6XKDQA`
planned three queries — "moderate alcohol consumption cardiovascular disease
risk", "alcohol and heart disease meta-analysis", "moderate drinking CVD
protective effect study" — and all three ask the same question. Retrieval was
not the budget's fault: phase 25 made gather search every planned query. The
plan never asked for the other side, and nothing in the answer noticed the gap:
eight supported claims, all observational, no line saying the answer had one
side. Q6's first attempt in this phase shows the same hole from the other end
(below): three PMC pages and one journal page refused, an empty answer, and no
statement about the side that was missing.

**What changed.** One module, `mas/runtime/contested.py`, wired into the plan
node, the write node and the completeness pass. All of it is deterministic: no
new model call, no new failure mode, no change to the writer, the validator or
the conflict rules.

* **The question's shape.** `read_shape` calls a question contested when it says
  so itself in one of four shapes — a **dispute** ("is X disputed"), a **verdict**
  (a yes/no lead over an effect term: "does X reduce Y"), an **evidence** question
  ("what does the evidence say about X"), or a **comparison of two answers**
  ("is X vs Y better for Z"). Everything else is not contested: a dated number, a
  filing, a document's own conclusion ("what does the IPCC report conclude") and
  a bare comparison of two figures each have one answer. The vocabulary is the
  question's shape, never its subject, and `Shape.reason` says why in the plan's
  words: `asks whether the finding holds (reduce)`.
* **The contrary query.** `contrary_query` builds it through the same
  `shape_pair` budget filter breadth uses, from the plan's own longest query plus
  one suffix — `no effect` for a verdict or a comparison, `criticism` for an
  evidence or dispute question. It is the plan's words plus a suffix, so it
  cannot introduce a fact. The three-query cap is unchanged: a plan with room
  gains the query, a full plan gives up its last one and `displaced` records
  which, and a plan that already asks for the other side is left alone.
* **The split and the sentence.** The write node sorts every supported claim:
  `questions` when it carries a null finding ("no significant association") or a
  qualifier ("a limitation of this review"), `supports` when it asserts the
  question's own pole and is about the question at all, `unclear` otherwise. A
  negation is read where it stands, within six tokens of the effect word it
  denies — which is why Q6's "the three case-control studies did not suggest that
  one type of drink was more cardioprotective" has no side, while "did not
  increase mortality" supports a question about harm. `complete_answer` appends
  one sentence from that split: `The sources disagree: 3 of 10 captured claims
  question it, for example "…".` or `No source questioning this was captured:
  the search for the contrary evidence ("…") returned 3 pages, 2 of them could
  not be read, and none produced a claim against it.` A question that is not
  contested gets no line at all.
* **The status word.** `evidence_one_sided` is a degraded cause, and it fires
  only when the contrary search ran, returned pages, and at least one could not be
  read — a needed step failed and the answer was produced anyway. A contrary
  search that returned nothing is not a cause: the literature has nothing there,
  which is an answer. Neither is a two-sided answer.

**Tests that fail on `4b2cfa38`.** Seven graph tests run the real research graph
with a scripted model and assert on the answer a reader sees; all seven fail on
the old commit (evidence: `docs/audit/2026-12-13/p30/before-tests.txt`):

```text
FAILED tests_v2/test_contested_sides.py::test_the_plan_searches_for_the_other_side_of_a_contested_question
E   AssertionError: assert ['moderate al...disease risk'] == ['moderate al...disease no effect']
E     Right contains one more item: 'moderate alcohol consumption cardiovascular disease no effect'
FAILED tests_v2/test_contested_sides.py::test_one_sided_capture_makes_the_answer_say_so
E   AssertionError: assert 'No source questioning this was captured' in
    'Moderate alcohol consumption was associated with a lower risk of heart disease [c_7CSQG01HNEB8YYQGR1VZYXWT59].'
FAILED tests_v2/test_contested_sides.py::test_two_sided_capture_makes_the_answer_state_the_split
E   AssertionError: assert 'The sources disagree: 1 of 2 captured claims question it' in
    'Moderate alcohol consumption was associated with a lower risk of heart disease [c_7CSQG01HNEB8YYQGR1VZYXWT59].'
FAILED tests_v2/test_contested_sides.py::test_a_refused_contrary_page_makes_the_run_degraded
E   AssertionError: assert False is True   (the run is not degraded on 4b2cfa38)
FAILED tests_v2/test_contested_sides.py::test_a_contrary_search_that_finds_nothing_is_not_degraded
E   AssertionError: assert 'returned no pages' in 'Moderate alcohol consumption was associated...'
FAILED tests_v2/test_contested_sides.py::test_the_plan_of_a_factual_question_is_untouched
E   AttributeError: 'RunState' object has no attribute 'contested'
FAILED tests_v2/test_contested_sides.py::test_a_factual_answer_grows_no_balance_sentence
E   AttributeError: 'RunState' object has no attribute 'contested'
============================== 7 failed in 4.03s ==============================
```

The forty unit cases in `tests_v2/test_contested.py` do not collect on
`4b2cfa38` — `ModuleNotFoundError: No module named 'mas.runtime.contested'`
(`docs/audit/2026-12-13/p30/before-unit-tests.txt`). The offline `contested`
suite adds **12** eval cases: **194 -> 206** offline cases, no existing case
changed and no baseline re-written.

**Live: Q6, the question that failed round 4.** Three runs, one per condition.
The evidence files are in `docs/audit/2026-12-13/p30/`.

*Q6, first attempt* — `run_01M9R39Y1YD559RAZGKA7XZAE8`, 20.4 s, `--max-sources 4`.
The planner's three queries kept their first two slots and the contrary query
took the third:

```text
plan   planned · 3 queries: "moderate alcohol consumption cardiovascular disease risk",
       "alcohol and heart disease meta-analysis",
       "moderate alcohol consumption cardiovascular disease no effect"
```

The contrary query returned one page and it refused:
`https://www.ajconline.org/article/S0002-9149%2825%2900590-9/fulltext` (403, "a
browser challenge page, not the document"). So did all three supporting pages
(`PMC8924109`, `PMC5440363`, `PMC7020057` — challenge pages). With nothing
captured there is no answer to disclose: the run says *"no source was captured,
so there was no evidence to support an answer; the run did not guess"*, and
`state.contested.sides` records `contrary_state: ok`, `contrary_pages: 1`,
`unreadable: [the AJC page]`.

*Q6, second attempt* — `run_01M9R3D9D4SY37F7WR7RHEJSZK`, 83.3 s,
`--max-sources 8`. Eight pages attempted, three read (PMC8924109 54,322 chars,
ScienceDaily 13,058, Nature 110,256), five refused (PMC5440363 and PMC7020057
challenge pages, the EHN Heart PDF failed to fetch, AHA journals 403, PubMed
403). The contrary query returned eight results; two were fetched — ScienceDaily
(read) and the EHN Heart PDF (refused). Ten supported claims: **5 support, 3
question, 2 unclear**. The answer carries:

```text
The sources disagree: 3 of 10 captured claims question it, for example "When
considering the full range of alcohol-related health effects, the potential
cardiovascular benefits of moderate alcohol consumption are outweighed by
harmful effects".
```

and its own prose presents both sides ("Conversely, studies investigating
genetic polymorphisms have yielded inconclusive results ... pooled Mendelian
randomization data show no association").

*Q6, third attempt* (`--fresh`, `--max-sources 6`) —
`run_01M9R3Q88KZQ7GJ6VJTT9A2JFZ`, 61.0 s. Three captured and analysed, three
refused (PMC8924109 and PMC7020057 challenge pages, UpToDate empty). Nine
supported claims: **6 support, 3 question, 0 unclear**; 155 words, 8 cited
sentences, 0 uncited. The sentence:

```text
The sources disagree: 3 of 9 captured claims question it, for example "In
stratified analyses, low-volume alcohol consumption was not significantly
protective for cohorts ages 55 years or younger at baseline".
```

*Q1, a question with one answer* — `run_01M9R3H2YDWEX92F5EA7BQN5FK`, 62.1 s.
`shape.contested: false`, no contrary query, `contrary_state: not_searched`, and
the answer is unchanged in shape: two sentences plus the single-source line, 35
words. No balance sentence, no softened finding.

**What stays open.**

* The one-sided disclosure and the `evidence_one_sided` cause did not fire in a
  live run today: Q6 got counter-evidence in two of its three attempts, and the
  attempt that got none at all had no answer to disclose in. Both are proven by
  the seven graph tests and the twelve eval cases, not by a live run — the same
  position phase 25 was in with its fetch retry.
* The contrary query costs the plan its third slot: every Q6 run above replaced
  the planner's third query (`moderate drinking CVD protective effect study`,
  `... mortality cohort study`, `... risk reduction evidence`). The record names
  what was displaced; whether a contested question deserves a fourth search is a
  budget question this phase did not open.
* The class detector is lexical. A counter-claim phrased entirely in synonyms of
  the question's subject ("ethanol", "cardiac events") is `unclear` rather than
  `questions`, which can produce a false "no source questioning this was
  captured". The conservative direction is deliberate — a false disagreement
  would make every contested answer a fence-sitter — but it is a real limit.
* The writer is not told which side a claim is on. It writes from all supported
  claims as before and the sentence is appended; a writer that omitted every
  counter-claim would still leave the reader told that the sources disagree, but
  with the counter-evidence only in the appended line and the evidence panel.
* No dashboard work: `state.contested` travels in the API's state dump and the
  CLI has a `sides` row, but the dashboard does not render the split yet.

### 13.12 Phase 31: the relation word, the derivative page, and the unused capture

Round 4's defect list had four cosmetic entries left and every material entry
closed by phases 25-30. The brief numbers the three it asks for R4-13, R4-14 and
R4-15; in this document's table they are R4-2 (a changed temporal relation),
R4-3 (a derivative document cited for the decision) and R4-7 (a breadcrumb
capture marked `degraded`). One branch, `p31/last-three`, from `3d93bea7`.

**R4-13 — a temporal relation its quote does not state.** Q5's quote said the
warming happened *between* 1850-1900 and the answer said *since*. The period
tokens matched and no numeral differed, so neither the period check nor the
figure check could see it. `mas/runtime/temporal.py` reads the closed vocabulary
of relation words — between ... and, from ... to, since, until, by, through,
before, after, as of — and a word only counts when it governs a period the text
states, so `by the Committee` is not a relation and `by 2024` is. `between` and
`from ... to` are one `range` relation: a writer paraphrasing one as the other
has not changed the claim. A sentence that states a relation none of its cited
quotes states is a violation of phase 22's class, with the same one repair call:
the prompt names the quoted relation, the repaired sentence is re-checked by the
same comparator, and a failed repair keeps the words but removes the citation,
sets `SentenceRecord.reason = "uncited_relation_violation"` and appends
`One sentence's citation was removed because its time span does not appear in
the quoted evidence.` A quote that states no relation is silent evidence: the
sentence may use any, and no flag fires. `enforce_fidelity` runs both classes in
one call and records `checked_relations`, `relation_violations`,
`relation_repairs` and `relation_stripped` beside the numeric fields; a repair
or a strip is a degraded cause (`relation_repaired`,
`relation_citation_stripped`), exactly as the numeric pair is.

**R4-14 — a derivative document cited for the decision it repeats.** Q1's
setting claim came from the Implementation Note's directive, although the run
also captured the minutes page, which states the decision. `mas/agents/attachment.py`
ranks captured sentences for a claim whose quote only *implements* a decision. A
candidate must state every non-period numeral the claim states, carry a decision
verb and no implementation context, and share at least one adjacent pair of the
claim's own content terms; candidates are ranked by the claim's terms and pairs
they contain, with the decision verbs weighted. The replacement quote is a
verbatim sentence from a snapshot the run already holds, located by the same
`find_quote` the extractor uses. The extract node runs the pass after the
planned sources are extracted and before validation: the new claim is recorded
against the better source, the original stays in the ledger as history but
leaves `state.claims` without a verdict, so it can never be cited, and a
`claim.reattached` event records the old and new source, the quote, the score
and the shared terms. The fixture is two excerpts of round 4's own captures
(`tests_v2/fixtures/p31/q1_attachment.json`): the directive page and the
minutes page, plus the 2026 statement from the same run whose numerals differ.
A claim whose only captured source is the directive is left alone, and a page
whose numerals differ is never a candidate however many object terms it shares.

**R4-15 — an unused capture marked a good answer degraded.** Q4's breadth pass
captured the FY24 Q3 PDF, the extract role ran out of deadline, and the run was
`degraded: source_unanalysed` although the answer never used that page. Phase 31
records which source each claim was drawn from (`RunState.claim_sources`) and
marks an unanalysed capture `unused` when no claim came from it. `compute_degraded`
counts only the unanalysed captures a claim came from; the source line says
`5 captured, 4 analysed, 1 unused (deadline)` and the run notes the unused page.
`partial` keeps its meaning (a capture was not read), so the page is still
visible; it is no longer a failed step. A capture a claim came from still
degrades the run, which is the case the old cause existed for.

**Tests that fail on `3d93bea7`.** Three tests fail by assertion on the old
head and the two new unit modules do not collect (`enforce_fidelity` and
`mas.agents.attachment` do not exist there); the neighbouring cases (a quote
with no relation, a claim whose only source is the directive, a capture a claim
came from) pass on both heads. Evidence:
`docs/audit/2026-12-14/p31/before-tests.txt`.

```text
FAILED tests_v2/test_degraded.py::test_a_capture_no_claim_came_from_is_unused_not_degraded
E   AssertionError: assert ['source_unanalysed'] == []
E     Left contains one more item: 'source_unanalysed'

FAILED tests_v2/test_research.py::test_a_changed_temporal_relation_is_rewritten_to_the_quoted_one
E   AssertionError: assert 'since 1850-1900' not in 'The report ...QN5MA26HCXM]'
E     'since 1850-1900' is contained here:
E       f warming since 1850-1900. [c_1F14P5T6VXDZ6TBQN5MA26HCXM]

FAILED tests_v2/test_research.py::test_the_answer_cites_the_page_that_decided_the_range
E   assert False
E    +  where False = any(<generator object ...>)

ERROR collecting tests_v2/test_relations.py
E   ImportError: cannot import name 'enforce_fidelity' from 'mas.runtime.fidelity'
ERROR collecting tests_v2/test_attachment.py
E   ModuleNotFoundError: No module named 'mas.agents.attachment'
```

**Live: Q5, the relation change.** `run_01M9T0Q81G2NAK3ZWT7K6V08NS`, 244.1 s, answered in 96 words.
The run captured both spellings on different pages — the un.org page said
`between 1850-1900`, the climateaction.org page said `since 1850-1900` — and the
answer's sentence `Emissions ... account for roughly 1.1 °C of that warming
since 1850-1900.` cites both claims. `relation_checked: 2`, 0 violations, 0
repairs, 0 strips: the union rule supported the sentence because one cited quote
states `since`. The check is live on this run's own text; the violation path is
proven by the graph test and the Q5 fixture, not by a live answer that chose the
other spelling. A second Q5 run with breadth disabled took the other branch —
one capturable page, zero claims, an empty answer — so it could not exercise the
relation check at all (`run_01M9T10J6JSWCRGNZ7WD2GZPJN`, 55.5 s).

**Live: Q4, the degraded flag.** `run_01M9T1S4Y6R4YSR0QVGQJXKGY1`, 190.0 s,
`--max-sources 6 --deadline-s 300 --fresh`. The breadth pass captured the FY25
Q2 consolidated financial statements PDF; its extract call exhausted the
deadline and the source was recorded `unanalysed (deadline)`, with no claim from
it. The answer was produced (29 words, 2 cited claims) and the run's record is:

```text
status       succeeded (partial)
sources      6 captured, 5 analysed, 1 unused (deadline)
degraded     []  (no cause)
notes        analysis: 1 captured page(s) had no claim and the answer did not
             need them; recorded as unused, not as a failed step
```

That is R4-7's shape with the flag now correct. Two earlier Q4 runs
(`run_01M9T139TQEZSVTGZZ0N0XE71C`, 4 captured / 4 analysed;
`run_01M9T1G6BSZ68DD1ST4FBGZ8QY`, 6 captured / 6 analysed) analysed every
capture — the phase-25 reservation refused the extra fetch in the first — so
the rule had nothing to decide; only the tight run produced the unanalysed
breadcrumb. A capture a claim came from is still degraded, proven by
`test_a_captured_source_that_was_not_analysed_is_degraded` on both heads.

**Round 4's defect list is now empty.** R4-4/R4-5/R4-6 were closed in phases
28-30; R4-1 was closed by phase 26's period rule and phase 29's repair role, and
its live Q1 re-run in §13.10 had 0 period flags; R4-13/R4-14/R4-15 close here.
No round-4 entry remains open.

**What stays open from this phase.** The relation detector is lexical: a source
that sets a span without one of the vocabulary words (`starting in 1850`,
`1850 onward`) is not seen, and the conservative direction is deliberate — it
can miss a changed span, never invent one. The attachment ranker runs on the
planned sources' claims in the extract node; a breadth claim is validated inside
the breadth node and is not re-ranked there. The unused rule is claim-based: a
capture whose extraction produced no claim cannot be "needed" by the answer by
construction, which is the definition the brief asked for; a capture that fails
and leaves no answer at all is still reported by the empty answer's reason, not
by `degraded`.

## 14. Phase 34 (2026-12-14): where the minutes go, and the one lever that cuts them

**Verdict.** The budget is measured, not guessed: across 36 accepted live runs
the **extract phase is 42 % of the run's wall clock** (3,298 s of 7,840 s), and
99.4 % of that phase is one model call waiting on the provider — 127 calls,
3,277 s of provider wait, issued one after another. That is the largest lever in
the system that does not trade the product's promise for speed. The phase now
issues the independent page extractions together (bounded by the existing context
concurrency, 2), and nothing else changed. On the live before/after the extract
phase's maximum calls in flight is 1 before and 2 after, and the phase spends
28-47 % fewer of the run's own call-latencies; `eval-all --baseline` matches
(211/211), Q4 names the quarter and Q6 names both sides, with run ids in §14.5.

### 14.1 The time budget from the recorded runs

**Corpus.** Every accepted live research run whose trace is on this device and is
named by an audit round or a phase report: the eight round-3 runs
(`docs/audit/2026-12-12`), the eight round-4 runs (`docs/audit/2026-12-13`, the
accepted retry for Q1), and the 20 after-runs of phases 25-31 named in their
reports. 36 runs, one gateway (`http://127.0.0.1:8787/v1`, `pooled-model`), the
same settings, `--max-sources 4`, cache on.

**Method.** One `events.jsonl` per run is the source. A phase's wall is its own
`phase.started` → `phase.finished` `duration_ms`. **Provider wait** is the union of
that phase's `model.request` → (`model.response` | `model.retry` | `model.failure`)
intervals, so a timeout is counted as the wait it was, and two overlapping calls
after this phase's change count once against the wall clock. **Tool wait** is the
union of each `tool.result`'s own `duration_ms`. **Local** is the phase wall left
after both waits: pure code. The union is why the instrument can be re-run after a
concurrency change without double-counting.

| Phase | Wall (s) | Share | Model calls | Provider wait (s) | Tool calls | Tool wait (s) | Local (s) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| plan | 147 | 2 % | 36 | 146 | 0 | 0 | 1 |
| gather | 697 | 9 % | 0 | 0 | 224 | 685 | 12 |
| **extract** | **3,298** | **42 %** | **127** | **3,277** | 0 | 0 | **21** |
| validate | 501 | 6 % | 213 | 389 | 0 | 0 | 112 |
| breadth | 1,415 | 18 % | 77 | 1,097 | 107 | 308 | 9 |
| consistency | 98 | 1 % | 15 | 96 | 0 | 0 | 3 |
| write | 1,679 | 21 % | 52 | 1,670 | 0 | 0 | 9 |
| finish | 0 | 0 % | 0 | 0 | 0 | 0 | 0 |

Provider wait per call: extract **25.8 s**, write 32.1 s, breadth 14.2 s,
consistency 6.4 s, plan 4.1 s, validate 1.8 s. Extract is the only phase that is
both a large share of the wall clock and a long wait repeated across independent
items.

**The provider is the variable, so measure it.** The same corpus split by when it
ran:

| Group | Runs | Wall (s) | Median run (s) | Extract share | Provider call median / mean (s) | Extract calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Round 3 | 8 | 1,315 | 88 | 49 % | 5.1 / 10.7 | 22 |
| Round 4 | 8 | 2,770 | 347 | 52 % | 4.8 / 13.8 | 30 |
| Phases 25-31 | 20 | 3,756 | 185 | 32 % | 3.7 / 8.9 | 75 |

Round 4's trace wall is 111 % above round 3's (the published CLI walls,
§13, are +94 %), but the median call was 6 % *faster*:
the wall difference is the long tail (90 s timeouts on extract, 30 calls against
22) and more claims to validate, not slower calls. That is why §14.4 compares
each pair's wall **and** the same wall divided by the run's own mean provider
latency.

**The failed round-4 Q1 is in the corpus's story but not the table.** Its trace is
601.9 s: extract 463.5 s (77 %), write 82.6 s, gather 20.9 s. It failed at write
with 2.5 s left; phase 29 fixed the reservation that caused it. It is a run with
no answer, so it is not an accepted run and is not averaged in.

### 14.2 The lever: read the captured pages together

Extract is the only phase that is both large and a serial loop of independent
work. In the 36-run corpus it is 3,298 s (42 % of all wall), it is 99.4 %
provider wait, and it is **127 calls over 36 runs — 3.5 calls per run, issued one
after another**. Each call is one captured page: the prompt is the question plus
that page, the quote guard resolves every quote against that page's snapshot, and
the claim id is derived from `(source_id, text)`. No call reads or writes another
call's input; the ledger serialises its own appends, and the extraction record is
keyed by the snapshot, prompt and model. Four pages therefore need four calls,
but not four waits.

How much that is worth, estimated from each run's own `source.analysed.seconds`
(the per-page extract wall the trace already records), scheduling those page jobs
greedily across `W` workers:

| Group | Extract wall (s) | W=2 saving | W=4 saving |
| --- | ---: | ---: | ---: |
| Round 3 | 649 | 282 s (21 % of the run wall) | 295 s (22 %) |
| Round 4 | 1,446 | 445 s (16 %) | 500 s (18 %) |
| Phases 25-31 | 1,204 | 355 s (9 %) | 409 s (11 %) |
| All 36 | 3,298 | **1,082 s (14 % of all wall; 33 % of extract)** | 1,204 s (15 %) |

The estimate treats each page's whole chain (including its retries) as one job and
assumes overlap does not slow the calls: the gateway's per-provider semaphore is
4 and the provider runs the calls independently, so it should not. The bound is
the context's existing `concurrency` (2), the same bound validate already uses;
going to 4 buys only one more point in this corpus because one long call per run
usually dominates, and it is not needed to prove the lever.

**What was not picked, with its number.** The write phase is 21 % of the wall
(1,679 s) but it is one answer call per run (52 calls for 36 runs, the extra ones
are repairs): there is no independent list to overlap, and splitting the answer
would change the product and its fidelity checks. Breadth is 18 % (1,415 s) but it
is a refinement pass with its own 45 s ceiling and one or two claims to widen —
its four shaped searches and two fetches are the next serial list, ranked in
§14.6, not this phase. Gather is 9 % (697 s) but its 224 tool calls average 3 s
and the analysis reservation orders the fetches; it is 3 s of wait, not 26 s of
model wait. Validate is 6 % and is **already** concurrent at 2;
consistency and plan are 3 % together. "Fewer sources", "skip validation" and
"cache model answers" were rejected outright: they buy speed by making an
unverified answer.

### 14.3 The change, exactly

`mas/runtime/research.py`, `ExtractNode`:

* the phase collects the sources still pending (`analysis != "analysed"`) and
  reads them through a `ThreadPoolExecutor` bounded by `ctx.concurrency` (2),
  the same bound validate already uses; one pending source, or a context
  configured with concurrency 1, keeps the serial path unchanged;
* results are consumed in source order, so `mark_analysed` / `mark_unanalysed`,
  `state.add_claims` and the `source.analysed` events keep the order the serial
  loop produced. The claim ledger itself serialises its own appends; a claim id
  is derived from `(source_id, text)`, so no two workers can collide;
* a worker that raises after the run clock is spent is recorded unanalysed with
  reason `deadline` (the page never had the share the reservation promised, and
  the serial loop would have refused it before the call); a failure with time on
  the clock still propagates and fails the phase, as before;
* the three nodes that build a prompt from the supported claims (consistency,
  breadth, write) now read them in the run's own state order, not the ledger's
  insertion order. Under concurrency two pages can enter the ledger in either
  order; the state's claim list is filled in source order by the node that read
  them. Without this, the writer's prompt differed from the serial build's and
  the replay eval exhausted its recorded answers ("no unused answer for it");
  the ordering is a no-op on a serial run, and the runtime baseline passed three
  times in a row after it.

No prompt, source cap, claim cap, validation rule, consistency rule, budget or
reservation changed. The new test is `tests_v2/test_extract_concurrency.py`: a
scripted model records how many calls are inside it at once; with two pending
pages the node must reach 2. At `8eecb672` the same test answers 1 and fails.

### 14.4 The before/after on the same questions

Two builds: `8eecb672` (before) and the phase branch (after), the same gateway,
the same CLI (`run "<question>" --max-sources 4`), and a fresh trace, ledger and
state directory for every run, so neither build's capture cache or extraction
records answer the other's run. Four shapes, run before then after in the same
minute so a provider drift lands on both sides. All eight runs answered.

| Shape | Build | Run | Wall (s) | Extract (s) | Extract calls | Extract jobs | In flight | Mean call (s) | Extract ÷ call |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Q1 dated number | before | `run_01M9TNWSNDX5PQ7VCPEAJRS00S` | 60.2 | 14.4 | 5 | 4 (13.6 s) | 1 | 2.69 | 5.34 |
| | after | `run_01M9TNYN7NJ65QS2JTBHF6ABGZ` | 51.6 | 6.9 | 5 | 4 (11.9 s) | **2** | 2.35 | **2.94** |
| Q2 comparison | before | `run_01M9TP08G3TP0TT84BY88RDM91` | 48.0 | 18.6 | 5 | 3 (18.6 s) | 1 | 3.69 | 5.04 |
| | after | `run_01M9TP1R5WAWNM5E0TXRS0E0Y5` | 74.8 | 23.2 | 6 | 4 (29.6 s) | **2** | 4.91 | **4.73** |
| Q4 company | before | `run_01M9TP41S33NSEV39C49E8PZ8N` | 71.6 | 6.2 | 3 | 3 (6.2 s) | 1 | 2.01 | 3.09 |
| | after | `run_01M9TP68ESZJ9ETD0KXSTWRKND` | 64.4 | 3.9 | 3 | 3 (6.0 s) | **2** | 1.97 | **1.97** |
| Q6 contested | before | `run_01M9TP8836JWYR2830VYNJP2ND` | 18.8 | 0.0 | 0 | 0 | — | — | — |
| | after | `run_01M9TP8V548EA78V0PB35J07G2` | 30.0 | 4.3 | 1 | 1 (4.2 s) | 1 | 4.19 | 1.02 |

*Calls* counts every `model.request` in the extract phase (a coverage-floor
retry is a second call); *jobs* counts the `source.analysed` records, each of
which carries its own `seconds`. *Extract ÷ call* is the phase wall divided by
the run's own mean extract-call latency — the normaliser that makes a fast
provider and a slow provider comparable.

**The controlled pair, same evidence both sides.** The before build's Q1 ledger
(the capture cache and its objects) was copied into two ledgers with
`runs/` and `extractions/` removed, so both builds reuse the same four pages from
the cache and must extract fresh. The work is the same; only the concurrency
differs.

| Build | Run | Wall (s) | Extract (s) | Extract jobs | In flight | Mean call (s) | Extract ÷ call |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| before | `run_01M9TPBQ4T6MBCP9CVKSVFGP2V` | 62.8 | 14.2 | 4 (13.5 s) | 1 | 2.66 | 5.33 |
| after | `run_01M9TPDN74G2F69ZM57F7TS2Y6` | 78.4 | 15.9 | 4 (25.3 s) | **2** | 4.19 | **3.81** |

The after run's extract calls were 1.6× slower (mean 4.19 s against 2.66 s), so
its absolute phase wall is larger; expressed in its own call latency the phase
spent 3.81 call-times against 5.33, **28 % less**, with twice the calls in flight.

**Three alternating repetitions of Q1** (before, after, before, after, before,
after; fresh evidence each time, each pair in the same minute):

| Repetition | Build | Run | Wall (s) | Extract (s) | Extract jobs | In flight | Mean call (s) | Extract ÷ call |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | before | `run_01M9TPKMEKMEBVAMT2NBDXR940` | 83.4 | 17.0 | 4 (16.9 s) | 1 | 3.32 | 5.11 |
| 1 | after | `run_01M9TPP6M4AWN985G8FJYGH86K` | 77.7 | 15.6 | 4 (21.1 s) | **2** | 4.19 | **3.73** |
| 2 | before | `run_01M9TPRK5P1Y3Y4FQ9WV3DFFA9` | 67.4 | 30.9 | 4 (30.1 s) | 1 | 5.99 | 5.15 |
| 2 | after | `run_01M9TPTNQW7Y6B5Z7K32NRMGE7` | 46.7 | 8.5 | 4 (12.0 s) | **2** | 2.37 | **3.59** |
| 3 | before | `run_01M9TPY64NTWPHVKMX3SFH682C` | 86.1 | 18.6 | 4 (18.2 s) | 1 | 3.61 | 5.15 |
| 3 | after | `run_01M9TQ0TWDK4MWZDTF3W585NB1` | 79.6 | 9.8 | 4 (14.4 s) | **2** | 2.86 | **3.45** |
| **median** | before | | **83.4** | **18.6** | 4 | 1 | | **5.15** |
| **median** | after | | **77.7** | **9.9** | 4 | **2** | | **3.59** |

The same question with four extract jobs each time; the provider's own latency
changed by up to 2.5× between the two sides of a repetition (rep1's after calls
were slower, reps 2 and 3's were faster), and the normalised ratio still fell in
all three: **5.11→3.73, 5.15→3.59, 5.15→3.45**. The absolute wall fell in all
three pairs, and the median extract phase halved (18.6→9.9 s). The after run that
was killed mid-breadth by a stopped harness was discarded (it had no terminal
event).

The provider was fast and variable today: extract calls were 2-6 s, against the
36-run corpus's 25.8 s mean (which is driven by the timeout tail). The whole-run
walls are 50-80 s and the extract phase is 4-23 s of that, so a single pair's
wall difference is mostly the rest of the graph and the provider, not the lever.
The phase measurement is the one that isolates it: the **maximum number of
extract calls in flight is 1 before and 2 after** on every multi-page pair, and
the extract wall expressed in the run's own mean extract-call latency falls on
every pair with more than one job. Absolute walls in the pairs that did the same
work fell (Q1 −14 %, Q4 −10 %, and all three Q1 repetitions −7 %, −31 %,
−8 %); Q2's after run did more work (4 jobs and 29.6 s
against 3 and 18.6 s) so its wall rose, and Q6's before attempt answered nothing
(0 captures) so its 18.8 s is not a comparable run.

**What the numbers mean.** The concurrency is real and the phase spends fewer of
its own call-latencies on the clock. On today's fast provider the absolute saving
is a few seconds; on the round-4 provider profile, where extract was 52 % of a
2,770 s eight-run round, the same overlap is the 16-18 % of wall measured in
§14.2. The lever was chosen from the 36-run budget, not from today's weather.

### 14.5 Accuracy: no trade

* `python -m mas.evals.runner --suite all --baseline` — **211 cases, 211 pass, 0
  fail, 0 unmeasured**, 17 suites; the baseline matches.
* The new ordering test fails at `8eecb672` (`max_in_flight == 1`) and passes
  here (`2`).
* **Q4 (company fact, the quarter named).** `run_01M9TR18XK507RGCH25Z2KY7BV`,
  at the head that ships, round-4's own evidence (3 captures and 7 claims reused;
  two extractions retried, 5 sources analysed). Answer: *"In the fourth quarter
  of fiscal 2024, Apple's total net sales were $94,930 million … During this same
  period, the company's net income was $14,736 million."* 38 words, 2 cited
  sentences carrying 3 claim ids, fidelity 0 violations, no period repair. The
  status is `degraded` only because the closing single-source sentence carries no
  citation (the phase-33 D8 signal), not because a figure failed a check.
* **Q6 (contested, both sides named).** `run_01M9TR5SWGMBS72N3F1B0BXDVN`, at the
  same head, fresh evidence: 1 review page read (three PMC links were browser
  challenge pages), 3 claims — 1 supports, 2 question. The answer names both:
  *"Cohort and case-control data indicate that low to moderate alcohol
  consumption is associated with a decreased risk … However, pooled Mendelian
  randomization data show no association … either no association or a harmful
  relationship …"* plus *"The sources disagree: 2 of 3 captured claims question
  it, for example …"*. The `contested` report records the contrary query
  `moderate alcohol consumption cardiovascular disease no effect` and
  `contrary_state: ok`. The first attempt at this head
  (`run_01M9TR3S8PFESABYBEHTB33HBY`, 14.5 s) captured nothing — all four pages
  were challenge pages — and answered nothing; that is the availability failure
  phase 33 documents, and the retry is the recorded run.
* The fresh after Q4 first attempt (`run_01M9TP68ESZJ9ETD0KXSTWRKND`) named the
  period as *"the three months ended September 28, 2024"* — the same fiscal
  quarter, stated by its end date. It is the extraction variance phase 16
  documents (both builds extracted fresh, and the press-release claim's own text
  differed between them), not a concurrency effect; the cached-evidence run
  above is the same evidence as round 4 and names the quarter.

### 14.6 Ranked list: what this phase did not do

1. **Breadth's pass.** 18 % of the 36-run wall (1,415 s): 77 model calls
   (1,097 s) and 107 tool calls (308 s). Its four shaped searches and its two
   fetched pages are independent; overlapping them is the next serial list, an
   estimated 4-8 % of wall. It needs its own ceiling and reservation arithmetic,
   which is why it is a phase and not a line.
2. **Gather's searches.** 9 % of wall (697 s), 224 tool calls, 685 s of tool wait;
   the three planned queries are serial at ~2 s each. Overlapping them while
   keeping the round-robin source spread is an estimated 4-5 %, and the fetch
   order still has to honour the analysis reservation.
3. **The retry chain's three 90 s attempts.** Round 4's Q1 and Q2 each spent
   180-270 s on the first link before the fallback answered. Starting the
   fallback after the first timeout (or capping the first link at one attempt)
   would cut those runs by up to 180 s; it changes the provider policy and the
   cost of a slow call, so it needs a decision.
4. **Validate's local time.** 112 s of pure code across 213 calls (6 % of wall,
   22 % of the phase). Raising its bound from 2 to 4 overlaps the calls but not
   the code; the local time needs a profile first.
5. **The writer's input.** 21 % of wall, 52 calls, 32 s each. The prompt carries
   every supported claim with its quote; trimming it changes what the writer can
   say and is only safe with the fidelity checks re-run. Not a concurrency lever.
6. **Plan and consistency.** 3 % together; not worth a phase.

### 14.7 Honest verdict

The budget is no longer a guess: extract is the largest phase, it is almost all
provider wait, and it was serial over independent pages. The phase now overlaps
those pages, bounded, with no prompt or validation change, and the accuracy gates
are green. The measured phase win is 28-47 % of the extract phase expressed in
the run's own call latency on the pairs that did the same work; on today's
fast provider that is a few seconds of a one-minute run, and on round 4's slow
provider it is the 16-18 % of wall the
estimate predicts. The next largest serial list is breadth, then gather; the
provider's timeout tail is the thing that still turns a minute into ten.
