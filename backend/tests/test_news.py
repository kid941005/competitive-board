"""市场消息：抓取解析、去重、游标翻页、页面渲染与源管理的回归测试。

两种跑法都支持：
    pytest tests/test_news.py
    python tests/test_news.py
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

os.environ["CIB_DATA_DIR"] = tempfile.mkdtemp(prefix="cib-news-")
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import news, settings_store, timeutil
from app.db import engine, init_db
from app.main import app
from app.models import Entity, NewsItem, NewsSource
from app.news_fetch import (
    FeedError,
    FetchResult,
    dedupe_key,
    fetch_feed,
    normalize_title,
    parse_feed,
    title_key,
)
from fastapi.testclient import TestClient
from sqlmodel import Session, select

ADMIN_PW = "AdminPass123"

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>t</title>
<item><title>村田发布新款压电泵</title>
  <link>https://example.com/a?utm_source=rss</link>
  <description>&lt;p&gt;新品摘要&lt;/p&gt;</description>
  <pubDate>Tue, 25 Nov 2025 08:00:00 GMT</pubDate><guid>a-1</guid></item>
<item><title>Second</title><link>https://example.com/b</link>
  <description>b</description>
  <pubDate>Wed, 26 Nov 2025 09:30:00 +0000</pubDate></item>
</channel></rss>"""

GOOGLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>g</title>
<item><title>同一条 Google 消息</title>
  <link>https://news.google.com/rss/articles/CBMiA?oc=5</link>
  <description>same</description>
  <pubDate>Tue, 25 Nov 2025 08:00:00 GMT</pubDate><guid>a</guid></item>
<item><title>同一条 Google 消息</title>
  <link>https://news.google.com/rss/articles/CBMiB?oc=5</link>
  <description>same</description>
  <pubDate>Tue, 25 Nov 2025 08:00:00 GMT</pubDate><guid>b</guid></item>
</channel></rss>"""

OFFICIAL_DUP_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>o</title>
<item><title>官方同一条消息</title>
  <link>https://vendor.example.com/news/1</link>
  <description>same</description>
  <pubDate>Tue, 25 Nov 2025 08:00:00 GMT</pubDate><guid>o-1</guid></item>
<item><title>官方同一条消息</title>
  <link>https://vendor.example.com/news/2?utm_source=rss</link>
  <description>same</description>
  <pubDate>Tue, 25 Nov 2025 08:00:00 GMT</pubDate><guid>o-2</guid></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>f</title>
<entry><title>Atom 条目</title><link rel="alternate" href="/news/1"/>
  <summary>摘要</summary><published>2025-11-24T10:00:00Z</published><id>tag:1</id></entry>
</feed>"""


def _boot():
    init_db()
    client = TestClient(app)
    client.__enter__()
    assert client.post("/login", data={"username": "admin", "password": ADMIN_PW}).status_code in (200, 303)
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/compare").text).group(1)
    return client, csrf


def _add_source(session: Session, name: str = "测试源", url: str = "https://example.com/feed/", **kw):
    source = NewsSource(name=name, url=url, kind="rss", lang="zh", **kw)
    session.add(source)
    session.commit()
    session.refresh(source)
    return source


def _seed_items(session: Session, source: NewsSource, count: int, *, entity_id=None, image_url=None,
                kicker=None, category=None, avatar_url=None):
    base = datetime(2025, 11, 1, 8, 0, tzinfo=timezone.utc)
    for i in range(count):
        session.add(
            NewsItem(
                source_id=source.id,
                entity_id=entity_id,
                guid=f"g{i}",
                url=f"https://example.com/n{i}",
                title=f"标题 {i}",
                summary="摘要",
                image_url=image_url,
                kicker=kicker,
                category=category,
                avatar_url=avatar_url,
                lang="zh",
                published_at=base + timedelta(hours=i),
                fetched_at=base,
                # dedupe_key 全表唯一：同一份假数据喂给多个源时要带上源 id
                dedupe_key=f"src{source.id}-{i}",
            )
        )
    session.commit()


def _fetcher(body: str, *, etag: str | None = "v1"):
    def fetch(_url, **_kw):
        return FetchResult(status=200, body=body.encode("utf-8"), etag=etag)

    return fetch


