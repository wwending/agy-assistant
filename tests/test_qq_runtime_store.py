"""Unit tests for QQRuntimeStore (encrypted SQLite Channel Runtime Config)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.channels.qq.runtime_store import QQRuntimeStore, mask_secret
from app.config import Settings


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "data_dir": tmp_path,
        "session_secret": "test-session-secret-0123456789",
        "qq_bot_app_id": "102000001",
        "qq_bot_app_secret": "env-secret-abcd",
        "qq_bot_sandbox": False,
        "allowed_qq_user_openids": "ENV_OPENID_1, ENV_OPENID_2",
        "qq_allow_outbound_urls": False,
        "qq_enable_markdown": True,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_mask_secret_variants() -> None:
    assert mask_secret("") == ""
    assert mask_secret("   ") == ""
    assert mask_secret("abc") == "已配置"
    assert mask_secret("abcd") == "已配置（尾号 abcd）"
    assert mask_secret("super-secret-9876") == "已配置（尾号 9876）"


def test_env_fallback_when_no_sqlite_row(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = QQRuntimeStore(settings)

    eff = store.load_effective()
    assert eff.source == "env"
    assert eff.has_override is False
    assert eff.enabled is True
    assert eff.app_id == "102000001"
    assert eff.app_secret == "env-secret-abcd"
    assert eff.has_secret is True
    assert eff.has_stored_secret is False
    assert eff.secret_decryption_error is False
    assert eff.sandbox is False
    assert eff.allowed_user_openids == ("ENV_OPENID_1", "ENV_OPENID_2")
    assert eff.allow_outbound_urls is False
    assert eff.enable_markdown is True
    assert eff.updated_at is None
    assert "env-secret-abcd" not in repr(eff)

    projected = eff.to_settings(settings)
    assert projected.qq_bot_app_id == "102000001"
    assert projected.qq_bot_app_secret == "env-secret-abcd"
    assert projected.allowed_qq_users == {"ENV_OPENID_1", "ENV_OPENID_2"}


def test_save_config_encrypts_secret_at_rest_and_uses_wal(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = QQRuntimeStore(settings)

    eff = store.save_config(
        app_id="102999999",
        app_secret="top-secret-xyz9",
        sandbox=True,
        allow_outbound_urls=True,
        enable_markdown=False,
    )
    assert eff.source == "sqlite"
    assert eff.has_override is True
    assert eff.app_id == "102999999"
    assert eff.app_secret == "top-secret-xyz9"
    assert eff.has_secret is True
    assert eff.has_stored_secret is True
    assert eff.secret_decryption_error is False
    assert eff.sandbox is True
    assert eff.allow_outbound_urls is True
    assert eff.enable_markdown is False
    assert eff.allowed_user_openids == ("ENV_OPENID_1", "ENV_OPENID_2")
    assert eff.updated_at is not None

    conn = sqlite3.connect(str(settings.db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
        row = conn.execute(
            "SELECT config_json FROM channel_runtime_configs WHERE channel = 'qq'"
        ).fetchone()
        assert row is not None
        raw_json = str(row[0])
        assert "top-secret-xyz9" not in raw_json
        parsed = json.loads(raw_json)
        assert parsed["app_secret_enc"]
        assert "app_secret" not in parsed
    finally:
        conn.close()


def test_save_config_preserves_secret_on_blank_and_clears_when_requested(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = QQRuntimeStore(settings)

    # First write with blank secret materializes env secret.
    eff1 = store.save_config(app_id="102000002", app_secret="", sandbox=True)
    assert eff1.app_secret == "env-secret-abcd"
    assert eff1.has_stored_secret is True

    # Subsequent write with None/blank secret preserves existing stored secret.
    store.save_config(app_id="102000002", app_secret="new-secret-4321")
    eff2 = store.save_config(app_id="102000003", app_secret="")
    assert eff2.app_id == "102000003"
    assert eff2.app_secret == "new-secret-4321"

    eff3 = store.save_config(clear_secret=True)
    assert eff3.app_secret == ""
    assert eff3.has_secret is False
    assert eff3.has_stored_secret is False
    assert eff3.secret_decryption_error is False


def test_full_override_remove_env_openid_persists_across_restarts(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store1 = QQRuntimeStore(settings)

    eff = store1.remove_allowed_user("ENV_OPENID_1")
    assert eff.source == "sqlite"
    assert eff.allowed_user_openids == ("ENV_OPENID_2",)
    assert eff.app_id == "102000001"
    assert eff.app_secret == "env-secret-abcd"

    # Simulate process restart with a fresh store instance.
    store2 = QQRuntimeStore(settings)
    reloaded = store2.load_effective()
    assert reloaded.source == "sqlite"
    assert reloaded.allowed_user_openids == ("ENV_OPENID_2",)

    # Adding a user appends without duplicates.
    added = store2.add_allowed_user("NEW_OPENID_3")
    assert added.allowed_user_openids == ("ENV_OPENID_2", "NEW_OPENID_3")
    added_again = store2.add_allowed_user("NEW_OPENID_3")
    assert added_again.allowed_user_openids == ("ENV_OPENID_2", "NEW_OPENID_3")

    # Reset deletes row and reverts to .env defaults.
    reset = store2.reset_to_env()
    assert reset.source == "env"
    assert reset.has_override is False
    assert reset.allowed_user_openids == ("ENV_OPENID_1", "ENV_OPENID_2")


def test_session_secret_rotation_degrades_gracefully(tmp_path: Path) -> None:
    settings_v1 = _make_settings(tmp_path, session_secret="secret-key-v1")
    store_v1 = QQRuntimeStore(settings_v1)
    store_v1.save_config(app_id="102000001", app_secret="stored-secret-5555")

    settings_v2 = _make_settings(tmp_path, session_secret="secret-key-v2-rotated")
    store_v2 = QQRuntimeStore(settings_v2)

    eff = store_v2.load_effective()
    assert eff.source == "sqlite"
    assert eff.app_id == "102000001"
    assert eff.app_secret == ""
    assert eff.has_secret is False
    assert eff.has_stored_secret is True
    assert eff.secret_decryption_error is True
    assert eff.is_configured is False

    # Re-entering app_secret under the rotated key recovers cleanly.
    recovered = store_v2.save_config(app_secret="reentered-secret-7777")
    assert recovered.app_secret == "reentered-secret-7777"
    assert recovered.has_secret is True
    assert recovered.has_stored_secret is True
    assert recovered.secret_decryption_error is False


def test_corrupt_ciphertext_in_sqlite_degrades_gracefully(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = QQRuntimeStore(settings)
    store.save_config(app_id="102000001", app_secret="valid-secret")

    conn = sqlite3.connect(str(settings.db_path))
    try:
        conn.execute(
            "UPDATE channel_runtime_configs SET config_json = ? WHERE channel = 'qq'",
            (json.dumps({"app_id": "102000001", "app_secret_enc": "!!!not-base64!!!"}),),
        )
        conn.commit()
    finally:
        conn.close()

    eff = store.load_effective()
    assert eff.app_secret == ""
    assert eff.has_stored_secret is True
    assert eff.secret_decryption_error is True


def test_save_qr_onboarding_and_validation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, allowed_qq_user_openids="ENV_OWNER")
    store = QQRuntimeStore(settings)

    eff = store.save_qr_onboarding(
        app_id="102888888",
        app_secret="qr-secret-2026",
        owner_openid="QR_OWNER_1",
    )
    assert eff.source == "sqlite"
    assert eff.app_id == "102888888"
    assert eff.app_secret == "qr-secret-2026"
    assert eff.enabled is True
    assert eff.sandbox is False
    assert eff.allowed_user_openids == ("ENV_OWNER", "QR_OWNER_1")

    with pytest.raises(ValueError):
        store.add_allowed_user("   ")
    with pytest.raises(ValueError):
        store.remove_allowed_user("")
    with pytest.raises(ValueError):
        store.save_qr_onboarding(app_id="", app_secret="abc")
