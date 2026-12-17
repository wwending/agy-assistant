from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.workspace_overlay import main, render_mcp_config, render_settings

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_SETTINGS = REPO_ROOT / "workspace_template" / "settings.json"
TEMPLATE_MCP = REPO_ROOT / "workspace_template" / ".agents" / "mcp_config.json.template"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_render_settings_template_only_rewrites_paths(tmp_path: Path) -> None:
    out_path = tmp_path / "home" / ".gemini" / "antigravity-cli" / "settings.json"
    result = render_settings(
        template_path=TEMPLATE_SETTINGS,
        output_path=out_path,
        workspace_dir="/srv/custom/agy/",
        assistant_home="/srv/custom/",
    )

    assert out_path.is_file()
    assert b"\r" not in out_path.read_bytes()
    assert result == _read_json(out_path)
    deny_rules = result["permissions"]["deny"]
    assert "write_file(/srv/custom/agy/.agents/)" in deny_rules
    assert "write_file(/srv/custom/.gemini/antigravity-cli/settings.json)" in deny_rules
    assert "write_file(/srv/custom/agy/settings.json)" in deny_rules
    assert "read_file(/app/private_overlay/)" in deny_rules
    if os.name == "posix":
        assert stat.S_IMODE(out_path.stat().st_mode) == 0o600