# ── 解析 ────────────────────────────────────────────────────────────────────
def test_parse_rss_extracts_title_link_summary_and_time():
    items = parse_feed(RSS.encode("utf-8"))
    assert len(items) == 2
    first = items[0]
    assert first.title == "村田发布新款压电泵"
    assert first.url == "https://example.com/a?utm_source=rss"
    # 摘要里的 HTML 标签必须被去掉，否则模板会把它当文本原样吐出来
    assert first.summary == "新品摘要"
    assert first.published_at == datetime(2025, 11, 25, 8, 0, tzinfo=timezone.utc)
    assert items[1].published_at == datetime(2025, 11, 26, 9, 30, tzinfo=timezone.utc)


def test_parse_atom_resolves_relative_link_and_iso_time():
    items = parse_feed(ATOM.encode("utf-8"), base_url="https://xmems.com/feed/")
    assert len(items) == 1
    assert items[0].url == "https://xmems.com/news/1"
    assert items[0].published_at == datetime(2025, 11, 24, 10, 0, tzinfo=timezone.utc)


def test_doctype_is_rejected_before_parsing():
    # 带 DTD 的文档可以声明外部实体，解析前直接拒掉（XXE）
    bad = b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]><rss></rss>'
    try:
        parse_feed(bad)
    except FeedError:
        pass
    else:
        raise AssertionError("DTD 必须被拒绝")


def test_dedupe_key_ignores_tracking_params_and_anchor():
    a = dedupe_key("https://Example.com/x/?utm_source=rss#top", 1, "")
    b = dedupe_key("https://example.com/x", 2, "")
    assert a == b
    # 没有链接时退回源 + guid：同一源里 guid 不同就是两条
    assert dedupe_key(None, 7, "abc") != dedupe_key(None, 7, "abd")


# ── 入库 ────────────────────────────────────────────────────────────────────
def test_refresh_stores_items_once():
    init_db()
    with Session(engine) as session:
        source = _add_source(session)
        first = news.refresh_source(session, source, fetch=_fetcher(RSS))
        session.commit()
        assert first["added"] == 2
        assert first["status"] == "ok"
        # 同一份 feed 再抓一遍：去重键挡住重复入库
        second = news.refresh_source(session, source, fetch=_fetcher(RSS))
        session.commit()
        assert second["added"] == 0
        assert source.item_count == 2
        assert len(session.exec(select(NewsItem)).all()) == 2


def test_google_news_same_title_different_links_stored_once():
    init_db()
    with Session(engine) as session:
        source = _add_source(
            session,
            name="Google 标题源",
            url="https://news.google.com/rss/search?q=x",
        )
        first = news.refresh_source(session, source, fetch=_fetcher(GOOGLE_RSS))
        session.commit()
        assert first["added"] == 1
        rows = session.exec(
            select(NewsItem).where(NewsItem.source_id == source.id)
        ).all()
        assert len(rows) == 1
        assert rows[0].dedupe_key == title_key("同一条 Google 消息")

        # 同一篇稿子换了新的 Google 跳转链接再抓一遍：标题键必须继续挡住
        changed = GOOGLE_RSS.replace("CBMiA", "CBMiC").replace("CBMiB", "CBMiD")
        second = news.refresh_source(session, source, fetch=_fetcher(changed))
        session.commit()
        assert second["added"] == 0
        rows = session.exec(
            select(NewsItem).where(NewsItem.source_id == source.id)
        ).all()
        assert len(rows) == 1


def test_normalize_title_ignores_spaces_and_stock_code():
    assert normalize_title("华为 Mate 90") == normalize_title("华为Mate 90")
    assert normalize_title("欧菲光(002456.SZ)：公司发布预告") == normalize_title(
        "欧菲光：公司发布预告"
    )
    assert normalize_title("   ") == ""


def test_official_rss_same_title_different_links_stored_once():
    """非 Google 源也要按标题去重：官方 RSS 与 Google 检索会同时收录同一篇稿子。"""
    init_db()
    with Session(engine) as session:
        source = _add_source(
            session,
            name="官方标题源",
            url="https://vendor.example.com/feed/",
        )
        first = news.refresh_source(session, source, fetch=_fetcher(OFFICIAL_DUP_RSS))
        session.commit()
        assert first["added"] == 1
        rows = session.exec(
            select(NewsItem).where(NewsItem.source_id == source.id)
        ).all()
        assert len(rows) == 1
        assert rows[0].dedupe_key == title_key("官方同一条消息")

        # 同一篇稿子换一条直连地址再抓：标题键必须继续挡住
        changed = OFFICIAL_DUP_RSS.replace("/news/1", "/news/9").replace(
            "/news/2", "/news/10"
        )
        second = news.refresh_source(session, source, fetch=_fetcher(changed))
        session.commit()
        assert second["added"] == 0
        rows = session.exec(
            select(NewsItem).where(NewsItem.source_id == source.id)
        ).all()
        assert len(rows) == 1


