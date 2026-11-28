"""Article scraper for WeChat Official Account (`mp.weixin.qq.com`) and general web URLs."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from markdownify import markdownify as html_to_markdown

from app.storage import canonicalize_url

logger = logging.getLogger(__name__)

DESKTOP_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

WECHAT_HEADERS = {
    "User-Agent": DESKTOP_CHROME_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
}

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
}

_ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".avif"}
_BEIJING_TZ = timezone(timedelta(hours=8))

_CAPTCHA_URL_MARKER = "wappoc_appmsgcaptcha"
_CAPTCHA_HTML_MARKERS = (
    "wappoc_appmsgcaptcha",
    "环境异常",
    "完成验证后即可继续访问",
)
_DELETED_MARKERS = (
    "此内容已被发布者删除",
    "该内容已被发布者删除",
    "此内容因违规无法查看",
    "此内容发送失败无法查看",
    "该公众号已被屏蔽",
    "内容已被删除",
    "该内容暂时无法查看",
    "该账号已自主注销",
    "此账号已被屏蔽",
)
_MEDIA_TAGS = ("img", "video", "audio", "iframe")
_IGNORED_TEXT_CONTAINERS = ("script", "style", "noscript")

_JS_STRING_CAPTURE = r"""(?:'([^'\\]*(?:\\.[^'\\]*)*)'|"([^"\\]*(?:\\.[^"\\]*)*)")"""
_JS_STRING_NONCAPTURE = r"""(?:'[^'\\]*(?:\\.[^'\\]*)*'|"[^"\\]*(?:\\.[^"\\]*)*")"""
_JS_ESCAPE_RE = re.compile(r"""\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|[\\/"'nrt])""")
_SIMPLE_JS_ESCAPES = {
    "\\": "\\",
    "/": "/",
    '"': '"',
    "'": "'",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_WECHAT_PAYLOAD_RE = re.compile(
    rf"""(?:\bcontent_noencode\s*[:=]\s*(?:JsDecode\(\s*|htmlDecode\(\s*)?{_JS_STRING_NONCAPTURE}\s*\)?"""
    rf"""|\bvar\s+msg_(?:title|desc)\s*=\s*(?:htmlDecode\(\s*|JsDecode\(\s*)?{_JS_STRING_NONCAPTURE}\s*\)?"""
    rf"""|\b(?:title|desc|nick_name)\s*:\s*(?:JsDecode\(\s*|htmlDecode\(\s*)?{_JS_STRING_NONCAPTURE}\s*\)?"""
    rf"""|\bvar\s+nickname\s*=\s*(?:htmlDecode\(\s*|JsDecode\(\s*)?{_JS_STRING_NONCAPTURE}\s*\)?"""
    rf"""|<meta\b[^>]*\bproperty\s*=\s*["']og:(?:title|description)["'][^>]*>)""",
    flags=re.DOTALL | re.IGNORECASE,
)


class ScraperError(Exception):
    """Base error raised when fetching or parsing an Article fails."""


class CaptchaBlockedError(ScraperError):
    """Raised when WeChat returns an anti-bot verification / captcha page."""


class _BrowserHtml(str):
    """String subclass carrying the final resolved browser URL."""

    final_url: str

    def __new__(cls, content: str, final_url: str) -> _BrowserHtml:
        instance = super().__new__(cls, content)
        instance.final_url = final_url
        return instance


@dataclass(slots=True)
class ScrapedArticle:
    """Extracted Article payload ready for persistence."""

    title: str
    official_account: str
    publish_time: str | None
    source_type: str  # "wechat" or "web"
    markdown_content: str
    image_count: int
    canonical_url: str
    original_url: str


def _replace_js_escape(match: re.Match[str]) -> str:
    token = match.group(1)
    if token.startswith(("x", "u")):
        return chr(int(token[1:], 16))
    return _SIMPLE_JS_ESCAPES.get(token, token)


def _decode_js_value(raw: str) -> str:
    """Decode common JS escape sequences and HTML entities from inline WeChat variables."""
    value = _JS_ESCAPE_RE.sub(_replace_js_escape, raw.strip())
    return html.unescape(value).strip()


def _extract_js_var(html_text: str, pattern: str) -> str | None:
    match = re.search(pattern, html_text, flags=re.DOTALL)
    if not match:
        return None
    for group in match.groups():
        if group is not None and group.strip():
            return _decode_js_value(group)
    return None


def _extract_js_array_block(html_text: str, key: str) -> str | None:
    """Extract the balanced `[...]` body for a JS array literal property/assignment."""
    match = re.search(rf"\b{re.escape(key)}\s*[:=]\s*\[", html_text)
    if not match:
        return None

    depth = 1
    in_quote: str | None = None
    escaped = False
    start = match.end()
    for idx in range(start, len(html_text)):
        ch = html_text[idx]
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return html_text[start:idx]
    return None


def _is_wechat_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "mp.weixin.qq.com" or host.endswith(".weixin.qq.com")


def _is_wechat_captcha_url(url: str) -> bool:
    return _CAPTCHA_URL_MARKER in url.lower()


def _has_meaningful_js_content(content_el: Tag | None) -> bool:
    """Return True when `#js_content` contains non-empty visible text or media elements."""
    if content_el is None:
        return False
    for node in content_el.descendants:
        if isinstance(node, NavigableString):
            if (
                not isinstance(node, Comment)
                and node.strip()
                and node.find_parent(_IGNORED_TEXT_CONTAINERS) is None
            ):
                return True
        elif isinstance(node, Tag) and node.name in _MEDIA_TAGS:
            if node.find_parent(_IGNORED_TEXT_CONTAINERS) is None:
                return True
    return False


def _strip_wechat_article_payload(html_text: str) -> str:
    """Strip inline article prose/metadata fields before scanning for block markers."""
    return _WECHAT_PAYLOAD_RE.sub(" ", html_text)


def _find_deleted_wechat_marker(html_text: str) -> str | None:
    """Return the first unavailable/deleted marker outside article payload, if any."""
    cleaned = _strip_wechat_article_payload(html_text)
    for marker in _DELETED_MARKERS:
        if marker in cleaned:
            return marker
    return None


def _detect_wechat_captcha(
    html_text: str,
    final_url: str,
    *,
    soup: BeautifulSoup | None = None,
) -> bool:
    """Detect genuine WeChat verification/captcha pages without false positives on prose."""
    if _is_wechat_captcha_url(final_url):
        return True

    parsed_soup = soup if soup is not None else BeautifulSoup(html_text, "html.parser")
    if _has_meaningful_js_content(parsed_soup.select_one("#js_content")):
        return False

    cleaned = _strip_wechat_article_payload(html_text)
    if _CAPTCHA_URL_MARKER in cleaned.lower():
        return True
    return any(marker in cleaned for marker in _CAPTCHA_HTML_MARKERS[1:])


def _get_tag_attr_str(tag: Tag, *attrs: str) -> str:
    """Return the first non-empty string attribute value on a BeautifulSoup tag."""
    for attr in attrs:
        val = tag.get(attr)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            first = str(val[0]).strip()
            if first:
                return first
    return ""


def _extract_fallback_media_links(container: Tag) -> list[str]:
    """Extract fallback Markdown links when `#js_content` only embeds media tags."""
    links: list[str] = []
    for tag in container.find_all(("iframe", "video", "audio")):
        src = _get_tag_attr_str(tag, "data-src", "src")
        if src:
            links.append(f"[{tag.name}]({src})")
    return links


def _extract_wechat_metadata(
    html_text: str,
    soup: BeautifulSoup,
    *,
    default_title: str,
    prefer_js_title: bool,
) -> tuple[str, str, str | None]:
    """Extract `(title, official_account, publish_time)` from WeChat article HTML."""
    js_msg_title = _extract_js_var(
        html_text,
        rf"""\bvar\s+msg_title\s*=\s*(?:htmlDecode\(\s*)?{_JS_STRING_CAPTURE}""",
    )
    js_obj_title = _extract_js_var(
        html_text,
        rf"""\btitle\s*:\s*(?:JsDecode\(\s*)?{_JS_STRING_CAPTURE}""",
    )
    og_title_el = soup.find("meta", property="og:title")
    og_title = (
        html.unescape(str(og_title_el["content"])).strip()
        if isinstance(og_title_el, Tag) and og_title_el.get("content")
        else None
    )
    h1_el = soup.select_one("#activity-name")
    h1_title = h1_el.get_text(" ", strip=True) if h1_el else None
    doc_title = soup.title.get_text(" ", strip=True) if soup.title else None

    if prefer_js_title:
        title = js_msg_title or js_obj_title or og_title or h1_title or doc_title or default_title
    else:
        title = js_msg_title or og_title or h1_title or doc_title or js_obj_title or default_title

    official_account = _extract_js_var(
        html_text,
        rf"""\bvar\s+nickname\s*=\s*(?:htmlDecode\(\s*)?{_JS_STRING_CAPTURE}""",
    )
    if not official_account:
        js_name = soup.select_one("#js_name")
        if js_name:
            official_account = js_name.get_text(" ", strip=True)
    if not official_account:
        author_meta = soup.find("meta", attrs={"name": "author"})
        if isinstance(author_meta, Tag) and author_meta.get("content"):
            official_account = html.unescape(str(author_meta["content"])).strip()
    if not official_account:
        official_account = _extract_js_var(
            html_text,
            rf"""\bnick_name\s*:\s*(?:JsDecode\(\s*)?{_JS_STRING_CAPTURE}""",
        )
    official_account = official_account or "未知公众号"

    publish_time: str | None = None
    ct_raw = _extract_js_var(
        html_text,
        r"""\bvar\s+ct\s*=\s*(?:"(\d+)"|'(\d+)'|(\d+))""",
    ) or _extract_js_var(
        html_text,
        r"""\bcreate_time\s*:\s*(?:JsDecode\(\s*)?(?:'(\d+)'|"(\d+)"|(\d+))""",
    )
    if ct_raw and ct_raw.isdigit():
        publish_time = datetime.fromtimestamp(int(ct_raw), tz=_BEIJING_TZ).isoformat(
            timespec="seconds"
        )
    else:
        pub_el = soup.select_one("#publish_time")
        if pub_el:
            pub_text = pub_el.get_text(" ", strip=True)
            if pub_text:
                publish_time = pub_text

    return title, official_account, publish_time


def _guess_image_ext(image_url: str, content_type: str | None) -> str:
    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        if mime in _CONTENT_TYPE_EXT:
            return _CONTENT_TYPE_EXT[mime]

    parsed = urlsplit(image_url)
    qs = parse_qs(parsed.query)
    wx_fmt = (qs.get("wx_fmt", [""])[0] or "").strip().lower()
    if wx_fmt:
        ext = f".{wx_fmt.lstrip('.')}"
        if ext == ".jpeg":
            return ".jpg"
        if ext in _ALLOWED_EXTS:
            return ext

    suffix = Path(parsed.path).suffix.lower()
    if suffix == ".jpeg":
        return ".jpg"
    if suffix in _ALLOWED_EXTS:
        return suffix

    return ".jpg"


def _normalize_markdown(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


class ArticleScraper:
    """Two-tier scraper (fast HTTP first, optional browser fallback on WeChat captcha)."""

    def __init__(
        self,
        data_dir: Path | str,
        client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._injected_client = client
        self.timeout = timeout

    @asynccontextmanager
    async def _get_client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._injected_client is not None:
            yield self._injected_client
            return
        # `trust_env=False` guarantees mp.weixin.qq.com NEVER uses the Telegram HTTP_PROXY.
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=self.timeout,
            headers=WECHAT_HEADERS,
            trust_env=False,
        ) as client:
            yield client

    async def _extract_browser_page(self, page: Any, url: str) -> _BrowserHtml:
        """Navigate with a browser page, wait for attached content/status, and capture HTML + URL."""
        goto_timeout_ms = max(int(self.timeout * 1000), 1000)
        selector_timeout_ms = min(goto_timeout_ms, 10000)
        await page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout_ms)
        try:
            await page.wait_for_selector(
                "#js_content, #js_article, .weui-msg",
                state="attached",
                timeout=selector_timeout_ms,
            )
        except Exception:
            # Picture-posts or non-standard blocks may omit those selectors; inspect loaded DOM/URL.
            pass
        content = cast(str, await page.content())
        final_url = str(getattr(page, "url", "") or url)
        return _BrowserHtml(content, final_url)

    async def _fetch_with_browser(self, url: str) -> str:
        """Tier-2 optional stealth browser fallback when WeChat serves a captcha or incomplete page.

        Gracefully attempts `camoufox`, then falls back to `playwright` if available;
        otherwise raises `CaptchaBlockedError`.
        """
        errors: list[str] = []

        try:
            from camoufox.async_api import AsyncCamoufox  # type: ignore[import-not-found]
        except ImportError:
            AsyncCamoufox = None

        if AsyncCamoufox is not None:
            try:
                async with AsyncCamoufox(headless=True) as browser:
                    page = await browser.new_page()
                    return await self._extract_browser_page(page, url)
            except Exception as exc:
                errors.append(f"Camoufox failed: {exc}")
                logger.warning("Camoufox fallback failed for %s: %s", url, exc)

        try:
            from playwright.async_api import async_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            if errors:
                raise CaptchaBlockedError(
                    f"WeChat browser fallback failed ({'; '.join(errors)}); "
                    "playwright is not installed."
                ) from exc
            raise CaptchaBlockedError(
                "WeChat article requires browser fallback, but neither camoufox nor "
                "playwright is installed."
            ) from exc

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(
                        user_agent=DESKTOP_CHROME_UA,
                        locale="zh-CN",
                    )
                    page = await context.new_page()
                    return await self._extract_browser_page(page, url)
                finally:
                    await browser.close()
        except Exception as exc:
            errors.append(f"Playwright failed: {exc}")
            raise CaptchaBlockedError(
                f"WeChat browser fallback failed ({'; '.join(errors)})."
            ) from exc

    async def _download_single_image(
        self,
        client: httpx.AsyncClient,
        img_url: str,
        images_dir: Path,
        article_id: str,
        image_index: int,
        referer: str,
    ) -> str | None:
        """Download a single image to local article media storage and return its `/media/...` URL."""
        resp = await client.get(
            img_url,
            headers={
                "User-Agent": DESKTOP_CHROME_UA,
                "Referer": referer,
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        resp.raise_for_status()
        if not resp.content:
            return None

        ext = _guess_image_ext(img_url, resp.headers.get("content-type"))
        filename = f"img_{image_index:03d}{ext}"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / filename).write_bytes(resp.content)
        return f"/media/{article_id}/{filename}"

    async def _download_and_rewrite_images(
        self,
        client: httpx.AsyncClient,
        container: Tag,
        article_id: str,
        page_url: str,
        referer: str,
    ) -> int:
        images_dir = self.data_dir / "articles" / article_id / "images"
        downloaded_map: dict[str, str] = {}
        image_counter = 0

        for img in container.find_all("img"):
            raw_src = _get_tag_attr_str(img, "data-src", "data-original", "src")
            if not raw_src or raw_src.startswith("data:"):
                continue

            if raw_src.startswith("//"):
                abs_url = f"https:{raw_src}"
            else:
                abs_url = urljoin(page_url, raw_src)

            if not abs_url.startswith(("http://", "https://")):
                continue

            if abs_url in downloaded_map:
                img["src"] = downloaded_map[abs_url]
                if "data-src" in img.attrs:
                    del img.attrs["data-src"]
                continue

            try:
                next_index = image_counter + 1
                local_url = await self._download_single_image(
                    client=client,
                    img_url=abs_url,
                    images_dir=images_dir,
                    article_id=article_id,
                    image_index=next_index,
                    referer=referer,
                )
                if local_url is None:
                    continue
                image_counter = next_index
                downloaded_map[abs_url] = local_url
                img["src"] = local_url
                if "data-src" in img.attrs:
                    del img.attrs["data-src"]
            except Exception as exc:
                logger.warning(
                    "Failed to download image %s for article %s: %s", abs_url, article_id, exc
                )
                img["src"] = abs_url
                if "data-src" in img.attrs:
                    del img.attrs["data-src"]

        return image_counter

    async def _extract_wechat_picture_post(
        self,
        client: httpx.AsyncClient,
        html_text: str,
        soup: BeautifulSoup,
        url: str,
        canonical_url: str,
        article_id: str,
    ) -> ScrapedArticle | None:
        """Extract WeChat '小绿书' / picture-post articles (`content_noencode` + `picture_page_info_list`)."""
        body_raw = _extract_js_var(
            html_text,
            rf"""\bcontent_noencode\s*[:=]\s*(?:JsDecode\(\s*)?{_JS_STRING_CAPTURE}""",
        )
        has_pic_list = "picture_page_info_list" in html_text
        if not body_raw and not has_pic_list:
            return None

        title, official_account, publish_time = _extract_wechat_metadata(
            html_text,
            soup,
            default_title="无标题图文",
            prefer_js_title=True,
        )

        # Extract image URLs from balanced `picture_page_info_list: [...]` block.
        pic_urls: list[str] = []
        seen_urls: set[str] = set()
        search_scope = _extract_js_array_block(html_text, "picture_page_info_list") or ""
        for m in re.finditer(
            rf"""\bcdn_url\s*:\s*(?:JsDecode\(\s*)?{_JS_STRING_CAPTURE}""",
            search_scope,
        ):
            raw_url = next((g for g in m.groups() if g is not None), "")
            img_url = _decode_js_value(raw_url)
            if img_url.startswith("//"):
                img_url = f"https:{img_url}"
            if img_url.startswith(("http://", "https://")) and img_url not in seen_urls:
                seen_urls.add(img_url)
                pic_urls.append(img_url)
            if len(pic_urls) >= 30:
                break

        images_dir = self.data_dir / "articles" / article_id / "images"
        image_md_lines: list[str] = []
        image_counter = 0
        for img_url in pic_urls:
            try:
                next_index = image_counter + 1
                local_url = await self._download_single_image(
                    client=client,
                    img_url=img_url,
                    images_dir=images_dir,
                    article_id=article_id,
                    image_index=next_index,
                    referer="https://mp.weixin.qq.com/",
                )
                if local_url is None:
                    continue
                image_counter = next_index
                image_md_lines.append(f"![]({local_url})")
            except Exception as exc:
                logger.warning("Failed to download picture-post image %s: %s", img_url, exc)
                image_md_lines.append(f"![]({img_url})")

        parts: list[str] = []
        if body_raw:
            parts.append(body_raw.strip())
        if image_md_lines:
            parts.append("\n\n".join(image_md_lines))
        markdown_content = _normalize_markdown("\n\n".join(parts))
        if not markdown_content:
            return None

        return ScrapedArticle(
            title=title,
            official_account=official_account,
            publish_time=publish_time,
            source_type="wechat",
            markdown_content=markdown_content,
            image_count=image_counter,
            canonical_url=canonical_url,
            original_url=url,
        )

    async def _build_wechat_article_from_js_content(
        self,
        client: httpx.AsyncClient,
        html_text: str,
        soup: BeautifulSoup,
        content_el: Tag,
        page_url: str,
        original_url: str,
        canonical_url: str,
        article_id: str,
    ) -> ScrapedArticle | None:
        """Convert a populated `#js_content` element into a `ScrapedArticle`."""
        title, official_account, publish_time = _extract_wechat_metadata(
            html_text,
            soup,
            default_title="无标题文章",
            prefer_js_title=False,
        )

        for unwanted in content_el.find_all(list(_IGNORED_TEXT_CONTAINERS)):
            unwanted.decompose()

        image_count = await self._download_and_rewrite_images(
            client=client,
            container=content_el,
            article_id=article_id,
            page_url=page_url,
            referer="https://mp.weixin.qq.com/",
        )

        markdown_content = _normalize_markdown(
            html_to_markdown(str(content_el), heading_style="ATX", bullets="-")
        )
        if not markdown_content:
            media_links = _extract_fallback_media_links(content_el)
            markdown_content = _normalize_markdown("\n\n".join(media_links))
        if not markdown_content:
            return None

        return ScrapedArticle(
            title=title,
            official_account=official_account,
            publish_time=publish_time,
            source_type="wechat",
            markdown_content=markdown_content,
            image_count=image_count,
            canonical_url=canonical_url,
            original_url=original_url,
        )

    async def _try_extract_wechat_article(
        self,
        client: httpx.AsyncClient,
        html_text: str,
        page_url: str,
        original_url: str,
        canonical_url: str,
        article_id: str,
    ) -> ScrapedArticle | None:
        """Try extracting a WeChat article or picture-post; raise on deleted markers."""
        if _is_wechat_captcha_url(page_url):
            return None

        soup = BeautifulSoup(html_text, "html.parser")
        content_el = soup.select_one("#js_content")
        if _has_meaningful_js_content(content_el):
            assert content_el is not None
            article = await self._build_wechat_article_from_js_content(
                client=client,
                html_text=html_text,
                soup=soup,
                content_el=content_el,
                page_url=page_url,
                original_url=original_url,
                canonical_url=canonical_url,
                article_id=article_id,
            )
            if article is not None:
                return article

        if not _detect_wechat_captcha(html_text, page_url, soup=soup):
            pic_post = await self._extract_wechat_picture_post(
                client, html_text, soup, original_url, canonical_url, article_id
            )
            if pic_post is not None:
                return pic_post

        deleted_marker = _find_deleted_wechat_marker(html_text)
        if deleted_marker is not None:
            raise ScraperError(f"WeChat article unavailable: {deleted_marker}")

        return None

    async def _fetch_wechat_article(
        self,
        client: httpx.AsyncClient,
        url: str,
        canonical_url: str,
        article_id: str,
    ) -> ScrapedArticle:
        resp = await client.get(url, headers=WECHAT_HEADERS)
        resp.raise_for_status()
        html_text = resp.text
        final_url = str(resp.url)

        article = await self._try_extract_wechat_article(
            client=client,
            html_text=html_text,
            page_url=final_url,
            original_url=url,
            canonical_url=canonical_url,
            article_id=article_id,
        )
        if article is not None:
            return article

        browser_html = await self._fetch_with_browser(url)
        browser_url = str(getattr(browser_html, "final_url", "") or url)
        article = await self._try_extract_wechat_article(
            client=client,
            html_text=browser_html,
            page_url=browser_url,
            original_url=url,
            canonical_url=canonical_url,
            article_id=article_id,
        )
        if article is not None:
            return article

        raise CaptchaBlockedError(
            "WeChat article content (#js_content) unavailable after fallback."
        )

    async def _fetch_web_article(
        self,
        client: httpx.AsyncClient,
        url: str,
        canonical_url: str,
        article_id: str,
    ) -> ScrapedArticle:
        resp = await client.get(url, headers=WECHAT_HEADERS)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        title = ""
        og_title = soup.find("meta", property="og:title")
        if isinstance(og_title, Tag) and og_title.get("content"):
            title = html.unescape(str(og_title["content"])).strip()
        if not title and soup.title:
            title = soup.title.get_text(" ", strip=True)
        if not title:
            h1 = soup.find("h1")
            if h1:
                title = h1.get_text(" ", strip=True)
        title = title or canonical_url

        official_account = ""
        site_name = soup.find("meta", property="og:site_name")
        if isinstance(site_name, Tag) and site_name.get("content"):
            official_account = html.unescape(str(site_name["content"])).strip()
        if not official_account:
            host = (urlsplit(url).hostname or "web").lower()
            official_account = host.removeprefix("www.") or "web"

        publish_time: str | None = None
        pub_meta = soup.find("meta", property="article:published_time")
        if isinstance(pub_meta, Tag) and pub_meta.get("content"):
            publish_time = str(pub_meta["content"]).strip()
        else:
            time_el = soup.find("time")
            if isinstance(time_el, Tag):
                dt_attr = time_el.get("datetime")
                publish_time = (
                    str(dt_attr).strip() if dt_attr else time_el.get_text(" ", strip=True) or None
                )

        container = soup.find("article") or soup.find("main") or soup.body
        if not isinstance(container, Tag):
            container = soup
        for unwanted in container.find_all(
            ["script", "style", "noscript", "nav", "footer", "header", "aside", "iframe"]
        ):
            unwanted.decompose()

        image_count = await self._download_and_rewrite_images(
            client=client,
            container=container,
            article_id=article_id,
            page_url=str(resp.url),
            referer=str(resp.url),
        )

        markdown_content = _normalize_markdown(
            html_to_markdown(str(container), heading_style="ATX", bullets="-")
        )

        return ScrapedArticle(
            title=title,
            official_account=official_account,
            publish_time=publish_time,
            source_type="web",
            markdown_content=markdown_content,
            image_count=image_count,
            canonical_url=canonical_url,
            original_url=url,
        )

    async def fetch_article(self, url: str, article_id: str) -> ScrapedArticle:
        """Fetch an Article (WeChat or generic web), localize images, and convert to Markdown."""
        canonical_url = canonicalize_url(url)
        async with self._get_client() as client:
            if _is_wechat_url(url):
                return await self._fetch_wechat_article(client, url, canonical_url, article_id)
            return await self._fetch_web_article(client, url, canonical_url, article_id)
