from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.scraper import ArticleScraper, CaptchaBlockedError

WECHAT_SAMPLE_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta property="og:title" content="Fallback OG Title" />
  <script>
    var msg_title = '深度解析 &amp; 实践：微信文章抓取';
    var nickname = htmlDecode("极客\\x20架构圈");
    var ct = "1730000000";
  </script>
</head>
<body>
  <h1 id="activity-name">Activity Heading</h1>
  <a id="js_name">Fallback Account</a>
  <div id="js_content">
    <h2>核心架构</h2>
    <p>这是一篇测试公众号文章，包含两张懒加载图片。</p>
    <p><img data-src="https://mmbiz.qpic.cn/mmbiz_png/abc123/640?wx_fmt=png" /></p>
    <p><img data-src="https://mmbiz.qpic.cn/mmbiz_jpg/def456/640?wx_fmt=jpeg" /></p>
    <script>console.log("should be stripped");</script>
  </div>
</body>
</html>
"""

CAPTCHA_HTML = """<!DOCTYPE html>
<html>
<head><title>验证</title></head>
<body>
  <div class="weui-msg">环境异常，完成验证后即可继续访问 wappoc_appmsgcaptcha</div>
</body>
</html>
"""

GENERIC_WEB_HTML = """<!DOCTYPE html>
<html>
<head>
  <title>Engineering Blog Post</title>
  <meta property="og:site_name" content="Example Engineering" />
  <meta property="article:published_time" content="2026-05-01T08:00:00Z" />
</head>
<body>
  <header><nav>Top Navigation Menu</nav></header>
  <article>
    <h1>SQLite in Production</h1>
    <p>Local-first markdown archives age gracefully.</p>
    <img src="/assets/diagram.webp" alt="Architecture" />
    <script>alert("xss")</script>
  </article>
  <footer>Copyright 2026</footer>
</body>
</html>
"""


async def test_scrape_wechat_article_metadata_and_localized_images(tmp_path: Path) -> None:
    seen_referers: dict[str, str | None] = {}
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-content"
    jpg_bytes = b"\xff\xd8\xff\xe0fake-jpg-content"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://mp.weixin.qq.com/s/"):
            return httpx.Response(
                200, text=WECHAT_SAMPLE_HTML, headers={"content-type": "text/html; charset=utf-8"}
            )
        if "mmbiz.qpic.cn/mmbiz_png" in url:
            seen_referers[url] = request.headers.get("referer")
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        if "mmbiz.qpic.cn/mmbiz_jpg" in url:
            seen_referers[url] = request.headers.get("referer")
            return httpx.Response(200, content=jpg_bytes, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)
        result = await scraper.fetch_article(
            "https://mp.weixin.qq.com/s/TestWeChat01?chksm=1234&scene=126",
            article_id="art_wechat_01",
        )

    assert result.source_type == "wechat"
    assert result.title == "深度解析 & 实践：微信文章抓取"
    assert result.official_account == "极客 架构圈"
    assert result.publish_time is not None and result.publish_time.startswith("2024-")
    assert result.canonical_url == "https://mp.weixin.qq.com/s/TestWeChat01"
    assert result.image_count == 2

    # Every mmbiz.qpic.cn request MUST carry Referer: https://mp.weixin.qq.com/
    assert len(seen_referers) == 2
    assert all(ref == "https://mp.weixin.qq.com/" for ref in seen_referers.values())

    # Images written locally and rewritten in Markdown to /media/<id>/img_NNN.<ext>
    images_dir = tmp_path / "data" / "articles" / "art_wechat_01" / "images"
    assert (images_dir / "img_001.png").read_bytes() == png_bytes
    assert (images_dir / "img_002.jpg").read_bytes() == jpg_bytes
    assert "/media/art_wechat_01/img_001.png" in result.markdown_content
    assert "/media/art_wechat_01/img_002.jpg" in result.markdown_content
    assert "mmbiz.qpic.cn" not in result.markdown_content
    assert "should be stripped" not in result.markdown_content


async def test_wechat_captcha_detection_triggers_browser_fallback_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fallback_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=CAPTCHA_HTML,
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fake_browser_fallback(url: str) -> str:
            nonlocal fallback_called
            fallback_called = True
            raise CaptchaBlockedError("captcha blocked in test")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fake_browser_fallback)

        with pytest.raises(CaptchaBlockedError):
            await scraper.fetch_article(
                "https://mp.weixin.qq.com/s/CaptchaArticle99",
                article_id="art_captcha",
            )

    assert fallback_called is True


async def test_generic_webpage_fallback(tmp_path: Path) -> None:
    webp_bytes = b"RIFFxxxxWEBPVP8 fake-webp"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://blog.example.com/posts/sqlite":
            return httpx.Response(
                200, text=GENERIC_WEB_HTML, headers={"content-type": "text/html; charset=utf-8"}
            )
        if url == "https://blog.example.com/assets/diagram.webp":
            return httpx.Response(200, content=webp_bytes, headers={"content-type": "image/webp"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)
        result = await scraper.fetch_article(
            "https://blog.example.com/posts/sqlite",
            article_id="art_web_01",
        )

    assert result.source_type == "web"
    assert result.title == "Engineering Blog Post"
    assert result.official_account == "Example Engineering"
    assert result.publish_time == "2026-05-01T08:00:00Z"
    assert result.image_count == 1
    assert "SQLite in Production" in result.markdown_content
    assert "Top Navigation Menu" not in result.markdown_content
    assert "Copyright 2026" not in result.markdown_content
    assert "alert(" not in result.markdown_content
    assert "/media/art_web_01/img_001.webp" in result.markdown_content
    assert (
        tmp_path / "data" / "articles" / "art_web_01" / "images" / "img_001.webp"
    ).read_bytes() == webp_bytes
