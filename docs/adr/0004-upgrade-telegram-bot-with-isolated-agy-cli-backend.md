---
status: accepted
---

# Extend the Unified Telegram Bot with an Isolated Non-Root `agy` CLI Backend (`stream-json`)

We evolve the existing `<your-telegram-bot>` into a unified Personal Assistant rather than running a second bot, routing URLs to fast Knowledge Base Capture, `/note` to quiet Article Annotations, and free-form messages or article-card replies to `agy` CLI (`1.5.18`) running under a dedicated non-root Linux user (`assistant`) in `/home/assistant/agy`. We invoke `agy -p --conversation <id> --output-format stream-json` per turn instead of keeping a resident `agy acp` process running.

## Considered Options

- **Separate Telegram Bot for Assistant**: Keeps article bookmarking and chat completely separate, but splits mobile ergonomics across two chats and weakens "reply to an article card to discuss it" workflows.
- **Run `agy` as `root` with `--sandbox` only**: Avoids a one-time OAuth login for a second user, but leaves host secrets (`/opt/wechat-article-kb/.env`, Docker/Postgres) exposed if Linux sandbox degrades or a `command(...)` allow rule executes outside sandbox.
- **Persistent `agy acp` stdio daemon**: Enables interactive `session/request_permission` buttons, but holds 150–400 MiB RAM resident 24/7 on a 3.8 GiB VPS and restricts custom clients to Gemini-only models.
- **Unified Bot + Non-Root `assistant` User (`/home/assistant/agy`) + Per-Turn `agy -p --output-format stream-json` (Chosen)**: Zero idle RAM between turns, full model tiering (`gemini-4-neon-medium` default chat, `gemini-4-neon-high` for complex tasks, `gemini-3.8-flash-medium` for proactive jobs & memory distillation), headless `/compact` support, and hard OS-level isolation.

## Consequences

- Pure URL messages archive immediately without invoking interactive chat; `/note <text>` binds quiet Annotations; free-form text and replies to Article cards route to the Assistant (injecting the replied Article's metadata/ID when replying to a card).
- The bridge enforces a per-chat `asyncio.Lock` and global concurrency semaphore so interactive turns, Article Enrichment, and Proactive Jobs never corrupt the same `conversation_id` or exceed VPS RAM.
- Child `agy` processes run as `assistant` in `/home/assistant/agy` with `TELEGRAM_BOT_TOKEN` stripped, `AGY_CLI_DISABLE_AUTO_UPDATE=true`, `HTTP_PROXY`/`HTTPS_PROXY=http://127.0.0.1:7890`, and `NO_PROXY=localhost,127.0.0.1,::1`.
- Proactive Jobs are persisted in SQLite inside the bot daemon (exposed to `agy` via a narrow local MCP server) rather than relying on Antigravity's desktop-only `/automation` or ephemeral `/schedule`.
