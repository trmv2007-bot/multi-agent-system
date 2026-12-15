# The product path — a checklist to re-run

What a person does with this product, in order, with the command or HTTP call
behind each step. Run it on a **throwaway copy** of a real `.mas`, never the live
one, and never with the live server's port. Written 2026-12-13 against `main`
`3e0805f4`; the build-mode section (rows 22-30) was added 2026-12-14 against
`main` `92d77729` and walked again on that phase's branch. The run ids below are
from those days' copies.

```bash
# 1. One copy of a real ledger, and the checkout's code (not the editable install)
cd /c/Users/rishi/.capy/work/p27
cp -r /c/Users/rishi/multi-agent-system/.mas workdir/.mas
cd workdir
export PYTHONPATH='C:/Users/rishi/.capy/worktrees/<jam>/multi-agent-system'
set -a; . ~/.capy/work/keypool.env; set +a
python -c "import mas; print(mas.__file__)"   # must print the checkout, not rishi\multi-agent-system
```

| # | What is checked | How | 2026-12-13 |
| --- | --- | --- | --- |
| 1 | `mas-api` starts; `/health` reports the route and the queue | `python -m mas.api.cli --port 8799`, then `curl -s 127.0.0.1:8799/health` | pass — `provider: gateway`, `provider_configured: true`, `queue: {depth: 0, max_queued: 2}`; during a run `active_run_id` was the run |
| 2 | A real run starts from the API | `curl -sX POST 127.0.0.1:8799/runs -H 'content-type: application/json' -d '{"question": "...", "max_sources": 3}'` | pass — 202, `run_id` returned before the worker started |
| 3 | Phase events arrive live, in order, with no missing or duplicated phase | `curl -N 127.0.0.1:8799/runs/<id>/stream` and record every frame | pass — `run_01M9QRCS5H5STVKWRAA7170MDS`: 94 frames, seq 1..94, 0 gaps, 0 duplicates, 8 phases each started then finished in order (`plan, gather, extract, validate, breadth, consistency, write, finish`), last frame `run.finished`, 201 s |
| 4 | The dashboard shows the same run live | open `/`, select the run, watch `.hud__phase` | pass — phases `checking claims` then `consistency` arrived while the run continued; answer and chips appeared without a reload |
| 5 | The finished answer links each claim to its evidence, and the link opens the captured text | dashboard: click a `.cite` chip | pass — claim `c_5TBWA7KB8FE38XVKMY2S774S0T`; panel showed `supported`, "Federal Reserve Board - Implementation Note issued December 18, 2024", the quote marked in the capture, one version, challenge enabled; no JSON dump |
| 6 | A run can be replayed, and the replay matches | `python -m mas.runtime.cli replay <id>` | pass — 1/1 claims, 1/1 verdicts, `status matched`, start `consistency`, 0.1 s (`run_01M9QRM3V84278PVYW1HY4WT8B`) |
| 7 | A run can be cancelled mid-flight and stops at a node boundary | `curl -sX POST 127.0.0.1:8799/runs/<id>/cancel`, or the dashboard's HUD Cancel | pass — real run `run_01M9QRMRSR7WXT7MWB40W5TQ4X`: cancelled after `gather` (completed `plan,gather`), 6 sources captured, 0 claims, exactly one terminal event `run.cancelled`, no error. Dashboard cancel: "Cancelled at plan.", HUD cleared |
| 8 | `mas cache stats`, dry run, and a real prune agree — and a real prune refuses while a run is live | `cache stats`; `cache prune --older-than 0`; `cache prune --older-than 0 --yes` | pass — 14 objects / 11 entries; dry run "would delete 8 objects and 8 entries (117.1 KB), kept 6 cited"; real prune "deleted 8 objects and 8 entries (117.1 KB), 6 remain"; all 6 claim-cited objects still on disk, 0 missing. A real prune now exits 1 with "prune refused: run <id> is still active" while any run is `running` or `queued`, because that run may reuse a capture the prune would delete; a dry run is always allowed, and `--force` is the deliberate override. |
| 9 | A pruned run still shows what remains and says what is missing | `GET /runs/<id>/sources/<sid>` for a pruned capture; `replay` | pass — kept claim's evidence still loads; a pruned capture answers 404 `snapshot_missing` with the object's hash; replay of the pruned run still matched 1/1 (only uncited captures were taken) |
| 10 | Optional surfaces report unavailability instead of crashing | `POST /voice/transcribe` with unusable audio; the voice/computer tests that hide the extras; a computer run on a machine without a backend | pass — 422 `invalid_request` "the clip could not be decoded as audio (InvalidDataError)" and 501 `voice_unavailable` when the extra is absent; computer tools answer `unsupported` with a reason. On this PC the extras *are* installed: SAPI produced a 73,660-byte WAV and faster-whisper transcribed it to "Phase 27." |