def test_not_modified_marks_ok_without_adding():
    init_db()
    with Session(engine) as session:
        source = _add_source(session, name="304 源", url="https://example.com/304/")
        source.last_error = "上次的错"
        session.add(source)
        session.commit()
        result = news.refresh_source(
            session, source, fetch=lambda _u, **_kw: FetchResult(status=304)
        )
        session.commit()
        assert result == {"source": "304 源", "status": "ok", "added": 0, "error": None}
        assert source.last_error is None


def test_fetch_error_is_recorded_on_source():
    init_db()
    with Session(engine) as session:
        source = _add_source(session, name="坏源", url="https://example.com/bad/")

        def boom(_url, **_kw):
            raise FeedError("HTTP 500")

        result = news.refresh_source(session, source, fetch=boom)
        session.commit()
        assert result["status"] == "error"
        assert "HTTP 500" in result["error"]
        assert source.last_status == "error"
        assert "HTTP 500" in source.last_error


# ── 查询与页面 ──────────────────────────────────────────────────────────────
def test_cursor_paging_has_no_duplicates_and_keeps_desc_order():
    client, _csrf = _boot()
    with Session(engine) as session:
        source = _add_source(session, name="翻页源", url="https://example.com/page/")
        _seed_items(session, source, 5)
        source_id = source.id

    titles: list[str] = []
    cursor = None
    for _ in range(5):
        # 同一进程里的用例共用一个库，翻页断言必须按源收窄
        url = f"/news/items?limit=2&source={source_id}" + (f"&cursor={cursor}" if cursor else "")
        payload = client.get(url).json()
        assert payload["total"] == 5
        titles.extend(re.findall(r"标题 \d", payload["html"]))
        cursor = payload["next_cursor"]
        if not cursor:
            break
    # 游标翻页不能重复也不能漏：5 条消息正好被三页取完，顺序按发布时间倒序
    assert titles == ["标题 4", "标题 3", "标题 2", "标题 1", "标题 0"], titles
    client.__exit__(None, None, None)


def test_news_page_renders_feed_and_requires_login():
    client, _csrf = _boot()
    with Session(engine) as session:
        source = _add_source(session, name="页面源", url="https://example.com/view/")
        _seed_items(session, source, 3)
    page = client.get("/news")
    assert page.status_code == 200
    assert "标题 2" in page.text and "newsWall" in page.text
    client.__exit__(None, None, None)

    anon = TestClient(app)
    anon.__enter__()
    # 未登录：页面跳登录页（TestClient 默认跟随跳转，这里要看不跟随的结果）
    assert anon.get("/news", follow_redirects=False).status_code == 303
    assert anon.get("/news/items").status_code == 401
    anon.__exit__(None, None, None)


def test_relative_time_buckets_calendar_yesterday_and_year():
    """相对时间按说明分档：分钟/小时取整，昨天看本地日历，更早看当年/跨年。"""
    tz = timeutil.APP_TZ

    def local(year, month, day, hour, minute=0):
        return datetime(year, month, day, hour, minute, tzinfo=tz).astimezone(timezone.utc)

    now = local(2026, 12, 24, 12, 0)
    cases = [
        (None, ""),
        (now + timedelta(seconds=30), "刚刚"),  # 未来时钟偏差不给负数
        (now, "刚刚"),
        (now - timedelta(seconds=59), "刚刚"),
        (now - timedelta(seconds=60), "1分钟前"),
        (now - timedelta(minutes=59, seconds=59), "59分钟前"),
        (now - timedelta(minutes=60), "1小时前"),
        (now - timedelta(hours=23, minutes=59), "23小时前"),
        # 昨晚本地 23:30，只过去 12.5 小时：仍按小时，不跳「昨天」
        (local(2026, 12, 23, 23, 30), "12小时前"),
        (local(2026, 12, 23, 12, 0), "昨天 12:00"),
        (local(2026, 12, 23, 0, 5), "昨天 00:05"),
        (local(2026, 12, 22, 23, 59), "12月22日"),  # 前天了，不误报昨天
        (local(2026, 11, 24, 12, 0), "11月24日"),
        (local(2025, 12, 31, 23, 30), "2025年12月31日"),
    ]
    for value, want in cases:
        assert timeutil.relative_time(value, now=now) == want, (value, want)


