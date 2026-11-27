"""Pydantic v2 domain models aligned with GLOSSARY.md."""

from __future__ import annotations

from pydantic import BaseModel, Field


class Annotation(BaseModel):
    """A personal note bound to a specific Article."""

    id: int
    article_id: str
    content: str
    source: str
    created_at: str


class ArticleSummary(BaseModel):
    """Compact representation of a captured Article (without full Markdown body)."""

    id: str
    canonical_url: str
    original_url: str
    title: str
    official_account: str
    publish_time: str | None = None
    source_type: str = "wechat"
    summary: str = ""
    key_takeaways: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    reuse_contexts: list[str] = Field(default_factory=list)
    topic: str = ""
    status: str = "unenriched"
    capture_count: int = 1
    first_captured_at: str
    last_captured_at: str
    annotations_count: int = 0


class ArticleDetail(ArticleSummary):
    """Full representation of an Article including preserved Markdown and Annotations."""

    markdown_content: str = ""
    markdown_path: str = ""
    image_count: int = 0
    annotations: list[Annotation] = Field(default_factory=list)
    telegram_message_ids: list[int] = Field(default_factory=list)
    enrichment_error: str | None = None


class AccountSummary(BaseModel):
    """Summary statistics for a single Official Account (or web publication source)."""

    name: str
    article_count: int
    total_captures: int
    latest_captured_at: str


class CaptureResult(BaseModel):
    """Outcome of capturing an Article URL."""

    article: ArticleDetail
    is_recapture: bool
    enrichment_queued: bool


class EnrichmentResult(BaseModel):
    """Structured Enrichment output produced by Codex CLI or written back via MCP."""

    summary: str
    key_takeaways: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    reuse_contexts: list[str] = Field(default_factory=list)
    topic: str = ""
