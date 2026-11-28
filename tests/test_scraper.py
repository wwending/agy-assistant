from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.scraper import (
    ArticleScraper,
    CaptchaBlockedError,
    ScraperError,
    _BrowserHtml,
    _detect_wechat_captcha,
)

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


async def test_wechat_article_with_hidden_js_content_and_verify_prose_skips_browser_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    article_html = """<!DOCTYPE html>
<html>
<head>
  <script>
    var msg_title = '让 AI 自己去验证代码逻辑';
    var nickname = '工程实践笔记';
    var ct = "1735000000";
    var cgiData = {
      content_noencode: JsDecode('先写测试，再让代码去验证它。即便文章提到环境异常，也不应被误判。'),
    };
  </script>
</head>
<body>
  <div class="rich_media_content" id="js_content" style="visibility: hidden; opacity: 0;">
    <p>先写测试，再让代码去验证它。</p>
    <p>即使文中讨论了环境异常和完成验证后即可继续访问等示例文案，正文依然应该直接收录。</p>
  </div>
</body>
</html>
"""
    url = "https://mp.weixin.qq.com/s/VerifyProseArticle01"
    assert _detect_wechat_captcha(article_html, url) is False

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=article_html, headers={"content-type": "text/html; charset=utf-8"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fail_if_called(target_url: str) -> str:
            raise AssertionError(f"_fetch_with_browser should not be called for {target_url}")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fail_if_called)
        result = await scraper.fetch_article(url, article_id="art_verify_prose")

    assert result.title == "让 AI 自己去验证代码逻辑"
    assert result.official_account == "工程实践笔记"
    assert "再让代码去验证它" in result.markdown_content
    assert "环境异常" in result.markdown_content


async def test_wechat_article_quoting_deleted_marker_in_js_content_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    article_html = """<!DOCTYPE html>
<html>
<head>
  <script>
    var msg_title = '关于内容下线提示文案的分析';
    var nickname = '归档观察';
    var ct = "1735000100";
  </script>
</head>
<body>
  <div id="js_content" style="visibility: hidden;">
    <p>常见提示包括：“该内容已被发布者删除”或“此内容因违规无法查看”。</p>
  </div>
</body>
</html>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=article_html, headers={"content-type": "text/html; charset=utf-8"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fail_if_called(target_url: str) -> str:
            raise AssertionError("_fetch_with_browser should not be called")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fail_if_called)
        result = await scraper.fetch_article(
            "https://mp.weixin.qq.com/s/QuotedDeleted01",
            article_id="art_quoted_deleted",
        )

    assert result.title == "关于内容下线提示文案的分析"
    assert "该内容已被发布者删除" in result.markdown_content


async def test_wechat_captcha_redirect_final_url_triggers_browser_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redirect_url = "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=abc"
    assert (
        _detect_wechat_captcha(
            "<div id='js_content'><p>placeholder</p></div>",
            redirect_url,
        )
        is True
    )

    fallback_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://mp.weixin.qq.com/s/RedirectCaptcha":
            return httpx.Response(302, headers={"Location": redirect_url})
        return httpx.Response(
            200,
            text="<html><body><div id='js_content'><p>dummy</p></div></body></html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fake_browser_fallback(target_url: str) -> str:
            nonlocal fallback_called
            fallback_called = True
            raise CaptchaBlockedError("redirect captcha blocked")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fake_browser_fallback)

        with pytest.raises(CaptchaBlockedError):
            await scraper.fetch_article(
                "https://mp.weixin.qq.com/s/RedirectCaptcha",
                article_id="art_redirect_captcha",
            )

    assert fallback_called is True


async def test_wechat_captcha_recovers_valid_article_from_browser_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nrecovered"
    recovered_html = """<!DOCTYPE html>
<html>
<head>
  <script>
    var msg_title = '恢复成功的文章';
    var nickname = '技术周刊';
    var ct = "1735000200";
  </script>
