from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def _env_to_dict(raw_env: Any) -> dict[str, str]:
    """Normalize Compose `environment` mapping or KEY=VALUE list into a dict."""
    if isinstance(raw_env, dict):
        return {str(k): str(v) for k, v in raw_env.items()}
    if isinstance(raw_env, list):
        result: dict[str, str] = {}
        for item in raw_env:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                result[k] = v
        return result
    return {}


def test_docker_artifacts_exist() -> None:
    expected_files = [
        REPO_ROOT / "Dockerfile",
        REPO_ROOT / ".dockerignore",
        REPO_ROOT / "docker-compose.yml",
        REPO_ROOT / "docker-compose.agy.yml",
        REPO_ROOT / "deploy" / "docker-entrypoint.sh",
        REPO_ROOT / "deploy" / "Caddyfile.docker",
    ]
    for path in expected_files:
        assert path.is_file(), f"Missing Docker deployment artifact: {path.relative_to(REPO_ROOT)}"


def test_legacy_systemd_scripts_removed() -> None:
    removed_files = [
        REPO_ROOT / "deploy" / "wechat-article-kb.service",
        REPO_ROOT / "deploy" / "enable_host_services.sh",
        REPO_ROOT / "deploy" / "setup_assistant_host.sh",
        REPO_ROOT / "deploy" / "Caddyfile.snippet",
    ]
    for path in removed_files:
        assert not path.exists(), (
            f"Legacy host systemd file must be removed: {path.relative_to(REPO_ROOT)}"
        )


def test_dockerfile_is_neutral_pure_python_without_agy() -> None:
    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM python:3.11-slim" in dockerfile_text
    assert "useradd -m -s /bin/bash assistant" in dockerfile_text
    assert "pip install --no-cache-dir ." in dockerfile_text
    assert "COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh" in dockerfile_text
    assert "chmod 0755 /usr/local/bin/docker-entrypoint.sh" in dockerfile_text
    assert "EXPOSE 8765" in dockerfile_text
    assert "HEALTHCHECK" in dockerfile_text
    assert "http://127.0.0.1:8765/health" in dockerfile_text
    assert 'ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]' in dockerfile_text
    assert (
        'CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]' in dockerfile_text
    )

    # Core image MUST remain strictly neutral: never bake in or install `agy`
    assert not re.search(r"\bagy\b", dockerfile_text, flags=re.IGNORECASE), (
        "Core Dockerfile must not bake in or reference `agy` binary installation"
    )


def test_dockerignore_excludes_secrets_data_and_dev_artifacts() -> None:
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".coverage",
        "data/",
        "private_overlay/",
        ".env",
        ".env.*",
        "tests/",
        "*.egg-info",
    ):
        assert required in lines, f"Missing expected .dockerignore rule: {required}"


def test_docker_compose_base_config() -> None:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert isinstance(compose, dict)

    services = compose["services"]
    assert "app" in services
    assert "caddy" in services

    app_svc = services["app"]
    assert app_svc["build"] == "."
    assert app_svc["restart"] == "unless-stopped"
    assert app_svc["env_file"] == ".env" or ".env" in app_svc["env_file"]

    app_env = _env_to_dict(app_svc.get("environment"))
    assert app_env["DATA_DIR"] == "/app/data"
    assert app_env["HOST"] == "0.0.0.0"
    assert app_env["PORT"] == "8765"

    assert "127.0.0.1:${PORT:-8765}:8765" in app_svc["ports"]
    assert "host.docker.internal:host-gateway" in app_svc["extra_hosts"]
    assert "./data:/app/data" in app_svc["volumes"]
    assert "./plugins:/app/plugins" in app_svc["volumes"]
    assert "./private_overlay:/app/private_overlay:ro" in app_svc["volumes"]

    caddy_svc = services["caddy"]
    assert caddy_svc["image"] == "caddy:2-alpine"
    assert caddy_svc["profiles"] == ["caddy"]
    assert caddy_svc["restart"] == "unless-stopped"
    assert "80:80" in caddy_svc["ports"]
    assert "443:443" in caddy_svc["ports"]
    assert "443:443/udp" in caddy_svc["ports"]
    caddy_env = _env_to_dict(caddy_svc.get("environment"))
    assert caddy_env["PUBLIC_DOMAIN"] == "${PUBLIC_DOMAIN:-kb.example.com}"
    assert "./deploy/Caddyfile.docker:/etc/caddy/Caddyfile:ro" in caddy_svc["volumes"]
    assert "caddy_data:/data" in caddy_svc["volumes"]
    assert "caddy_config:/config" in caddy_svc["volumes"]
    assert "app" in caddy_svc["depends_on"]

    volumes = compose["volumes"]
    assert "caddy_data" in volumes
    assert "caddy_config" in volumes