def test_render_settings_merges_additive_overlay_and_dedups(tmp_path: Path) -> None:
    overlay_path = tmp_path / "overlay" / "settings.json"
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_text(
        json.dumps(
            {
                "$schema": "https://antigravity.google/schemas/v1/settings.json",
                "permissions": {
                    "allow": [
                        "mcp(wechat-kb/*)",
                        "mcp(amap-maps/*)",
                        "mcp(amap-maps/*)",
                    ],
                    "ask": ["command(npm)"],
                    "deny": [
                        "read_file(/etc/shadow)",
                        "write_file(/home/assistant/agy/private_notes/)",
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    out_path = tmp_path / "out" / "settings.json"
    result = render_settings(
        template_path=TEMPLATE_SETTINGS,
        output_path=out_path,
        workspace_dir="/data/workspace",
        assistant_home="/data/home",
        overlay_path=overlay_path,
    )

    perms = result["permissions"]
    # Built-in sandbox fields preserved
    assert result["enableTerminalSandbox"] is True
    assert result["allowNonWorkspaceAccess"] is False
    assert result["toolPermission"] == "proceed-in-sandbox"

    # Deduped allow list with explicit overlay rule appended
    assert perms["allow"].count("mcp(wechat-kb/*)") == 1
    assert perms["allow"].count("mcp(amap-maps/*)") == 1
    assert perms["allow"][-1] == "mcp(amap-maps/*)"

    # Ask & deny rules merged and path-rewritten without losing built-in denies
    assert perms["ask"] == ["command(npm)"]
    assert "read_file(/etc/shadow)" in perms["deny"]
    assert perms["deny"].count("read_file(/etc/shadow)") == 1
    assert "read_file(/app/private_overlay/)" in perms["deny"]
    assert "write_file(/data/workspace/private_notes/)" in perms["deny"]


@pytest.mark.parametrize(
    "payload",
    [
        {"enableTerminalSandbox": False, "permissions": {"allow": ["mcp(amap-maps/*)"]}},
        {"allowNonWorkspaceAccess": True},
        {"toolPermission": "auto"},
        {"agentMode": "auto"},
        {"unknownKey": 123},
        {"permissions": "not-a-dict"},
        {"permissions": {"extra": ["mcp(a/*)"]}},
        {"permissions": {"allow": "mcp(amap-maps/*)"}},
        {"permissions": {"allow": [123]}},
        {"permissions": {"deny": ["   "]}},
    ],
)
def test_render_settings_rejects_invalid_or_unsafe_overlay(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    overlay_path = tmp_path / "settings.json"
    overlay_path.write_text(json.dumps(payload), encoding="utf-8")
    out_path = tmp_path / "out.json"

    with pytest.raises(ValueError):
        render_settings(
            template_path=TEMPLATE_SETTINGS,
            output_path=out_path,
            workspace_dir="/home/assistant/agy",
            assistant_home="/home/assistant",
            overlay_path=overlay_path,
        )
    assert not out_path.exists()


def test_render_settings_rejects_malformed_json_non_object_and_dir_overlay(tmp_path: Path) -> None:
    out_path = tmp_path / "out.json"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        render_settings(
            TEMPLATE_SETTINGS,
            out_path,
            "/home/assistant/agy",
            "/home/assistant",
            overlay_path=bad_json,
        )

    array_json = tmp_path / "array.json"
    array_json.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        render_settings(
            TEMPLATE_SETTINGS,
            out_path,
            "/home/assistant/agy",
            "/home/assistant",
            overlay_path=array_json,
        )

    dir_overlay = tmp_path / "dir.json"
    dir_overlay.mkdir()
    with pytest.raises(ValueError):
        render_settings(
            TEMPLATE_SETTINGS,
            out_path,
            "/home/assistant/agy",
            "/home/assistant",
            overlay_path=dir_overlay,
        )


def test_render_mcp_config_template_only(tmp_path: Path) -> None:
    ws_out = tmp_path / "ws" / ".agents" / "mcp_config.json"
    global_out = tmp_path / "home" / ".gemini" / "config" / "mcp_config.json"

    result = render_mcp_config(
        template_path=TEMPLATE_MCP,
        output_paths=[ws_out, global_out],
        bearer_token="tok-123",
    )

    assert result is not None
    servers = result["mcpServers"]
    assert set(servers.keys()) == {"wechat-kb", "agy-scheduler", "daily-briefing"}
    assert servers["wechat-kb"]["headers"]["Authorization"] == "Bearer tok-123"
    assert _read_json(ws_out) == result
    assert _read_json(global_out) == result
    assert b"\r" not in ws_out.read_bytes()
    if os.name == "posix":
        assert stat.S_IMODE(ws_out.stat().st_mode) == 0o600
        assert stat.S_IMODE(global_out.stat().st_mode) == 0o600


def test_render_mcp_config_merges_overlay_and_preserves_builtin(tmp_path: Path) -> None:
    overlay_path = tmp_path / "overlay" / "mcp_config.json"
    overlay_path.parent.mkdir(parents=True)
    overlay_path.write_text(
        json.dumps(
            {
                "$schema": "https://example.invalid/mcp.json",
                "mcpServers": {
                    "amap-maps": {
                        "url": "https://mcp.amap.com/mcp?key=secret-key",
                    },
                    "daily-briefing": {
                        "url": "http://127.0.0.1:8765/mcp/briefings-custom",
                        "headers": {"Authorization": "Bearer custom"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    ws_out = tmp_path / "ws" / "mcp_config.json"
    global_out = tmp_path / "global" / "mcp_config.json"

    result = render_mcp_config(
        template_path=TEMPLATE_MCP,
        output_paths=[ws_out, global_out],
        bearer_token="tok-xyz",
        overlay_path=overlay_path,
    )

    assert result is not None
    servers = result["mcpServers"]
    assert set(servers.keys()) == {"wechat-kb", "agy-scheduler", "daily-briefing", "amap-maps"}
    assert servers["wechat-kb"]["headers"]["Authorization"] == "Bearer tok-xyz"
    assert servers["agy-scheduler"]["headers"]["Authorization"] == "Bearer tok-xyz"
    assert servers["amap-maps"]["url"] == "https://mcp.amap.com/mcp?key=secret-key"
    assert servers["daily-briefing"]["url"] == "http://127.0.0.1:8765/mcp/briefings-custom"
    assert _read_json(ws_out) == result
    assert _read_json(global_out) == result


def test_render_mcp_config_overlay_only_when_token_unset(tmp_path: Path) -> None:
    overlay_path = tmp_path / "mcp_config.json"
    overlay_path.write_text(
        json.dumps({"mcpServers": {"amap-maps": {"url": "https://mcp.amap.com/mcp?key=k"}}}),
        encoding="utf-8",
    )
    ws_out = tmp_path / "ws" / "mcp_config.json"

    result = render_mcp_config(
        template_path=TEMPLATE_MCP,
        output_paths=[ws_out],
        bearer_token="   ",
        overlay_path=overlay_path,
    )
    assert result == {"mcpServers": {"amap-maps": {"url": "https://mcp.amap.com/mcp?key=k"}}}
    assert _read_json(ws_out) == result


def test_render_mcp_config_noop_when_token_and_overlay_absent(tmp_path: Path) -> None:
    ws_out = tmp_path / "ws" / "mcp_config.json"
    result = render_mcp_config(
        template_path=TEMPLATE_MCP,
        output_paths=[ws_out],
        bearer_token="",
        overlay_path=tmp_path / "missing.json",
    )
    assert result is None
    assert not ws_out.exists()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"mcpServers": {}, "unexpected": True},
        {"mcpServers": ["not-a-dict"]},
        {"mcpServers": {"": {"url": "https://example.test"}}},
        {"mcpServers": {"amap-maps": "not-an-object"}},
    ],
)
def test_render_mcp_config_rejects_invalid_overlay(tmp_path: Path, payload: dict[str, Any]) -> None:
    overlay_path = tmp_path / "mcp_config.json"
    overlay_path.write_text(json.dumps(payload), encoding="utf-8")
    out_path = tmp_path / "out.json"

    with pytest.raises(ValueError):
        render_mcp_config(
            template_path=TEMPLATE_MCP,
            output_paths=[out_path],
            bearer_token="tok",
            overlay_path=overlay_path,
        )
    assert not out_path.exists()


def test_render_mcp_config_rejects_malformed_json_and_dir_overlay(tmp_path: Path) -> None:
    out_path = tmp_path / "out.json"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        render_mcp_config(TEMPLATE_MCP, [out_path], "tok", overlay_path=bad_json)

    dir_overlay = tmp_path / "dir.json"
    dir_overlay.mkdir()
    with pytest.raises(ValueError):
        render_mcp_config(TEMPLATE_MCP, [out_path], "tok", overlay_path=dir_overlay)


def test_cli_subprocess_and_main_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overlay_dir = tmp_path / "overlay"
    overlay_dir.mkdir()
    settings_overlay = overlay_dir / "settings.json"
    settings_overlay.write_text(
        json.dumps({"permissions": {"allow": ["mcp(amap-maps/*)"]}}),
        encoding="utf-8",
    )
    mcp_overlay = overlay_dir / "mcp_config.json"
    mcp_overlay.write_text(
        json.dumps({"mcpServers": {"amap-maps": {"url": "https://mcp.amap.com/mcp?key=cli"}}}),
        encoding="utf-8",
    )

    settings_out = tmp_path / "settings.json"
    mcp_ws_out = tmp_path / "ws_mcp.json"
    mcp_global_out = tmp_path / "global_mcp.json"

    proc_settings = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.workspace_overlay",
            "settings",
            "--template",
            str(TEMPLATE_SETTINGS),
            "--overlay",
            str(settings_overlay),
            "--output",
            str(settings_out),
            "--workspace-dir",
            "/home/custom/agy",
            "--assistant-home",
            "/home/custom",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_settings.returncode == 0, proc_settings.stderr
    assert "mcp(amap-maps/*)" in _read_json(settings_out)["permissions"]["allow"]

    env = dict(os.environ)
    env["MCP_BEARER_TOKEN"] = "cli-bearer-token"
    proc_mcp = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.workspace_overlay",
            "mcp",
            "--template",
            str(TEMPLATE_MCP),
            "--overlay",
            str(mcp_overlay),
            "--output",
            str(mcp_ws_out),
            "--output",
            str(mcp_global_out),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_mcp.returncode == 0, proc_mcp.stderr
    assert "amap-maps" in _read_json(mcp_ws_out)["mcpServers"]
    assert "wechat-kb" in _read_json(mcp_global_out)["mcpServers"]

    # Invalid overlay returns non-zero exit code with ERROR: on stderr
    bad_overlay = tmp_path / "bad_settings.json"
    bad_overlay.write_text("{bad", encoding="utf-8")
    proc_bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.workspace_overlay",
            "settings",
            "--template",
            str(TEMPLATE_SETTINGS),
            "--overlay",
            str(bad_overlay),
            "--output",
            str(tmp_path / "ignored.json"),
            "--workspace-dir",
            "/home/custom/agy",
            "--assistant-home",
            "/home/custom",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_bad.returncode == 1
    assert proc_bad.stderr.startswith("ERROR:")

    # Direct main() invocation with MCP_BEARER_TOKEN env var
    monkeypatch.setenv("MCP_BEARER_TOKEN", "direct-token")
    direct_out = tmp_path / "direct_mcp.json"
    rc = main(
        [
            "mcp",
            "--template",
            str(TEMPLATE_MCP),
            "--overlay",
            str(mcp_overlay),
            "--output",
            str(direct_out),
        ]
    )
    assert rc == 0
    assert _read_json(direct_out)["mcpServers"]["wechat-kb"]["headers"]["Authorization"] == (
        "Bearer direct-token"
    )


def test_render_settings_syncs_enable_terminal_sandbox_while_preserving_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_false = tmp_path / "false.json"
    res_false = render_settings(
        template_path=TEMPLATE_SETTINGS,
        output_path=out_false,
        workspace_dir="/home/assistant/agy",
        assistant_home="/home/assistant",
        enable_terminal_sandbox=False,
    )
    assert res_false["enableTerminalSandbox"] is False
    assert res_false["allowNonWorkspaceAccess"] is False
    assert res_false["toolPermission"] == "proceed-in-sandbox"
    assert "command(sudo)" in res_false["permissions"]["deny"]
    assert "read_file(/app/private_overlay/)" in res_false["permissions"]["deny"]

    out_true = tmp_path / "true.json"
    res_true = render_settings(
        template_path=TEMPLATE_SETTINGS,
        output_path=out_true,
        workspace_dir="/home/assistant/agy",
        assistant_home="/home/assistant",
        enable_terminal_sandbox=True,
    )
    assert res_true["enableTerminalSandbox"] is True

    # CLI flag overrides env var; unset flag falls back to AGY_ENABLE_SANDBOX
    monkeypatch.setenv("AGY_ENABLE_SANDBOX", "false")
    env_out = tmp_path / "env_false.json"
    assert (
        main(
            [
                "settings",
                "--template",
                str(TEMPLATE_SETTINGS),
                "--output",
                str(env_out),
                "--workspace-dir",
                "/home/assistant/agy",
                "--assistant-home",
                "/home/assistant",
            ]
        )
        == 0
    )
    assert _read_json(env_out)["enableTerminalSandbox"] is False

    cli_out = tmp_path / "cli_true.json"
    assert (
        main(
            [
                "settings",
                "--template",
                str(TEMPLATE_SETTINGS),
                "--output",
                str(cli_out),
                "--workspace-dir",
                "/home/assistant/agy",
                "--assistant-home",
                "/home/assistant",
                "--enable-terminal-sandbox",
                "true",
            ]
        )
        == 0
    )
    assert _read_json(cli_out)["enableTerminalSandbox"] is True

    # Blank value preserves template default (True)
    monkeypatch.setenv("AGY_ENABLE_SANDBOX", "   ")
    blank_out = tmp_path / "blank.json"
    assert (
        main(
            [
                "settings",
                "--template",
                str(TEMPLATE_SETTINGS),
                "--output",
                str(blank_out),
                "--workspace-dir",
                "/home/assistant/agy",
                "--assistant-home",
                "/home/assistant",
            ]
        )
        == 0
    )
    assert _read_json(blank_out)["enableTerminalSandbox"] is True

    # Invalid boolean fails cleanly with non-zero exit code and ERROR: on stderr
    proc_invalid = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.workspace_overlay",
            "settings",
            "--template",
            str(TEMPLATE_SETTINGS),
            "--output",
            str(tmp_path / "invalid.json"),
            "--workspace-dir",
            "/home/assistant/agy",
            "--assistant-home",
            "/home/assistant",
            "--enable-terminal-sandbox",
            "maybe",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_invalid.returncode == 1
    assert proc_invalid.stderr.startswith("ERROR:")


@pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None,
    reason="POSIX bash required to run deploy/docker-entrypoint.sh",
)
def test_docker_entrypoint_end_to_end_overlay_idempotent(tmp_path: Path) -> None:
    overlay_dir = tmp_path / "overlay"
    overlay_dir.mkdir(parents=True)
    (overlay_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"amap-maps": {"url": "https://mcp.amap.com/mcp?key=e2e"}}}),
        encoding="utf-8",
    )
    (overlay_dir / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["mcp(amap-maps/*)"]}}),
        encoding="utf-8",
    )

    home_dir = tmp_path / "home"
    ws_dir = home_dir / "agy"
    data_dir = tmp_path / "data"

    env = dict(os.environ)
    env.update(
        {
            "APP_DIR": str(REPO_ROOT),
            "TEMPLATE_DIR": str(REPO_ROOT / "workspace_template"),
            "OVERLAY_DIR": str(overlay_dir),
            "DATA_DIR": str(data_dir),
            "HOME": str(home_dir),
            "AGY_WORKSPACE": str(ws_dir),
            "AGY_USER": "",
            "AI_BACKEND": "agy",
            "AGY_ENABLE_SANDBOX": "false",
            "MCP_BEARER_TOKEN": "e2e-token",
        }
    )

    entrypoint = REPO_ROOT / "deploy" / "docker-entrypoint.sh"
    first = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0, first.stderr

    # Custom live MEMORY.md must not be clobbered on restart
    live_memory = ws_dir / "MEMORY.md"
    live_memory.write_text("# Live Personal Memory\n", encoding="utf-8")

    second = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0, second.stderr

    assert live_memory.read_text(encoding="utf-8") == "# Live Personal Memory\n"

    ws_mcp = ws_dir / ".agents" / "mcp_config.json"
    global_mcp = home_dir / ".gemini" / "config" / "mcp_config.json"
    settings_out = home_dir / ".gemini" / "antigravity-cli" / "settings.json"

    for path in (ws_mcp, global_mcp, settings_out):
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    ws_servers = _read_json(ws_mcp)["mcpServers"]
    global_servers = _read_json(global_mcp)["mcpServers"]
    assert set(ws_servers.keys()) == {"wechat-kb", "agy-scheduler", "daily-briefing", "amap-maps"}
    assert ws_servers == global_servers

    settings_data = _read_json(settings_out)
    assert settings_data["enableTerminalSandbox"] is False
    assert settings_data["permissions"]["allow"].count("mcp(amap-maps/*)") == 1
    assert "read_file(/app/private_overlay/)" in settings_data["permissions"]["deny"]
