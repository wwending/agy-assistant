---
status: superseded by ADR-0005
---

# Reuse Host-Installed Codex CLI for Automated Enrichment Instead of Paid LLM APIs

The user already runs an authenticated `codex-cli` (`0.162.0`) on `server-122` and does not want to configure or pay for separate LLM API keys for this bot. Background enrichment workers will therefore invoke the host's `codex` CLI in non-interactive mode (serialized via a lightweight job queue) after each Capture, while keeping rigid programmatic classification minimal and imposing no artificial count caps on generated takeaways or tags.

## Considered Options

- **Direct LLM HTTP API (OpenAI / Anthropic / DeepSeek SDK)**: Simpler to containerize, but introduces separate API key management and per-token billing the user explicitly wants to avoid.
- **Manual/On-Demand Enrichment via MCP Only**: Zero background runtime dependency, but loses the immediate "personal bot" feedback loop right after capturing an article from mobile.
- **Host Codex CLI Worker with Free-Form Depth (Chosen)**: Delivers an autonomous personal-bot experience at zero marginal API cost, lets the agent adapt summary/takeaway/tag granularity to each article's actual depth (passing existing tags only as soft reference), and preserves full original Markdown on disk so Codex/AGY can re-classify or synthesize later.

## Consequences

- The service runs with access to the host `/root/.local/bin/codex` binary and `/root/.codex` auth state (e.g., as a lightweight host `systemd` service on `server-122`).
- Capture must succeed and persist the immutable full Markdown + localized images immediately before enrichment runs; if `codex` ever fails or expires, the Article remains safely archived in an `unenriched` state for retry or MCP enrichment.
