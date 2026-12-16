# agy-assistant

[![CI](https://github.com/wwending/agy-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/wwending/agy-assistant/actions/workflows/ci.yml)

A self-hosted **24/7 Personal AI Assistant & WeChat Article Knowledge Base** deployed Docker-first with a pluggable **AI Backend** (`auto`, `agy`, `none`, extensible for future Codex CLI and direct LLM API adapters). It supports Telegram and native QQ Official Bot v2, with a private Web UI, SQLite-backed password management, and a Channel interface for future adapters such as Feishu and WeChat Work (WeCom).

## What It Does

1. **Pluggable AI Backend & Pure Knowledge Base Mode**
   - `AI_BACKEND=auto` (default) automatically enables the Antigravity (`agy`) CLI when mounted, or degrades cleanly to `none` (Pure Knowledge Base mode) with zero CLI dependencies.
   - `AI_BACKEND=none` runs full WeChat article **Capture**, offline image archival, Markdown storage, SQLite FTS5 search, Web UI, Telegram/QQ commands, and MCP server without any external CLI.
   - `AI_BACKEND=agy` enables interactive multi-turn reasoning, background **Enrichment**, and scheduled **Proactive Jobs** via an isolated non-root `assistant` workspace.
2. **Multi-Channel Assistant and Plugin Engine**
   - The native QQ adapter uses `AssistantRouter`. Telegram keeps its existing message routing and shares the same `PluginManager` for commands and message hooks. Plugins load from `plugins/` and the `agy_assistant.plugins` entry-point group.
   - Send a standalone article URL to **Capture** it. The service localizes images, archives Markdown (`data/articles/<id>/article.md`), and queues background **Enrichment** when an AI Backend is active. Use `/note <text>` to attach an **Annotation**.
   - Chat in independent **Sessions** keyed by Channel and destination. Telegram supports typing indicators, streaming draft edits, and enriched context for article-card replies. QQ sends the final reply as plain text (or optional native Markdown) and defangs outbound URLs by default.
3. **Isolated Persistent Workspace (`/home/assistant/agy`)**
   - Runs optional CLI backends under a dedicated non-root Linux user (`assistant`), with stripped host secrets, `settings.json` allow/deny rules (`0600`), deterministic `PreToolUse` hooks, and a `SessionStart` hook that injects Beijing time (`Asia/Shanghai`) and recent **Daily Logs**.
   - Sessions share evergreen **Memory** (`MEMORY.md`), append-only **Daily Logs** (`memory/YYYY-MM-DD.md`), and a single **Knowledge Base**. Workspace **Skills** describe workflows the Assistant can follow using tools such as MCP.
4. **Model Tiering & Auto-Compaction (when using `agy`)**
   - Default interactive chat: `gemini-4-neon-medium`
   - On-demand deep reasoning (`/deep`, `/model neon-high`, or explicit trigger phrases): `gemini-4-neon-high`
   - Background Enrichment, scheduled **Proactive Jobs**, and `/compact`: `gemini-4-hydrogen-xhigh`
   - Automatic headless `/compact` when session input tokens cross `AGY_COMPACT_TOKEN_THRESHOLD` (default `80000`).
5. **SQLite-Persisted Proactive Jobs & Local MCP**
   - Built-in scheduler supporting one-shot reminders (`once`) and daily/weekly/5-field cron schedules (`Asia/Shanghai`), seeded with `morning-brief` (`08:30`) and `nightly-memory-distill` (`23:45`), plus `HEARTBEAT_OK` silent suppression.
   - Each **Proactive Job** targets one Session Key (`target_session_key`). If delivery to a non-Telegram target fails, the app tries the first valid configured Telegram destination once, when available.
   - Exposes two Streamable HTTP MCP endpoints with static Bearer auth:
     - `/mcp` (`wechat-kb`): `list_official_accounts`, `search_articles`, `get_article`, `list_unenriched`, `update_article_metadata`, `add_annotation`
     - `/mcp/scheduler` (`agy-scheduler`): `list_scheduled_jobs`, `create_reminder`, `create_recurring_job`, `delete_scheduled_job`
6. **Private Web UI, SQLite Password Auth & Permanent Markdown Archive**
   - Password-protected Web UI (`FastAPI` + `Jinja2`) with **Official Account** grouping, **Re-capture** resonance counting (`capture_count`), Chinese-friendly SQLite FTS5 search (`trigram` + short-query fallback), and offline image preservation.
   - Manage your Web UI password and revoke other browser sessions from `/settings` (stored as a salted `scrypt` hash + `session_version` in SQLite). Recover from forgotten passwords via `/weblogin` on allowlisted Telegram/QQ chats or offline via `python -m app.cli set-password`.

## Architecture

```text
Docker Compose (app + optional --profile caddy + optional docker-compose.agy.yml)
FastAPI service (app/main.py)
  Channel
    TelegramChannel -> TelegramBot -----+
    QQChannel -------> AssistantRouter -+-> Plugin Engine (PluginManager)
                       ^                   plugins/ + agy_assistant.plugins entry points
    Future adapters ---+                           |
    (Feishu, WeChat Work)                          v  when propagation continues
                                         Built-in commands, Capture, /weblogin, and chat
                                           |   |
                                           |   +-> AI Backend (auto | agy | none | future Codex / LLM API)
                                           |         Separate Sessions by session_key
                                           |         Shared workspace: Memory, Daily Logs, Skills
                                           |         MCP: wechat-kb and agy-scheduler (local HTTP)
                                           v
    Web UI (/settings, /login) & API ----> Shared Knowledge Base (SQLite + Markdown + Enrichment)

  ProactiveScheduler -> ChannelRegistry -> target_session_key
                                        -> Telegram fallback on primary failure only
```

See [ADR-0007 (Multi-Channel Plugin Architecture)](docs/adr/0007-multi-channel-plugin-architecture.md), [ADR-0008 (Docker-First Deployment & Pluggable AI Backend)](docs/adr/0008-docker-first-deployment-and-pluggable-ai-backend.md), [ADR-0009 (SQLite Web Password & Channel Recovery)](docs/adr/0009-sqlite-web-password-and-channel-one-time-recovery.md), [the glossary](GLOSSARY.md), and [the contribution guide](CONTRIBUTING.md).

## Deployment (Docker Compose — Primary)

The core `Dockerfile` builds a neutral pure-Python image with **no `agy` binary baked in**. Container startup runs an idempotent entrypoint (`deploy/docker-entrypoint.sh`) that initializes `DATA_DIR` and, when an assistant workspace is active, syncs hooks and skills, merges optional `private_overlay/settings.json` permissions and `private_overlay/mcp_config.json` servers into the rendered configuration, and preserves live `GEMINI.md`, `MEMORY.md`, and `memory/`.

### 1. Quick Start — Pure Knowledge Base Mode

```bash
cp .env.example .env
chmod 600 .env
# Edit .env with WEB_PASSWORD, SESSION_SECRET, MCP_BEARER_TOKEN, PUBLIC_BASE_URL,
# and optional Telegram / QQ credentials.
# Tip: to reach a proxy running on the Docker host, set HTTP_PROXY=http://host.docker.internal:7890

docker compose up -d
```

The service listens on `127.0.0.1:8765` (with a built-in `/health` check). Without `agy` mounted, `AI_BACKEND=auto` starts cleanly in Pure Knowledge Base mode (`none`).

### 2. Optional HTTPS Reverse Proxy (`--profile caddy`)

Set `PUBLIC_DOMAIN=kb.example.com` and `PUBLIC_BASE_URL=https://kb.example.com` in `.env`, point DNS `A`/`AAAA` records to your server, and start with the built-in Caddy profile:

```bash
docker compose --profile caddy up -d
```

Caddy (`deploy/Caddyfile.docker`) automatically provisions TLS certificates and reverse-proxies `{$PUBLIC_DOMAIN}` to `app:8765`. If you already run Caddy or Nginx on the host, omit `--profile caddy` and proxy to `127.0.0.1:8765`.

### 3. Optional Antigravity (`agy`) CLI Overlay

To enable the full `agy` Personal Assistant & Enrichment backend while keeping the base Docker image neutral:

1. **(Optional) Personalize via Private Overlay**: Place your personal `GEMINI.md`, `MEMORY.md`, or custom `skills/` inside `./private_overlay/` (gitignored — see [ADR-0006](docs/adr/0006-separate-public-workspace-template-from-private-overlay.md)).
   - **Custom MCP servers & explicit permissions**: To add third-party MCP servers (for example `amap-maps`) that survive container restarts and image rebuilds, define them in `./private_overlay/mcp_config.json` (`chmod 600` recommended; merged with the built-in `mcpServers`) and explicitly grant tool access in `./private_overlay/settings.json`:
     ```json
     {
       "permissions": {
         "allow": ["mcp(amap-maps/*)"]
       }
     }
     ```
     Only additive `permissions` (`allow`, `ask`, `deny`) are accepted in `private_overlay/settings.json`; built-in MCP endpoints, sandbox defaults, and security `deny` rules (including blocking assistant runtime reads of `/app/private_overlay/`) are always preserved.
2. Install `agy` on the host (default `/usr/local/bin/agy`, or set `AGY_HOST_BIN` in `.env`) and start with `docker-compose.agy.yml` (add `--profile caddy` if you also want built-in HTTPS):
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.agy.yml up -d
   ```
   `docker-compose.agy.yml` sets `AI_BACKEND=agy`, `AGY_ENABLE_SANDBOX=false` (so the container stays unprivileged without `--privileged`), mounts the host `agy` binary read-only, and persists `/home/assistant` in the `assistant_home` named volume.
3. Complete the one-time Google OAuth login inside the container as the non-root `assistant` user:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.agy.yml exec app \
     su - assistant -c "agy acp --login"
   ```
   *(If outbound Google OAuth requires a host proxy, prepend `HTTP_PROXY=http://host.docker.internal:7890 HTTPS_PROXY=http://host.docker.internal:7890 NO_PROXY=localhost,127.0.0.1` inside the quoted command.)*

### 4. Web UI Password Management & Lockout Recovery

- **Bootstrap**: On first boot, `WEB_PASSWORD` in `.env` is used as the initial login password.
- **Change password & revoke sessions**: Sign in and open `/settings` to change your Web UI password or log out all other browser devices. Password overrides are stored as salted `scrypt` hashes in SQLite (`data/kb.sqlite3`), superseding `.env` without modifying `.env` or disrupting Telegram, QQ, or MCP Bearer auth.
- **Forgotten password recovery (Channel)**: Send `/weblogin` from an allowlisted Telegram or QQ chat to receive a 5-minute single-use login link/code, then set a new password in `/settings` within the 10-minute reset window.
- **Offline CLI fallback**: Reset the Web UI password directly from the host shell:
  ```bash
  docker compose exec app python -m app.cli set-password
  ```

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

## Bot Commands (Telegram & QQ)

| Command | Description |
| --- | --- |
| `/new` | Start a new **Session** (long-term `MEMORY.md` is preserved) |
| `/ping` | Reply with the current Channel and local handler latency (`example_ping` Plugin) |
| `/weblogin` | Issue a 5-minute single-use Web UI login token for passwordless recovery |
| `/compact [note]` | Manually compact the active conversation context |
| `/model [alias\|reset]` | Inspect or switch active model (`neon-med`, `neon-high`, `hydrogen`, `reset`) |
| `/deep <prompt>` | Force `gemini-4-neon-high` for a single turn |
| `/stop` | Interrupt an in-flight assistant reply |
| `/jobs` | View, pause/resume, run now, or delete **Proactive Jobs** |
| `/note <text>` | Quietly attach an **Annotation** to a replied or recent article |
| `/recent`, `/accounts`, `/search <q>` | Browse and search your **Knowledge Base** |
| `/reenrich` | Reply to an article card to re-run **Enrichment** |
| `/status`, `/resume [n]` | Inspect KB, AI Backend, and background batch import status |

## Security Model

- **Container & Non-Root Isolation**: Runs in an unprivileged Docker container (no `--privileged` required). Optional `agy` CLI subprocesses drop privileges to the dedicated non-root `assistant` user via `runuser`.
- **Environment Sanitization**: Before spawning CLI subprocesses, the app strips `TELEGRAM_BOT_TOKEN`, `WEB_PASSWORD`, `SESSION_SECRET`, `MCP_BEARER_TOKEN`, `QQ_BOT_APP_ID`, `QQ_BOT_APP_SECRET`, and variables matching `*_BOT_SECRET` or `*_APP_SECRET` (case-insensitive). Loopback `NO_PROXY=localhost,127.0.0.1,::1` keeps local MCP traffic off outbound proxies.
- **Defense in Depth**: Combines container boundary, non-root `assistant` user, `~/.gemini/antigravity-cli/settings.json` allow/deny rules (`0600`), and a deterministic `PreToolUse` hook blocking secret files, privilege escalation, network exfiltration commands, and hook self-modification.
- **SQLite Web Auth & Single-Use Recovery**: Web UI password overrides are hashed with salted `scrypt` in SQLite; password changes bump `session_version` to invalidate old browser cookies immediately. `/weblogin` uses GET confirmation + POST consumption so chat link-preview crawlers cannot burn tokens.
- **Public / Private Separation**: `private_overlay/`, `.env*`, `data/`, and exported JSON files are permanently gitignored and excluded via `.dockerignore`.

## Contributing

First time contributing? Start with the [Contribution Guide](CONTRIBUTING.md) for our Issue-first workflow, docs-first conventions ([`GLOSSARY.md`](GLOSSARY.md) & `docs/adr/`), and Conventional Commits rules.

Before opening a PR, set up your environment via [Quick Start (Local Development)](#quick-start-local-development) and run the [Mandatory Pre-PR Checks](CONTRIBUTING.md#mandatory-pre-pr-checks) (`ruff check .`, `ruff format --check .`, `mypy app`, and `pytest -v --cov=app --cov-report=term-missing`, plus `mypy --platform linux app` and `mypy plugins` when applicable).

## License

[MIT](LICENSE)