def test_dynamic_feed_exposes_publisher_relative_time_and_image():
    """动态条目要回答「谁发布了什么」：公司优先头像字、相对时间、配图与正文都由查询层给出。"""
    client, _csrf = _boot()
    image = "https://cdn.example.com/feed/pump.jpg?w=1200"
    with Session(engine) as session:
        entity = Entity(kind="competitor", name="华为技术")
        session.add(entity)
        session.commit()
        session.refresh(entity)
        source = _add_source(session, name="Muse 官方", url="https://example.com/feed-dynamic/")
        _seed_items(session, source, 1, entity_id=entity.id, image_url=image)
        source_id = source.id

    with Session(engine) as session, patch("app.news.relative_time", return_value="3小时前"):
        payload = news.query_items(session, source_id=source_id, limit=5)
    assert payload["total"] == 1
    item = payload["items"][0]
    assert item["source_name"] == "Muse 官方"
    assert item["entity_name"] == "华为技术"
    assert item["avatar_text"] == "华"
    assert item["avatar_icon"] is None  # 没有 category 时走首字兜底
    assert item["kicker"] is None and item["category"] is None and item["avatar_url"] is None
    assert item["published_rel"] == "3小时前"
    assert item["image_url"] == image
    assert "published_ago" not in item and "source_mark" not in item
    assert item["published_full"] == timeutil.fmt_local(item["published_at"], "%Y-%m-%d %H:%M")
    assert item["published_iso"].endswith("+00:00")
    item_id = item["id"]

    with patch("app.news.relative_time", return_value="3小时前"):
        page = client.get(f"/news?source={source_id}")
    assert page.status_code == 200
    for needle in (
        '<div class="feed-page">',
        'class="filters feed-filters"',
        '<div class="feed" id="newsWall"',
        '<article class="feed-item" data-day="2025-11-01" data-lang="zh">',
        '<div class="feed-avatar" aria-hidden="true">华</div>',
        '<h3 class="feed-title"><a href="https://example.com/n0" target="_blank" rel="noopener noreferrer">标题 0</a></h3>',
        '<time class="feed-time" datetime="2025-11-01T08:00:00+00:00"',
        '>3小时前</time>',
        '<p class="feed-text">摘要</p>',
        '<div class="feed-meta"><b>华为技术</b> · Muse 官方</div>',
        '<a class="feed-img" href="https://example.com/n0" target="_blank" rel="noopener noreferrer">',
        f'<img src="{image}" alt="" loading="lazy" referrerpolicy="no-referrer">',
        '<div class="feed-actions">',
        f'<button type="button" class="feed-act" data-fav="{item_id}" aria-pressed="false">♡ 收藏</button>',
        '<a class="feed-act" href="https://example.com/n0" target="_blank" rel="noopener noreferrer">↗ 原文</a>',
    ):
        assert needle in page.text, f"动态页面缺少发布者/内容/操作信息 {needle!r}"
    assert page.text.count('<article class="feed-item"') == 1
    for legacy in (
        "statrow", "news-day", "news-timeline", "news-filterbox", "news-card",
        "news-avatar", "news-ago", "published_ago",
    ):
        assert legacy not in page.text, f"页面仍输出旧结构/字段 {legacy!r}"
    client.__exit__(None, None, None)


def test_avatar_text_prefers_entity_then_source_then_fallback():
    """头像首字：先公司，再来源；都取不到时兜底「讯」，英文保留原字符。"""
    assert news._avatar_text(" 华为技术 ", "Muse 官方") == "华"
    assert news._avatar_text(None, " Muse 官方") == "M"
    assert news._avatar_text("", "   ") == "讯"
    assert news._avatar_text(None, None) == "讯"


