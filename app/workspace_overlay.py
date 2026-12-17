"""Idempotent rendering and Private Overlay merging for workspace settings and MCP configs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_PERMISSION_LIST_KEYS: tuple[str, ...] = ("allow", "ask", "deny")
_ALLOWED_SETTINGS_OVERLAY_TOP_KEYS: frozenset[str] = frozenset({"$schema", "permissions"})
_ALLOWED_MCP_OVERLAY_TOP_KEYS: frozenset[str] = frozenset({"$schema", "mcpServers"})
_TRUE_BOOL_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_BOOL_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})


def _parse_optional_bool(raw: str | None, *, label: str) -> bool | None:
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if not normalized:
        return None
    if normalized in _TRUE_BOOL_VALUES:
        return True
    if normalized in _FALSE_BOOL_VALUES:
        return False
    raise ValueError(f"{label} must be a boolean value (true/false), got: {raw!r}")


def _load_json_dict(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"{label} must be a regular file: {path}")
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} JSON root must be an object: {path}")
    return parsed


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(content.encode("utf-8"))
    os.chmod(path, 0o600)


def _validate_settings_overlay(
    overlay_data: dict[str, Any], overlay_path: Path
) -> dict[str, list[str]]:
    extra_top = set(overlay_data.keys()) - _ALLOWED_SETTINGS_OVERLAY_TOP_KEYS
    if extra_top:
        keys = ", ".join(sorted(extra_top))
        raise ValueError(
            f"settings overlay {overlay_path} may only define '$schema' and 'permissions'; "
            f"forbidden keys: {keys}"
        )

    raw_perms = overlay_data.get("permissions")
    if raw_perms is None:
        return {}
    if not isinstance(raw_perms, dict):
        raise ValueError(f"settings overlay {overlay_path} 'permissions' must be an object")

    extra_perm = set(raw_perms.keys()) - set(_PERMISSION_LIST_KEYS)
    if extra_perm:
        keys = ", ".join(sorted(extra_perm))
        raise ValueError(f"settings overlay {overlay_path} 'permissions' has unknown keys: {keys}")

    validated: dict[str, list[str]] = {}
    for key in _PERMISSION_LIST_KEYS:
        if key not in raw_perms:
            continue
        rules = raw_perms[key]
        if not isinstance(rules, list) or any(
            not isinstance(item, str) or not item.strip() for item in rules
        ):
            raise ValueError(
                f"settings overlay {overlay_path} 'permissions.{key}' must be a list of non-empty strings"
            )
        validated[key] = list(rules)
    return validated


def _dedup_append(target: list[Any], items: Sequence[Any]) -> list[Any]:
    seen_strings: set[str] = {item for item in target if isinstance(item, str)}
    for item in items:
        if isinstance(item, str):
            if item not in seen_strings:
                seen_strings.add(item)
                target.append(item)
        elif item not in target:
            target.append(item)
    return target


def render_settings(
    template_path: Path,
    output_path: Path,
    workspace_dir: str,
    assistant_home: str,
    *,
    overlay_path: Path | None = None,
    template_workspace: str = "/home/assistant/agy",
    template_gemini: str = "/home/assistant/.gemini",
    enable_terminal_sandbox: bool | None = None,
) -> dict[str, Any]:
    """Render workspace `settings.json` from template and merge additive overlay permissions."""
    data = _load_json_dict(template_path, "settings template")
    if enable_terminal_sandbox is not None:
        data["enableTerminalSandbox"] = enable_terminal_sandbox

    overlay_perms: dict[str, list[str]] = {}
    if overlay_path is not None and overlay_path.exists():
        overlay_data = _load_json_dict(overlay_path, "settings overlay")
        overlay_perms = _validate_settings_overlay(overlay_data, overlay_path)

    norm_workspace = workspace_dir.rstrip("/") or "/"
    norm_home = assistant_home.rstrip("/") or "/"
    target_gemini = f"{norm_home.rstrip('/')}/.gemini"

    def _rewrite_rule(rule: str) -> str:
        return rule.replace(template_workspace, norm_workspace).replace(
            template_gemini, target_gemini
        )

    perms = data.get("permissions")
    if isinstance(perms, dict) or overlay_perms:
        if perms is None:
            perms = {}
            data["permissions"] = perms
        if not isinstance(perms, dict):
            raise ValueError(f"settings template {template_path} 'permissions' must be an object")

        for key in _PERMISSION_LIST_KEYS:
            base_raw = perms.get(key)
            overlay_raw = overlay_perms.get(key, [])
            if base_raw is None and not overlay_raw:
                continue
            if base_raw is not None and not isinstance(base_raw, list):
                raise ValueError(
                    f"settings template {template_path} 'permissions.{key}' must be a list"
                )
            merged: list[Any] = []
            rewritten_base = [
                _rewrite_rule(item) if isinstance(item, str) else item for item in (base_raw or [])
            ]
            rewritten_overlay = [_rewrite_rule(item) for item in overlay_raw]
            _dedup_append(merged, rewritten_base)
            _dedup_append(merged, rewritten_overlay)
            perms[key] = merged

    _write_private_json(output_path, data)
    return data


def _validate_mcp_servers_map(servers: Any, source_label: str) -> dict[str, dict[str, Any]]:
    if not isinstance(servers, dict):
        raise ValueError(f"{source_label} 'mcpServers' must be an object")
    validated: dict[str, dict[str, Any]] = {}
    for name, cfg in servers.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{source_label} 'mcpServers' keys must be non-empty strings")
        if not isinstance(cfg, dict):
            raise ValueError(f"{source_label} 'mcpServers.{name}' must be an object")
        validated[name] = dict(cfg)
    return validated


def render_mcp_config(
    template_path: Path | None,
    output_paths: Sequence[Path],
    bearer_token: str = "",
    *,
    overlay_path: Path | None = None,
) -> dict[str, Any] | None:
    """Render `mcp_config.json` from template + bearer token and merge optional overlay servers."""
    token = bearer_token.strip()
    has_base = False
    base_servers: dict[str, dict[str, Any]] = {}

    if token and template_path is not None and template_path.is_file():
        rendered_raw = template_path.read_text(encoding="utf-8").replace(
            "__MCP_BEARER_TOKEN__", token
        )
        parsed_base = json.loads(rendered_raw)
        if not isinstance(parsed_base, dict):
            raise ValueError(f"MCP template JSON root must be an object: {template_path}")
        base_servers = _validate_mcp_servers_map(
            parsed_base.get("mcpServers"), f"MCP template {template_path}"
        )
        has_base = True

    has_overlay = False
    overlay_servers: dict[str, dict[str, Any]] = {}

    if overlay_path is not None and overlay_path.exists():
        overlay_data = _load_json_dict(overlay_path, "MCP overlay")
        extra_top = set(overlay_data.keys()) - _ALLOWED_MCP_OVERLAY_TOP_KEYS
        if extra_top:
            keys = ", ".join(sorted(extra_top))
            raise ValueError(
                f"MCP overlay {overlay_path} may only define '$schema' and 'mcpServers'; "
                f"forbidden keys: {keys}"
            )
        if "mcpServers" not in overlay_data:
            raise ValueError(f"MCP overlay {overlay_path} must define 'mcpServers'")
        overlay_servers = _validate_mcp_servers_map(
            overlay_data["mcpServers"], f"MCP overlay {overlay_path}"
        )
        has_overlay = True

    if not has_base and not has_overlay:
        return None

    merged_servers: dict[str, Any] = {**base_servers, **overlay_servers}
    rendered_obj: dict[str, Any] = {"mcpServers": merged_servers}

    for out_path in output_paths:
        _write_private_json(out_path, rendered_obj)

    return rendered_obj


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.workspace_overlay",
        description="Render workspace settings and MCP configuration with Private Overlay merging.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    settings_parser = subparsers.add_parser("settings", help="Render merged settings.json")
    settings_parser.add_argument("--template", type=Path, required=True)
    settings_parser.add_argument("--overlay", type=Path, default=None)
    settings_parser.add_argument("--output", type=Path, required=True)
    settings_parser.add_argument("--workspace-dir", required=True)
    settings_parser.add_argument("--assistant-home", required=True)
    settings_parser.add_argument("--template-workspace", default="/home/assistant/agy")
    settings_parser.add_argument("--template-gemini", default="/home/assistant/.gemini")
    settings_parser.add_argument(
        "--enable-terminal-sandbox",
        default=None,
        help="Optional boolean override for enableTerminalSandbox (falls back to AGY_ENABLE_SANDBOX)",
    )

    mcp_parser = subparsers.add_parser("mcp", help="Render merged mcp_config.json")
    mcp_parser.add_argument("--template", type=Path, default=None)
    mcp_parser.add_argument("--overlay", type=Path, default=None)
    mcp_parser.add_argument("--output", type=Path, action="append", required=True)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint invoked by `deploy/docker-entrypoint.sh`."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "settings":
            raw_sandbox = (
                args.enable_terminal_sandbox
                if args.enable_terminal_sandbox is not None
                else os.environ.get("AGY_ENABLE_SANDBOX")
            )
            enable_terminal_sandbox = _parse_optional_bool(
                raw_sandbox,
                label="--enable-terminal-sandbox / AGY_ENABLE_SANDBOX",
            )
            render_settings(
                template_path=args.template,
                output_path=args.output,
                workspace_dir=args.workspace_dir,
                assistant_home=args.assistant_home,
                overlay_path=args.overlay,
                template_workspace=args.template_workspace,
                template_gemini=args.template_gemini,
                enable_terminal_sandbox=enable_terminal_sandbox,
            )
            return 0
        if args.command == "mcp":
            render_mcp_config(
                template_path=args.template,
                output_paths=args.output,
                bearer_token=os.environ.get("MCP_BEARER_TOKEN", ""),
                overlay_path=args.overlay,
            )
            return 0
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
