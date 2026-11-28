---
status: accepted
---

# Adopt Native Multi-Channel Ports and Adapters with Single-Target Proactive Routing

We evolve `agy-assistant` from the monolithic `app/telegram_bot.py` into native Ports & Adapters for Telegram, upcoming QQ Official Bot v2, and future Feishu and WeChat support. A Channel handles the messaging transport, a Plugin adds in-process host middleware, commands, or lifecycle hooks, MCP exposes out-of-process tools to `agy`, and a Skill provides prompt and workflow instructions inside the workspace. Each Channel has independent Sessions addressed by a channel-scoped `session_key`, while persistent Memory, Daily Logs, and the Knowledge Base are shared. A Proactive Job delivers to its originating `target_session_key`. An explicitly configured Telegram fallback is attempted only after primary delivery fails, and jobs never broadcast to multiple destinations.

## Considered Options

- **AstrBot Bridge Plugin**: Reuses platform connectivity but makes Assistant routing and deployment depend on a separate host.
- **OpenAI-Compatible Provider Wrapper**: Exposes conversational generation through a common API but leaves Capture, deterministic commands, and proactive delivery to each integration.
- **Copy-Paste Per-Platform Bots**: Ships the first adapter quickly but duplicates routing, command behavior, and capability handling.
- **Broadcast Proactive Jobs to All Channels**: Maximizes visibility but duplicates notifications and can expose a job outside its originating destination.
- **Native Multi-Channel Ports & Adapters + 4-Layer Extension Model + Single-Target Proactive Routing (Chosen)**: Centralizes Assistant behavior, gives extensions defined boundaries, and preserves the destination of each Proactive Job.

## Consequences

- `ChannelCapabilities` drives graceful degradation through final-only replies for transports without streaming edits, URL defanging when `allows_plain_urls=False`, and chunking by `max_message_len`.
- The zero-downtime SQLite migration backfills `chat_sessions.session_key` and `proactive_jobs.target_session_key` from legacy Telegram chat IDs while preserving backward compatibility.
- The host discovers in-process Plugins from the local `plugins/` directory and through `importlib.metadata.entry_points(group="agy_assistant.plugins")`, isolating discovery and hook failures.
- All Channel adapters keep Telegram, QQ, and other platform credentials out of child `agy` process environments.
