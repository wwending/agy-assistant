#!/usr/bin/env bash
set -euo pipefail

# Idempotent container entrypoint replacing host-level systemd/bootstrap scripts (ADR-0008).
APP_DIR="${APP_DIR:-/app}"
DATA_DIR="${DATA_DIR:-/app/data}"
TEMPLATE_DIR="${TEMPLATE_DIR:-$APP_DIR/workspace_template}"
OVERLAY_DIR="${OVERLAY_DIR:-$APP_DIR/private_overlay}"
ASSISTANT_USER="${AGY_USER:-assistant}"
AGY_BIN_PATH="${AGY_BIN:-/usr/local/bin/agy}"
AI_BACKEND_MODE="${AI_BACKEND:-auto}"

# 1. Always ensure runtime data directory exists
mkdir -p "$DATA_DIR"

resolve_assistant_home() {
  if [[ -n "$ASSISTANT_USER" ]] && id -u "$ASSISTANT_USER" >/dev/null 2>&1; then
    local passwd_home=""
    passwd_home="$(getent passwd "$ASSISTANT_USER" 2>/dev/null | cut -d: -f6 || true)"
    if [[ -n "$passwd_home" ]]; then
      printf '%s\n' "$passwd_home"
      return 0
    fi
    printf '/home/%s\n' "$ASSISTANT_USER"
    return 0
  fi
  printf '%s\n' "${HOME:-/home/assistant}"
}

should_init_workspace() {
  local mode="${AI_BACKEND_MODE,,}"
  if [[ "$mode" == "none" ]]; then
    return 1
  fi
  if [[ "$mode" == "agy" || -x "$AGY_BIN_PATH" || -n "${AGY_WORKSPACE:-}" ]]; then
    return 0
  fi
  return 1
}