</head>
<body>
  <div id="js_content" style="visibility: hidden; opacity: 0;">
    <p>通过浏览器后，再让代码去验证它。</p>
    <p><img data-src="/mmbiz_png/recovered/640?wx_fmt=png" /></p>
  </div>
</body>
</html>
"""
    seen_image_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mp.weixin.qq.com/s/Recoverable01":
            return httpx.Response(
                200, text=CAPTCHA_HTML, headers={"content-type": "text/html; charset=utf-8"}
            )
        if url == "https://mp.weixin.qq.com/mmbiz_png/recovered/640?wx_fmt=png":
            seen_image_urls.append(url)
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fake_browser_fallback(target_url: str) -> str:
            return _BrowserHtml(recovered_html, "https://mp.weixin.qq.com/s/FinalResolved")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fake_browser_fallback)
        result = await scraper.fetch_article(
            "https://mp.weixin.qq.com/s/Recoverable01",
            article_id="art_recovered",
        )

    assert result.title == "恢复成功的文章"
    assert result.official_account == "技术周刊"
    assert result.image_count == 1
    assert "再让代码去验证它" in result.markdown_content
    assert "/media/art_recovered/img_001.png" in result.markdown_content
    assert seen_image_urls == ["https://mp.weixin.qq.com/mmbiz_png/recovered/640?wx_fmt=png"]


async def test_wechat_empty_js_content_triggers_fallback_and_never_archives_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_html = """<!DOCTYPE html>
<html>
<head><script>var msg_title = '空内容测试';</script></head>
<body>
  <div id="js_content">
    <p><br/></p>
    <script>console.log("only script");</script>
  </div>
</body>
</html>
"""
    fallback_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=empty_html, headers={"content-type": "text/html; charset=utf-8"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fake_browser_fallback(target_url: str) -> str:
            nonlocal fallback_called
            fallback_called = True
            return empty_html

        monkeypatch.setattr(scraper, "_fetch_with_browser", fake_browser_fallback)

        with pytest.raises(CaptchaBlockedError):
            await scraper.fetch_article(
                "https://mp.weixin.qq.com/s/EmptyContent01",
                article_id="art_empty",
            )

    assert fallback_called is True


async def test_wechat_empty_js_content_falls_back_to_picture_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\npic-post"
    pic_html = """<!DOCTYPE html>
<html>
<head>
  <script>
    var msg_title = '空正文容器的小绿书';
    var nickname = '摄影手记';
    var ct = "1735000300";
    var data = {
      content_noencode: JsDecode('图文动态，先拍下来再去验证它。'),
      picture_page_info_list: [
        { cdn_url: JsDecode('https://mmbiz.qpic.cn/mmbiz_png/empty_fallback/640?wx_fmt=png') }
      ],
    };
  </script>
</head>
<body><div id="js_content">   </div></body>
</html>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://mp.weixin.qq.com/s/"):
            return httpx.Response(
                200, text=pic_html, headers={"content-type": "text/html; charset=utf-8"}
            )
        if "mmbiz.qpic.cn/mmbiz_png/empty_fallback" in url:
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fail_if_called(target_url: str) -> str:
            raise AssertionError("_fetch_with_browser should not be called for picture-post")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fail_if_called)
        result = await scraper.fetch_article(
            "https://mp.weixin.qq.com/s/EmptyToPic01",
            article_id="art_empty_to_pic",
        )

    assert result.title == "空正文容器的小绿书"
    assert result.image_count == 1
    assert "图文动态，先拍下来再去验证它" in result.markdown_content
    assert "/media/art_empty_to_pic/img_001.png" in result.markdown_content


