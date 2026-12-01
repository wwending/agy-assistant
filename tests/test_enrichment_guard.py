from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app import enrichment_guard


def _call(name: str, args: Any) -> dict[str, Any]:
    return {"hookEventName": "PreToolUse", "toolCall": {"name": name, "args": args}}


@pytest.mark.parametrize(
    "tool", ["ReadFile", "view_file", "write_file", "edit_file", "delete_file"]
)
def test_schema_is_read_only(tmp_path: Path, tool: str) -> None:
    expected = "allow" if tool in {"ReadFile", "view_file"} else "deny"
    for path in ("schema.json", str(tmp_path / "schema.json")):
        decision, _ = enrichment_guard.evaluate(_call(tool, {"AbsolutePath": path}), tmp_path)
        assert decision == expected


@pytest.mark.parametrize("tool", ["list_dir", "read_file", "WriteFile", "move_file"])
def test_allows_relative_and_absolute_work_paths(tmp_path: Path, tool: str) -> None:
    args = {"OutputPaths": ["work", "work/nested/input.md", str(tmp_path / "work" / "output.md")]}
    assert enrichment_guard.evaluate(_call(tool, args), tmp_path) == ("allow", "")


@pytest.mark.parametrize("tool", ["read_file", "write_file"])
@pytest.mark.parametrize(
    "path",
    [
        ".agents/hooks.json",
        ".agents/hooks/enrichment_guard.py",
        "settings.json",
        "work/../settings.json",
        "work/../../outside.md",
        "work-other/path.md",
        "/root/.env",
        "\\root\\.env",
        "/app/data/articles/example.md",
        "/media/art_123/img.jpg",
        "/etc/passwd",
        "~/work/example.md",
        "C:work/example.md",
        "work/file\0.md",
    ],
)
def test_denies_paths_outside_allowlist(tmp_path: Path, tool: str, path: str) -> None:
    decision, reason = enrichment_guard.evaluate(_call(tool, {"PaTh": path}), tmp_path)
    assert decision == "deny"
    assert reason


@pytest.mark.parametrize(
    "extra",
    [
        {"Dest": "settings.json"},
        {"options": [{"target_path": "../outside"}]},
        {"nested": {"output_files": ["work/also-safe", "settings.json"]}},
        {"options": [{"OutputFiles": ["work/also-safe", "/media/out.md"]}]},
        {"options": {"TaRgEt_PaTh": "settings.json"}},
    ],
)
def test_checks_every_path_even_under_unknown_arg_keys(
    tmp_path: Path, extra: dict[str, Any]
) -> None:
    payload = {"tool_call": {"name": "move_file", "args": {"Src": "work/source", **extra}}}
    assert enrichment_guard.evaluate(payload, tmp_path)[0] == "deny"


@pytest.mark.parametrize("key", ["Content", "ReplacementContent", "CodeContent", "Query"])
@pytest.mark.parametrize(
    "text", ["https://example.test/article", "/media/id/image.jpg", "../foo", "settings.json"]
)
def test_ignores_path_like_text_in_non_path_arguments(tmp_path: Path, key: str, text: str) -> None:
    args = {"PaTh": "work/output.md", key: text}
    assert enrichment_guard.evaluate(_call("WriteFile", args), tmp_path) == ("allow", "")


def test_allows_valid_nested_paths_and_ignores_non_path_strings(tmp_path: Path) -> None:
    args = {
        "Src": "work/source.md",
        "options": [
            "../foo",
            {"Dest": "work/target.md", "OutputFiles": ["work/target.md", "work/extra.md"]},
        ],
    }
    assert enrichment_guard.evaluate(_call("move_file", args), tmp_path) == ("allow", "")