## A follow-up stands on a parent's captures (2026-12-14, phase 32)

Run on the checkout's own copy under `C:/Users/rishi/.capy/work/p32-live`, not
`Rishi`'s live `.mas`, on a throwaway API at `127.0.0.1:8797`: the same code as
above, with `MAS_TRACE_DIR`/`MAS_LEDGER_DIR`/`MAS_STATE_DIR` pointing into that
folder. The parent is a real gateway answer, the children are real runs.

| # | What is checked | How | 2026-12-14 |
| --- | --- | --- | --- |
| 11 | A follow-up reuses its parent's captures and never its claims | `mas run "What did the Committee say about inflation?" --follow-up run_01M9THB0GTM8XVQTGFERZCXM0W` | pass — parent 4 captured / 12 claims / 79-word answer; child `run_01M9THTKFWZ6K3KQAB22CAYKQY` reports "2 of 4 parent sources reused, 4 fetched, 20 claims validated", the 2 inherited captures keep the parent's ids (`s_01M9THBFFNJQK0NSMS2QPQMK9F` statement, `s_01M9THBKT50VN9DSEGXB4Z7G5C` PDF), the other 2 parent pages were `not_relevant` and the child searched fresh. 0 of the child's 20 claim ids appear in the parent's 12, and all 14 cited claims are the child's own |
| 12 | A follow-up's dashboard page shows both answers, each opening its own evidence | open `/` on `#<child>` | pass — 18/18 browser checks (Playwright, `docs/audit/2026-12-14/p32/walk.txt`): parent question shown, parent answer 7 chips, child 14 chips, no chip shared, parent block "finished · 14 claims · 7 citations"; a parent chip opens "The earlier answer's evidence" with the parent's claim and its quote marked in the capture, a child chip opens the child's claim; *Ask a follow-up* fills "Following up on …" and turns the button into *Ask follow-up*, *Clear* hides it; a plain run shows neither the banner nor the parent block |
| 13 | The rail nests a follow-up under its parent, and a chain stays visible | dashboard runs rail | pass — parent, child and a follow-up of the child (`run_01M9THZC13868JZEJ80SAX4Y4Y`) render as depth 0, 1, 2 with 14 px / 26 px / 42 px indents; before the fix the depth-2 run vanished from the rail entirely |
| 14 | The pair survives a restart | stop the API, start it again with the same `MAS_STATE_DIR`, `GET /runs/<child>` | pass — 200, `follow_up_of` intact, the same report line, and the walk above passed again after the restart |
| 15 | Following up on something that cannot stand refuses in one sentence | `mas run … --follow-up run_missing`; `POST /runs {"follow_up_of": "run_missing"}`; `--follow-up <running>`; `--follow-up … --fresh` | pass — missing parent: CLI exit 2 "cannot follow up: there is no run run_missing in this state directory to follow up on", API 422 `invalid_request` with the same sentence; a parent still writing: 422 "run run_01M9TJ98P5VPFXE3GX2J27BKQS is still running; a follow-up needs the captures a finished run holds" (CLI exit 2, same words); `--fresh` with `--follow-up`: exit 2 "a follow-up cannot bypass the cache: --follow-up reuses its parent's captures only while the cache policy allows it, so --fresh cannot be used" |

