# Multi-Agent System 2.0

A research and build system where every claim in an answer can be checked
against the captured source it came from.

You ask a question. The system searches, captures the pages it reads as
immutable snapshots, extracts the claims each page actually supports, validates
each claim with a different model family, and writes an answer that cites only
the claims that survived. Every step is written to an append-only trace and an
append-only evidence ledger, and the HTTP API and dashboard render those files
rather than a summary held in memory.

If the evidence does not establish an answer, the answer is empty and says why.
It never fills the space.

## What it is

Three modes run on one explicit node engine:

| Mode | What it does | How to reach it |
| --- | --- | --- |
| **research** | plan queries, capture pages, extract claims, validate each claim against its snapshot, write a cited answer | `mas run "question"` |
| **build** | plan a page, draft a section per call, assemble, run deterministic checks, review, fix only the flagged sections | `mas build "brief"` |
| **computer** | observe the desktop, take one typed action at a time, with a per-run permission and an action budget | `mas run "task" --mode computer --allow-computer` |

Replay and resume are operations on a run, not a fourth mode: `mas replay` re-executes a recorded run's nodes from recorded answers, and `mas resume` continues one that crashed. (v1's pipeline, team and Agent modes do not exist in this tree.)

One command runs the whole product:

```bash
mas run "How did US electric vehicle sales change in 2024?"
```

It prints a compact table read from the finished run's own trace — sources
captured, claims extracted, verdicts by value, answer length, tokens, wall time
— and then the answer. `mas runs` lists recent runs; `mas replay <run_id>`
re-executes one offline from the answers it recorded.

A page the ledger captured inside the freshness window (seven days by default)
is reused instead of fetched again, and the source says how old it is.
`mas run "..." --fresh` refuses the cache for one run; `mas cache stats` and
`mas cache prune --older-than DAYS` (a dry run unless `--yes`) inspect and bound
the store. `MAS_CACHE__MAX_AGE_S` and `MAS_CACHE__ENABLED` are the settings.

The search chain remembers which of its keyless providers refused this machine: one
that challenged inside ten minutes is tried last on the next run (never skipped) and
forgotten as soon as it answers or the cooldown expires. `MAS_SEARCH__HEALTH_ENABLED`
and `MAS_SEARCH__HEALTH_COOLDOWN_S` are the settings; the file is
`state/provider_health.json`, holds no query text, and a corrupt one is simply no
memory.

An extraction of the same text, question and model is stored under the ledger
too, so a second run reads the claims instead of asking the model again — and
the claim, its evidence and the panel say when it was extracted and by what.
The claims are still validated again; the saving is the extraction call. A
zero-claim extraction over a long page gets one stricter retry, recorded.

## Quickstart on a clean machine

Windows, Python 3.10 or newer. The commands are the same on macOS and Linux
apart from the activation line.

```bash
git clone <this repository>
cd multi-agent-system
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -e .
```

Set the two values the gateway needs. Any OpenAI-compatible Chat Completions
endpoint works; this example points at a local gateway on port 8787:

```bash
set MAS_GATEWAY__BASE_URL=http://127.0.0.1:8787
set MAS_GATEWAY__API_KEY=your-key
```

PowerShell: `$env:MAS_GATEWAY__BASE_URL = "http://127.0.0.1:8787"`. macOS/Linux:
`export MAS_GATEWAY__BASE_URL=...`. The legacy names `KEYPOOL_BASE_URL`,
`KEYPOOL_API_KEY` and `KEYPOOL_MODEL` are accepted as aliases, and a `.env` file
in the working directory is read too; `MAS_*` wins, then the legacy name.

Then:

```bash
mas run "How did US electric vehicle sales change in 2024?"
mas-api
```

`mas-api` serves the dashboard and the HTTP API on `http://127.0.0.1:8766`.
Open it, ask a question, and watch the run stream in: the plan, every search,
every captured page, every claim and its verdict, and the answer. The module
forms work if you would rather not use the console scripts:
`python -m mas.runtime.cli run "..."` and `python -m mas.api.cli`.

## The evidence model

An answer sentence is not evidence. A **claim** is, and it is only as good as
the quote behind it.

1. **Capture.** A fetched page is stored as extracted text under
   `.mas/ledger/objects/<sha256>.txt`, addressed by the SHA-256 of that text.
   The address is the content; a changed file cannot hide behind the same name.
   Every capture gets a `source_id` (`s_` + ULID) and one line in
   `sources.jsonl`.
