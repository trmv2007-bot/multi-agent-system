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

## What is still unexercised by hand

- A real PyAutoGUI click, the Tk cursor overlay, and a multi-monitor change.
  Stub mode's fake backend covers the run, but no test here moves the mouse.
- SAPI speech through a speaker (the WAV was generated and transcribed, not
  listened to).
- A prune racing a live run. The prune protects claim-cited objects and recent
  captures, not a capture an in-flight run is about to reuse.
