"""Application configuration loaded from environment variables and `.env`."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for the WeChat Article Knowledge Base service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    data_dir: Path = Path("./data")
    plugins_dir: Path = Path("./plugins")
    public_base_url: str = "https://kb.example.com"
    assistant_name: str = "Assistant"
    web_password: str = "change-me"
    session_secret: str = "change-me-session-secret"
    mcp_bearer_token: str = "change-me-mcp-token"
    telegram_bot_token: str = ""
    allowed_telegram_user_ids: str = ""
    http_proxy: str = ""
    codex_bin: str = "/root/.local/bin/codex"
    codex_model: str = ""
    codex_timeout_seconds: int = 180
    annotation_window_minutes: int = 10
    host: str = "127.0.0.1"
    port: int = 8765

    # Antigravity (agy) CLI Personal Assistant & Enrichment settings (ADR-0004 / ADR-0005)
    agy_bin: str = "/usr/local/bin/agy"
    agy_user: str = "assistant"
    agy_workspace: Path = Path("/home/assistant/agy")
    agy_chat_model: str = "gemini-4-neon-medium"
    agy_deep_model: str = "gemini-4-neon-high"
    agy_routine_model: str = "gemini-3.8-flash-medium"
    agy_turn_timeout_seconds: int = 300
    agy_compact_token_threshold: int = 80000
    agy_enable_sandbox: bool = True
    morning_brief_enabled: bool = True
    morning_brief_time: str = "08:30"
    nightly_memory_time: str = "23:45"

    @property
    def allowed_tg_ids(self) -> set[int]:
        """Return the set of whitelisted Telegram numeric user IDs."""
        ids: set[int] = set()
        for part in self.allowed_telegram_user_ids.split(","):
            raw = part.strip()
            if not raw:
                continue
            try:
                ids.add(int(raw))
            except ValueError:
                continue
        return ids

    @property
    def primary_telegram_session_key(self) -> str | None:
        """Return the session key for the first valid configured Telegram user ID."""
        for part in self.allowed_telegram_user_ids.split(","):
            try:
                chat_id = int(part.strip())
            except ValueError:
                continue
            return f"telegram:{chat_id}"
        return None

    @property
    def db_path(self) -> Path:
        """Path to the SQLite Knowledge Base database file."""
        return self.data_dir / "kb.sqlite3"

    @property
    def assistant_db_path(self) -> Path:
        """Path to the SQLite database storing Assistant Sessions and Proactive Jobs."""
        return self.data_dir / "assistant.sqlite3"

    @property
    def articles_dir(self) -> Path:
        """Directory storing per-article Markdown files and localized images."""
        return self.data_dir / "articles"

    @property
    def normalized_base_url(self) -> str:
        """Public base URL with any trailing slash stripped."""
        return self.public_base_url.rstrip("/")


def get_settings() -> Settings:
    """Load and return a fresh Settings instance."""
    return Settings()