def test_denies_link_escape_with_existing_or_missing_child(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (outside / "existing.md").touch()
    link = work / "link"
    if os.name == "nt":
        from _winapi import CreateJunction

        CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
        (work / "linked_env").symlink_to("/root/.env")
        assert (
            enrichment_guard.evaluate(_call("read_file", {"Path": "work/linked_env"}), tmp_path)[0]
            == "deny"
        )

    for path in ("work/link/existing.md", "work/link/missing.md"):
        for tool in ("read_file", "write_file"):
            assert enrichment_guard.evaluate(_call(tool, {"Path": path}), tmp_path)[0] == "deny"


@pytest.mark.parametrize("tool", ["finish", "Finish", " FINISH "])
def test_allows_builtin_finish_structured_output_tool(tmp_path: Path, tool: str) -> None:
    args = {
        "summary": "文章摘要",
        "key_takeaways": ["要点 1"],
        "tags": ["AI工程"],
        "reuse_contexts": ["复盘参考"],
        "topic": "AI工程",
    }
    assert enrichment_guard.evaluate(_call(tool, args), tmp_path) == ("allow", "")


@pytest.mark.parametrize("args", [None, [], "invalid", 123])
def test_denies_finish_tool_with_non_object_args(tmp_path: Path, args: Any) -> None:
    decision, reason = enrichment_guard.evaluate(_call("finish", args), tmp_path)
    assert decision == "deny"
    assert reason


@pytest.mark.parametrize(
    "tool", ["run_command", "read_url", "execute_url", "mcp_wechat_kb", "browser_open", "unknown"]
)
def test_denies_tools_outside_file_allowlist(tmp_path: Path, tool: str) -> None:
    assert enrichment_guard.evaluate(_call(tool, {"path": "work/example"}), tmp_path)[0] == "deny"


@pytest.mark.parametrize(
    "args",
    [
        {},
        [],
        {"Query": "https://example.test/article"},
        {"Content": ["work/pretend-path.md", {"text": "../foo"}]},
        {"Paths": []},
        {"Path": ""},
        {"Path": 1},
        {"Path": {"NestedPath": "work/output.md"}},
        {"Paths": ["work/output.md", False]},
    ],
)
def test_denies_missing_or_invalid_path_args(tmp_path: Path, args: Any) -> None:
    assert enrichment_guard.evaluate(_call("read_file", args), tmp_path)[0] == "deny"


def _run_guard(script: Path, cwd: Path, payload: str, *options: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-I", str(script), *options],
        input=payload,
        cwd=cwd,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert not proc.stderr
    return json.loads(proc.stdout)


def test_copied_hook_uses_session_root_and_accepts_explicit_override(tmp_path: Path) -> None:
    script = tmp_path / "session" / ".agents" / "hooks" / "enrichment_guard.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(enrichment_guard.__file__, script)
    path = str(script.parents[2] / "work" / "nested" / "file.md")
    payload = {**_call("ReadFile", {"path": path}), "cwd": str(tmp_path)}

    assert _run_guard(script, tmp_path, json.dumps(payload)) == {"decision": "allow"}
    assert (
        _run_guard(script, tmp_path, json.dumps(payload), "--root", str(tmp_path))["decision"]
        == "deny"
    )
    payload = _call("read_file", {"path": "/app/data/articles/example.md"})
    assert _run_guard(script, tmp_path, json.dumps(payload))["decision"] == "deny"


def test_original_script_uses_payload_cwd_or_process_cwd(tmp_path: Path) -> None:
    script = Path(enrichment_guard.__file__)
    sandbox = tmp_path / "sandbox"
    payload = _call("read_file", {"Path": str(sandbox / "schema.json")})
    assert _run_guard(script, tmp_path, json.dumps(payload))["decision"] == "deny"
    assert _run_guard(script, tmp_path, json.dumps({**payload, "cwd": str(sandbox)})) == {
        "decision": "allow"
    }
    payload = _call("read_file", {"Path": str(tmp_path / "schema.json")})
    assert _run_guard(script, tmp_path, json.dumps(payload)) == {"decision": "allow"}


@pytest.mark.parametrize("payload", ["", "not-json", "[]", "{}", '{"toolCall": []}'])
def test_hook_denies_malformed_payload(tmp_path: Path, payload: str) -> None:
    output = _run_guard(Path(enrichment_guard.__file__), tmp_path, payload, "--root", str(tmp_path))
    assert output["decision"] == "deny"
    assert output["reason"]