@pytest.mark.parametrize(
    "marker",
    [
        "此内容已被发布者删除",
        "该内容已被发布者删除",
        "此内容因违规无法查看",
        "此内容发送失败无法查看",
        "该公众号已被屏蔽",
        "内容已被删除",
        "该内容暂时无法查看",
    ],
)
async def test_wechat_deleted_article_direct_http_raises_scraper_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    deleted_html = f"""<!DOCTYPE html>
<html><body><div class="weui-msg"><h2 class="weui-msg__title">{marker}</h2></div></body></html>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=deleted_html, headers={"content-type": "text/html; charset=utf-8"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fail_if_called(target_url: str) -> str:
            raise AssertionError("_fetch_with_browser should not be called on deleted article")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fail_if_called)

        with pytest.raises(ScraperError, match="WeChat article unavailable") as exc_info:
            await scraper.fetch_article(
                "https://mp.weixin.qq.com/s/DeletedArticle",
                article_id="art_deleted",
            )
    assert not isinstance(exc_info.value, CaptchaBlockedError)
    assert marker in str(exc_info.value)


async def test_wechat_deleted_article_after_browser_fallback_raises_scraper_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted_html = "<html><body><div class='weui-msg'>此内容已被发布者删除</div></body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=CAPTCHA_HTML, headers={"content-type": "text/html; charset=utf-8"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fake_browser_fallback(target_url: str) -> str:
            return _BrowserHtml(deleted_html, "https://mp.weixin.qq.com/s/DeletedAfterCaptcha")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fake_browser_fallback)

        with pytest.raises(ScraperError, match="此内容已被发布者删除") as exc_info:
            await scraper.fetch_article(
                "https://mp.weixin.qq.com/s/DeletedAfterCaptcha",
                article_id="art_deleted_browser",
            )
    assert not isinstance(exc_info.value, CaptchaBlockedError)


async def test_wechat_picture_post_with_verify_prose_and_nested_list_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\npic1"
    jpg_bytes = b"\xff\xd8\xff\xe0pic2"
    requested_urls: list[str] = []

    pic_html = """<!DOCTYPE html>
<html>
<head>
  <script>
    var msg_title = '小绿书嵌套数组测试';
    var nickname = '随拍集';
    var ct = "1735000400";
    var pageState = {
      content_noencode: JsDecode('第一行说明\\n再让代码去验证它，环境异常也要稳住'),
      picture_page_info_list: [
        {
          cdn_url: JsDecode('https:\\/\\/mmbiz.qpic.cn\\/mmbiz_png\\/pic1\\/640?wx_fmt=png'),
          tags: ['city', 'night']
        },
        {
          cdn_url: 'https://mmbiz.qpic.cn/mmbiz_jpg/pic2/640?wx_fmt=jpeg'
        }
      ],
      recommend_list: [
        { cdn_url: 'https://mmbiz.qpic.cn/mmbiz_jpg/unrelated/0' }
      ]
    };
  </script>
</head>
<body></body>
</html>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.startswith("https://mp.weixin.qq.com/s/"):
            return httpx.Response(
                200, text=pic_html, headers={"content-type": "text/html; charset=utf-8"}
            )
        if "mmbiz_png/pic1" in url:
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        if "mmbiz_jpg/pic2" in url:
            return httpx.Response(200, content=jpg_bytes, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client)

        async def fail_if_called(target_url: str) -> str:
            raise AssertionError("_fetch_with_browser should not be called")

        monkeypatch.setattr(scraper, "_fetch_with_browser", fail_if_called)
        result = await scraper.fetch_article(
            "https://mp.weixin.qq.com/s/PictureNested01",
            article_id="art_pic_nested",
        )

    assert result.title == "小绿书嵌套数组测试"
    assert result.official_account == "随拍集"
    assert result.image_count == 2
    assert "第一行说明\n再让代码去验证它，环境异常也要稳住" in result.markdown_content
    assert "/media/art_pic_nested/img_001.png" in result.markdown_content
    assert "/media/art_pic_nested/img_002.jpg" in result.markdown_content
    assert all("unrelated" not in u for u in requested_urls)


