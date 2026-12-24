"""Agent 推送市场消息接口（POST /api/v1/news）的回归测试。

覆盖：鉴权 scope、字段校验、去重、dry_run、幂等键、公司归属与保留源。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ["CIB_DATA_DIR"] = tempfile.mkdtemp(prefix="cib-push-")
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import tokens
from app.db import engine
from app.main import app
from app.models import Entity, NewsItem, NewsSource
from fastapi.testclient import TestClient
from sqlmodel import Session, select

_counter = 0
ADMIN_PW = "AdminPass123"


def _client() -> TestClient:
    global _counter
    if _counter == 1:
        return TestClient(app)
    _counter = 1
    c = TestClient(app)
    c.__enter__()
    return c


def _headers(scopes=("ingest",), name="推送测试"):
    with Session(engine) as s:
        raw, _ = tokens.create_token(s, name=name, scopes=list(scopes))
        s.commit()
    return {"Authorization": f"Bearer {raw}"}


def _entity(name="推送测试公司", name_en="Push Test Co") -> Entity:
    with Session(engine) as s:
        ent = s.exec(select(Entity).where(Entity.name == name)).first()
        if ent is None:
            ent = Entity(kind="competitor", name=name, name_en=name_en)
            s.add(ent)
            s.commit()
            s.refresh(ent)
        return ent


def test_push_creates_item_and_creates_reserved_source():
    c = _client()
    ent = _entity()
    r = c.post(
        "/api/v1/news",
        headers=_headers(),
        json={"items": [{
            "title": "友商发布新款压电泵",
            "url": "https://example.com/push/a?utm_source=agent",
            "summary": "<p>这是摘要</p>",
            "published_at": "2026-11-20T08:00:00Z",
            "entity_name": ent.name,
            "lang": "zh",
        }]},
    )
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert data["created"] == 1 and data["updated"] == 0 and data["duplicated"] == 0
    assert data["source"]["name"] == "Agent 推送"
    assert data["items"][0]["url"] == "https://example.com/push/a?utm_source=agent"
    assert data["items"][0]["entity"] == ent.name
    with Session(engine) as s:
        source = s.exec(select(NewsSource).where(NewsSource.url == "agent://push")).first()
        assert source is not None and source.kind == "push"
        item = s.exec(select(NewsItem).where(NewsItem.title == "友商发布新款压电泵")).first()
        assert item is not None
        assert item.summary == "这是摘要"  # HTML 被清洗
        assert item.entity_id == ent.id
        assert item.image_url is None  # 不带配图的旧推送照常入库
        assert item.kicker is None and item.category is None and item.avatar_url is None
        assert data["items"][0]["image_url"] is None
        assert data["items"][0]["kicker"] is None and data["items"][0]["category"] is None
        assert data["items"][0]["avatar_url"] is None


def test_push_deduplicates_same_url_across_tracking_params():
    c = _client()
    base = {"title": "去重测试", "published_at": "2026-11-20T09:00:00Z"}
    first = c.post("/api/v1/news", headers=_headers(name="去重1"),
                   json={"items": [{**base, "url": "https://example.com/push/b?utm_medium=x"}]})
    assert first.status_code == 201, first.text
    second = c.post("/api/v1/news", headers=_headers(name="去重2"),
                    json={"items": [{**base, "url": "https://example.com/push/b?utm_source=y"}]})
    assert second.status_code == 200, second.text
    assert second.json()["data"]["duplicated"] == 1
    with Session(engine) as s:
        rows = s.exec(select(NewsItem).where(NewsItem.title == "去重测试")).all()
        assert len(rows) == 1


def test_push_requires_ingest_scope():
    c = _client()
    r = c.post("/api/v1/news", headers=_headers(scopes=("read",), name="只读推送"),
               json={"items": [{"title": "无权限"}]})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN"


def test_push_rejects_invalid_url_without_partial_write():
    c = _client()
    r = c.post("/api/v1/news", headers=_headers(name="坏链接"),
               json={"items": [
                   {"title": "好的一条", "url": "https://example.com/push/c"},
                   {"title": "坏的一条", "url": "javascript:alert(1)"},
               ]})
    assert r.status_code == 422
    with Session(engine) as s:
        assert s.exec(select(NewsItem).where(NewsItem.title == "好的一条")).first() is None


def test_push_dry_run_does_not_write():
    c = _client()
    image = "https://cdn.example.com/push/dry-run.jpg"
    r = c.post("/api/v1/news", headers=_headers(name="预演"),
               json={"items": [{"title": "预演消息", "url": "https://example.com/push/d",
                                "image_url": image}], "dry_run": True})
    assert r.status_code == 200 and r.json()["meta"]["dry_run"] is True
    assert r.json()["data"]["created"] == 1
    assert r.json()["data"]["items"][0]["image_url"] == image
    with Session(engine) as s:
        assert s.exec(select(NewsItem).where(NewsItem.title == "预演消息")).first() is None


def test_push_idempotency_key_replays():
    c = _client()
    body = {"items": [{"title": "幂等推送", "url": "https://example.com/push/e"}]}
    h = {**_headers(name="幂等"), "Idempotency-Key": "push-1"}
    first = c.post("/api/v1/news", headers=h, json=body)
    second = c.post("/api/v1/news", headers=h, json=body)
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["meta"]["replayed"] is True
    with Session(engine) as s:
        assert len(s.exec(select(NewsItem).where(NewsItem.title == "幂等推送")).all()) == 1


def test_push_unknown_company_is_rejected():
    c = _client()
    r = c.post("/api/v1/news", headers=_headers(name="公司校验"),
               json={"items": [{"title": "不存在的公司", "entity_name": "没有这家公司"}]})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NOT_FOUND"


def test_push_without_url_uses_guid_for_dedupe():
    c = _client()
    body = {"items": [{"title": "无链接消息", "guid": "g-1"}]}
    first = c.post("/api/v1/news", headers=_headers(name="无链接1"), json=body)
    second = c.post("/api/v1/news", headers=_headers(name="无链接2"), json=body)
    assert first.status_code == 201
    assert second.json()["data"]["duplicated"] == 1


def test_push_stores_image_and_feed_renders_it():
    """POST 带 image_url：响应回显、入库保存，随后 /news 页面真实输出圆角配图结构。"""
    c = _client()
    image = "https://cdn.example.com/push/muse-dynamic.jpg?w=1200"
    title = "带图动态推送"
    r = c.post(
        "/api/v1/news",
        headers=_headers(name="带图推送"),
        json={"items": [{
            "title": title,
            "url": "https://example.com/push/image-ok",
            "summary": "带图的摘要",
            "published_at": "2026-12-24T01:30:00Z",
            "image_url": image,
        }]},
    )
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert data["created"] == 1
    assert data["items"][0]["image_url"] == image
    with Session(engine) as s:
        item = s.exec(select(NewsItem).where(NewsItem.title == title)).one()
        assert item.image_url == image

    login = c.post(
        "/login",
        data={"username": "admin", "password": ADMIN_PW},
        follow_redirects=False,
    )
    assert login.status_code in (302, 303), login.status_code
    page = c.get("/news")
    assert page.status_code == 200
    assert '<div class="feed" id="newsWall"' in page.text
    assert f'<img src="{image}" alt="" loading="lazy" referrerpolicy="no-referrer">' in page.text
    assert 'class="feed-img"' in page.text


def test_push_invalid_or_overlong_media_urls_drop_fields_without_failing_batch():
    """说明：媒体 URL 不合格只拒绝该字段，不整批 422；kicker/category 去空白、空串存 NULL。"""
    c = _client()
    bad_urls = (
        "javascript:alert(1)", "data:image/png;base64,AAAA", "/static/local.png",
        "https://cdn.example.com/" + "a" * 1100,
    )
    for index, bad in enumerate(bad_urls):
        title = f"宽松媒体校验-{index}"
        r = c.post(
            "/api/v1/news",
            headers=_headers(name=f"宽松媒体-{index}"),
            json={"items": [{
                "title": title,
                "url": f"https://example.com/push/lenient-{index}",
                "image_url": bad, "avatar_url": bad,
                "kicker": "  频率对不上  ", "category": "  压电风扇  ",
            }]},
        )
        assert r.status_code == 201, (bad, r.text)
        item = r.json()["data"]["items"][0]
        assert item["image_url"] is None and item["avatar_url"] is None
        assert item["kicker"] == "频率对不上" and item["category"] == "压电风扇"
        with Session(engine) as s:
            row = s.exec(select(NewsItem).where(NewsItem.title == title)).one()
            assert row.image_url is None and row.avatar_url is None
            assert (row.kicker, row.category) == ("频率对不上", "压电风扇")
    r = c.post("/api/v1/news", headers=_headers(name="空白元数据"),
               json={"items": [{"title": "空白元数据清洗", "kicker": "   ", "category": "",
                                "avatar_url": "   ", "image_url": "   "}]})
    assert r.status_code == 201, r.text
    row = r.json()["data"]["items"][0]
    assert row["kicker"] is None and row["category"] is None
    assert row["avatar_url"] is None and row["image_url"] is None


def test_push_duplicate_backfills_empty_media_fields_and_counts_updated():
    """相同去重键补推：只给原为空的新字段补值，回执 updated；再推同内容为 duplicated。"""
    c = _client()
    title = "补图旧消息"
    body = {"items": [{
        "title": title, "url": "https://example.com/push/backfill-1", "guid": "muse-feed:backfill-1",
        "summary": "原始摘要", "published_at": "2026-12-20T08:00:00Z",
    }]}
    first = c.post("/api/v1/news", headers=_headers(name="补图首推"), json=body)
    assert first.status_code == 201, first.text
    d1 = first.json()["data"]
    assert (d1["created"], d1["updated"], d1["duplicated"]) == (1, 0, 0)
    assert d1["items"][0]["status"] == "created" and d1["items"][0]["kicker"] is None
    with Session(engine) as s:
        before = s.exec(select(NewsItem).where(NewsItem.title == title)).one()
        before_snapshot = (before.title, before.summary, before.url, before.published_at)

    enrich = {"items": [{**body["items"][0],
                        "image_url": "https://cdn.example.com/push/backfill-1.jpg",
                        "kicker": "频率对不上", "category": "压电风扇",
                        "avatar_url": "https://cdn.example.com/push/avatar-1.jpg"}]}
    second = c.post("/api/v1/news", headers=_headers(name="补图补推"), json=enrich)
    assert second.status_code == 200, second.text
    d2 = second.json()["data"]
    assert (d2["created"], d2["updated"], d2["duplicated"]) == (0, 1, 0), d2
    it = d2["items"][0]
    assert it["status"] == "updated" and it["kicker"] == "频率对不上" and it["category"] == "压电风扇"
    assert it["image_url"] == enrich["items"][0]["image_url"]
    assert it["avatar_url"] == enrich["items"][0]["avatar_url"]
    with Session(engine) as s:
        after = s.exec(select(NewsItem).where(NewsItem.title == title)).one()
        assert (after.title, after.summary, after.url, after.published_at) == before_snapshot
        assert after.kicker == "频率对不上" and after.category == "压电风扇"
        assert after.image_url == enrich["items"][0]["image_url"]
        assert after.avatar_url == enrich["items"][0]["avatar_url"]
        assert len(s.exec(select(NewsItem).where(NewsItem.title == title)).all()) == 1

    login = c.post("/login", data={"username": "admin", "password": ADMIN_PW}, follow_redirects=False)
    assert login.status_code in (302, 303)
    html = c.get("/news/items?limit=60&q=补图旧消息").json()["html"]
    assert '<p class="feed-kicker">频率对不上</p>' in html
    assert '<span class="feed-category">压电风扇</span>' in html
    assert f'<img src="{enrich["items"][0]["image_url"]}" alt="" loading="lazy" referrerpolicy="no-referrer">' in html

    third = c.post("/api/v1/news", headers=_headers(name="补图再推"), json=enrich)
    assert third.status_code == 200, third.text
    d3 = third.json()["data"]
    assert (d3["created"], d3["updated"], d3["duplicated"]) == (0, 0, 1)
    assert d3["items"][0]["status"] == "duplicated"


def test_push_duplicate_only_fills_empty_fields_and_never_overwrites():
    """已有非空值（含标题/摘要/旧图/旧眉题）不得被补推覆盖；只补仍为空的 category/avatar_url。"""
    c = _client()
    title = "不覆盖已有媒体字段"
    first = c.post("/api/v1/news", headers=_headers(name="不覆盖首推"), json={"items": [{
        "title": title, "url": "https://example.com/push/no-overwrite",
        "summary": "原始摘要不可改", "image_url": "https://cdn.example.com/push/old.jpg",
        "kicker": "原眉题", "published_at": "2026-12-21T08:00:00Z",
    }]})
    assert first.status_code == 201, first.text
    second = c.post("/api/v1/news", headers=_headers(name="不覆盖补推"), json={"items": [{
        "title": title, "url": "https://example.com/push/no-overwrite",
        "summary": "新摘要不应写入", "image_url": "https://cdn.example.com/push/new.jpg",
        "kicker": "新眉题", "category": "压电风扇",
        "avatar_url": "https://cdn.example.com/push/avatar-new.jpg",
        "published_at": "2027-01-01T00:00:00Z",
    }]})
    assert second.status_code == 200, second.text
    data = second.json()["data"]
    assert (data["created"], data["updated"], data["duplicated"]) == (0, 1, 0)
    with Session(engine) as s:
        row = s.exec(select(NewsItem).where(NewsItem.title == title)).one()
        assert row.image_url == "https://cdn.example.com/push/old.jpg"
        assert row.kicker == "原眉题"
        assert row.summary == "原始摘要不可改"
        assert row.category == "压电风扇" and row.avatar_url == "https://cdn.example.com/push/avatar-new.jpg"


def test_push_dry_run_reports_created_updated_duplicated_without_writes():
    """dry-run 三类计数都给：created / updated / duplicated，且不落任何写入。"""
    c = _client()
    old_title = "试运行待补旧条"
    full_title = "试运行完整旧条"
    old_url = "https://example.com/push/dry-old"
    full_url = "https://example.com/push/dry-full"
    assert c.post("/api/v1/news", headers=_headers(name="试运行种旧"), json={"items": [
        {"title": old_title, "url": old_url, "summary": "旧摘要", "published_at": "2026-12-19T08:00:00Z"}
    ]}).status_code == 201
    assert c.post("/api/v1/news", headers=_headers(name="试运行种全"), json={"items": [
        {"title": full_title, "url": full_url, "image_url": "https://cdn.example.com/push/full.jpg",
         "kicker": "旧眉题", "category": "压电风扇",
         "avatar_url": "https://cdn.example.com/push/full-avatar.jpg",
         "published_at": "2026-12-19T09:00:00Z"}
    ]}).status_code == 201
    r = c.post("/api/v1/news", headers=_headers(name="试运行三类"), json={"dry_run": True, "items": [
        {"title": "试运行将新增", "url": "https://example.com/push/dry-new", "image_url": "https://cdn.example.com/push/new.jpg"},
        {"title": old_title, "url": old_url, "image_url": "https://cdn.example.com/push/dry-old.jpg",
         "kicker": "补出来的眉题", "category": "压电风扇"},
        {"title": full_title, "url": full_url, "image_url": "https://cdn.example.com/push/full.jpg",
         "kicker": "旧眉题", "category": "压电风扇",
         "avatar_url": "https://cdn.example.com/push/full-avatar.jpg"},
    ]})
    assert r.status_code == 200 and r.json()["meta"]["dry_run"] is True, r.text
    data = r.json()["data"]
    assert (data["created"], data["updated"], data["duplicated"]) == (1, 1, 1), data
    assert [x["status"] for x in data["items"]] == ["created", "updated", "duplicated"]
    with Session(engine) as s:
        assert s.exec(select(NewsItem).where(NewsItem.title == "试运行将新增")).first() is None
        old = s.exec(select(NewsItem).where(NewsItem.title == old_title)).one()
        assert old.image_url is None and old.kicker is None and old.category is None and old.avatar_url is None
        full = s.exec(select(NewsItem).where(NewsItem.title == full_title)).one()
        assert full.kicker == "旧眉题" and full.category == "压电风扇"


def test_push_category_and_kicker_metadata_render_in_news_feed():
    """验收 1：推送 image_url + kicker + category 后 /news 可见配图、副标题、分类头像。"""
    c = _client()
    title = "Muse元数据完整推送"
    image = "https://cdn.example.com/push/full-meta.jpg"
    r = c.post("/api/v1/news", headers=_headers(name="完整元数据"), json={"items": [{
        "title": title, "url": "https://example.com/push/full-meta", "summary": "带副标题与分类的摘要",
        "published_at": "2026-12-24T02:30:00Z", "image_url": image,
        "kicker": "频率对不上", "category": "压电风扇",
    }]})
    assert r.status_code == 201, r.text
    it = r.json()["data"]["items"][0]
    assert (it["kicker"], it["category"], it["avatar_url"]) == ("频率对不上", "压电风扇", None)
    login = c.post("/login", data={"username": "admin", "password": ADMIN_PW}, follow_redirects=False)
    assert login.status_code in (302, 303)
    html = c.get("/news/items?limit=60&q=Muse元数据完整推送").json()["html"]
    assert "<p class=\"feed-kicker\">频率对不上</p>" in html
    assert "<span class=\"feed-category\">压电风扇</span>" in html
    assert "feed-avatar-icon" in html and "🌀" in html
    assert f'<img src="{image}" alt="" loading="lazy" referrerpolicy="no-referrer">' in html
    assert html.index("feed-kicker") < html.index("feed-title-row") < html.index("feed-category")



if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
