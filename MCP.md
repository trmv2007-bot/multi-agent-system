# MCP — there is no MCP server in 2.0

v1 shipped an MCP server (`src/mcp/`, launched by `run_mcp.py` or the
`multi-agent-mcp` console script). It exposed `research_report`, `team_task`,
`web_search`, `fetch_url`, `search_github` and `get_current_time` over stdio and
HTTP.

**v1 is deleted in 2.0.0, and v2 has no MCP adapter.** `grep -rn "mcp" mas/`
returns nothing: no server, no client, no dependency, no console script. There
is nothing in this repository to point Claude Desktop, Claude Code or another
MCP client at.

## Why it was removed

- **No consumer.** Nothing in v2 imports the v1 server, and no v2 test or eval
  starts it. The v1 server wrapped the v1 engine; keeping it would mean
  maintaining a second engine behind a second protocol.
- **No tests that mean anything here.** v1 tested its own plumbing. v2's
  integration surface is the HTTP API, and that is what the tests and browser
  suite exercise.
- **One auth model.** The API is loopback-only by default and requires a bearer
  token before it will bind to a non-loopback host. An MCP server would repeat
  that rule or weaken it.

The decision is recorded in [docs/adr/0004-delete-a2a-demote-mcp.md](adr/0004-delete-a2a-demote-mcp.md).

## What to use instead

The integration surface is the API `mas-api` serves on `127.0.0.1:8766`:

| Call | What it gives you |
| --- | --- |
| `POST /runs` | `{"question": "..."}` starts a research run; `{"mode": "build", "brief": "..."}` a build; `{"mode": "computer", "task": "...", "allow_computer": true}` a computer run. 202 with the run row. |
| `GET /runs/{run_id}` | status, mode, timings, counters |
| `GET /runs/{run_id}/stream` | SSE: `id:` is the event `seq`, `event:` is the kind, `data:` is the full event JSON |
| `GET /runs/{run_id}/claims` | every claim with its verdict history, quote and offset |
| `GET /runs/{run_id}/sources/{source_id}` | the captured snapshot and its metadata |
| `GET /runs/{run_id}/trace` | the whole event log |
| `POST /runs/{run_id}/claims/{claim_id}/challenge` | append a post-run verdict version |

The CLI is the other path: `mas run "question"` prints the same evidence table
and answer without a server.

## If you want MCP anyway

Write the adapter **outside** `mas/`, as a thin MCP server that calls the HTTP
API. It should:

1. `POST /runs` with the question and return the run id immediately;
2. follow `GET /runs/{id}/stream` (or poll `GET /runs/{id}`) until a terminal
   event, then read `GET /runs/{id}` for the answer and `GET /runs/{id}/claims`
   for the evidence;
3. return `{answer, claims, sources, run_id}` — not a prose summary that drops
   the claim IDs, because the IDs are what make the answer checkable;
4. never re-implement research, validation or the writer, and never talk to the
   gateway itself. Two engines would drift.

That adapter does not exist in this repository today. The v1 MCP server is not
it, and is gone.