2. **Extract.** For each source the model proposes claims, and for each claim
   the exact sentence it rests on. Code re-finds that sentence in the snapshot
   with whitespace, quote-style and dash normalisation; a quote that cannot be
   found is dropped and counted, not silently kept.
3. **Validate.** A **different model family** grades the claim against a stored
   excerpt, with a code-enforced window: `supported`, `contradicted`,
   `insufficient_evidence` or `ambiguous`. A `supported` or `contradicted`
   verdict is only accepted with a quote that code can locate in the snapshot at
   the recorded offset. Anything else becomes `insufficient_evidence` with the
   reason (`guard:quote_not_found`, `guard:invalid_output`, `guard:window`),
   and every version is appended to the run's `ledger.jsonl`.
4. **Write.** The writer sees only supported claims, and every citation marker
   is checked against that set. A marker naming anything else is stripped and
   counted. The answer event records the text, the cited claim IDs and the
   source IDs it used.

One real example from a run on 2026-12-05 (`run_01M930BTG72Q9CAFT1J8E9RV7T`):

| Step | Value |
| --- | --- |
| source | `https://digital-strategy.ec.europa.eu/en/factpages/general-purpose-ai-obligations-under-ai-act` |
| source id | `s_01M930C2FN26D2KJAKJ0R4D7VM` |
| snapshot | `objects/abdf24477e17dddc8dea83241425f6a7b9278af82655428cef59d2ab32683d23.txt` |
| claim | "The EU AI Act's obligations for providers of general-purpose AI models enter into application on 2 August 2025." |
| quote | "These obligations enter into application on 2 August 2025." (offset 311) |
| verdict | `supported`, method `model`, validator `pooled-deepseek` |
| answer | "...enter into application on 2 August 2025 [c_7S5VDYEW7AD4HC7ESYTC4QB536]." |

Every row above is in the trace or the ledger of that run. The API serves them
at `GET /runs/{run_id}/claims` and `GET /runs/{run_id}/sources/{source_id}`;
the dashboard renders the same records; `mas replay <run_id>` re-derives the
answer offline from the recorded responses.

### What a verdict does and does not mean

- `supported` means the cited snapshot contains the claim at the recorded
  offsets. It does not mean the snapshot is right, recent or representative.
- `contradicted`, `insufficient_evidence` and `ambiguous` are asserted values,
  never inferred from a missing event. A claim with no verdict is rendered as
  `unvalidated` — not as a pass.
- There are **no confidence scores**, by design. A number invites the reader to
  trust the number instead of the evidence.
- A challenge appends a new verdict version; it never edits or deletes an
  earlier one. The latest version is the current state and the history stays
  readable.

## The reliability model, in plain words

Every model call goes through one supervisor, and the run shares one budget.

- **One deadline.** The run has a wall-clock deadline; retries, sleeps and
  request timeouts count against it, so no backoff can outlast the run.
- **Transient faults retry the same link.** `rate_limit`, `timeout`, `network`
  and `server_error` back off (0.5 s doubling, 0–25 % jitter), capped by
  `Retry-After` and by what is left of the deadline.
- **Terminal faults move on.** `auth` and `context_overflow` are tried once per
  link; a gateway `404` for an unknown model is in this class.
- **Quality faults are repaired once.** `empty`, `reasoning_only`,
  `invalid_json` and `truncated` spend at most one extra call with the original
  prompt, the parse error and the schema. Deterministic cleanup (fences,
  trailing commas, a BOM, prose around the value) happens first and is recorded
  as `ok`.
- **The breaker counts availability only.** Three consecutive transient
  failures open a `(provider, model)` link for a cooldown; one half-open probe
  closes it. A quality fault proves the provider is up and resets the count, so
  a bad answer never takes a healthy link out of service.
- **A typed failure beats a degraded answer.** If every link on a role is
  exhausted, the call raises `SupervisorError` with a failure kind and the run
  ends with `run.failed` and that kind. The system never invents prose to cover
  a model that did not answer.
