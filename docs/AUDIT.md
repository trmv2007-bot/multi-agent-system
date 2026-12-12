# Dogfood audit — where the answer outruns its evidence

**Round 1:** 2026-12-10, `origin/main` at `15f3c2e2`, branch `audit/dogfood`
**Round 2:** 2026-12-11, `origin/main` at `345e2bef`, branch `audit/round-2`
**Auditor:** phases 17 and 21, on the same PC as the live gateway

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