def test_docker_compose_agy_overlay_config() -> None:
    overlay_path = REPO_ROOT / "docker-compose.agy.yml"
    raw_text = overlay_path.read_text(encoding="utf-8")
    compose = yaml.safe_load(raw_text)
    assert isinstance(compose, dict)

    app_svc = compose["services"]["app"]
    env = _env_to_dict(app_svc.get("environment"))
    assert env["AI_BACKEND"] == "agy"
    assert env["AGY_ENABLE_SANDBOX"].lower() == "false"
    assert env["AGY_BIN"] == "/usr/local/bin/agy"
    assert env["AGY_USER"] == "assistant"
    assert env["AGY_WORKSPACE"] == "/home/assistant/agy"

    volumes = app_svc["volumes"]
    assert "${AGY_HOST_BIN:-/usr/local/bin/agy}:/usr/local/bin/agy:ro" in volumes
    assert "assistant_home:/home/assistant" in volumes
    assert "assistant_home" in compose["volumes"]

    # Header documents compose overlay usage and one-time OAuth login
    assert "docker compose -f docker-compose.yml -f docker-compose.agy.yml up -d" in raw_text
    assert "agy acp --login" in raw_text


def test_caddyfile_docker_config() -> None:
    caddyfile = (REPO_ROOT / "deploy" / "Caddyfile.docker").read_text(encoding="utf-8")
    assert "{$PUBLIC_DOMAIN:kb.example.com}" in caddyfile
    assert "reverse_proxy app:8765" in caddyfile
    assert "flush_interval -1" in caddyfile
    assert "read_timeout 120s" in caddyfile
    assert "write_timeout 120s" in caddyfile


def test_docker_entrypoint_lf_endings_and_idempotency_guards() -> None:
    entrypoint_path = REPO_ROOT / "deploy" / "docker-entrypoint.sh"
    raw_bytes = entrypoint_path.read_bytes()
    assert b"\r" not in raw_bytes, "deploy/docker-entrypoint.sh must use LF line endings only"

    text = raw_bytes.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert 'mkdir -p "$DATA_DIR"' in text
    assert "private_overlay" in text
    assert "workspace_template" in text
    assert "MEMORY.md" in text
    assert "GEMINI.md" in text
    assert "mcp_config.json.template" in text
    assert "mcp_config.json" in text
    assert "MCP_BEARER_TOKEN" in text
    assert "settings.json" in text
    assert "app.workspace_overlay" in text
    assert "--enable-terminal-sandbox" in text
    assert "AGY_ENABLE_SANDBOX" in text
    assert "/home/assistant/agy" in text
    assert "/home/assistant/.gemini" in text
    assert 'git -C "$workspace_dir" init -q' in text
    assert 'chown -R "$ASSISTANT_USER:$ASSISTANT_USER"' in text
    assert text.rstrip().endswith('exec "$@"')


def test_env_example_and_deploy_workflow_updated_for_docker() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "AI_BACKEND=auto" in env_example
    assert "PUBLIC_DOMAIN=kb.example.com" in env_example
    assert "host.docker.internal:7890" in env_example
    assert "AGY_ENABLE_SANDBOX=false" in env_example
    assert "python -m app.cli set-password" in env_example

    deploy_wf_text = (REPO_ROOT / ".github" / "workflows" / "deploy.yml").read_text(
        encoding="utf-8"
    )
    deploy_wf = yaml.safe_load(deploy_wf_text)
    assert isinstance(deploy_wf, dict)
    assert "docker compose" in deploy_wf_text
    assert "wechat-article-kb.service" not in deploy_wf_text
    assert "systemd" not in deploy_wf_text
