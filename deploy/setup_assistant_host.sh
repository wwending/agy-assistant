#!/usr/bin/env bash
set -euo pipefail

# Idempotent host bootstrap for the isolated non-root `assistant` user & AGY workspace (ADR-0004 / ADR-0006).
APP_DIR="${APP_DIR:-/opt/wechat-article-kb}"
ENV_FILE="${ENV_FILE:-$APP_DIR/.env}"
TEMPLATE_DIR="$APP_DIR/workspace_template"
OVERLAY_DIR="${OVERLAY_DIR:-$APP_DIR/private_overlay}"
ASSISTANT_USER="${ASSISTANT_USER:-assistant}"
ASSISTANT_HOME="/home/$ASSISTANT_USER"
WORKSPACE_DIR="$ASSISTANT_HOME/agy"
AGY_SRC="${AGY_SRC:-/root/.local/bin/agy}"
AGY_DST="${AGY_DST:-/usr/local/bin/agy}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: Please run this script as root." >&2
  exit 1
fi

# 1. Create dedicated non-root user if not present
if ! id -u "$ASSISTANT_USER" >/dev/null 2>&1; then
  echo "[1/7] Creating non-root user '$ASSISTANT_USER'..."
  useradd -m -s /bin/bash "$ASSISTANT_USER"
else
  echo "[1/7] User '$ASSISTANT_USER' already exists."
fi

# 2. Install `agy` binary into /usr/local/bin/agy (world-executable, owned by root)
if [[ -f "$AGY_SRC" ]]; then
  echo "[2/7] Installing $AGY_SRC -> $AGY_DST (0755)..."
  install -m 0755 "$AGY_SRC" "$AGY_DST"
elif [[ -x "$AGY_DST" ]]; then
  echo "[2/7] Using existing $AGY_DST (chmod 0755)..."
  chmod 0755 "$AGY_DST"
else
  echo "ERROR: Could not find agy binary at $AGY_SRC or $AGY_DST." >&2
  exit 1
fi

# 3. Prepare workspace directory tree without clobbering MEMORY.md or memory/
echo "[3/7] Syncing workspace template into $WORKSPACE_DIR (preserving MEMORY.md and memory/)..."
mkdir -p \
  "$WORKSPACE_DIR/memory" \
  "$WORKSPACE_DIR/inbox" \
  "$WORKSPACE_DIR/outbox" \
  "$WORKSPACE_DIR/.agents/hooks" \
  "$WORKSPACE_DIR/.agents/skills" \
  "$ASSISTANT_HOME/.gemini/antigravity-cli" \
  "$ASSISTANT_HOME/.gemini/config"

# Prefer gitignored private_overlay/ when present; never clobber an existing live GEMINI.md or MEMORY.md with public templates (ADR-0006).
if [[ -f "$OVERLAY_DIR/GEMINI.md" ]]; then
  echo "      Applying private overlay GEMINI.md..."
  cp "$OVERLAY_DIR/GEMINI.md" "$WORKSPACE_DIR/GEMINI.md"
elif [[ ! -f "$WORKSPACE_DIR/GEMINI.md" && -f "$TEMPLATE_DIR/GEMINI.md" ]]; then
  echo "      Seeding initial template GEMINI.md..."
  cp "$TEMPLATE_DIR/GEMINI.md" "$WORKSPACE_DIR/GEMINI.md"
else
  echo "      Keeping existing GEMINI.md untouched."
fi

if [[ ! -f "$WORKSPACE_DIR/MEMORY.md" ]]; then
  if [[ -f "$OVERLAY_DIR/MEMORY.md" ]]; then
    echo "      Seeding initial MEMORY.md from private overlay..."
    cp "$OVERLAY_DIR/MEMORY.md" "$WORKSPACE_DIR/MEMORY.md"
  elif [[ -f "$TEMPLATE_DIR/MEMORY.md" ]]; then
    echo "      Seeding initial template MEMORY.md..."
    cp "$TEMPLATE_DIR/MEMORY.md" "$WORKSPACE_DIR/MEMORY.md"
  fi
else
  echo "      Keeping existing MEMORY.md untouched."
fi

if [[ -f "$TEMPLATE_DIR/.agents/hooks.json" ]]; then
  cp "$TEMPLATE_DIR/.agents/hooks.json" "$WORKSPACE_DIR/.agents/hooks.json"