- **An empty run says which link failed.** Every role that produces something
  has two links. A capacity fault (429, 503, timeout, connection reset, or a
  200 whose content is empty while the reasoning hit the output cap) moves to
  the role's second link; a link whose breaker is open is recorded as skipped
  rather than silently dropped. `RunState.model_calls`, the CLI's `MODEL
  CHAINS` section, a failure note and the terminal event all carry the same
  account: role, link, error class, attempts and whether it was retried. A
  fallback makes the run named, not degraded: a complete answer from link 2 is
  still `ok`.
- **`mas doctor` answers "would a run come back empty right now?"** It prints
  every role's links, the model each resolves to and the last error class each
  probe saw, using at most one tiny completion per distinct link. A role with
  fewer than two links, two identical links, or every link failing is a failed
  check. See `docs/CONTRACTS.md` §13j.
- **What is tested offline.** The `providers` suite scripts every fault class
  through the real supervisor and asserts the trace: retries, `Retry-After`,
  breakers, the repair call, the typed failure and the absence of a fabricated
  completion.

## The permission model for computer use

Computer use is off unless the run is created with it on, and a run that drives
the desktop says so in its first trace event.

- `mas run "task" --mode computer --allow-computer` is the CLI's explicit yes;
  without the flag the CLI prints why and exits 2. `POST /runs` with
  `"mode": "computer"` needs `"allow_computer": true` or answers 403.
- The budget defaults to 40 actions and the hard cap is 50; the default is not
  configurable above 50. `--max-actions` and `MAS_COMPUTER__MAX_ACTIONS` set it,
  and a stop at the limit says how many were spent and how to raise it.
- Every action is two events: `action.requested` before it can run and
  `action.completed` with its outcome (`ok`, `refused`, `unsupported`,
  `failed`).
- Code validates each decision before acting: `done` with no actions, an
  undescribed click target, an absent element, missing text, more than three
  actions in one decision (refused, never truncated), or a screen resolution
  that changed between observation and click are refused with a typed reason.
- Escape is the person's hatch: the overlay hides and the run is cancelled once,
  and no further action starts.
- Computer runs cannot be resumed — a desktop is not a deterministic replay.
- The real backend is `pyautogui` + `pywinauto` on Windows. `MAS_COMPUTER__BACKEND=fake`
  (and stub mode) uses a fake desktop that writes real PNGs and records calls;
  that is what the offline `computer` suite runs.

## The API and the dashboard

`mas-api` is loopback by default: `127.0.0.1:8766`. A non-loopback host is
refused unless `MAS_API_TOKEN` is set, and then every request needs the bearer
token. The page at `/` is the dashboard; `GET /api` is the JSON index of the
routes.

| Route | What it returns |
| --- | --- |
| `POST /runs` | start a research, build or computer run (202 with the run row) |
| `GET /runs`, `GET /runs/{id}` | run summaries and one run with its status |
| `GET /runs/{id}/stream` | SSE; every frame has `id: <seq>`, `event: <kind>` and the event JSON; `Last-Event-ID` replays inclusively |
| `GET /runs/{id}/claims`, `/claims/{claim_id}` | the ledger's claims and their verdict history |
| `GET /runs/{id}/sources/{source_id}` | one captured snapshot with its record |
| `GET /runs/{id}/trace` | the run's events |
| `POST /runs/{id}/claims/{claim_id}/challenge` | append a post-run verdict version (409 while the run is live) |
| `GET /runs/{id}/files`, `/artifacts/page.html` | a build's files and generated page |
| `GET /runs/{id}/actions`, `/captures/{name}` | a computer run's action audit and PNGs |
| `POST /voice/transcribe`, `/voice/speak` | optional local voice; 501 without the `[voice]` extra |

The dashboard is one static page with plain ES modules, served from the package
— no build step, no network at page load. It renders the trace as it streams:
phases, sources and their snapshots, claims with their verdicts and quotes, the
answer with clickable citations, build tabs and computer captures.

## Evals

One entry point:

```bash
python -m mas.evals.runner --list
```

prints every suite with its case count and whether it is offline or live.
Fourteen offline suites: `smoke`, `providers`, `tools`, `ledger`, `consistency`,
`search`, `queries`, `doctor`, `breadth`, `cache`, `reuse`, `runtime`, `build`,
`computer` (deterministic, no key and no network); and three live ones:
`verify-live`, `research`, `extraction`.

```bash
python -m mas.evals.runner --suite all --baseline       # every offline suite
python -m mas.evals.runner --suite research --allow-network   # six live questions
```

A **regression** (a check that was passing and now fails, or a failing check)
exits 2. A case that could not be measured — no network, no key, a runner that
crashed — exits 3. Everything passing exits 0. Live cases are unmeasured
without `--allow-network`, and CI runs them with `--expect-unmeasured`, which
turns "all cases were honestly not measured here" into a passing step and fails
if one ever measures itself.

The `research` suite grades a live run without a human by reading its trace:
at least one source captured, at least one claim extracted, at least one cited
claim, every cited claim `supported`, no answer sentence citing a
`contradicted` claim, and an answer between 40 and 220 words. It cannot prove an
answer is correct — the validator can be wrong — but it proves the answer is
checkable.

Baselines are committed under `mas/evals/baselines/`. `--update-baseline`
refuses to write one from a suite that is not fully passing.

## Development checks

`make` is not used; run the commands directly:

```bash
ruff check mas tests_v2 e2e_v2
mypy mas
python -m pytest tests_v2 -q
python -m pytest e2e_v2 -q          # a real browser; install once with python -m playwright install chromium
```

CI runs the same checks on Python 3.12 and 3.13, every offline eval suite
against its baseline, the live suites as `--expect-unmeasured`, and the
dashboard in Chromium. Nothing in CI touches the network or needs a key.

## Limits

- **No confidence scores.** The four verdicts are the whole vocabulary. A score
  would hide the evidence behind a number.
- **A quote can be locally true and still wrong for the answer.** A verdict is
  about one quote in one snapshot, not about the world. During the phase-8
  sweep, a resignation report and a later reinstatement release both passed
  validation, and the answer repeated both as if they agreed: each claim was
  supported by its own source, and nothing compared the two.
- **Cross-claim consistency is bounded, and still misses things.** Phase 9
  compares supported claims pairwise: if two of them give the same subject,
  metric and period in the same unit class and the values differ by more than 1%
  (after scale conversion), the run records a conflict and the writer must
  present both values and both sources or omit the group. That catches the
  7.1%/7.4% share pair from 2026-12-05. Phase 10 adds one qualitative pass:
  supported claims from different sources are paired deterministically (a shared
  signature subject, or a content-word overlap of at least 0.6 with two shared
  words; compatible periods; at most 24 pairs), and one call on the validator's
  model labels each pair `contradicts`, `consistent` or `unrelated`. A
  `contradicts` is kept only when both of its quotes are found in their own
  snapshots at a real offset; otherwise it is downgraded with
  `guard:quote_not_found`, a failed call is `judgement_failed`, and a run below
  30 seconds of budget records `skipped: budget` instead of racing the deadline.
  Neither kind is ever resolved by recency, authority or a tie-break: a conflict
  is presented, and a person decides. The pass still misses: a contradiction
  phrased without shared content words, a pair whose period appears on one side
  only, a pair that never gets a quote into the snapshot, and anything past the
  24-pair cap (counted as leftovers, not judged). A missed conflict is the
  failure mode, not a fabricated one.
- **The wider search is bounded, and still misses pages it cannot see.** Phase
  11 selects at most two uncorroborated claims per run (a numeric claim whose
  signature group has one member, then a strongly worded claim from one source),
  builds two queries from each claim — since phase 20 from the claim's signature
  and through the shaper, so both fit the measured 7-word / 70-character budget
  the engines answer — dedupes results against every URL already captured, and
  fetches at most two new pages. A disagreement suffix the budget cannot hold is
  dropped and recorded rather than sent long. Inside a priority, the claim whose
  words, year and metric match the question sorts first. Those pages go through
  the same extraction, quote guard and validation as every other source, with a
  budget capped at the pass's wall-clock ceiling so one slow page cannot hold the
  run. A short run budget, a spent ceiling or a cancelled run records
  `skipped (budget|ceiling|cancelled)`, and a pass that finds nothing records
  `no_new_sources`; neither is a run failure. It cannot reach a paywalled page,
  a page behind a login, or a page the search engine never surfaces for any of
  its two queries — the negative result is reported with its cause rather than
  papering over the gap. Phase 20 put the wider search's queries inside the
  same budget as the plan's, after a live run lost both of them to challenges.
- **The answer says what it does not know, but only about what it can check.**
  Phase 14 classifies every sentence of the answer (`cited`, `uncited`,
  `conflict`) and labels every supported figure `corroborated`, `single_source`
  or `conflict`, decided from the supported claims and never from how hard the
  run tried. When the answer cites a figure no second source supports, code
  appends one sentence naming the count; when the run detected a disagreement
  that the answer did not present in full, code appends one sentence naming the
  claims and records `conclusion = unresolved`. The model never writes either
  line and neither counts toward the word cap. The limits: a claim with no
  comparable number is not assessed at all, so prose can still read as settled
  when nothing checked it; a corroboration is a second *captured* source, not an
  independent one (two pages repeating one press release corroborate each
  other); the sentence splitter knows a short list of dotted abbreviations
  (`U.S.`, `e.g.`, initials) but an abbreviation it has never seen still ends a
  sentence, which invents an uncited fragment; and a figure inside a sentence
  with no marker is counted as uncited only as part of that sentence, not as a
  figure.
- **A quote can be a fragment that omits the period the claim attaches to
  it.** Phase 17's audit found claims and sentences dated by a document's
  header or a table heading while the quoted words carried no date, and a
  sentence that applied its own date to an undated figure. The answer now
  carries a deterministic caveat naming how many cited claims' periods their
  quotes do not contain; it does not rewrite the sentence, because the date is
  often correct and deleting it would invent a different fact. See
  `docs/CONTRACTS.md` §13c.
- **A quote can be a fragment that omits a figure the writer changed.** Round 2
  of the audit found the writer correcting a source's typo (`–2°C` became
  `–0.2°C`): the corrected number is the value the IPCC reports, and the
  citation no longer contains it. Phase 22 compares every numeral in a cited
  sentence with the claims behind it (dates and quarter labels stay with the
  period check), makes one repair call only when a figure is missing, and
  re-checks the repair with the same comparator. A figure the evidence does not
  state is never left in a cited sentence: the repair replaces it with the
  source's value, or the sentence keeps its words and loses its citation,
  marked `uncited_numeric_violation`, with one appended line naming the count.
  `1,000`/`1000`, `7,1`/`7.1`, `−2`/`-2` and `2°C`/`2 °C` are one value each.
  See `docs/CONTRACTS.md` §13i.
- **`degraded` means a failed step, not a finding.** A run that produced an
  answer is degraded only when something it needed failed and was worked
  around: a search provider was challenged and another served the query, a
  planned search no provider could serve, a captured source could not be
  analysed, a validation or consistency label call failed, or a numeric
  violation was repaired or forced a citation strip. A period flag, a conflict,
  a single-source figure, an uncited connective sentence and a stripped
  unsupported marker are findings, not degradations. The round-2 audit found
  the word inverted (three honest answers called degraded, two rotated searches
  not); the CLI summary and `run.finished` now name every cause. See
  `docs/CONTRACTS.md` §19.
- **The gateway is the only model route.** The default role chains contain only
  the gateway (the research roles lead with `pooled-model`; computer, validation,
  repair and classification lead with `pooled-deepseek`). The Ollama
  adapter exists but is disabled unless `MAS_OLLAMA_ENABLED=true` and a role
  chain names it; on a clean install there is no local model in the path.
- **Desktop paths are Windows-only.** Computer use is `pyautogui`/`pywinauto`
  and the overlay is Tk; the voice extra uses SAPI. Neither runs on a headless
  Linux machine, and CI exercises only the fake backend.
- **The web is not the archive.** Some sites refuse this machine: Wikipedia and
  Britannica answered 403 throughout the phase-8 sweep, and a search result that
  cannot be fetched is recorded as a failed source, not retried somewhere else.
  Search tries DuckDuckGo's HTML endpoint, then its lite endpoint, then Mojeek
  (an independent keyless index) when a challenge or a bad page stops the
  previous provider; a blocked search is recorded as `search_unavailable`, not
  as "no results". See `docs/CONTRACTS.md` §13f.
- **The SSRF guard resolves once.** Private, loopback, link-local and
  cloud-metadata addresses are refused at request time and on every redirect
  hop; a DNS server that rebinds between the check and the connect is out of
  scope.
- **Live suites are manual.** They are not in CI and their numbers move with the
  web. The offline suites are the regression gate; the live ones are a periodic
  honest look.

## Layout

```
mas/
  contracts.py        the event contract: envelope, kinds, ULIDs, verdict values
  trace.py            one JSONL per run, fsynced, single writer, derived SQLite index
  ledger/             snapshots, claims, verdict versions, the quote guard
  providers/          the gateway and Ollama adapters, the stub, the fault injector
  supervisor.py       deadline, retries, repair, circuit breaker, typed failures
  agents/             plan/extract/validate/write/review as functions over one context
  tools/              the registry seam, search, fetch and the SSRF guard, computer tools
  runtime/            the node engine, research, build, computer, CLI
  api/                FastAPI app, run manager, SSE, loopback token rules
  dashboard/          the static page and its ES modules
  evals/              the harness, the suites, the runner
  overlay/, voice.py  the optional cursor overlay and local voice
e2e_v2/               the browser tests
docs/                 CONTRACTS.md, ARCHITECTURE.md, ADRs
```

See `docs/ARCHITECTURE.md` for the module map, the run lifecycle and where the
trace, ledger and SQLite index each live. `docs/adr/` records the design
decisions. `docs/CONTRACTS.md` is the event contract the trace, API, dashboard
and evals all obey.

## License

MIT.
