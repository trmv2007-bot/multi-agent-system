# ADR 0004 — Delete A2A, demote MCP to an optional adapter

Status: accepted, 2026-12-05. Removes the v1 servers.

## Context

v1 shipped two integration servers:

- an **A2A** server (`src/a2a/`), which published an agent card and accepted
  remote tasks over HTTP;
- an **MCP** server (`src/mcp/`, `run_mcp.py`), which exposed research, team,
  search, fetch, GitHub search and time as MCP tools over stdio and HTTP.

Both were built before there was a consumer. In v1 they had tests of their own
plumbing, but nothing in v2 imports them, no v2 test or eval starts them, and
the product's integration surface is now the HTTP API on `127.0.0.1:8766` with
its SSE stream and its claim/evidence routes. An MCP server that wraps a
different, older engine is not an integration for v2; it is a second product.

The A2A protocol also carried a security shape that v2 no longer wants to
maintain: a server that runs agents on request, with a bind that had to be
loopback-only or token-gated, duplicating the API's own rule.

## Decision

1. **A2A is deleted.** There is no A2A server, no agent card and no `a2a-sdk`
   dependency in 2.0.0. A remote caller uses the HTTP API, which has one
   documented auth model (loopback-only, or a bearer token before a non-loopback
   bind can start).
2. **MCP is demoted to an optional adapter, and no adapter ships in 2.0.0.**
   MCP is removed from the core dependencies. The package does not describe,
   start or advertise an MCP server. If an MCP client is needed later, the
   adapter belongs outside `mas/`: a thin MCP server that calls the HTTP API
   (`POST /runs`, `GET /runs/{id}`, `GET /runs/{id}/stream`) and returns the
   answer with its claims and sources. `MCP.md` states this and does not
   describe a server that is not in the tree.
3. **The integration contract is the API plus the trace.** A caller that wants
   the evidence gets the same records the dashboard uses; it does not get a
   second, partial view through a tool wrapper.

## Consequences

- **Good:** two fewer servers, two fewer dependency trees (`a2a-sdk`, `mcp` and
  their transitive packages), and one auth model. Nothing in the installed
  package opens a port that the API does not own. The deleted code cannot rot.
- **Cost:** an MCP-native client cannot call this system out of the box. The
  replacement is a small adapter over HTTP, or the CLI; both are documented.
  Anyone still running v1's `multi-agent-mcp` must pin v1 or write the adapter.
- **No protocol compatibility promise:** v2 is a major version. A2A and MCP
  were v1 surfaces and are not part of the 2.0 contract.

## Alternatives considered

- Keep the MCP server as an optional extra (`pip install -e ".[mcp]"`):
  rejected for 2.0.0 because it would have to be re-pointed at the v2 engine
  and tested against it; shipping an untested adapter is worse than shipping
  none.
- Keep A2A behind a flag: rejected. It has no consumer, and a flag does not
  make an unmaintained protocol safe.
