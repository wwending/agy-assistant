# agy-assistant

[![CI](https://github.com/wwending/agy-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/wwending/agy-assistant/actions/workflows/ci.yml)

A self-hosted **24/7 Personal AI Assistant & WeChat Article Knowledge Base** powered by the Antigravity (`agy`) CLI on Linux. It supports Telegram and native QQ Official Bot v2, with a private Web UI and a Channel interface for future adapters such as Feishu and WeChat Work (WeCom).

## What It Does

1. **Multi-Channel Assistant and Plugin Engine**
   - The native QQ adapter uses `AssistantRouter`. Telegram keeps its existing message routing and shares the same `PluginManager` for commands and message hooks. Plugins load from `plugins/` and the `agy_assistant.plugins` entry-point group.
   - Send a standalone article URL to **Capture** it. The service localizes images, archives Markdown (`data/articles/<id>/article.md`), and queues background **Enrichment**. Use `/note <text>` to attach an **Annotation**.
   - Chat in independent **Sessions** keyed by Channel and destination. Telegram supports typing indicators, streaming draft edits, and enriched context for article-card replies. QQ sends the final reply as plain text and defangs outbound URLs by default.
2. **OS-Isolated Persistent Workspace (`/home/assistant/agy`)**
   - Runs the Assistant under a dedicated non-root Linux user (`assistant`), with `--sandbox` enabled by default for interactive turns, stripped host secrets, deterministic `PreToolUse` hooks, and a `SessionStart` hook that injects Beijing time (`Asia/Shanghai`) and recent **Daily Logs**.
   - Sessions share evergreen **Memory** (`MEMORY.md`), append-only **Daily Logs** (`memory/YYYY-MM-DD.md`), and a single **Knowledge Base**. Workspace **Skills** describe workflows the Assistant can follow using tools such as MCP.
3. **Model Tiering & Auto-Compaction**
   - Default interactive chat: `gemini-4-neon-medium`
   - On-demand deep reasoning (`/deep`, `/model neon-high`, or explicit trigger phrases): `gemini-4-neon-high`
   - Background Enrichment, scheduled **Proactive Jobs**, and `/compact`: `gemini-3.8-flash-medium`
   - Automatic headless `/compact` when session input tokens cross `AGY_COMPACT_TOKEN_THRESHOLD` (default `80000`).
4. **SQLite-Persisted Proactive Jobs & Local MCP**
   - Built-in scheduler supporting one-shot reminders (`once`) and daily/weekly/5-field cron schedules (`Asia/Shanghai`), seeded with `morning-brief` (`08:30`) and `nightly-memory-distill` (`23:45`), plus `HEARTBEAT_OK` silent suppression.
   - Each **Proactive Job** targets one Session Key (`target_session_key`). If delivery to a non-Telegram target fails, the app tries the first valid configured Telegram destination once, when available.
   - Exposes two Streamable HTTP MCP endpoints with clean static Bearer auth:
     - `/mcp` (`wechat-kb`): `list_official_accounts`, `search_articles`, `get_article`, `list_unenriched`, `update_article_metadata`, `add_annotation`
     - `/mcp/scheduler` (`agy-scheduler`): `list_scheduled_jobs`, `create_reminder`, `create_recurring_job`, `delete_scheduled_job`
5. **Private Web UI & Permanent Markdown Archive**
   - Password-protected Web UI (`FastAPI` + `Jinja2`) with **Official Account** grouping, **Re-capture** resonance counting (`capture_count`), Chinese-friendly SQLite FTS5 search (`trigram` + short-query fallback), and offline image preservation.

## Architecture

```text
FastAPI service (app/main.py)
  Channel
    TelegramChannel -> TelegramBot -----+
    QQChannel -------> AssistantRouter -+-> Plugin Engine (PluginManager)
                       ^                   plugins/ + agy_assistant.plugins entry points
    Future adapters ---+                           |
    (Feishu, WeChat Work)                          v  when propagation continues
                                         Built-in commands, Capture, and chat
                                           |   |
                                           |   +-> AgyRunner -> isolated agy CLI
                                           |         Separate Sessions by session_key
                                           |         Shared workspace: Memory, Daily Logs, Skills
                                           |         MCP: wechat-kb and agy-scheduler (local HTTP)
                                           v
    Web UI and Capture API ------------> Shared Knowledge Base (SQLite + Markdown + Enrichment)

  ProactiveScheduler -> ChannelRegistry -> target_session_key
                                        -> Telegram fallback on primary failure only
```

See [the multi-Channel architecture decision](docs/adr/0007-multi-channel-plugin-architecture.md), [the glossary](GLOSSARY.md), and [the contribution guide](CONTRIBUTING.md).

## Quick Start (Local Development)

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

cp .env.example .env
# Edit .env with your own WEB_PASSWORD, SESSION_SECRET, MCP_BEARER_TOKEN,
# TELEGRAM_BOT_TOKEN, ALLOWED_TELEGRAM_USER_IDS, PUBLIC_BASE_URL, and ASSISTANT_NAME

uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Run the quality gates from the repository root:

```bash
ruff check .
ruff format --check .
mypy app
mypy --platform linux app
mypy plugins
pytest -v --cov=app --cov-report=term-missing
```

### QQ Official Bot v2

Create a QQ bot, enable WebSocket events, and set `QQ_BOT_APP_ID`, `QQ_BOT_APP_SECRET`, and `ALLOWED_QQ_USER_OPENIDS` in `.env`. Restart the service and send `/help` from an allowlisted direct chat. See [the QQ setup guide](docs/qq-bot-setup.md) for sandbox, group chat, link, and proactive delivery settings.

### Plugins and Extensions

Send `/ping` from an authorized chat to try the built-in `example_ping` Plugin. See [the Plugin and Channel developer guide](docs/plugin-dev.md) for local discovery, third-party packaging, and new Channel adapters.

## Server Deployment (Debian/Ubuntu + systemd + Caddy)

1. Install Antigravity CLI (`agy`) on the host and deploy this repository to `/opt/wechat-article-kb` (or your preferred `APP_DIR`) with a virtualenv at `/opt/wechat-article-kb/.venv`.
2. Create `/opt/wechat-article-kb/.env` from `.env.example` (chmod `0600`) and set your secrets, `PUBLIC_BASE_URL`, and `ASSISTANT_NAME`.
3. **(Optional) Personalize via Private Overlay**: Place your personal `GEMINI.md`, `MEMORY.md`, or custom `skills/` inside `private_overlay/` (gitignored — see [ADR-0006](docs/adr/0006-separate-public-workspace-template-from-private-overlay.md)).
4. Bootstrap the isolated `assistant` user, `/usr/local/bin/agy`, hooks, settings, and local MCP config:
   ```bash
   sudo bash /opt/wechat-article-kb/deploy/setup_assistant_host.sh
   ```
5. Complete the one-time Google OAuth login as the `assistant` user:
   ```bash
   su - assistant -c "HTTP_PROXY=http://127.0.0.1:7890 HTTPS_PROXY=http://127.0.0.1:7890 NO_PROXY=localhost,127.0.0.1 agy acp --login"
   ```
6. Install the systemd unit and Caddy reverse proxy:
   ```bash
   PUBLIC_DOMAIN=kb.example.com sudo -E bash /opt/wechat-article-kb/deploy/enable_host_services.sh
   ```

## Telegram Bot Commands

| Command | Description |
| --- | --- |
| `/new` | Start a new **Session** (long-term `MEMORY.md` is preserved) |
| `/ping` | Reply with the current Channel and local handler latency (`example_ping` Plugin) |
| `/compact [note]` | Manually compact the active conversation context |
| `/model [alias\|reset]` | Inspect or switch active model (`neon-med`, `neon-high`, `flash`, `reset`) |
| `/deep <prompt>` | Force `gemini-4-neon-high` for a single turn |
| `/stop` | Interrupt an in-flight assistant reply |
| `/jobs` | View, pause/resume, run now, or delete **Proactive Jobs** |
| `/note <text>` | Quietly attach an **Annotation** to a replied or recent article |
| `/recent`, `/accounts`, `/search <q>` | Browse and search your **Knowledge Base** |
| `/reenrich` | Reply to an article card to re-run **Enrichment** |
| `/status`, `/resume [n]` | Inspect KB, assistant, and background batch import status |

## Security Model

- **OS User Isolation**: `agy` runs strictly as non-root `assistant`, never as `root`.
- **Environment Sanitization**: Before spawning `agy`, the app strips `TELEGRAM_BOT_TOKEN`, `WEB_PASSWORD`, `SESSION_SECRET`, `MCP_BEARER_TOKEN`, `QQ_BOT_APP_ID`, `QQ_BOT_APP_SECRET`, and variables matching `*_BOT_SECRET` or `*_APP_SECRET` (case-insensitive). Loopback `NO_PROXY=localhost,127.0.0.1,::1` keeps local MCP traffic off outbound proxies.
- **Defense in Depth**: Combines `agy --sandbox`, `~/.gemini/antigravity-cli/settings.json` allow/deny rules (`0600`), and a deterministic `PreToolUse` hook blocking secret files, privilege escalation, network exfiltration commands, and hook self-modification.
- **Public / Private Separation**: `private_overlay/`, `.env*`, `data/`, and exported JSON files are permanently gitignored.

## License

[MIT](LICENSE)