def test_avatar_icon_maps_known_categories_only():
    """分类图标表逐项对应；空白/未知/空分类返回 None，交给首字兜底。"""
    for category, icon in {
        "压电风扇": "🌀", "压电微泵": "💧", "压电液泵": "💧", "压电气泵": "💧",
        "驱动芯片": "🔌", "压电专利": "📄", "专利": "📄", "手机散热": "📱",
        "客户端": "📱", "友商动态": "🏭", "论文": "🎓",
    }.items():
        assert news._avatar_icon(category) == icon
    assert news._avatar_icon(" 压电风扇 ") == "🌀"
    assert news._avatar_icon("未知分类") is None and news._avatar_icon(None) is None


def test_avatar_tiers_prefer_url_then_category_icon_then_text():
    """头像三级兜底：avatar_url 图（内带图标/首字 fallback）→ 分类图标 → entity/source 首字。"""
    client, _csrf = _boot()
    avatar = "https://cdn.example.com/feed/avatar-tier.jpg"
    with Session(engine) as session:
        by_url = _add_source(session, name="头像图源", url="https://example.com/avatar-url-tier/")
        by_icon = _add_source(session, name="头像图标源", url="https://example.com/avatar-icon-tier/")
        by_text = _add_source(session, name="头像首字源", url="https://example.com/avatar-text-tier/")
        _seed_items(session, by_url, 1, category="压电风扇", avatar_url=avatar)
        _seed_items(session, by_icon, 1, category="驱动芯片")
        _seed_items(session, by_text, 1, category="未知分类")
        ids = (by_url.id, by_icon.id, by_text.id)
        got = news.query_items(session, source_id=by_url.id)["items"][0]
        assert got["avatar_url"] == avatar and got["avatar_icon"] == "🌀"
        assert got["category"] == "压电风扇" and got["avatar_text"] == "头"

    url_html = client.get(f"/news/items?limit=10&source={ids[0]}").json()["html"]
    expected_url = (
        '<div class="feed-avatar feed-avatar-image" aria-hidden="true">'
        f'<img src="{avatar}" alt="" loading="lazy" referrerpolicy="no-referrer">'
        '<span class="feed-avatar-fallback"><span class="feed-avatar-glyph">🌀</span></span></div>'
    )
    assert expected_url in url_html
    assert 'class="feed-avatar feed-avatar-icon"' not in url_html
    icon_html = client.get(f"/news/items?limit=10&source={ids[1]}").json()["html"]
    assert '<div class="feed-avatar feed-avatar-icon" aria-hidden="true"><span class="feed-avatar-glyph">🔌</span></div>' in icon_html
    assert "feed-avatar-image" not in icon_html
    text_html = client.get(f"/news/items?limit=10&source={ids[2]}").json()["html"]
    assert '<div class="feed-avatar" aria-hidden="true">头</div>' in text_html
    assert "feed-avatar-icon" not in text_html and "feed-avatar-image" not in text_html
    client.__exit__(None, None, None)


def test_feed_shows_kicker_above_title_and_category_in_meta_order():
    """kicker 在标题上方一行；category 进入来源行，顺序为 公司 · 分类 · 来源；空值不占位。"""
    client, _csrf = _boot()
    with Session(engine) as session:
        entity = Entity(kind="competitor", name="汉得利 BESTAR")
        session.add(entity)
        session.commit()
        session.refresh(entity)
        source = _add_source(session, name="Muse 动态", url="https://example.com/feed-kicker-meta/")
        _seed_items(session, source, 1, entity_id=entity.id, kicker="频率对不上", category="压电风扇")
        source_id = source.id
        got = news.query_items(session, source_id=source_id)["items"][0]
        assert (got["kicker"], got["category"]) == ("频率对不上", "压电风扇")
        assert got["avatar_icon"] == "🌀"

    html = client.get(f"/news/items?limit=10&source={source_id}").json()["html"]
    assert '<p class="feed-kicker">频率对不上</p>' in html
    assert '<div class="feed-meta"><b>汉得利 BESTAR</b> · <span class="feed-category">压电风扇</span> · Muse 动态</div>' in html
    assert html.index("feed-kicker") < html.index("feed-title-row") < html.index("feed-category")
    assert '<div class="feed-avatar feed-avatar-icon" aria-hidden="true"><span class="feed-avatar-glyph">🌀</span></div>' in html
    client.__exit__(None, None, None)

