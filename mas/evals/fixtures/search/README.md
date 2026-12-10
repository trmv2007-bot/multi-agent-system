# Search fixtures

Real saved pages, not hand-written snippets. The parser tests and the offline
`search` eval suite read these files through `httpx.MockTransport`, so a run of
either never reaches the network.

| File | What it is | Provenance |
| --- | --- | --- |
| `duckduckgo_html_results.html` | a DuckDuckGo HTML results page for `US battery electric vehicle sales 2024` (10 organic results) | captured from `html.duckduckgo.com/html/` on My_Pc, 2026-12-10 |
| `duckduckgo_lite_results.html` | the same query on the `lite` endpoint (10 results) | captured from `lite.duckduckgo.com/lite/` on My_Pc, 2026-12-10 |
| `duckduckgo_html_challenge.html` | DuckDuckGo's anomaly page (`202`, `anomaly-modal`) | captured with a bot user agent on My_Pc, 2026-12-10 |
| `duckduckgo_lite_challenge.html` | the same anomaly page from the `lite` endpoint | captured on My_Pc, 2026-12-10 |
| `duckduckgo_html_no_results.html` | a valid zero-result page (`result--no-result`, "No results found") | reused verbatim from `tingly-dev/tingly-box`, `internal/webtools/duckduckgo/testdata/no_results.html` (MPL-2.0), which saved a real DuckDuckGo response |
| `mojeek_results.html` | a Mojeek results page for `rust async runtime` (10 rows) | reused verbatim from `agent-sh/tools`, `crates/websearch/tests/fixtures/mojeek.html` (MIT), which saved a real response |
| `mojeek_challenge.html` | Mojeek's ALTCHA challenge page (`<title>Captcha</title>`, `captcha-wrap`) | captured from `www.mojeek.com/search` on My_Pc, 2026-12-10 |

The challenge fixtures are kept byte-for-byte so the detection is tested against
what the engines actually sent, not against a description of it. The two reused
fixtures are unchanged copies of real captured pages; their repositories and
licences are named above so the provenance survives a file move.