fi

if [[ -d "$TEMPLATE_DIR/.agents/hooks" ]]; then
  cp -a "$TEMPLATE_DIR/.agents/hooks/." "$WORKSPACE_DIR/.agents/hooks/"
  chmod 0755 "$WORKSPACE_DIR/.agents/hooks/"*.py 2>/dev/null || true
fi

if [[ -d "$TEMPLATE_DIR/.agents/skills" ]]; then
  cp -a "$TEMPLATE_DIR/.agents/skills/." "$WORKSPACE_DIR/.agents/skills/"
fi

if [[ -d "$OVERLAY_DIR/skills" ]]; then
  echo "      Applying private overlay skills..."
  cp -a "$OVERLAY_DIR/skills/." "$WORKSPACE_DIR/.agents/skills/"
fi

# 4. Initialize git repo in workspace to bound upward rule discovery
if [[ ! -d "$WORKSPACE_DIR/.git" ]]; then
  echo "[4/7] Initializing git repository in $WORKSPACE_DIR..."
  git -C "$WORKSPACE_DIR" init -q
else
  echo "[4/7] Git repository already initialized in $WORKSPACE_DIR."
fi

# 5. Install ~/.gemini/antigravity-cli/settings.json (0600)
if [[ -f "$TEMPLATE_DIR/settings.json" ]]; then
  echo "[5/7] Installing $ASSISTANT_HOME/.gemini/antigravity-cli/settings.json (0600)..."
  install -m 0600 "$TEMPLATE_DIR/settings.json" "$ASSISTANT_HOME/.gemini/antigravity-cli/settings.json"
else
  echo "WARNING: $TEMPLATE_DIR/settings.json not found; skipping settings install." >&2
fi

# 6. Render MCP config into both global ~/.gemini/config/mcp_config.json and .agents/mcp_config.json
echo "[6/7] Rendering MCP config ($ASSISTANT_HOME/.gemini/config/mcp_config.json & $WORKSPACE_DIR/.agents/mcp_config.json)..."
MCP_TEMPLATE="$TEMPLATE_DIR/.agents/mcp_config.json.template"
MCP_TARGET="$WORKSPACE_DIR/.agents/mcp_config.json"
MCP_GLOBAL_TARGET="$ASSISTANT_HOME/.gemini/config/mcp_config.json"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: Environment file $ENV_FILE not found." >&2
  exit 1
fi

chmod 0600 "$ENV_FILE"

if [[ -f "$MCP_TEMPLATE" ]]; then
  python3 - "$ENV_FILE" "$MCP_TEMPLATE" "$MCP_TARGET" "$MCP_GLOBAL_TARGET" <<'PY'
import os
import sys
from pathlib import Path

env_path, tmpl_path = Path(sys.argv[1]), Path(sys.argv[2])
out_paths = [Path(p) for p in sys.argv[3:]]
token = ""
for raw_line in env_path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    if k.strip() == "MCP_BEARER_TOKEN":
        token = v.strip().strip('"').strip("'")
        break

if not token:
    sys.stderr.write("ERROR: MCP_BEARER_TOKEN not found or empty in .env\n")
    sys.exit(1)

rendered = tmpl_path.read_text(encoding="utf-8").replace("__MCP_BEARER_TOKEN__", token)
for out_path in out_paths:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    os.chmod(out_path, 0o600)
PY
else
  echo "WARNING: $MCP_TEMPLATE not found; skipping MCP config render." >&2
fi

# 7. Fix ownership across /home/assistant
echo "[7/7] Setting ownership to $ASSISTANT_USER:$ASSISTANT_USER on $ASSISTANT_HOME..."
chown -R "$ASSISTANT_USER:$ASSISTANT_USER" "$ASSISTANT_HOME"
chmod 0600 "$ASSISTANT_HOME/.gemini/antigravity-cli/settings.json" 2>/dev/null || true
chmod 0600 "$MCP_TARGET" "$MCP_GLOBAL_TARGET" 2>/dev/null || true

cat <<'EOF'

======================================================================
Host setup complete!
Next step: complete one-time Google OAuth login for the `assistant` user:

su - assistant -c "HTTP_PROXY=http://127.0.0.1:7890 HTTPS_PROXY=http://127.0.0.1:7890 NO_PROXY=localhost,127.0.0.1 agy acp --login"

======================================================================
EOF
