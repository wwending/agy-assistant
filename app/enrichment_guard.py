"""Fail-closed PreToolUse hook for an isolated AGY Enrichment session."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

STRUCTURED_OUTPUT_TOOLS = {"finish"}
READ_ONLY_FILE_TOOLS = {
    "read_file",
    "readfile",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "listdir",
    "find_by_name",
    "grep_search",
    "glob",
    "ls",
}
WRITE_FILE_TOOLS = {
    "write_file",
    "writefile",
    "write_to_file",
    "edit_file",
    "editfile",
    "replace_file_content",
    "multi_replace_file_content",
    "delete_file",
    "deletefile",
    "remove_file",
    "create_file",
    "patch_file",
    "move_file",
    "rename_file",
}
PATH_KEYS = {
    "path",
    "paths",
    "file",
    "files",
    "filepath",
    "file_path",
    "target",
    "target_file",
    "target_path",
    "absolute_path",
    "directory",
    "dir",
    "directory_path",
    "search_path",
    "search_directory",
    "source",
    "destination",
    "dest",
    "src",
    "cwd",
    "root",
    "uri",
    "filename",
    "out_file",
    "output_path",
}
PATH_SUFFIXES = ("_path", "_dir", "_file", "_directory", "_paths", "_files")
CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _is_path_key(key: str) -> bool:
    return any(
        name in PATH_KEYS or name.endswith(PATH_SUFFIXES)
        for name in (key.lower(), CAMEL_CASE_BOUNDARY.sub("_", key).lower())
    )


def _collect_paths(value: Any, paths: list[str], *, path_argument: bool = False) -> None:
    if isinstance(value, str):
        if path_argument:
            paths.append(value)
    elif isinstance(value, list):
        if path_argument and not value:
            raise ValueError("Empty file path list.")
        for item in value:
            _collect_paths(item, paths, path_argument=path_argument)
    elif path_argument:
        raise ValueError("File path arguments must be strings or lists of paths.")
    elif isinstance(value, dict):
        for key, item in value.items():
            _collect_paths(item, paths, path_argument=_is_path_key(key))


def _sandbox_root(payload: dict[str, Any]) -> Path:
    script = Path(__file__).resolve()
    if (
        len(script.parents) >= 3
        and script.parent.name == "hooks"
        and script.parents[1].name == ".agents"
    ):
        return script.parents[2]
    return Path(payload.get("cwd") or Path.cwd())


def _resolve_path(raw: str, root: Path) -> Path:
    if not raw.strip() or "\0" in raw or raw.startswith("~"):
        raise ValueError("Invalid file path.")

    candidate = Path(raw)
    # A foreign drive or a drive-relative path cannot be resolved against the session root.
    if PureWindowsPath(raw).drive and not candidate.is_absolute():
        raise ValueError("Invalid drive-qualified file path.")
    if raw.startswith("\\") and not candidate.anchor:
        raise ValueError("Invalid rooted file path.")
    if not raw.startswith(("/", "\\")) and not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve(strict=False)


def evaluate(payload: dict[str, Any], sandbox_root: Path | None = None) -> tuple[str, str]:
    """Return the hook decision and a reason for a denial."""
    if not isinstance(payload, dict):
        return "deny", "Expected a JSON object."
    tool_call = payload.get("toolCall", payload.get("tool_call"))
    if not isinstance(tool_call, dict):
        return "deny", "Expected a tool call object."

    name = tool_call.get("name")
    tool = name.strip().lower() if isinstance(name, str) else ""
    args = tool_call.get("args")
    if tool in STRUCTURED_OUTPUT_TOOLS:
        if not isinstance(args, dict):
            return "deny", "Expected a structured output arguments object."
        return "allow", ""
    if tool not in READ_ONLY_FILE_TOOLS and tool not in WRITE_FILE_TOOLS:
        return "deny", "Tool is outside the Enrichment file allowlist."

    if not isinstance(args, dict):
        return "deny", "Expected a file tool arguments object."

    try:
        paths: list[str] = []
        _collect_paths(args, paths)
        if not paths:
            return "deny", "File tool call has no path arguments."

        root = (sandbox_root if sandbox_root is not None else _sandbox_root(payload)).resolve()
        work = (root / "work").resolve(strict=False)
        schema = (root / "schema.json").resolve(strict=False)
        if work != root / "work" or schema != root / "schema.json":
            return "deny", "Enrichment sandbox paths must stay at their original locations."

        for raw_path in paths:
            resolved = _resolve_path(raw_path, root)
            if resolved.is_relative_to(work) or (
                tool in READ_ONLY_FILE_TOOLS and resolved == schema
            ):
                continue
            return "deny", "File path is outside the Enrichment allowlist for this tool."
    except (OSError, RuntimeError, TypeError, ValueError):
        return "deny", "Could not resolve file tool paths safely."

    return "allow", ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin.buffer)
    except (ValueError, RecursionError):
        decision, reason = "deny", "Expected a valid PreToolUse JSON payload."
    else:
        decision, reason = evaluate(payload, args.root)

    output = {"decision": decision}
    if reason:
        output["reason"] = reason
    print(json.dumps(output))


if __name__ == "__main__":
    main()
