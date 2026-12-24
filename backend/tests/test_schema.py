"""表结构迁移与唯一约束的回归（F-06 + F-07）。

为什么要单独一个文件：这两个问题只在**升级**时才会咬人 ——
新库一切正常，老库升级后才发现「索引没建」或「服务起不来」。

  1. 全新库：create_all 建表，migrate 补索引并写版本号
  2. 0.7.x 老库：没有 schema_meta、没有唯一索引，还带着重复数据
     → 迁移必须先合并重复、再建索引（顺序反了会直接建失败）
  3. 库比代码新：拒绝启动，而不是等查询时 no such column
  4. 唯一索引真的在兜底：并发建同型号回 409，不是 500
  5. 同一批里出现重复项（表格两行同指标、批量接口两项同格）不能炸

两种跑法都支持：pytest tests/ 或 python tests/test_schema.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="cib-schema-test-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_USER"] = "admin"
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _http import enable_csrf
from _wide import wide_headers
from app import news_fetch, schema
from app.db import engine as app_engine
from app.db import init_db
from app.importer import import_rows
from app.main import app
from app.models import AuditLog, Entity, NewsItem, NewsSource, Product, ProductSpec, SpecMetric
from app.seed import seed
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select

_state: dict[str, object] = {}


def _admin() -> TestClient:
    if _state.get("admin"):
        return _state["admin"]  # type: ignore[return-value]
    init_db()
    seed(force=True)
    c = TestClient(app)
    c.__enter__()
    r = c.post("/login", data={"username": "admin", "password": "AdminPass123"},
               follow_redirects=False)
    assert r.status_code == 303
    enable_csrf(c)
    _state["admin"] = c
    return c


def _token() -> dict:
    if "h" not in _state:
        r = _admin().post("/api/v1/tokens",
                          json={"name": "结构测试", "scopes": ["read", "write", "admin"]})
        assert r.status_code == 201, r.text
        _state["h"] = {"Authorization": f"Bearer {r.json()['data']['token']}"}
    return _state["h"]  # type: ignore[return-value]


def _temp_engine(name: str):
    return create_engine(f"sqlite:///{Path(_TMP) / name}")


# 全库唯一索引清单（_indexes 已排序）。加新表/新唯一约束时同步这里。
UX_INDEXES = [
    "ux_adoptions_customer_product",
    "ux_news_items_dedupe",
    "ux_news_sources_name",
    "ux_news_sources_url",
    "ux_products_entity_model",
    "ux_specs_product_metric",
]


def _indexes(engine) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'ux_%'"
        )).fetchall()
    return sorted(r[0] for r in rows)


def _version(engine) -> int:
    """还没迁移过时 schema_meta 不存在，按 0 处理。"""
    with engine.connect() as conn:
        exists = conn.execute(text(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='schema_meta'"
        )).scalar()
        if not exists:
            return 0
        return schema.read_version(conn)


# ── 1. 全新库 ──────────────────────────────────────────────────────────────
def test_fresh_database_gets_indexes_and_version():
    engine = _temp_engine("fresh.db")
    SQLModel.metadata.create_all(engine)
    assert _version(engine) == 0, "新库还没有版本号"
    result = schema.migrate(engine)
    assert result["to"] == schema.CURRENT_SCHEMA_VERSION
    assert _indexes(engine) == UX_INDEXES
    assert _version(engine) == schema.CURRENT_SCHEMA_VERSION

    # 幂等：再跑一次不重复建、不报错
    again = schema.migrate(engine)
    assert again["applied"] == []


# ── 2. 老库升级 + 重复数据合并 ─────────────────────────────────────────────
def test_upgrade_from_old_database_merges_duplicates():
    engine = _temp_engine("old.db")
    SQLModel.metadata.create_all(engine)   # 0.7.x 的建表方式：没有 schema_meta、没有唯一索引
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.add(Entity(id=1, kind="competitor", name="甲"))
        s.add(SpecMetric(id=1, key="flow_air", category="g", name="空气流量", unit="L/min",
                         value_type="number", better="higher", precision=2))
        s.add(SpecMetric(id=2, key="pressure_air", category="g", name="静压", unit="kPa",
                         value_type="number", better="higher", precision=2))
        s.commit()
        # 同一家公司下「MP6」与「mp6 」是同一个型号（大小写与尾部空格）
        s.add(Product(id=10, entity_id=1, model="MP6", category="pump_air"))
        s.add(Product(id=11, entity_id=1, model="mp6 ", category="pump_air"))
        s.commit()
        s.add(ProductSpec(id=100, product_id=10, metric_id=1, value_num=0.5,
                          updated_at=now - timedelta(days=1)))
        s.add(ProductSpec(id=101, product_id=10, metric_id=2, value_num=12, updated_at=now))
        s.add(ProductSpec(id=102, product_id=11, metric_id=1, value_num=0.9, updated_at=now))
        s.add(ProductSpec(id=103, product_id=11, metric_id=2, value_num=99, updated_at=now))
        s.add(ProductSpec(id=104, product_id=10, metric_id=1, value_num=0.7, updated_at=now))
        s.commit()

    schema.migrate(engine)

    with Session(engine) as s:
        products = s.exec(select(Product)).all()
        assert len(products) == 1, f"重复型号应合并成 1 条，实际 {[p.model for p in products]}"
        assert products[0].id == 10, "保留参数更多的那条"
        specs = s.exec(select(ProductSpec)).all()
        assert len(specs) == 2, f"每个指标只该留一格，实际 {len(specs)}"
        values = {sp.metric_id: sp.value_num for sp in specs}
        assert values[2] == 12, "冲突格以赢家为准"
        # v6 把流量从 L/min 换算到 mL/min（×1000），所以老库的 0.7 落成 700
        assert values[1] == 700, "同格重复保留最近更新的一条（再按 v6 换算到 mL/min）"

        logs = s.exec(select(AuditLog).where(AuditLog.origin == "migration")).all()
        assert logs, "合并动作必须留审计，否则数据凭空少了一条没人说得清"
        assert all(row.actor == "system" for row in logs)

    assert _indexes(engine) == UX_INDEXES


# ── 2b. v10：消息源按名称/归一化地址去重 ───────────────────────────────────
def test_v10_merges_duplicate_news_sources_and_adds_name_index():
    engine = _temp_engine("v10.db")
    SQLModel.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.add(NewsSource(id=1, name="重复源", url="https://example.com/feed", enabled=False))
        s.add(NewsSource(id=2, name=" 重复源 ", url="https://example.com/feed/?utm_source=x",
                         enabled=True))
        s.add(NewsSource(id=3, name="正常源", url="https://example.com/other", enabled=True))
        s.commit()
        s.add(NewsItem(source_id=1, guid="a", title="旧条目", published_at=now, dedupe_key="k1"))
        s.add(NewsItem(source_id=2, guid="b", title="新条目", published_at=now, dedupe_key="k2"))
        s.commit()

    result = schema.migrate(engine)
    assert any(step.startswith("v10") for step in result["applied"]), result

    with Session(engine) as s:
        sources = s.exec(select(NewsSource).order_by(NewsSource.id)).all()
        assert [src.id for src in sources] == [2, 3]
        winner = s.get(NewsSource, 2)
        assert winner.name == "重复源", "保留源名称只去空白，仍可读"
        assert winner.item_count == 2, "被合并源的条目数要累加到保留源"
        assert s.get(NewsSource, 1) is None
        assert {item.source_id for item in s.exec(select(NewsItem)).all()} == {2}
        logs = s.exec(select(AuditLog).where(AuditLog.origin == "migration")).all()
        assert any("合并消息源" in (row.note or "") for row in logs), "合并必须留审计"

    assert "ux_news_sources_name" in _indexes(engine)
    with Session(engine) as s:
        s.add(NewsSource(name="唯一索引探测", url="https://example.com/unique-name-1"))
        s.commit()
    try:
        with Session(engine) as s:
            s.add(NewsSource(name="唯一索引探测", url="https://example.com/unique-name-2"))
            s.commit()
    except IntegrityError:
        pass
    else:
        raise AssertionError("名称唯一索引必须兜住同名源")


# ── 2c. v11：Google News 同标题重复按标题键合并 ─────────────────────────────
def test_v11_merges_duplicate_google_news_and_rekeys():
    engine = _temp_engine("v11.db")
    SQLModel.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.add(
            NewsSource(
                id=1,
                name="Google 源",
                url="https://news.google.com/rss/search?q=x",
                enabled=True,
            )
        )
        s.commit()
        s.add(
            NewsItem(
                source_id=1,
                guid="a",
                url="https://news.google.com/rss/articles/CBMiA?oc=5",
                title="同一条消息",
                published_at=now,
                dedupe_key="old-a",
            )
        )
        s.add(
            NewsItem(
                source_id=1,
                guid="b",
                url="https://news.google.com/rss/articles/CBMiB?oc=5",
                title="同一条消息",
                published_at=now,
                dedupe_key="old-b",
            )
        )
        s.add(
            NewsItem(
                source_id=1,
                guid="c",
                url="https://news.google.com/rss/articles/CBMiC?oc=5",
                title="另一条消息",
                published_at=now,
                dedupe_key="old-c",
            )
        )
        s.commit()

    result = schema.migrate(engine)
    assert any(step.startswith("v11") for step in result["applied"]), result

    with Session(engine) as s:
        rows = s.exec(select(NewsItem).order_by(NewsItem.id)).all()
        assert len(rows) == 2
        assert [row.title for row in rows] == ["同一条消息", "另一条消息"]
        assert rows[0].dedupe_key == news_fetch.title_key("同一条消息")
        assert rows[1].dedupe_key == news_fetch.title_key("另一条消息")
        logs = s.exec(select(AuditLog).where(AuditLog.origin == "migration")).all()
        assert any("重复市场消息" in (row.object_label or "") for row in logs)

    with Session(engine) as s:
        s.add(
            NewsItem(
                source_id=1,
                guid="d",
                url="https://news.google.com/rss/articles/CBMiD?oc=5",
                title="同一条消息",
                published_at=now,
                dedupe_key=news_fetch.title_key("同一条消息"),
            )
        )
        try:
            s.commit()
        except IntegrityError:
            pass
        else:
            raise AssertionError("标题键必须由唯一索引继续挡住重复")


# ── 2d. v12：全源同标题去重（v11 只管 Google，官方 RSS 仍重复） ───────────
def test_v12_merges_same_title_across_sources_and_rekeys_non_google():
    engine = _temp_engine("v12.db")
    SQLModel.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.add(
            NewsSource(
                id=1,
                name="官方源",
                url="https://vendor.example.com/feed",
                enabled=True,
            )
        )
        s.add(
            NewsSource(
                id=2,
                name="Google 源",
                url="https://news.google.com/rss/search?q=x",
                enabled=True,
            )
        )
        s.commit()
        # 同一篇稿子：Google 行有原文地址，官方行是直连地址。
        s.add(
            NewsItem(
                source_id=2,
                guid="g1",
                url="https://news.google.com/rss/articles/CBMiA?oc=5",
                real_url="https://vendor.example.com/news/1",
                title="跨源同一条消息",
                published_at=now,
                dedupe_key="google-old",
            )
        )
        s.add(
            NewsItem(
                source_id=1,
                guid="a1",
                url="https://vendor.example.com/news/1",
                title="跨源同一条消息",
                published_at=now,
                dedupe_key="official-old-1",
            )
        )
        # 一条非 Google 的独有消息：v11 不会碰它，v12 必须把它改成标题键。
        s.add(
            NewsItem(
                source_id=1,
                guid="a2",
                url="https://vendor.example.com/news/2",
                title="官方独有条目",
                published_at=now,
                dedupe_key="official-old-2",
            )
        )
        s.commit()

    result = schema.migrate(engine)
    assert any(step.startswith("v12") for step in result["applied"]), result

    with Session(engine) as s:
        rows = s.exec(select(NewsItem).order_by(NewsItem.id)).all()
        assert len(rows) == 2, [(r.id, r.title, r.source_id) for r in rows]
        merged = next(row for row in rows if row.title == "跨源同一条消息")
        # 保留官方直连行，但把 Google 行解析出的原文地址并过来。
        assert merged.source_id == 1
        assert merged.url == "https://vendor.example.com/news/1"
        assert merged.real_url == "https://vendor.example.com/news/1"
        assert merged.dedupe_key == news_fetch.title_key("跨源同一条消息")

        solo = next(row for row in rows if row.title == "官方独有条目")
        assert solo.dedupe_key == news_fetch.title_key("官方独有条目")

        assert s.get(NewsSource, 1).item_count == 2
        assert s.get(NewsSource, 2).item_count == 0
        logs = s.exec(select(AuditLog).where(AuditLog.origin == "migration")).all()
        assert any("重复市场消息" in (row.object_label or "") for row in logs)


# ── 2e. v14+v15：动态配图、副标题、分类、头像列（旧库加列、旧数据不丢、幂等）────────
def test_v14_v15_add_news_media_fields_preserving_old_rows_and_are_idempotent():
    """模拟 v13 旧库没有四个媒体字段：v14 加 image_url、v15 加其余三列；旧消息原样保留且可写可读。"""
    engine = _temp_engine("v14.db")
    SQLModel.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as s:
        s.add(NewsSource(id=1, name="旧库消息源", url="https://example.com/legacy-v14", enabled=True))
        s.commit()
        s.add(
            NewsItem(
                source_id=1,
                guid="legacy-v13",
                url="https://example.com/legacy-v14/news",
                title="升级前的老消息",
                summary="升级前的老摘要",
                published_at=now,
                dedupe_key="legacy-v14-key",
            )
        )
        s.commit()
    fresh = schema.migrate(engine)
    assert fresh["to"] == schema.CURRENT_SCHEMA_VERSION == 15
    new_cols = ("image_url", "kicker", "category", "avatar_url")
    with engine.begin() as conn:
        for column in new_cols:
            conn.exec_driver_sql(f"ALTER TABLE news_items DROP COLUMN {column}")
        conn.execute(text("UPDATE schema_meta SET value = '13' WHERE key = 'version'"))
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(news_items)").fetchall()}
        assert not (set(new_cols) & columns), "测试前提：降回没有媒体字段的 v13 表结构"

    result = schema.migrate(engine)
    assert result["from"] == 13 and result["to"] == 15
    assert any(step.startswith("v14") for step in result["applied"]), result
    assert any(step.startswith("v15") for step in result["applied"]), result
    with engine.connect() as conn:
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(news_items)").fetchall()}
        assert set(new_cols) <= columns
        old_rows = conn.execute(text(
            "SELECT title, summary, url, image_url, kicker, category, avatar_url FROM news_items"
        )).fetchall()
        assert old_rows == [("升级前的老消息", "升级前的老摘要", "https://example.com/legacy-v14/news", None, None, None, None)]

    image = "https://cdn.example.com/legacy-v14/new-image.jpg"
    with Session(engine) as s:
        row = s.exec(select(NewsItem).where(NewsItem.title == "升级前的老消息")).one()
        row.image_url = image
        row.kicker = "旧库补上的眉题"
        row.category = "压电风扇"
        row.avatar_url = "https://cdn.example.com/legacy-v14/avatar.jpg"
        s.add(row)
        s.commit()
    again = schema.migrate(engine)
    assert again["applied"] == [], "已是 v15 的库重复启动不应再执行任何迁移"
    # 即使迁移函数被直接重复调用，也必须识别已有列并原样返回。
    with Session(engine) as s:
        schema._v14_news_image_url(s)
        s.commit()
        schema._v15_news_feed_fields(s)
        s.commit()
        schema._v14_news_image_url(s)
        s.commit()
        schema._v15_news_feed_fields(s)
        s.commit()
    with Session(engine) as s:
        row = s.exec(select(NewsItem).where(NewsItem.title == "升级前的老消息")).one()
        assert row.image_url == image and row.summary == "升级前的老摘要"
        assert (row.kicker, row.category) == ("旧库补上的眉题", "压电风扇")
        assert row.avatar_url == "https://cdn.example.com/legacy-v14/avatar.jpg"



# ── 3. v3：合并风量/静压两套指标 ────────────────────────────────────────────
def test_v3_merges_fan_metrics_and_drops_vacuum():
    """跨大类对比里出现两行流量、两行静压 —— 迁移要把风扇那套并进气泵那套。

    关键不是「行数变少」，而是**量纲不能错**：风扇静压原单位是 Pa，气泵是 kPa，
    合并时必须 ÷1000，否则 1300 Pa 会变成 1300 kPa（差三个数量级，而且看起来
    只是「一个很大的值」）。
    """
    engine = _temp_engine("v3.db")
    SQLModel.metadata.create_all(engine)
    schema.migrate(engine)   # 先把索引与版本推到 3，再退回 2 模拟老库
    with Session(engine) as s:
        s.add(Entity(id=1, kind="competitor", name="甲"))
        for mid, key, name, unit, applies in (
            (1, "flow_air", "空气流量", "L/min", "pump_air"),
            (2, "pressure_air", "静压", "kPa", "pump_air"),
            (3, "vacuum_air", "真空度", "kPa", "pump_air"),
            (4, "flow_fan", "风量", "L/min", "fan"),
            (5, "pressure_fan", "静压", "Pa", "fan"),
        ):
            s.add(SpecMetric(id=mid, key=key, category="g", name=name, unit=unit,
                             value_type="number", better="higher", precision=2,
                             applies_to=applies))
        s.add(Product(id=10, entity_id=1, model="P1", category="pump_air"))
        s.add(Product(id=11, entity_id=1, model="F1", category="fan"))
        s.commit()
        s.add(ProductSpec(product_id=10, metric_id=1, value_num=0.5))
        s.add(ProductSpec(product_id=10, metric_id=3, value_num=10.5))
        s.add(ProductSpec(product_id=11, metric_id=4, value_num=1.5))
        s.add(ProductSpec(product_id=11, metric_id=5, value_num=1300))
        s.commit()
    with engine.begin() as conn:
        conn.execute(text("UPDATE schema_meta SET value = '2' WHERE key = 'version'"))

    result = schema.migrate(engine)
    assert any(step.startswith("v3") for step in result["applied"]), result

    with Session(engine) as s:
        keys = {m.key for m in s.exec(select(SpecMetric)).all()}
        assert "flow_fan" not in keys and "pressure_fan" not in keys
        assert "vacuum_air" not in keys, "真空度全库只有一条且规格书里没有，应删掉"

        press = s.exec(select(SpecMetric).where(SpecMetric.key == "pressure_air")).first()
        assert press is not None
        assert "fan" in (press.applies_to or "").split(","), "合并后静压要覆盖风扇大类"

        specs = {(sp.product_id, sp.metric_id): sp.value_num
                 for sp in s.exec(select(ProductSpec)).all()}
        assert specs[(11, press.id)] == 1.3, f"1300 Pa 应换算成 1.3 kPa，实际 {specs.get((11, press.id))}"
        assert specs[(10, 1)] == 500, (
            f"v3 不动流量，但 v6 把 0.5 L/min 换算成 500 mL/min，实际 {specs.get((10, 1))}")
        assert len(specs) == 3, f"真空度那条应被删除，实际剩 {len(specs)} 条"


# ── 5. v5：温度拆成下限 + 上限 ──────────────────────────────────────────────
def test_v5_splits_temperature_range_into_min_and_max():
    """老库只存了上限，「-40~+85」的下限只活在「测试条件」文字里 —— 迁移要补出来。

    -40 与 0 的低温能力差 40 ℃，但对比页上只有「上限」一行，看不出来。
    回填必须**从 condition 里的原文**取数，并且不能动上限。
    """
    engine = _temp_engine("v5.db")
    SQLModel.metadata.create_all(engine)
    schema.migrate(engine)   # 先推到当前版本，再退回 4 模拟老库
    with Session(engine) as s:
        s.add(Entity(id=1, kind="competitor", name="甲"))
        s.add(SpecMetric(id=1, key="op_temp_max", category="g", name="工作温度上限",
                         unit="℃", value_type="number", better="higher", precision=0,
                         applies_to="pump_air"))
        s.add(Product(id=10, entity_id=1, model="P1", category="pump_air"))
        s.add(Product(id=11, entity_id=1, model="P2", category="pump_air"))
        s.commit()
        s.add(ProductSpec(product_id=10, metric_id=1, value_num=85,
                          condition="原文 -40~+85"))
        s.add(ProductSpec(product_id=11, metric_id=1, value_num=45,
                          condition="原文 0~45"))
        s.commit()
    with engine.begin() as conn:
        conn.execute(text("UPDATE schema_meta SET value = '4' WHERE key = 'version'"))

    result = schema.migrate(engine)
    assert any(step.startswith("v5") for step in result["applied"]), result

    with Session(engine) as s:
        lo = s.exec(select(SpecMetric).where(SpecMetric.key == "op_temp_min")).first()
        assert lo is not None, "迁移应补出「工作温度下限」"
        assert lo.better == "lower", "下限是越低越好"
        assert "pump_air" in (lo.applies_to or "")
        vals = {(sp.product_id, sp.metric_id): sp.value_num
                for sp in s.exec(select(ProductSpec)).all()}
        assert vals[(10, lo.id)] == -40, vals
        assert vals[(11, lo.id)] == 0, vals
        assert vals[(10, 1)] == 85, "上限不该被改动"
        assert vals[(11, 1)] == 45

    # 幂等：再跑一次不多插一条下限
    schema.migrate(engine)
    with Session(engine) as s:
        assert len(s.exec(select(ProductSpec)).all()) == 4


# ── 6. v6：三类产品流量/压力单位统一 ──────────────────────────────────────
def test_v6_unifies_flow_and_pressure_units_across_three_categories():
    """液泵原用 µL/min 与 mbar，与气泵/风扇的 L/min、kPa 不能直接比。

    v6 把三类统一到 mL/min 与 kPa，**数值必须跟着换算**（不能只改标签，
    否则 0.3 会被读成 0.3 mL/min，差 1000 倍）：
    0.3 L/min → 300、8000 µL/min → 8、500 mbar → 50，气泵静压本就是 kPa 不动。
    """
    engine = _temp_engine("v6.db")
    SQLModel.metadata.create_all(engine)
    schema.migrate(engine)
    with Session(engine) as s:
        s.add(Entity(id=1, kind="competitor", name="甲"))
        for mid, key, name, unit, applies, prec in (
            (1, "flow_air", "空气流量", "L/min", "pump_air,fan", 3),
            (2, "flow_liquid", "液体流量", "µL/min", "pump_liquid", 0),
            (3, "pressure_air", "静压", "kPa", "pump_air,fan", 2),
            (4, "pressure_liquid", "背压", "mbar", "pump_liquid", 0),
        ):
            s.add(SpecMetric(id=mid, key=key, category="g", name=name, unit=unit,
                             value_type="number", better="higher", precision=prec,
                             applies_to=applies))
        s.add(Product(id=10, entity_id=1, model="AIR", category="pump_air"))
        s.add(Product(id=11, entity_id=1, model="LIQ", category="pump_liquid"))
        s.commit()
        s.add(ProductSpec(product_id=10, metric_id=1, value_num=0.3))
        s.add(ProductSpec(product_id=10, metric_id=3, value_num=50.0))
        s.add(ProductSpec(product_id=11, metric_id=2, value_num=8000))
        s.add(ProductSpec(product_id=11, metric_id=4, value_num=500))
        s.commit()
    with engine.begin() as conn:
        conn.execute(text("UPDATE schema_meta SET value = '5' WHERE key = 'version'"))

    result = schema.migrate(engine)
    assert any(step.startswith("v6") for step in result["applied"]), result

    with Session(engine) as s:
        m = {x.key: x for x in s.exec(select(SpecMetric)).all()}
        assert m["flow_air"].unit == "mL/min" and m["flow_liquid"].unit == "mL/min"
        assert m["pressure_air"].unit == "kPa" and m["pressure_liquid"].unit == "kPa"
        assert m["flow_air"].precision == 0, "L/min 最多 3 位小数，×1000 后是整数"
        assert m["flow_liquid"].precision == 1, "µL/min ÷1000 可能留一位小数"
        vals = {(sp.product_id, sp.metric_id): sp.value_num
                for sp in s.exec(select(ProductSpec)).all()}
        assert vals[(10, 1)] == 300, vals        # 0.3 L/min
        assert vals[(11, 2)] == 8, vals          # 8000 µL/min
        assert vals[(11, 4)] == 50, vals         # 500 mbar
        assert vals[(10, 3)] == 50.0, vals       # 静压本来就是 kPa，不该动

        logs = s.exec(select(AuditLog).where(AuditLog.origin == "migration")).all()
        assert any("mL/min" in (row.note or "") for row in logs), "换算必须留审计"

    # 幂等：版本已在 6，重复迁移不能再乘一次系数
    schema.migrate(engine)
    with Session(engine) as s:
        again = {(sp.product_id, sp.metric_id): sp.value_num
                 for sp in s.exec(select(ProductSpec)).all()}
    assert again == vals, f"重复迁移不该二次换算：{again}"


# ── 4. 库比代码新 ──────────────────────────────────────────────────────────
def test_database_newer_than_code_refuses_to_start():
    engine = _temp_engine("future.db")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(schema._VERSION_TABLE))
        conn.execute(text("INSERT INTO schema_meta (key, value) VALUES ('version', '99')"))
    try:
        schema.migrate(engine)
    except schema.SchemaTooNew as exc:
        assert "99" in str(exc)
    else:
        raise AssertionError("库比代码新时必须拒绝启动，而不是继续跑")


# ── 4. 唯一索引与 409 ──────────────────────────────────────────────────────
def test_unique_index_is_the_last_line_of_defence():
    c = _admin()
    h = _token()
    first = c.post("/api/v1/products", headers=h,
                   json={"entity_name": "并发验证公司", "model": "RACE-1", "category": "pump_air"})
    assert first.status_code == 201, first.text

    import app.api_v1 as api

    original = api._find_product_ci
    api._find_product_ci = lambda *a, **k: None      # 模拟「查的时候还没有」
    try:
        second = c.post("/api/v1/products", headers=h,
                        json={"entity_name": "并发验证公司", "model": "RACE-1",
                              "category": "pump_air"})
    finally:
        api._find_product_ci = original

    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "UNIQUE_CONFLICT"


def test_batch_with_duplicate_items_does_not_break():
    c = _admin()
    h = _token()
    with Session(app_engine) as s:
        p = s.exec(select(Product).where(Product.model == "MZB1001T02")).first()
        assert p is not None
        pid = p.id
        mid = s.exec(select(SpecMetric).where(SpecMetric.key == "flow_air")).first().id

    r = c.post("/api/v1/specs/batch", headers=h, json={"items": [
        {"product_id": pid, "metric_key": "flow_air", "value_num": 0.11},
        {"product_id": pid, "metric_key": "flow_air", "value_num": 0.12},
    ]})
    assert r.status_code == 200, r.text
    with Session(app_engine) as s:
        rows = s.exec(select(ProductSpec).where(
            ProductSpec.product_id == pid, ProductSpec.metric_id == mid)).all()
    assert len(rows) == 1 and rows[0].value_num == 0.12


def test_import_file_with_same_model_twice_keeps_one_spec():
    """同一份文件里同一个型号写了两行：后者覆盖前者，不能撞唯一索引。

    宽表时代这条仍然重要 —— 复制粘贴时很容易把一行贴两遍，而
    `(product_id, metric_id)` 上的唯一索引一旦被撞，整批都会回滚。
    """
    with Session(app_engine) as s:
        rep = import_rows(
            s,
            [{"企业名称": "重复行测试", "产品型号": "DUPD-1", "产品类别": "压电气泵",
              "流量L/min": "0.5"},
             {"企业名称": "重复行测试", "产品型号": "DUPD-1", "产品类别": "压电气泵",
              "流量L/min": "0.6"}],
            wide_headers(),
        )
        assert rep.errors == [], rep.errors
        p = s.exec(select(Product).where(Product.model == "DUPD-1")).first()
        assert p is not None
        rows = s.exec(select(ProductSpec).where(ProductSpec.product_id == p.id)).all()
    assert len(rows) == 1 and rows[0].value_num == 600, (
        f"后一行覆盖前一行，且 0.6 L/min 按 v6 换算成 600 mL/min，实际 {rows[0].value_num}")


# ── 8. SQLite 并发写锁防护（v1.1.1 本地 Docker 冒烟发现）───────────────────
def test_sqlite_pragmas_guard_against_lock_errors():
    """后台定时抓取写库时，前台登录/保存不能因为 "database is locked" 回 500。

    修法有两道：连接 busy_timeout ≥ 5s；journal_mode=WAL 只在 init_db 设一次
    （每条连接都执行 PRAGMA journal_mode 需要短暂独占锁，正是撞锁来源）。
    """
    init_db()
    with app_engine.connect() as conn:
        busy = conn.exec_driver_sql("PRAGMA busy_timeout").scalar()
        mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
        fk = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
    assert int(busy or 0) >= 5000, f"busy_timeout={busy}，后台抓取写库时前台写请求会 500"
    assert str(mode).lower() == "wal", f"journal_mode={mode}，期望 wal"
    assert int(fk or 0) == 1, "foreign_keys 必须开启"


# ── 运行器 ─────────────────────────────────────────────────────────────────
def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {name}  {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {name}  {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
