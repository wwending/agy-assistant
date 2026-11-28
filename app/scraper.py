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
from typing import cast
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag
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


class ScraperError(Exception):
    """Base error raised when fetching or parsing an Article fails."""


class CaptchaBlockedError(ScraperError):
    """Raised when WeChat returns an anti-bot verification / captcha page."""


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


def _decode_js_value(raw: str) -> str:
    """Decode common JS escape sequences and HTML entities from inline WeChat variables."""
    value = raw.strip()
    value = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), value)
    value = value.replace(r"\/", "/").replace(r"\"", '"').replace(r"\'", "'").replace(r"\\", "\\")
    return html.unescape(value).strip()


def _extract_js_var(html_text: str, pattern: str) -> str | None:
    match = re.search(pattern, html_text, flags=re.DOTALL)
    if not match:
        return None
    for group in match.groups():
        if group is not None and group.strip():
            return _decode_js_value(group)
    return None


def _is_wechat_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "mp.weixin.qq.com" or host.endswith(".weixin.qq.com")


def _detect_wechat_captcha(html_text: str, final_url: str) -> bool:
    lower_url = final_url.lower()
    if "wappoc_appmsgcaptcha" in lower_url:
        return True
    captcha_markers = (
        "wappoc_appmsgcaptcha",
        "环境异常",
        "完成验证后即可继续访问",
        "去验证",
    )
    if any(marker in html_text for marker in captcha_markers):
        return True
    return False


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

    async def _fetch_with_browser(self, url: str) -> str:
        """Tier-2 optional stealth browser fallback when WeChat serves a captcha page.

        Gracefully attempts `camoufox` or `playwright` if installed; otherwise raises
        `CaptchaBlockedError`.
        """
        try:
            from camoufox.async_api import AsyncCamoufox  # type: ignore[import-not-found]
        except ImportError:
            AsyncCamoufox = None

        if AsyncCamoufox is not None:
            try:
                async with AsyncCamoufox(headless=True) as browser:
                    page = await browser.new_page()
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_selector("#js_content", timeout=10000)
                    return cast(str, await page.content())
            except Exception as exc:
                raise CaptchaBlockedError(
                    f"WeChat captcha triggered and Camoufox fallback failed: {exc}"
                ) from exc

        try:
            from playwright.async_api import async_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CaptchaBlockedError(
                "WeChat captcha/verification triggered (wappoc_appmsgcaptcha); "
                "optional browser fallback (camoufox/playwright) is not installed."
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
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_selector("#js_content", timeout=10000)
                    return cast(str, await page.content())
                finally:
                    await browser.close()
        except Exception as exc:
            raise CaptchaBlockedError(
                f"WeChat captcha triggered and Playwright fallback failed: {exc}"
            ) from exc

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
            raw_src = (
                img.get("data-src") or img.get("data-original") or img.get("src") or ""
            ).strip()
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
                resp = await client.get(
                    abs_url,
                    headers={
                        "User-Agent": DESKTOP_CHROME_UA,
                        "Referer": referer,
                        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    },
                )
                resp.raise_for_status()
                if not resp.content:
                    continue

                image_counter += 1
                ext = _guess_image_ext(abs_url, resp.headers.get("content-type"))
                filename = f"img_{image_counter:03d}{ext}"
                images_dir.mkdir(parents=True, exist_ok=True)
                (images_dir / filename).write_bytes(resp.content)

                local_url = f"/media/{article_id}/{filename}"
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
            r"""content_noencode\s*:\s*(?:JsDecode\(\s*)?(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)")""",
        )
        has_pic_list = "picture_page_info_list" in html_text
        if not body_raw and not has_pic_list:
            return None

        title = _extract_js_var(
            html_text, r"""var\s+msg_title\s*=\s*(?:htmlDecode\(\s*)?(?:'([^']*)'|"([^"]*)")"""
        ) or _extract_js_var(
            html_text,
            r"""\btitle\s*:\s*(?:JsDecode\(\s*)?(?:'((?:\\.|[^'\\])+)'|"((?:\\.|[^"\\])+)")""",
        )
        if not title:
            og_title = soup.find("meta", property="og:title")
            if isinstance(og_title, Tag) and og_title.get("content"):
                title = html.unescape(str(og_title["content"])).strip()
        title = title or "无标题图文"

        official_account = (
            _extract_js_var(
                html_text, r"""var\s+nickname\s*=\s*(?:htmlDecode\(\s*)?(?:"([^"]*)"|'([^']*)')"""
            )
            or _extract_js_var(
                html_text,
                r"""\bnick_name\s*:\s*(?:JsDecode\(\s*)?(?:'((?:\\.|[^'\\])+)'|"((?:\\.|[^"\\])+)")""",
            )
        ) or "未知公众号"

        publish_time: str | None = None
        ct_raw = _extract_js_var(
            html_text, r"""var\s+ct\s*=\s*(?:"(\d+)"|'(\d+)'|(\d+))"""
        ) or _extract_js_var(
            html_text, r"""create_time\s*:\s*(?:JsDecode\(\s*)?(?:'(\d+)'|"(\d+)"|(\d+))"""
        )
        if ct_raw and ct_raw.isdigit():
            publish_time = datetime.fromtimestamp(int(ct_raw), tz=_BEIJING_TZ).isoformat(
                timespec="seconds"
            )

        # Extract image URLs from picture_page_info_list block
        pic_urls: list[str] = []
        seen_urls: set[str] = set()
        pic_block_match = re.search(
            r"picture_page_info_list\s*:\s*\[(.*?)\]\s*,",
            html_text,
            flags=re.DOTALL,
        )
        search_scope = pic_block_match.group(1) if pic_block_match else html_text
        for m in re.finditer(
            r"""cdn_url\s*:\s*(?:JsDecode\(\s*)?['"](https?://mmbiz\.qpic\.cn/[^'"]+)['"]""",
            search_scope,
        ):
            img_url = _decode_js_value(m.group(1))
            if img_url and img_url not in seen_urls:
                seen_urls.add(img_url)
                pic_urls.append(img_url)
            if len(pic_urls) >= 30:
                break

        images_dir = self.data_dir / "articles" / article_id / "images"
        image_md_lines: list[str] = []
        image_counter = 0
        for img_url in pic_urls:
            try:
                resp = await client.get(
                    img_url,
                    headers={
                        "User-Agent": DESKTOP_CHROME_UA,
                        "Referer": "https://mp.weixin.qq.com/",
                        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    },
                )
                resp.raise_for_status()
                if not resp.content:
                    continue
                image_counter += 1
                ext = _guess_image_ext(img_url, resp.headers.get("content-type"))
                filename = f"img_{image_counter:03d}{ext}"
                images_dir.mkdir(parents=True, exist_ok=True)
                (images_dir / filename).write_bytes(resp.content)
                image_md_lines.append(f"![](/media/{article_id}/{filename})")
            except Exception as exc:
                logger.warning("Failed to download picture-post image %s: %s", img_url, exc)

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

        deleted_markers = (
            "该内容已被发布者删除",
            "此内容因违规无法查看",
            "此内容发送失败无法查看",
            "该公众号已被屏蔽",
        )
        for marker in deleted_markers:
            if marker in html_text:
                raise ScraperError(f"WeChat article unavailable: {marker}")

        soup = BeautifulSoup(html_text, "html.parser")
        content_el = soup.select_one("#js_content")

        if content_el is None and not _detect_wechat_captcha(html_text, final_url):
            pic_post = await self._extract_wechat_picture_post(
                client, html_text, soup, url, canonical_url, article_id
            )
            if pic_post is not None:
                return pic_post

        if _detect_wechat_captcha(html_text, final_url) or content_el is None:
            html_text = await self._fetch_with_browser(url)
            soup = BeautifulSoup(html_text, "html.parser")
            content_el = soup.select_one("#js_content")
            if content_el is None and not _detect_wechat_captcha(html_text, url):
                pic_post = await self._extract_wechat_picture_post(
                    client, html_text, soup, url, canonical_url, article_id
                )
                if pic_post is not None:
                    return pic_post
            if _detect_wechat_captcha(html_text, url) or content_el is None:
                raise CaptchaBlockedError(
                    "WeChat article content (#js_content) unavailable after fallback."
                )

        # Title extraction
        title = _extract_js_var(
            html_text,
            r"""var\s+msg_title\s*=\s*(?:htmlDecode\(\s*)?(?:'([^']*)'|"([^"]*)")""",
        )
        if not title:
            og_title = soup.find("meta", property="og:title")
            if isinstance(og_title, Tag) and og_title.get("content"):
                title = html.unescape(str(og_title["content"])).strip()
        if not title:
            h1 = soup.select_one("#activity-name")
            if h1:
                title = h1.get_text(" ", strip=True)
        if not title and soup.title:
            title = soup.title.get_text(" ", strip=True)
        title = title or "无标题文章"

        # Official Account extraction
        official_account = _extract_js_var(
            html_text,
            r"""var\s+nickname\s*=\s*(?:htmlDecode\(\s*)?(?:"([^"]*)"|'([^']*)')""",
        )
        if not official_account:
            js_name = soup.select_one("#js_name")
            if js_name:
                official_account = js_name.get_text(" ", strip=True)
        if not official_account:
            author_meta = soup.find("meta", attrs={"name": "author"})
            if isinstance(author_meta, Tag) and author_meta.get("content"):
                official_account = html.unescape(str(author_meta["content"])).strip()
        official_account = official_account or "未知公众号"

        # Publish time extraction (`var ct = "1700000000"` -> ISO 8601)
        publish_time: str | None = None
        ct_raw = _extract_js_var(
            html_text,
            r"""var\s+ct\s*=\s*(?:"(\d+)"|'(\d+)'|(\d+))""",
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

        for unwanted in content_el.find_all(["script", "style", "noscript"]):
            unwanted.decompose()

        image_count = await self._download_and_rewrite_images(
            client=client,
            container=content_el,
            article_id=article_id,
            page_url=url,
            referer="https://mp.weixin.qq.com/",
        )

        markdown_content = _normalize_markdown(
            html_to_markdown(str(content_el), heading_style="ATX", bullets="-")
        )

        return ScrapedArticle(
            title=title,
            official_account=official_account,
            publish_time=publish_time,
            source_type="wechat",
            markdown_content=markdown_content,
            image_count=image_count,
            canonical_url=canonical_url,
            original_url=url,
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