## Saved answers and a one-file export (2026-12-14, phase 33)

Run on a throwaway copy of a real `.mas` under
`C:/Users/rishi/.capy/work/p33-live`, with the checkout's own code
(`PYTHONPATH` to the worktree, never the editable install), and the copy's own
`MAS_STATE_DIR` / `MAS_LEDGER_DIR` / `MAS_TRACE_DIR`. The gateway was used for
none of it: three real runs from 2026-12-08 were already in the copy.

| # | What is checked | How | 2026-12-14 |
| --- | --- | --- | --- |
| 16 | A finished answer is named and found again | `mas save run_01M9AN25YCFPGGAEJPWKR7P4QB --title "US EV sales in 2024, checked"`, then `mas saved` (in a second process) | pass — `saved run_01M9AN25YCFPGGAEJPWKR7P4QB as 'US EV sales in 2024, checked'`; the list printed `US EV sales in 2024, checked / run_01M9AN25YCFPGGAEJPWKR7P4QB / succeeded / 2026-12-14 / 119`, identically in the second process. A build run and an unknown run are each refused in one sentence; a run still `running` is refused with `... is still running; an answer can be saved once it is finished` |
| 17 | One answer exports as one file, and the file opens with no network | `mas export run_01M9AN25YCFPGGAEJPWKR7P4QB --out answer.html`; open `file:///.../answer.html` in headless Chromium and count requests | pass — `wrote answer.html (17.6 KB): 'US EV sales in 2024, checked'`; 18,066 bytes; 5 citation markers, 5 claim cards, 5 quotes; headless render: **0 http(s) requests, 0 failed**, 1 request (the file itself), 0 px horizontal overflow at 390 / 768 / 1280 px; the first claim's quote is in the DOM (`Combined U.S. sales of hybrid vehicles, plug-in hybrid electric vehicles, and battery electric vehicles (BEVs) ...`), and its source block carries the sha256 |
| 18 | The file carries no key and no local path | scan `answer.html` for the live gateway key, `C:\Users`, `/home/`, `sk-...`, `<script`, `<link`, ` src=` | pass — the key (read from `~/.capy/work/keypool.env`, never printed) appears 0 times, not even its first six characters; 0 hits for `C:\Users`, `/home/`, `sk-[A-Za-z0-9_-]{8,}`, `<script`, `<link`, ` src=`; the 7 `http(s)://` strings are the cited sources' own addresses |
| 19 | Saving an old answer keeps its evidence; an uncited capture still goes | in the copy: age every object to 40 days, add one uncited capture, `mas cache prune --older-than 1 --yes` | pass — `deleted 1 object(s) ... kept 5 object(s) a claim in a ledger cites and 0 inside the cutoff`; all 5 cited objects still on disk and still hash to their address, the uncited capture gone, and the saved run's `ledger.jsonl` byte-identical (7,911 bytes, same sha256 before and after). `mas saved` still lists it, and a re-export after the prune still carries all 5 quotes |
| 20 | The prune rule predates the phase | the same fixture (one cited capture, one uncited, both 40 days old) against the **base commit** `3520fa33`'s own code | pass — base prune: `deleted 1 object(s) ... kept 1 object(s) a claim in a ledger cites`; the protection is the ledger's cited set, which is why phase 33 needs no new rule and why un-saving cannot expose the evidence (proved by `tests_v2/test_saved_answers.py`) |
| 21 | The dashboard star names an answer, the rail keeps it, the link downloads it | `python -m pytest e2e_v2/test_dashboard.py -q -k saved_answer`; and a real browser at `#<run_id>` | pass — 1/1 browser test: the URL opens the run, the star saves `Handed to Sam`, the notice says so, the star becomes *Saved*, the *Saved* rail group shows the row with its name while the ordinary Research list no longer holds it, the export link resolves to `/runs/<id>/export.html` with the quote inside, a reload from the URL shows the same saved answer, and un-starring removes the name and keeps the answer on screen |


