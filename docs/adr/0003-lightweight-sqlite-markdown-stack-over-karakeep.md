---
status: accepted
---

# Build a Lightweight SQLite + Markdown + FastMCP Service Instead of Customizing Karakeep

`server-122` has 3.8 GiB total RAM (2.6 GiB available) and already hosts Blinko and PostgreSQL. Rather than deploying Karakeep + Meilisearch + headless Chrome (which consumes 1–1.5 GiB+ RAM, exposes 29 MCP tools that bloat coding-agent context, and requires workarounds for first-class Official Account grouping, Re-capture resonance counts, and host Codex CLI write-back), we will build a lightweight integrated Python service backed by SQLite FTS5 and standard local Markdown + image files.

## Considered Options

- **Karakeep + Custom WeChat Bridge + Custom MCP Wrapper**: Mature web/mobile reader UI and Meilisearch CJK search out of the box, but heavy memory footprint on a 3.8 GiB VPS and poor native fit for Official Account grouping, Re-capture weighting, and host Codex CLI integration.
- **Readeck + Bridge + Community MCP**: Lighter Go binary, but thin MCP write-back capabilities and still lacks native WeChat Official Account / Re-capture modeling.
- **Lightweight FastAPI + SQLite FTS5 + Markdown/Images + Built-in Web UI & 6-Tool Streamable HTTP MCP (Chosen)**: ~100–150 MiB idle RAM, zero vendor lock-in (transparent `Markdown + images/` on disk), native domain modeling (`Official Account`, `Re-capture` count, `Annotation`), and a compact 6-tool Streamable HTTP MCP (`/mcp`) tailored for Codex CLI and Antigravity.

## Consequences

- Article extraction still reuses proven open-source patterns (fast HTTP HTML parsing first, falling back to stealth headless browser only on `wappoc_appmsgcaptcha`), keeping idle memory minimal.
- SQLite FTS5 must use a CJK-capable indexing strategy (`trigram` tokenizer or Chinese segmentation) so Chinese full-text queries match accurately without Meilisearch.
- The Streamable HTTP `/mcp` endpoint uses clean static Bearer Token auth without OAuth `WWW-Authenticate` discovery headers to avoid Antigravity HTTP client auth-handshake conflicts.
