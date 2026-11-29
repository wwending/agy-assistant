---
status: accepted
---

# Unify Article Enrichment on Host `agy` CLI After Cancelling Codex Subscription

The user cancelled their Codex subscription and wants both the Personal Assistant and Knowledge Base Article Enrichment unified under their Antigravity (`agy` CLI `1.5.18`) account. We replace the `codex exec` enrichment runner with `agy -p --json-schema <schema> --output-format json --model gemini-3.8-flash-medium` (still keeping no artificial count caps on takeaways or tags and zero extra paid LLM API keys).

## Considered Options

- **Keep Codex CLI for Article Enrichment**: No longer viable after the Codex subscription ends.
- **Separate Paid LLM API Key**: Violates the user's zero-extra-API-billing preference.
- **Unified `agy` CLI (`gemini-3.8-flash-medium`) for Enrichment (Chosen)**: Reuses the user's active Antigravity account, uses fast/quota-efficient `gemini-3.8-flash-medium` for routine article distillation, and shares the same proxy and auth infrastructure as the Personal Assistant.

## Consequences

- `app/enricher.py` invokes `agy -p --json-schema ... --output-format json --disable-slash-commands --model gemini-3.8-flash-medium` (with `AGY_CLI_DISABLE_AUTO_UPDATE=true` and `HTTP_PROXY`/`HTTPS_PROXY=http://127.0.0.1:7890`, `NO_PROXY=localhost,127.0.0.1,::1`).
- The prompt supplies the full Article Markdown over stdin and forbids tools, MCP, shell commands, and reads of local files, `schema.json`, or `/media/...` links.
- Session-only `--settings` denies commands, URL access, and MCP, blocks reads and writes under `/root/`, `/etc/`, `/app/`, `/home/`, and `/proc/`, and blocks writes to `.agents/`, `settings.json`, and `schema.json`. The `PreToolUse` hook resolves file paths and enforces the session allowlist of read-only access to `schema.json` and read/write access to `work/`.
- On POSIX, the temporary session root is `0o755` and `work/` is `0o700`. When dropping privileges, the session root stays owned by `root` and only `work/` is assigned to `assistant`.
- Both interactive Assistant turns and Article Enrichment run under the same `assistant` user's `agy` auth state, serialized cleanly so VPS memory stays well within 3.8 GiB.
