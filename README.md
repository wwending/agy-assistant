# agy-assistant

A self-hosted **24/7 Personal AI Assistant & WeChat Article Knowledge Base** powered by the Antigravity (`agy`) CLI on a Linux server, unified behind a single Telegram Bot and a private Web UI.

## What It Does

1. **Unified Telegram Bot (Smart Routing)**
   - **Pure article URL** → Instantly scrapes, localizes images, archives permanent Markdown (`data/articles/<id>/article.md`), and queues background **Enrichment** via `agy` CLI (`gemini-3.8-flash-medium`).
   - **`/note <text>`** → Quietly attaches an **Annotation** to the replied article card (or most recently captured article).
   - **Free-form text, photos/documents, URL + commentary, or replying to an article card** → Streams directly to your isolated **Assistant** backed by `agy --output-format stream-json`, with live typing indicators, throttled draft edits, and automatic article context injection.
2. **OS-Isolated Persistent Workspace (`/home/assistant/agy`)**
   - Runs every `agy` turn under a dedicated non-root Linux user (`assistant`) with `--sandbox`, stripped host secrets (`TELEGRAM_BOT_TOKEN`, `WEB_PASSWORD`, `SESSION_SECRET`, `MCP_BEARER_TOKEN`), deterministic `PreToolUse` security hooks, and a `SessionStart` hook injecting Beijing time (`Asia/Shanghai`) and recent **Daily Logs**.
   - Maintains evergreen **Memory** (`MEMORY.md`) alongside append-only **Daily Logs** (`memory/YYYY-MM-DD.md`).
3. **Model Tiering & Auto-Compaction**
   - Default interactive chat: `gemini-4-neon-medium`
   - On-demand deep reasoning (`/deep`, `/model neon-high`, or explicit trigger phrases): `gemini-4-neon-high`
   - Background Enrichment, scheduled **Proactive Jobs**, and `/compact`: `gemini-3.8-flash-medium`
   - Automatic headless `/compact` when session input tokens cross `AGY_COMPACT_TOKEN_THRESHOLD` (default `80000`).
4. **SQLite-Persisted Proactive Jobs & Local MCP**
   - Built-in scheduler supporting one-shot reminders (`once`) and daily/weekly/5-field cron schedules (`Asia/Shanghai`), seeded with `morning-brief` (`08:30`) and `nightly-memory-distill` (`23:45`), plus `HEARTBEAT_OK` silent suppression.
   - Exposes two Streamable HTTP MCP endpoints with clean static Bearer auth:
     - `/mcp` (`wechat-kb`): `list_official_accounts`, `search_articles`, `get_article`, `list_unenriched`, `update_article_metadata`, `add_annotation`
     - `/mcp/scheduler` (`agy-scheduler`): `list_scheduled_jobs`, `create_reminder`, `create_recurring_job`, `delete_scheduled_job`
5. **Private Web UI & Permanent Markdown Archive**
   - Password-protected Web UI (`FastAPI` + `Jinja2`) with **Official Account** grouping, **Re-capture** resonance counting (`capture_count`), Chinese-friendly SQLite FTS5 search (`trigram` + short-query fallback), and offline image preservation.

## Architecture

```text
Telegram User (@your_bot)
   │
   ▼
FastAPI Daemon (app/main.py — systemd behind Caddy)
   ├── Pure URL ─────────► Scraper + SQLite FTS5 + Markdown Archive ──► AgyEnricher (flash)
   ├── /note ────────────► Quiet Article Annotation
   ├── Text / Media ─────► AgyRunner (per-chat lock + global RAM semaphore)
   │                          └── runuser -u assistant -- agy --sandbox --output-format stream-json
   │                                 ├── Workspace: /home/assistant/agy (GEMINI.md, MEMORY.md, memory/, inbox/)
   │                                 ├── Hooks: SessionStart (time + logs) & PreToolUse (security guard)
   │                                 └── Local MCP (127.0.0.1:8765): wechat-kb & agy-scheduler
   ├── ProactiveScheduler ► SQLite proactive_jobs (08:30 morning-brief, 23:45 memory-distill, reminders)
   └── Web UI & API ──────► /, /articles/<id>, /accounts, /api/capture, /mcp, /mcp/scheduler
```

Architectural decisions are documented in [`docs/adr/`](docs/adr/) and domain terminology in [`GLOSSARY.md`](GLOSSARY.md).

## Quick Start (Local Development)

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

cp .env.example .env
# Edit .env with your own WEB_PASSWORD, SESSION_SECRET, MCP_BEARER_TOKEN,
# TELEGRAM_BOT_TOKEN, ALLOWED_TELEGRAM_USER_IDS, PUBLIC_BASE_URL, and ASSISTANT_NAME

uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Run the test suite:

```bash
pytest -v
```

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
- **Environment Sanitization**: Host secrets are stripped before spawning `agy`; loopback `NO_PROXY=localhost,127.0.0.1,::1` keeps local MCP traffic off outbound proxies.
- **Defense in Depth**: Combines `agy --sandbox`, `~/.gemini/antigravity-cli/settings.json` allow/deny rules (`0600`), and a deterministic `PreToolUse` hook blocking secret files, privilege escalation, network exfiltration commands, and hook self-modification.
- **Public / Private Separation**: `private_overlay/`, `.env*`, `data/`, and exported JSON files are permanently gitignored.

## License

[MIT](LICENSE)
