# The product path — a checklist to re-run

What a person does with this product, in order, with the command or HTTP call
behind each step. Run it on a **throwaway copy** of a real `.mas`, never the live
one, and never with the live server's port. Written 2026-12-13 against `main`
`3e0805f4`; the run ids below are from that day's copy.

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


## What is still unexercised by hand

- A real PyAutoGUI click, the Tk cursor overlay, and a multi-monitor change.
  Stub mode's fake backend covers the run, but no test here moves the mouse.
- SAPI speech through a speaker (the WAV was generated and transcribed, not
  listened to).
- A prune racing a live run. The prune protects claim-cited objects and recent
  captures, not a capture an in-flight run is about to reuse.