def test_feed_renders_image_only_when_present_and_escapes_summary():
    """有图才有圆角配图、无图不留空位；摘要始终当纯文本输出，不把库里的标签当 HTML。"""
    client, _csrf = _boot()
    image = "https://cdn.example.com/feed/with-image.jpg"
    with Session(engine) as session:
        with_image = _add_source(session, name="带图源甲", url="https://example.com/feed-img-a/")
        no_image = _add_source(session, name="无图源乙", url="https://example.com/feed-img-b/")
        _seed_items(session, with_image, 1, image_url=image)
        _seed_items(session, no_image, 1)
        with_image_id, no_image_id = with_image.id, no_image.id
        row = session.exec(select(NewsItem).where(NewsItem.source_id == with_image.id)).one()
        row.summary = "<b>不是 HTML</b> & 摘要"
        session.add(row)
        session.commit()

    html = client.get(f"/news/items?limit=10&source={with_image_id}").json()["html"]
    assert html.count('class="feed-item"') == 1
    assert '<div class="feed-avatar" aria-hidden="true">带</div>' in html
    assert '<a class="feed-img" href="https://example.com/n0"' in html
    assert f'<img src="{image}" alt="" loading="lazy" referrerpolicy="no-referrer">' in html
    assert '&lt;b&gt;不是 HTML&lt;/b&gt; &amp; 摘要' in html
    assert "<b>不是 HTML</b>" not in html

    plain = client.get(f"/news/items?limit=10&source={no_image_id}").json()["html"]
    assert plain.count('class="feed-item"') == 1
    assert '<div class="feed-avatar" aria-hidden="true">无</div>' in plain
    assert "feed-img" not in plain and "<img" not in plain
    client.__exit__(None, None, None)

def test_entity_filter_and_options():
    client, _csrf = _boot()
    with Session(engine) as session:
        entity = Entity(kind="competitor", name="筛选测试公司", region="中国", tier="B")
        session.add(entity)
        session.commit()
        session.refresh(entity)
        hit = _add_source(session, name="命中源", url="https://example.com/hit/")
        miss = _add_source(session, name="未命中源", url="https://example.com/miss/")
        _seed_items(session, hit, 2, entity_id=entity.id)
        _seed_items(session, miss, 1)

        options = news.filter_options(session)
        names = [row["name"] for row in options["sources"]]
        assert "命中源" in names and "未命中源" in names

        payload = news.query_items(session, entity_id=entity.id)
        assert payload["total"] == 2
        assert all(item["entity_name"] == "筛选测试公司" for item in payload["items"])
    client.__exit__(None, None, None)


# ── 源管理 ──────────────────────────────────────────────────────────────────
def test_admin_source_crud_and_delete_cascades():
    client, csrf = _boot()
    client.headers["X-CSRF-Token"] = csrf

    created = client.post(
        "/admin/news/create",
        data={"name": "新源", "url": "https://example.com/new/feed/", "lang": "en", "enabled": "1"},
    )
    assert created.status_code in (200, 303)

    with Session(engine) as session:
        source = session.exec(select(NewsSource).where(NewsSource.name == "新源")).one()
        _seed_items(session, source, 2)
        source_id = source.id

    # 同一地址不能登记两次
    dup = client.post(
        "/admin/news/create",
        data={"name": "重复源", "url": "https://example.com/new/feed/", "lang": "en"},
    )
    assert dup.status_code in (200, 303)
    with Session(engine) as session:
        assert len(session.exec(select(NewsSource).where(NewsSource.name == "重复源")).all()) == 0

    # 同名不同地址也不能登记
    dup_name = client.post(
        "/admin/news/create",
        data={"name": "新源", "url": "https://example.com/same-name/feed", "lang": "en"},
    )
    assert dup_name.status_code in (200, 303)
    with Session(engine) as session:
        assert len(session.exec(select(NewsSource).where(
            NewsSource.url == "https://example.com/same-name/feed"
        )).all()) == 0

    # 地址只差末尾斜杠或 utm 参数，也算同一个源
    dup_url = client.post(
        "/admin/news/create",
        data={"name": "地址变体源", "url": "https://example.com/new/feed?utm_source=x", "lang": "en"},
    )
    assert dup_url.status_code in (200, 303)
    with Session(engine) as session:
        assert len(session.exec(select(NewsSource).where(NewsSource.name == "地址变体源")).all()) == 0

    # 更新时也不能把另一条改成已存在的名称
    with Session(engine) as session:
        second = NewsSource(name="第二源", url="https://example.com/second/feed", kind="rss", lang="zh")
        session.add(second)
        session.commit()
        second_id = second.id
    renamed = client.post(
        f"/admin/news/{second_id}/update",
        data={"name": "新源", "url": "https://example.com/second/feed", "lang": "zh"},
    )
    assert renamed.status_code in (200, 303)
    with Session(engine) as session:
        assert session.get(NewsSource, second_id).name == "第二源"

    client.post(f"/admin/news/{source_id}/toggle")
    with Session(engine) as session:
        assert session.get(NewsSource, source_id).enabled is False

    # 删除源要连带删掉它的消息，否则时间线会留下指向空源的孤儿行
    client.post(f"/admin/news/{source_id}/delete")
    with Session(engine) as session:
        assert session.get(NewsSource, source_id) is None
        assert session.exec(select(NewsItem).where(NewsItem.source_id == source_id)).all() == []
    client.__exit__(None, None, None)