def test_detect_wechat_captcha_ignores_bare_qu_yanzheng_and_checks_real_signals() -> None:
    assert _detect_wechat_captcha("<div>请去验证</div>", "https://mp.weixin.qq.com/s/1") is False
    assert (
        _detect_wechat_captcha(
            "<div class='weui-msg'>环境异常</div>", "https://mp.weixin.qq.com/s/1"
        )
        is True
    )
    assert (
        _detect_wechat_captcha("<div>完成验证后即可继续访问</div>", "https://mp.weixin.qq.com/s/1")
        is True
    )
    assert (
        _detect_wechat_captcha(
            "<div>ok</div>", "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?a=1"
        )
        is True
    )


async def test_fetch_with_browser_camoufox_fallback_to_playwright_and_tracks_final_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wait_calls: list[dict[str, Any]] = []
    goto_calls: list[dict[str, Any]] = []

    class FakeCamoufox:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeCamoufox:
            raise RuntimeError("camoufox binary missing")

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

    class FakePage:
        def __init__(self) -> None:
            self.url = "https://mp.weixin.qq.com/s/Initial"

        async def goto(self, target_url: str, **kwargs: Any) -> None:
            goto_calls.append({"url": target_url, **kwargs})
            self.url = "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?t=99"

        async def wait_for_selector(self, selector: str, **kwargs: Any) -> None:
            wait_calls.append({"selector": selector, **kwargs})

        async def content(self) -> str:
            return "<html><body><div>请完成验证</div></body></html>"

    class FakeContext:
        async def new_page(self) -> FakePage:
            return FakePage()

    class FakeBrowser:
        async def new_context(self, **kwargs: Any) -> FakeContext:
            return FakeContext()

        async def close(self) -> None:
            return None

    class FakeChromium:
        async def launch(self, **kwargs: Any) -> FakeBrowser:
            return FakeBrowser()

    class FakePlaywright:
        def __init__(self) -> None:
            self.chromium = FakeChromium()

    class FakeAsyncPlaywright:
        async def __aenter__(self) -> FakePlaywright:
            return FakePlaywright()

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

    fake_camoufox_pkg = types.ModuleType("camoufox")
    fake_camoufox_api = types.ModuleType("camoufox.async_api")
    fake_camoufox_api.AsyncCamoufox = FakeCamoufox  # type: ignore[attr-defined]

    fake_pw_pkg = types.ModuleType("playwright")
    fake_pw_api = types.ModuleType("playwright.async_api")
    fake_pw_api.async_playwright = lambda: FakeAsyncPlaywright()  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "camoufox", fake_camoufox_pkg)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", fake_camoufox_api)
    monkeypatch.setitem(sys.modules, "playwright", fake_pw_pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_api)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=CAPTCHA_HTML, headers={"content-type": "text/html; charset=utf-8"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        scraper = ArticleScraper(tmp_path / "data", client=client, timeout=5.0)

        browser_html = await scraper._fetch_with_browser("https://mp.weixin.qq.com/s/Initial")
        assert isinstance(browser_html, _BrowserHtml)
        assert browser_html.final_url == "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?t=99"

        with pytest.raises(CaptchaBlockedError):
            await scraper.fetch_article(
                "https://mp.weixin.qq.com/s/Initial",
                article_id="art_browser_url",
            )

    assert goto_calls[0]["timeout"] == 5000
    assert wait_calls[0]["state"] == "attached"
    assert "#js_content" in wait_calls[0]["selector"]
    assert wait_calls[0]["timeout"] == 5000


async def test_fetch_with_browser_missing_runtimes_error_message_is_accurate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "camoufox", None)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", None)
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)

    scraper = ArticleScraper(tmp_path / "data")
    with pytest.raises(CaptchaBlockedError) as exc_info:
        await scraper._fetch_with_browser("https://mp.weixin.qq.com/s/NoRuntime")
    assert "wappoc_appmsgcaptcha" not in str(exc_info.value)
    assert "neither camoufox nor playwright is installed" in str(exc_info.value)