init_assistant_workspace() {
  local assistant_home workspace_dir
  assistant_home="$(resolve_assistant_home)"
  workspace_dir="${AGY_WORKSPACE:-$assistant_home/agy}"

  # Safely create workspace & config directories without failing when running as unprivileged non-root
  if ! mkdir -p \
    "$workspace_dir/memory" \
    "$workspace_dir/inbox" \
    "$workspace_dir/outbox" \
    "$workspace_dir/.agents/hooks" \
    "$workspace_dir/.agents/skills" \
    "$assistant_home/.gemini/antigravity-cli" \
    "$assistant_home/.gemini/config" 2>/dev/null; then
    if [[ "$(id -u)" -ne 0 ]]; then
      echo "WARN: Skipping assistant workspace init at $workspace_dir (not writable by uid $(id -u))." >&2
      return 0
    fi
    echo "ERROR: Failed to create assistant workspace directories under $workspace_dir." >&2
    return 1
  fi

  # Prefer gitignored private_overlay/GEMINI.md when present; never clobber live GEMINI.md with public template.
  if [[ -f "$OVERLAY_DIR/GEMINI.md" ]]; then
    cp "$OVERLAY_DIR/GEMINI.md" "$workspace_dir/GEMINI.md"
  elif [[ ! -f "$workspace_dir/GEMINI.md" && -f "$TEMPLATE_DIR/GEMINI.md" ]]; then
    cp "$TEMPLATE_DIR/GEMINI.md" "$workspace_dir/GEMINI.md"
  fi

  # Seed MEMORY.md ONLY if missing (prefer private_overlay, else workspace_template). Never clobber live MEMORY.md or memory/.
  if [[ ! -f "$workspace_dir/MEMORY.md" ]]; then
    if [[ -f "$OVERLAY_DIR/MEMORY.md" ]]; then
      cp "$OVERLAY_DIR/MEMORY.md" "$workspace_dir/MEMORY.md"
    elif [[ -f "$TEMPLATE_DIR/MEMORY.md" ]]; then
      cp "$TEMPLATE_DIR/MEMORY.md" "$workspace_dir/MEMORY.md"
    fi
  fi

  # Sync workspace hooks, skills, and overlay skills
  if [[ -f "$TEMPLATE_DIR/.agents/hooks.json" ]]; then
    cp "$TEMPLATE_DIR/.agents/hooks.json" "$workspace_dir/.agents/hooks.json"
  fi

  if [[ -d "$TEMPLATE_DIR/.agents/hooks" ]]; then
    cp -a "$TEMPLATE_DIR/.agents/hooks/." "$workspace_dir/.agents/hooks/"
    chmod 0755 "$workspace_dir/.agents/hooks/"*.py 2>/dev/null || true
  fi

  if [[ -d "$TEMPLATE_DIR/.agents/skills" ]]; then
    cp -a "$TEMPLATE_DIR/.agents/skills/." "$workspace_dir/.agents/skills/"
  fi

  if [[ -d "$OVERLAY_DIR/skills" ]]; then
    cp -a "$OVERLAY_DIR/skills/." "$workspace_dir/.agents/skills/"
  fi

  # Sync settings.json (mode 0600), rendering absolute sandbox rules for active paths
  local settings_target="$assistant_home/.gemini/antigravity-cli/settings.json"
  if [[ -f "$TEMPLATE_DIR/settings.json" ]]; then
    if command -v python3 >/dev/null 2>&1; then
      python3 - "$TEMPLATE_DIR/settings.json" "$settings_target" "${workspace_dir%/}" "${assistant_home%/}" <<'PY'
import json
import os
import sys
from pathlib import Path

src_path = Path(sys.argv[1])
dst_path = Path(sys.argv[2])
workspace_dir = sys.argv[3]
assistant_home = sys.argv[4]

data = json.loads(src_path.read_text(encoding="utf-8"))
perms = data.get("permissions")
if isinstance(perms, dict):
    for key in ("allow", "ask", "deny"):
        rules = perms.get(key)
        if isinstance(rules, list):
            perms[key] = [
                rule.replace("/home/assistant/agy", workspace_dir).replace(
                    "/home/assistant/.gemini", f"{assistant_home}/.gemini"
                )
                if isinstance(rule, str)
                else rule
                for rule in rules
            ]

dst_path.parent.mkdir(parents=True, exist_ok=True)
dst_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.chmod(dst_path, 0o600)
PY
    else
      install -m 0600 "$TEMPLATE_DIR/settings.json" "$settings_target"
    fi
  fi

  # Render MCP config from MCP_BEARER_TOKEN environment variable (mode 0600); skip gracefully if unset
  local mcp_template="$TEMPLATE_DIR/.agents/mcp_config.json.template"
  local mcp_target="$workspace_dir/.agents/mcp_config.json"
  local mcp_global_target="$assistant_home/.gemini/config/mcp_config.json"
  if [[ -n "${MCP_BEARER_TOKEN:-}" && -f "$mcp_template" ]]; then
    python3 - "$mcp_template" "$mcp_target" "$mcp_global_target" <<'PY'
import os
import sys
from pathlib import Path

token = os.environ.get("MCP_BEARER_TOKEN", "").strip()
if not token:
    sys.exit(0)

tmpl_path = Path(sys.argv[1])
out_paths = [Path(p) for p in sys.argv[2:]]
rendered = tmpl_path.read_text(encoding="utf-8").replace("__MCP_BEARER_TOKEN__", token)
for out_path in out_paths:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    os.chmod(out_path, 0o600)
PY
  fi

  # Initialize git repository in workspace to bound upward rule discovery
  if [[ ! -d "$workspace_dir/.git" ]] && command -v git >/dev/null 2>&1; then
    git -C "$workspace_dir" init -q
  fi

  # Fix ownership to assistant user when container starts as root
  if [[ "$(id -u)" -eq 0 && -n "$ASSISTANT_USER" ]] && id -u "$ASSISTANT_USER" >/dev/null 2>&1; then
    chown -R "$ASSISTANT_USER:$ASSISTANT_USER" "$assistant_home"
    if [[ "$workspace_dir" != "$assistant_home" && "$workspace_dir" != "$assistant_home/"* ]]; then
      chown -R "$ASSISTANT_USER:$ASSISTANT_USER" "$workspace_dir"
    fi
    chmod 0600 "$settings_target" "$mcp_target" "$mcp_global_target" 2>/dev/null || true
  fi
}

if should_init_workspace; then
  init_assistant_workspace
fi

exec "$@"