## Build mode, end to end (2026-12-14, phase 35)

Walked on throwaway stores under `C:/Users/rishi/.capy/work/p35-live` (the
`92d77729` walks) and `C:/Users/rishi/.capy/work/p35-after` (the same walks after
the fixes), with the checkout's own code (`PYTHONPATH` to the worktree, never the
editable install), a throwaway API on `127.0.0.1:8796`, and the gateway key from
`~/.capy/work/keypool.env` — never Rishi's live `.mas`. **Real** rows used
`pooled-model`/`pooled-deepseek` through the gateway; **scripted** rows used
`MAS_PROVIDER=stub` and the build eval suite's bracket flags (`[empty-plan]`,
`[bad-plan]`, `[break-page]`, `[review]`), which a real brief never contains.
Every row names its command and its run id; `base` is `92d77729`.

| # | What is checked | How | 2026-12-14 |
| --- | --- | --- | --- |
| 22 | A CLI build writes a new page and records exactly the files it wrote | `mas build "Write a concise page ... on how to audit a build run: three sections ..."`, then `find builds/<id> -type f` and the trace's `build.file` events | pass — real `run_01M9TSAGP6RE2C7G354QTF1CAK`: 3 fragments + `page.html`, 6/6 checks passed, `diff (none)` because nothing was replaced. The four `build.file` events are exactly the four files on disk (`created`), and the report now prints the run id. At base `run_01M9TRKVNQY7NH5397D8G4N3T4` recorded the same four, each `created` |
| 23 | A build starts from the dashboard and its artifact opens there | browser: `mode=build`, brief, *Ask*; open the build tab | pass — real `run_01M9TSDHEH0WXGHSCBE2FX603B`: tab *The Build Change Receipt*, 2 sections, 6/6 checks, iframe `<h1>` and both `<h2>`s render, the download link is `/runs/<id>/artifacts/page.html` (200, 4,530 bytes, CSP `default-src 'none'`). At base `run_01M9TRVPXDWY68SFZ2ZZ9PB75E` |
| 24 | A change to an existing file is recorded with its before/after | a review fix inside a run: read the `build.file` events and `changes.diff` | pass — at base `run_01M9TRQ8WWY5CWF1KA12K4C8YZ` round 1 found a blocking missing `--filter` and recorded `sections/commands.html` and `page.html` as `modified`. On the fixed code the same event names a receipt: scripted `[review]` `run_01M9TSG6BWFWW9PB2SPTBJQJZ4` writes `changes.diff` with `--- a/sections/details.html`, the removed `[review-me]` placeholder and the added rewrite, and the same two hunks for `page.html`; the CLI report's `diff` row points at it. The real-model half is row 25 |
| 25 | A section rebuild changes one existing file, checks the new page first, and keeps the diff | `mas build --run-id run_01M9TSAGP6RE2C7G354QTF1CAK --section checks` | pass — real: 6/6 checks passed on the rebuilt page, `other sections unchanged yes`, only `page.html` and `sections/checks.html` sha256 changed, `changes.diff` holds both before/after hunks and the dashboard opens it. At base the same command wrote `other sections unchanged yes` but kept no diff and did not re-check the page |
| 26 | A deliberately failing build writes nothing, and the dashboard says why | scripted `mas build "Write a page... [empty-plan]"`; `curl /runs/<id>`; open the tab | pass — `run_01M9TSBR8DMZ95C9E69D13DSF6`: exit 1, terminal `run.failed`, no workspace and no page. Dashboard: `failed · planning sections`, the reason *the planner returned no sections; there is no page to build* visible, Download and Cancel hidden, frame hidden. At base `run_01M9TRRMW9YCCJ7XQ4XGX6V7J9` failed the same way but the tab showed no reason and a visible Download link that returned 404 |
| 27 | A malformed planner answer says the answer was not the JSON, not that the plan was empty | scripted `mas build "Write a page. [bad-plan]"` | pass — `run_01M9TSBS4WGSSXKV0MSZF9JZC8`: exit 1, *the planner's answer was not the agreed JSON, and the repair produced no plan sections; there is no page to build*, no workspace, terminal `run.failed`, and the dashboard shows that sentence. At base the same malformed answer failed as *the planner returned no sections* (`run_01M9TRP5EF3SN70GF98WMW7FBQ` in a throwaway store), blaming an empty plan the model never sent |
| 28 | A rebuild that would break the page is refused and changes nothing | scripted `mas build "... [break-page]"`, then `--section details`; sha256 before/after | pass — `run_01M9TSBT27A09P8KZ4BBCHRWTZ`: rebuild exit 1, *would replace a checked page with one that does not pass the same checks (html-parses failed: 2 markup problem(s)); nothing was saved*, and the page and fragment hashes are identical. At base the same replacement was accepted and the broken page written (the phase-35 probe's `broken-rebuild-refused` fails there) |
| 29 | A skipped check is degraded and named, never read as a pass | scripted `mas build "Write a page about the checks." --check-command <sleep 1> --check-timeout-s 0.3` | pass — `run_01M9TSBW3AY98JK9W6WC75XKW8`: `succeeded (degraded)`, 6 passed / 0 failed / 1 skipped, note *build: check(s) could not run: check-command (the command did not finish within 0.3s)*; finish `checks_ok=false`, `not_checked=["check-command"]`; dashboard `finished · degraded` with the skipped check and its reason. At base the same run was plain `succeeded` with `checks_ok=true` and no `not_checked` |
| 30 | The dashboard shows the artifact, the file inventory and its diffs | open `#<run>`, click a fragment row and `changes.diff`, read the iframe and the download | pass — real `run_01M9TSAGP6RE2C7G354QTF1CAK`: 5 file rows (page, 3 sections, `changes.diff`), `created` chips, clicking `sections/checks.html` shows its fragment, clicking `changes.diff` shows the unified diff, the iframe renders *Auditing a Build Run*, and the tab's byte count follows the current page (6,144 after the rebuild) instead of the stale event size (6,250). The failed-tab half is row 26 |

The four honesty properties (24's receipt, 27's message, 28's refusal, 29's
skipped check) are also proved two other ways: a probe at `92d77729` fails all
four and passes all four on the branch; and `tests_v2/test_build.py` gained five
tests, the build eval suite went 11 -> 14 cases (`build.change_diff`,
`build.malformed_plan`, `build.empty_plan`; `build.skipped_check` now asserts the
degraded finish), with the baseline updated for the same cases and every old case
still passing.

## The cursor overlay, a real click and voice (2026-12-14, phase 36)

Walked on this PC itself (one 1920x1080 screen, interactive session 1), with the
checkout's own code (`PYTHONPATH` to the worktree, never the editable install)
and Tk windows this phase created. No click landed outside such a window. The
artefacts named below are in the captain drive under `renders/HOME-412/`; the
JSON beside each is the measured record, not a transcript. The harness scripts
are copied there under `harness/`; run one with `PYTHONPATH` set to the checkout
(the copies write under `C:/Users/rishi/.capy/work/p36`).

| # | What is checked | How | 2026-12-14 |
| --- | --- | --- | --- |
| 31 | The cursor overlay draws, and its ring is on the target | `python renders/HOME-412/harness/live_desktop.py` (scratch harness, Tk button at a known rect; wait for the ring; read both windows' rectangles with `GetWindowRect`) | pass — button rect `(448, 391, 122, 55)`, centre `(509.0, 418.5)`; ring window rect `(498, 408, 520, 430)`, 22x22, centre `(509.0, 419.0)`, **delta (0.0, 0.5) px**; chip rect `(532, 441, 681, 475)`, alpha 0.95; the captured frame has blue ring pixels on all four edges (21/33/25/24 samples in ±1 px bands). `overlay_ring_crop.png` (231x115), `live_desktop.json` |
| 32 | A click lands where it was aimed, and a miss reports the position it hit | same harness: `ComputerSession.click` through the real `PyAutoGuiBackend` at the button centre, then at `(cx+60, cy+40)`; the Tk handler records `x_root/y_root` | pass — aimed click reported `point (509, 418)`, handler fired `(509, 418, 61, 27)`, cursor measured `(509, 418)`; off-target click reported `point (569, 458)`, handler stayed empty, cursor measured `(569, 458)`; a stale `1280x720` capture was refused with `resolution_changed` and no click. `live_desktop.json` |
| 33 | Speech speaks: a real WAV and a measured playback | `python renders/HOME-412/harness/live_speech.py` (`mas.voice.synthesize`, then `wave` header, then `winsound.PlaySound` synchronously) | pass — 177,802-byte RIFF WAV, 22,050 Hz mono 16-bit, 4.031 s; playback on this PC's output device took 4.281 s; `speech.wav`, `live_speech.json` |
| 34 | Multi-monitor mapping is correct, or the one-screen case is stated | live: `GetSystemMetrics(76..79)`; unit: `tests_v2/test_computer_tools.py::test_a_normalised_point_maps_through_the_virtual_desktops_origin`, `::test_a_click_reaches_the_screen_left_of_the_primary`, `::test_a_new_monitor_on_the_right_is_a_resolution_change_even_when_the_primary_is_same`; overlay: `tests_v2/test_overlay.py::test_a_two_screen_layout_maps_into_one_virtual_canvas` | pass, with the live half stated — **this PC has one screen**, `(0, 0, 1920, 1080)`. The fake `(-1920, 0, 3840, 1080)` layout maps 0.25 to **-960 px** (the screen left of the primary) and 0.75 to **2879.25 px** (past the primary's edge); controls normalise against the virtual rectangle; a same-size desktop whose origin moved is refused as a resolution change. A real second screen was not available. `live_desktop.json` |
| 35 | The permission gate holds: every action says the same sentence, and an allowed run records what it did | `python renders/HOME-412/harness/live_permission.py` (CLI, API `POST /runs`, manager, graph, all eight tools with `ComputerPermissions(allow_computer=False)`), then the allowed run from `renders/HOME-412/harness/live_run.py` | pass — the same sentence from all five surfaces: *computer use is off: this run needs explicit permission (--allow-computer on the command line, or allow_computer: true on POST /runs)*; API 403 `computer_not_allowed`, CLI exit 2, **8/8 tools refused, 0 backend calls**. Enabled: `run_01M9TV9WR0DF8MBW17SG8JTPKZ` succeeded in 1.94 s, one `mouse.click` with a `requested`/`completed` pair, target `P36 run target`, point `(0.265, 0.388)`, handler fired at `(509, 418)`, two captures (each `computer.capture` now records `left=0, top=0, width=1920, height=1080` and maps back to `(509,418)`), `computer.finish{reason: done}`. `live_permission.json`, `live_run.json`, `run_overlay.png` |
| 36 | The dashboard's computer tab shows the actions and their targets | `python renders/HOME-412/harness/live_dashboard.py` (throwaway stub API, real Chromium via Playwright, fresh page at `/#<run_id>`) | pass — `run_01M9TTNGAK90DKWRZ9FTZXNZEZ`: `#computer-view` visible, four rows: `click Save button (0.82, 0.12)`, `click Search field (0.35, 0.08)`, `type Search field`, `key`; budget `4 of 12 actions used · 8 left`; stop *The model said the task was finished.*; latest capture renders at 1280x720; the driving banner is gone after the terminal event. `dashboard_computer.png`, `live_dashboard.json` |

The two overlay honesty properties (the root is click-through and never keeps
the foreground, so the next observation does not read the overlay) are also a
test, but it opens a real full-screen window: it is **opt-in** and skipped by a
plain `pytest` run. Run it deliberately with
`MAS_LIVE_DESKTOP=1 python -m pytest tests_v2/test_overlay_live.py -q`; it also
skips off Windows or with no interactive session.

## Build progress, the page on its own, and a brief the format cannot deliver (2026-12-15, phase 40)

Walked on this PC with the checkout's own code (`PYTHONPATH` to the worktree,
never the editable install; a script run from `~/.capy/work` otherwise imports
`C:\Users\rishi\multi-agent-system`). The live and popup rows used a throwaway
stub API on `127.0.0.1:8897` and real Chromium; the design row used the
scripted provider and Rishi's real build run read-only. `base` is `2d86aaa9`.

| # | What is checked | How | 2026-12-15 |
| --- | --- | --- | --- |
| 37 | A live build tab shows each file and its section progress before the run ends | `python renders/P40/harness/live_progress.py` (stub API, brief `Write a slow docs page about live progress. [slow]`, open the tab while running) | pass — `run_01M9X0JTG9QWPTR98F25BYZJKZ`: at the first section, `.build__progress-text` read `1 of 3 sections written · Overview`, the Files card listed `sections/overview.html`, the artifact row was hidden, and the tab dot was `running`; at assembly the card held 4 rows (3 sections + `page.html`). At base the same live probe showed the Files card empty (`No file has been written yet.`) until the terminal event and there was no progress strip. `renders/P40/live-tab.png`, `finished-tab.png` |
| 38 | The built page opens outside the dashboard, with its path shown and copyable | same tab: click *Open in a new tab*, then *Copy path* | pass — the popup's `<h1>` is `Write a docs page about live build progress.` with 3 `section[data-section]` (the compiled design's perspective was measured on the `[design]` run in row 39); the link is `target="_blank"` at `/runs/<id>/artifacts/page.html`; `.build__path` showed `C:\Users\rishi\.capy\work\p40-probe2\builds\<run>\page.html` and the clipboard equalled it. At base there was no open link, path or copy action — only the iframe and Download. `renders/P40/opened-page.png` |
| 39 | A requested 3D-scrolling page gets the compiled layout, and an ask the format cannot deliver is named | `python renders/P40/harness/design_and_unmet.py` (scripted `[design]`, scripted `[unmet]`, then `render_page` over his real 7 JARVIS fragments) | pass — design run `run_01M9X12P3XCVQN59MZ1FGBWAD9`: `<body class="page page--layout-scrollytelling page--theme-dark page--accent-cyan">`, `perspective: 1100px`, `animation-timeline: view()`, a reduced-motion reset, 6/6 checks. In Chromium, a mid-page section's computed transform was `matrix3d(...)` (3° X, -90 px Z) at the top and identity once in view, and `reduced_motion=reduce` returned `none`. Unmet run `run_01M9X12PXFZ5671CP966X4EB1N`: `succeeded` and `degraded`, cause `build_brief_unmet` label *the page does not deliver: interactive 3D controls*, the note, and the tab's `Not produced` block. His real run's 7 sections re-render to **14,428 bytes** (from 13,066) with `perspective: 1100px`, 1440-wide, `scrollWidth == innerWidth`. At base the plan had no design or unmet field and the page was a fixed serif article. `renders/P40/jarvis-3d-top.png`, `jarvis-3d-full.png`, `jarvis-3d-mid.png` |
| 40 | The real planner picks the 3D layout and does not invent unmet asks | `python renders/P40/harness/plan_only.py` with the gateway key sourced (one plan call, no sections) | pass on the follow-up branch `p40/build-unmet-literal` — `run_01M9X2D0DWEZ0A1AVDQ23QT9RM`: `design = scrollytelling/dark/cyan`, 6 content sections, `unmet = []`, `degraded = false`. The first live attempt `run_01M9X1Y4R3Q84FWW06R9ZJZXMJ` had chosen the same design but also listed *"3D scrolling page"* and an inferred *"spoken voice or audio clips"* as unmet; the follow-up prompt requires a literal phrase from the brief and drops asks the chosen layout already delivers. (The same run then failed at `draft_sections` on gateway write timeouts, not on this change.) |

## What is still unexercised by hand

- A second physical screen, and any DPI scaling other than 100%. The mapping is
  tested with a fake virtual rectangle; the live walk had one 1920x1080 screen at
  100%. A mixed-DPI layout is the smallest change a future phase would need to
  test (Tk and Win32 can disagree on logical vs physical pixels).
- Speech was spoken once through this PC's output device. The audio was not
  captured back and transcribed, so "audible" is a measured playback duration,
  not a recording.
- A prune racing a live run. The prune protects claim-cited objects and recent
  captures, not a capture an in-flight run is about to reuse.

## The dashboard shell: home, settings and delete (2026-12-15, phase 37)

Walked on a throwaway store under `C:/Users/rishi/.capy/work/p37-walk/run4`
with the checkout's own code (`PYTHONPATH` to the worktree), a throwaway API on
`127.0.0.1:8791`, and `MAS_PROVIDER=stub` with `MAS_STUB__DELAY_S=0.25` so a live
run stayed live long enough to watch. The browser half is
`e2e_v2/test_dashboard.py`; all run ids below are real rows in that store.

| # | What is checked | How | 2026-12-15 |
| --- | --- | --- | --- |
| 37 | Home is the landing view and answers "what is going on" | open `/` with nothing selected | pass — `#home` visible on load, Gateway card `scripted provider · queue 0 of 2 · version 2.0.0 · ok`, composer above it. A run started from the API appeared without a reload: live card `running · reading sources`, `0 sources read · 0 claims so far`, `worker is on run_01M9X18YACRZ7Y010CHNY08QFC`; after it finished, Last runs held `run_01M9X197HVHENG5W1064QMBZZH` (`finished · 2.5s · 4 claims · 3 sources`), and the saved card held `★ P37 walk answer`. Clicking the live row opened the run; the Home link and logo returned to the same home view. |
| 38 | Delete from the open run and from the rail, with a confirmation naming what goes | open `#run_01M9X1928A4W5K4V76M8MEFH94`, click *Delete this run*; then delete the saved `run_01M9X18YACRZ7Y010CHNY08QFC` from the rail | pass — open confirmation named the question *How did Acme's cloud business perform in 2021?* and the run id, then `DELETE /runs/run_01M9X1928A4W5K4V76M8MEFH94`; the rail row vanished without a reload and `GET /runs/<id>` answered 404. The saved confirmation said **"forgets its saved name"**, and `GET /runs/run_01M9X18YACRZ7Y010CHNY08QFC` answered 404 after it; the URL of the deleted open run landed on home with *"Run run_01M9X1928A4W5K4V76M8MEFH94 is gone: its state row, trace and ledger were deleted. This is the home view."* |
| 39 | Settings shows the effective values, the file and the environment overrides; a save persists where the CLI reads it | click *Settings*, uncheck *reuse captured pages*, *Save settings*; then run `load_settings(env_file=<file>, environ={})` in a second process; set `MAS_CACHE__MAX_AGE_S=123` and try to change it | pass — panel named `C:\Users\rishi\.capy\work\p37-walk\run4\.env`; the save wrote `MAS_CACHE__ENABLED='false'` (with defaults, concurrency, computer and role chains beside it); a second process using the CLI's loader printed `False research 4`, so the CLI sees the change. With `MAS_CACHE__MAX_AGE_S` in the process environment the panel listed it and the API refused the edit with 422 `env_override`: *"MAS_CACHE__MAX_AGE_S is set in this process's environment; the environment wins over the settings file, so unset it before changing this value here"*. |
| 40 | Delete removes the run's own records and never a captured object | `tests_v2/test_delete_run.py`; `tests_v2/test_settings_api.py` | pass — 4 delete tests and 4 settings tests: state row, node history, saved name, trace directory and ledger file are gone; `SnapshotStore.get(sha256)` still reads the captured page; a live run is 409 `run_active`; missing is 404; defaults reach the next `manager.submit`; a bad value writes no file. Dashboard suite: 14/14 browser tests, including home with a live run, panel save, and both delete paths. |
