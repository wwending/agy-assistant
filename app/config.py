"""Application configuration loaded from environment variables and `.env`."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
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
    qq_bot_app_id: str = ""
    qq_bot_app_secret: str = Field(default="", repr=False)
    qq_bot_sandbox: bool = False
    allowed_qq_user_openids: str = ""
    qq_allow_group_chat: bool = False
    allowed_qq_group_openids: str = ""
    qq_allow_outbound_urls: bool = False
    qq_enable_markdown: bool = False
    qq_gateway_intents: int = 1 << 25  # GROUP_AND_C2C_EVENT
    http_proxy: str = ""
    codex_bin: str = "/root/.local/bin/codex"
    codex_model: str = ""
    codex_timeout_seconds: int = 180
    annotation_window_minutes: int = 10

    # Shared Inbound Coalescing (QQ & Telegram)
    message_coalesce_text_ms: int = 800
    message_coalesce_media_ms: int = 1500
    message_coalesce_max_wait_ms: int = 8000
    message_coalesce_max_batch_size: int = 20

    host: str = "127.0.0.1"
    port: int = 8765

    # Pluggable AI Backend selection: "auto" | "agy" | "none" (ADR-0008)
    ai_backend: str = "auto"

    # Antigravity (agy) CLI Personal Assistant & Enrichment settings (ADR-0004 / ADR-0005)
    agy_bin: str = "/usr/local/bin/agy"
    agy_user: str = "assistant"
    agy_workspace: Path = Path("/home/assistant/agy")
    agy_chat_model: str = "gemini-4-neon-medium"
    agy_deep_model: str = "gemini-4-neon-high"
    agy_routine_model: str = "gemini-4-hydrogen-xhigh"
    agy_compact_model: str = "gemini-4-hydrogen-medium"
    agy_cli_auto_compact_override: str = ""
    agy_turn_timeout_seconds: int = 300
    # Legacy setting retained for `.env` backwards compatibility; auto-compaction is now native in `agy`.
    agy_compact_token_threshold: int = 80000
    agy_interactive_concurrency: int = 2
    agy_background_concurrency: int = 1
    agy_enable_sandbox: bool = True
    agy_persistent_sessions: bool = True
    agy_session_idle_ttl_seconds: float = 1200.0
    agy_max_persistent_sessions: int = 2
    morning_brief_enabled: bool = True
    morning_brief_time: str = "08:30"
    morning_brief_target_session_keys: str = ""
    nightly_memory_time: str = "23:45"

    # Daily Briefing (long-form archive-first news/tech/knowledge edition, ADR-0011)
    daily_briefing_enabled: bool = False
    daily_briefing_time: str = "06:00"
    daily_briefing_model: str = ""
    daily_briefing_timeout_seconds: int = 600
    daily_briefing_retry_delay_seconds: int = 300
    daily_briefing_target_session_key: str = ""

    @property
    def qq_api_base_url(self) -> str:
        if self.qq_bot_sandbox:
            return "https://sandbox.api.sgroup.qq.com"
        return "https://api.sgroup.qq.com"

    @property
    def qq_bot_configured(self) -> bool:
        return bool(self.qq_bot_app_id.strip() and self.qq_bot_app_secret.strip())

    @property
    def allowed_qq_users(self) -> set[str]:
        return {
            openid for part in self.allowed_qq_user_openids.split(",") if (openid := part.strip())
        }

    @property
    def allowed_qq_groups(self) -> set[str]:
        return {
            openid for part in self.allowed_qq_group_openids.split(",") if (openid := part.strip())
        }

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
    def primary_qq_session_key(self) -> str | None:
        """Return the C2C session key for the first configured QQ user OpenID, if any."""
        for part in self.allowed_qq_user_openids.split(","):
            openid = part.strip()
            if openid:
                return f"qq:c2c:{openid}"
        return None

    @property
    def resolved_daily_briefing_target(self) -> str | None:
        """Resolve the default Proactive Job destination for Daily Briefing (prefers QQ C2C)."""
        explicit = self.daily_briefing_target_session_key.strip()
        if explicit:
            return explicit
        return self.primary_qq_session_key or self.primary_telegram_session_key

    @property
    def resolved_morning_brief_targets(self) -> list[str]:
        """Resolve Proactive Job delivery targets for Morning Check-in (`morning-brief`)."""
        from app.channels.base import normalize_session_key, parse_session_key

        raw = self.morning_brief_target_session_keys.strip()
        if raw:
            targets: list[str] = []
            seen: set[tuple[str, str | None, str]] = set()
            for part in raw.split(","):
                token = part.strip()
                if not token:
                    continue
                normalized = normalize_session_key(token)
                channel, scope, target = parse_session_key(normalized)
                canon = (channel.strip().lower(), scope.strip().lower() if scope else None, target)
                if canon not in seen:
                    seen.add(canon)
                    targets.append(normalized)
            return targets

        default_target = self.primary_telegram_session_key or self.primary_qq_session_key
        return [default_target] if default_target is not None else []

    @property
    def resolved_daily_briefing_model(self) -> str:
        """Resolve the AI model used to generate Daily Briefings (defaults to chat model)."""
        explicit = self.daily_briefing_model.strip()
        return explicit if explicit else self.agy_chat_model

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
    def briefings_dir(self) -> Path:
        """Directory storing per-day Daily Briefing Markdown archives (`YYYY-MM-DD.md`)."""
        return self.data_dir / "briefings"

    @property
    def normalized_base_url(self) -> str:
        """Public base URL with any trailing slash stripped."""
        return self.public_base_url.rstrip("/")


def get_settings() -> Settings:
    """Load and return a fresh Settings instance."""
    return Settings()