def test_refresh_minutes_setting_is_registered():
    spec = settings_store.SPEC_INDEX["news.refresh_minutes"]
    assert spec.kind == "int"
    assert spec.minimum == 0 and spec.maximum == 1440
    assert spec.group == "市场消息"


def test_default_lang_setting_is_registered():
    spec = settings_store.SPEC_INDEX["news.default_lang"]
    assert spec.kind == "str"
    assert spec.default == "zh"
    assert spec.choices == ("zh", "en")


def test_google_proxy_setting_validates_http_url():
    spec = settings_store.SPEC_INDEX["news.google_proxy"]
    assert spec.default == ""
    assert spec.parse("") == ("", None)
    assert spec.parse("http://127.0.0.1:7890") == ("http://127.0.0.1:7890", None)
    # 没有 scheme、非 http(s)、带路径都不能存，避免 urllib 里报奇怪的错
    assert spec.parse("127.0.0.1:7890")[1] is not None
    assert spec.parse("ftp://127.0.0.1:7890")[1] is not None
    assert spec.parse("http://127.0.0.1:7890/path")[1] is not None


def test_admin_page_marks_default_lang_selected_and_has_proxy_setting():
    client, _ = _boot()
    try:
        assert 'value="zh" selected' in client.get("/admin/news").text
        assert 'name="news.google_proxy"' in client.get("/admin/settings").text
    finally:
        client.__exit__(None, None, None)


def test_refresh_uses_proxy_only_for_google_sources():
    with Session(engine) as session:
        google = _add_source(
            session,
            name="谷歌代理源",
            url="https://news.google.com/rss/search?q=proxy-test",
        )
        normal = _add_source(
            session,
            name="普通代理源",
            url="https://example.com/proxy-normal/feed/",
        )
        ok, err = settings_store.update(session, "news.google_proxy", "http://127.0.0.1:7890", "test")
        assert ok, err
        session.commit()
        calls = []

        def fetch(url, **kw):
            calls.append((url, kw.get("proxy")))
            return FetchResult(status=304, body=b"", etag=None)

        try:
            news.refresh_source(session, google, fetch=fetch)
            news.refresh_source(session, normal, fetch=fetch)
        finally:
            settings_store.update(session, "news.google_proxy", "", "test")
            session.commit()
    assert calls == [
        ("https://news.google.com/rss/search?q=proxy-test", "http://127.0.0.1:7890"),
        ("https://example.com/proxy-normal/feed/", None),
    ]


def test_fetch_feed_builds_proxy_opener_when_proxy_given():
    seen = {}

    class FakeResponse:
        status = 200
        headers = {}

        def read(self, _n):
            return b'<rss version="2.0"><channel></channel></rss>'

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class FakeOpener:
        def open(self, _request, timeout):
            return FakeResponse()

    def fake_build(handler):
        seen["handler"] = handler
        return FakeOpener()

    with patch("app.news_fetch.urllib.request.build_opener", fake_build):
        result = fetch_feed(
            "https://news.google.com/rss/search?q=x", proxy="http://127.0.0.1:7890"
        )
    assert result.status == 200
    assert seen["handler"].proxies == {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
    }


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
