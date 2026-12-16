---
status: accepted
---

# Adopt Docker-First Deployment and a Pluggable AI Backend Abstraction

We migrate Linux deployment completely from host `systemd` service scripts to Docker Compose as the single primary deployment path, built around a neutral pure-Python core image that contains no preinstalled `agy` CLI binary. At the application boundary, we introduce a pluggable AI Backend abstraction (`AI_BACKEND=auto|agy|none`, defaulting to `auto`) that resolves to `agy` when available and degrades cleanly to `none` (pure Knowledge Base mode) when no CLI backend is present, leaving a clean seam for future Codex CLI and direct LLM API adapters without coupling the core image or Knowledge Base to `agy`. Optional capabilities attach via Compose overlays and profiles: `docker-compose.agy.yml` mounts the host `agy` binary and `assistant_home` volume with `AGY_ENABLE_SANDBOX=false`, while `--profile caddy` adds automatic HTTPS reverse proxying.

## Considered Options

- **Maintain Dual Host `systemd` and Docker Deployments**: Keeps legacy host scripts working alongside containers, but doubles operational maintenance, documentation surface, and drift between environments.
- **Bake `agy` CLI Directly into the Core Docker Image**: Simplifies `agy`-enabled startups, but bloats the base image, couples pure Knowledge Base users to proprietary CLI distribution and licensing, and ties the container lifecycle to a single AI backend.
- **Run Docker with `--privileged` to Preserve Nested `agy --sandbox`**: Retains inner Linux user-namespace sandboxing inside containers, but weakens host isolation far more than running an unprivileged container.
- **Neutral Core Docker Image + Optional Overlays/Profiles + Pluggable `AI_BACKEND` (Chosen)**: Delivers single-command pure Knowledge Base deployment (`docker compose up -d`), preserves optional `agy` and Caddy HTTPS setups via `docker-compose.agy.yml` and `--profile caddy`, and decouples Assistant reasoning and Article Enrichment from any single CLI or vendor.

## Consequences

- `deploy/docker-entrypoint.sh` runs idempotently on every container start: it ensures `DATA_DIR` exists, bootstraps `workspace_template/` and optional read-only `private_overlay/` when an `agy` workspace is configured, renders `mcp_config.json` from `MCP_BEARER_TOKEN` while merging optional `private_overlay/mcp_config.json` and additive `private_overlay/settings.json` permissions (`permissions.allow`/`ask`/`deny`), and never overwrites live `GEMINI.md`, `MEMORY.md`, or `memory/`.
- In Docker, `docker-compose.agy.yml` defaults `AGY_ENABLE_SANDBOX=false` so the container remains unprivileged; isolation relies on the container boundary, the non-root `assistant` user, stripped Channel secrets, and workspace `settings.json` / `PreToolUse` hooks.
- `docker-compose.yml` binds the app port to `127.0.0.1` by default, adds `host.docker.internal:host-gateway` for optional host proxy access, and keeps Caddy opt-in under `profiles: ["caddy"]` for users who already run a reverse proxy.
- When `AI_BACKEND` resolves to `none`, Article Capture, Web UI browsing, Annotations, `/weblogin`, and MCP search continue operating normally while Enrichment and Proactive Jobs skip backend execution gracefully instead of failing on missing binaries.
- Legacy host `systemd` unit files and host setup scripts are removed so Docker Compose is the single supported Linux deployment path.
