"""表结构与迁移。

为什么不用 Alembic：本项目的迁移只有三类动作 —— 建索引、补列、修数据，没有分支、
没有 downgrade 需求，却要同时跑在 SQLite 与 PostgreSQL 上。为此引入 Alembic 的
`env.py` / `alembic.ini` / `versions/` 三层配置，收益不抵成本；而真正必须做的事
（存量重复数据先合并、再建唯一索引）在两边都得手写。所以这里用一个约 150 行的
顺序迁移器，规则与 Alembic 一致：

- `schema_meta.version` 记录已应用到第几版；
- 每一步在自己的事务里执行，失败即回滚，不会留下半套结构；
- **库比代码新就拒绝启动** —— 老镜像配新库字段，等到查询时才报 `no such column`
  是最难查的一类故障；
- 每一步都必须幂等（`IF NOT EXISTS` / 先查后建），重复执行不出错。

唯一性放在数据库，而不是只靠代码：`Product(entity_id, lower(model))` 与
`ProductSpec(product_id, metric_id)` 一旦重复，`build_matrix` 会静默取后者，
而两处并发写入都能成功。索引是最后一道兜底。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import func, text
from sqlmodel import Session, select

from . import audit, news_sources, range_pair
from .models import Adoption, NewsItem, NewsSource, Product, ProductSpec, SpecMetric

# 当前代码期望的表结构版本。加一版就在这里改一个数字，并在 MIGRATIONS 末尾追加一步。
CURRENT_SCHEMA_VERSION = 15

_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   VARCHAR NOT NULL PRIMARY KEY,
    value VARCHAR NOT NULL
)
"""

# 产品型号在「同一家公司内」唯一；比较时忽略大小写与首尾空白。
# 表达式索引，SQLite 3.9+ 与 PostgreSQL 都支持。
UX_PRODUCT = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_products_entity_model "
    "ON products (entity_id, lower(trim(model)))"
)
# 一个 (型号, 指标) 只能有一格。重复时矩阵会按字典覆盖，静默丢掉其中一条。
UX_SPEC = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_specs_product_metric "
    "ON product_specs (product_id, metric_id)"
)
# 同一家客户对同一款泵只记一条采用关系（状态变了就更新那条，不并列两条）。
UX_ADOPTION = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_adoptions_customer_product "
    "ON adoptions (customer_id, product_id)"
)


# ── 迁移步骤 ───────────────────────────────────────────────────────────────
def _v1_baseline(session: Session) -> None:
    """基线：建表交给 SQLModel.metadata.create_all（已在本函数之前执行）。

    这一步只做标记，让「0.7.x 老库」与「全新库」站在同一条起跑线上。
    """


def _dedupe_products(session: Session) -> list[str]:
    """按 (公司, 归一型号) 合并重复型号。返回被合并的说明，供审计记录。

    合并规则（宁可保守）：
    - 保留参数最多的那一条（并列取 id 最小，即最早建档的）；
    - 其余各条把「赢家没有的指标」迁过去，冲突的格子保留赢家的值；
    - 迁完删除输家。整个过程只发生在同公司同型号之间，不影响其他数据。
    """
    rows = session.exec(select(Product)).all()
    groups: dict[tuple[int, str], list[Product]] = {}
    for p in rows:
        key = (p.entity_id, (p.model or "").strip().lower())
        groups.setdefault(key, []).append(p)

    notes: list[str] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        specs = {
            p.id: session.exec(
                select(ProductSpec).where(ProductSpec.product_id == p.id)
            ).all()
            for p in group
        }
        group.sort(key=lambda p: (-len(specs[p.id]), p.id or 0))
        winner, losers = group[0], group[1:]
        held = {s.metric_id for s in specs[winner.id]}
        for loser in losers:
            moved = dropped = 0
            adoption_count = 0
            held_customers = {a.customer_id for a in session.exec(
                select(Adoption).where(Adoption.product_id == winner.id)
            ).all()}
            for adoption in session.exec(select(Adoption).where(Adoption.product_id == loser.id)).all():
                if adoption.customer_id in held_customers:
                    session.delete(adoption)
                else:
                    adoption.product_id = winner.id
                    session.add(adoption)
                    held_customers.add(adoption.customer_id)
                    adoption_count += 1
            for s in specs[loser.id]:
                if s.metric_id in held:
                    session.delete(s)  # 赢家已有该指标，冲突格以赢家为准
                    dropped += 1
                else:
                    s.product_id = winner.id
                    session.add(s)
                    held.add(s.metric_id)
                    moved += 1
            session.flush()
            session.delete(loser)
            session.flush()
            notes.append(
                f"合并重复型号 {loser.model}（id={loser.id} → id={winner.id}，"
                f"迁入 {moved}、丢弃 {dropped}，迁移采用关系 {adoption_count}）"
            )
        # 型号名有大小写/空白差异时，统一成赢家的写法
        audit.record(
            session, actor="system", actor_kind="system", action="update",
            object_type="product", object_id=winner.id, label=winner.model,
            origin="migration",
            changes=[{"field": "重复型号合并", "old": f"{len(losers) + 1} 条", "new": "1 条"}],
            note="；".join(notes[-len(losers):]),
        )
    return notes


def _dedupe_specs(session: Session) -> int:
    """同一 (型号, 指标) 只留一行：留最近更新的一条（并列取 id 最大）。"""
    rows = session.exec(select(ProductSpec)).all()
    groups: dict[tuple[int, int], list[ProductSpec]] = {}
    for s in rows:
        groups.setdefault((s.product_id, s.metric_id), []).append(s)

    dropped = 0
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda s: (s.updated_at, s.id or 0), reverse=True)
        for extra in group[1:]:
            session.delete(extra)
            dropped += 1
    if dropped:
        session.flush()
        audit.record(
            session, actor="system", actor_kind="system", action="delete",
            object_type="spec", label="重复参数",
            origin="migration",
            changes=[{"field": "重复格", "old": str(dropped), "new": "0"}],
            note=f"同一型号的同一指标存在多行，保留最近更新的一条，删除 {dropped} 行",
        )
    return dropped


def _v2_unique_indexes(session: Session) -> None:
    """先合并重复数据，再建唯一索引。

    顺序不能反：存量库里只要有一对重复，CREATE UNIQUE INDEX 就会失败，
    而失败发生在启动阶段，用户看到的是「服务起不来」而不是「有两条重复」。
    """
    _dedupe_specs(session)
    _dedupe_products(session)
    conn = session.connection()
    conn.execute(text(UX_PRODUCT))
    conn.execute(text(UX_SPEC))


def _v3_merge_gas_metrics(session: Session) -> None:
    """把「风量 / 静压(风扇)」并进「空气流量 / 静压(气泵)」，删掉「真空度」。

    起因是跨大类对比：选一个气泵 + 一个风扇，表里会出现两行流量、两行静压 ——
    物理量明明是同一个，只因为指标字典按大类各建了一套。合并后每个物理量只有一行。

    细节：
    - 风扇的静压原单位是 Pa，气泵是 kPa，迁移时 ÷1000（同一物理量，不是近似）。
    - 两边都有值的型号（理论上不该有），保留目标指标那一格，源那一格删掉并记录条数。
    - 「真空度」全库只有村田一条，且没有任何规格书原文出现过，直接删掉指标与数据。
    - 每步先查再动，重复执行不出错（迁移器要求幂等）。
    """
    metrics = {m.key: m for m in session.exec(select(SpecMetric)).all()}
    merged: list[str] = []

    for src_key, dst_key, factor, unit_note in (
        ("flow_fan", "flow_air", 1.0, "L/min"),
        ("pressure_fan", "pressure_air", 0.001, "Pa → kPa"),
    ):
        src, dst = metrics.get(src_key), metrics.get(dst_key)
        if src is None or dst is None:
            continue

        if "fan" not in (dst.applies_to or "").split(","):
            dst.applies_to = ",".join(x for x in [(dst.applies_to or ""), "fan"] if x)
            session.add(dst)

        moved = dropped = 0
        specs = session.exec(
            select(ProductSpec).where(ProductSpec.metric_id == src.id)
        ).all()
        for spec in specs:
            value = spec.value_num * factor if spec.value_num is not None else None
            existing = session.exec(
                select(ProductSpec).where(
                    ProductSpec.product_id == spec.product_id,
                    ProductSpec.metric_id == dst.id,
                )
            ).first()
            if existing is not None:
                session.delete(spec)
                dropped += 1
                continue
            spec.metric_id = dst.id
            if value is not None:
                spec.value_num = value
            session.add(spec)
            moved += 1
        session.flush()
        session.delete(src)
        merged.append(f"{src_key} → {dst_key}（迁 {moved} 条、丢弃重复 {dropped} 条，{unit_note}）")

    vac = metrics.get("vacuum_air")
    if vac is not None:
        dropped = 0
        for spec in session.exec(
            select(ProductSpec).where(ProductSpec.metric_id == vac.id)
        ).all():
            session.delete(spec)
            dropped += 1
        session.delete(vac)
        merged.append(f"vacuum_air 删除（连带 {dropped} 条数据）")

    session.flush()
    if merged:
        audit.record(
            session, actor="system", actor_kind="system", action="update",
            object_type="metric", label="指标字典", origin="migration",
            changes=[{"field": "指标合并", "old": "按大类各一套", "new": "流量/静压各一项"}],
            note="；".join(merged),
        )


def _v3_adoption_index(session: Session) -> None:
    """客户采用关系的唯一索引（表本身由 create_all 建）。"""
    _v3_merge_gas_metrics(session)
    seen = set()
    removed = 0
    for row in session.exec(select(Adoption).order_by(
        Adoption.updated_at.desc(), Adoption.id.desc()
    )).all():
        key = (row.customer_id, row.product_id)
        if key in seen:
            session.delete(row)
            removed += 1
        else:
            seen.add(key)
    if removed:
        session.flush()
        audit.record(session, actor="system", actor_kind="system", action="delete",
                     object_type="adoption", label="重复采用关系", origin="migration",
                     changes=[{"field": "重复记录", "old": str(removed), "new": "0"}],
                     note="同客户同型号仅保留最近更新的记录")
    conn = session.connection()
    conn.execute(text(UX_ADOPTION))


# v4：把这四个指标放宽到覆盖全部三个大类。
# 依据是业务方实际登记的数据 —— 风扇与液泵同样有谐振频率、温度上限、寿命、噪音，
# 原来只标了 pump_air（噪音到 fan），于是导入时被「不适用于该大类」整格拦掉。
_WIDEN_APPLIES = {
    "resonance": "pump_air,pump_liquid,fan",
    "op_temp_max": "pump_air,pump_liquid,fan",
    "lifetime_h": "pump_air,pump_liquid,fan",
    "noise_dba": "pump_air,pump_liquid,fan",
}


def _v4_widen_applies_to(session: Session) -> None:
    """把通用的驱动/可靠性指标放宽到三个大类（只改 applies_to，不动数值）。"""
    changed: list[str] = []
    for metric in session.exec(select(SpecMetric)).all():
        target = _WIDEN_APPLIES.get(metric.key)
        if target and metric.applies_to != target:
            changed.append(f"{metric.key}: {metric.applies_to} → {target}")
            metric.applies_to = target
            session.add(metric)
    session.flush()
    if changed:
        audit.record(
            session, actor="system", actor_kind="system", action="update",
            object_type="metric", label="指标字典", origin="migration",
            changes=[{"field": "适用大类", "old": "按气泵限定", "new": "气泵+液泵+风扇"}],
            note="；".join(changed),
        )


# v5：工作温度本来就是范围，只存上限会把低温能力丢掉（-40 与 0 的差别全在
# 「测试条件」的文字里，对比页看不出来）。补「工作温度下限」并从原文回填。
_TEMP_MIN_METRIC = dict(
    key="op_temp_min", category="物理与可靠性", name="工作温度下限", unit="℃",
    value_type="number", better="lower", precision=0, display_order=535,
    is_key_metric=False, applies_to="pump_air,pump_liquid,fan",
)

def _v5_temperature_range(session: Session) -> None:
    """温度拆成下限 + 上限两格，并从「测试条件」里已有的原文回填下限。

    回填只读 `condition`（形如 `原文 -40~+85`），不动上限、不动来源与置信度；
    已经有下限的型号跳过，重复执行不会重复插。
    """
    hi_metric = session.exec(
        select(SpecMetric).where(SpecMetric.key == "op_temp_max")
    ).first()
    metric = session.exec(
        select(SpecMetric).where(SpecMetric.key == "op_temp_min")
    ).first()
    created = False
    # 空库（连 op_temp_max 都没有）不在这里建指标：字典由 seed 一次写全，
    # 提前插一条会让 seed 的「已有指标就跳过」守卫把整套字典跳过。
    if metric is None and hi_metric is not None:
        metric = SpecMetric(**_TEMP_MIN_METRIC)
        session.add(metric)
        session.flush()
        created = True
    backfilled = 0
    if hi_metric is not None and metric is not None:
        have = {
            sp.product_id
            for sp in session.exec(
                select(ProductSpec).where(ProductSpec.metric_id == metric.id)
            ).all()
        }
        for spec in session.exec(
            select(ProductSpec).where(ProductSpec.metric_id == hi_metric.id)
        ).all():
            if spec.product_id in have:
                continue
            rng = range_pair.parse_range(spec.condition)
            if rng is None:
                continue
            session.add(ProductSpec(
                product_id=spec.product_id, metric_id=metric.id,
                value_num=rng[0], condition=spec.condition,
                source_id=spec.source_id, confidence=spec.confidence,
                verified=spec.verified,
            ))
            backfilled += 1
    session.flush()

    if created or backfilled:
        audit.record(
            session, actor="system", actor_kind="system", action="create",
            object_type="metric", label="工作温度下限", origin="migration",
            changes=[{"field": "工作温度", "old": "只存上限", "new": "下限 + 上限两格"}],
            note=(("新增指标；" if created else "")
                  + f"从「测试条件」原文回填 {backfilled} 个型号的下限"),
        )



# v8：市场消息看板（友商新闻动态）。
# 表本身由 create_all 建，这一步只补索引 —— 去重键必须由数据库兜底，
# 否则两个进程同时抓到同一篇稿子就会写出两行，时间线里出现重复标题。
UX_NEWS_SOURCE_URL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_news_sources_url "
    "ON news_sources (lower(trim(url)))"
)
UX_NEWS_ITEM_DEDUPE = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_news_items_dedupe ON news_items (dedupe_key)"
)
# 翻页按 (发布时间, id) 倒序走游标，索引顺序与之对齐，避免每次翻页都全表排序。
IX_NEWS_ITEM_TIME = (
    "CREATE INDEX IF NOT EXISTS ix_news_items_published "
    "ON news_items (published_at DESC, id DESC)"
)


def _v8_news_tables(session: Session) -> None:
    conn = session.connection()
    conn.exec_driver_sql(UX_NEWS_SOURCE_URL)
    conn.exec_driver_sql(UX_NEWS_ITEM_DEDUPE)
    conn.exec_driver_sql(IX_NEWS_ITEM_TIME)


UX_NEWS_SOURCE_NAME = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_news_sources_name "
    "ON news_sources (lower(trim(name)))"
)


def _dedupe_news_sources(session: Session) -> None:
    """合并重复消息源：名称或归一化地址相同的只留一条。

    重复源最常见的来源是同一份 feed 被以 `.../feed`、`.../feed/`、带 utm 的
    形式重复添加。先按名称和归一化地址做并查集分组，再选一条保留：
    优先启用、条目更多、id 更小。被合并源的消息全部迁到保留源，不丢数据。
    合并完成后建名称唯一索引，以后从管理页也加不进同名源。
    """
    rows = session.exec(select(NewsSource).order_by(NewsSource.id)).all()
    parent = {int(src.id): int(src.id) for src in rows if src.id is not None}

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    by_name: dict[str, int] = {}
    by_url: dict[str, int] = {}
    for src in rows:
        if src.id is None:
            continue
        source_id = int(src.id)
        name_key = news_sources.normalize_source_name(src.name)
        if name_key:
            if name_key in by_name:
                union(source_id, by_name[name_key])
            else:
                by_name[name_key] = source_id
        url_key = news_sources.normalize_source_url(src.url)
        if url_key:
            if url_key in by_url:
                union(source_id, by_url[url_key])
            else:
                by_url[url_key] = source_id

    groups: dict[int, list[NewsSource]] = {}
    for src in rows:
        if src.id is None:
            continue
        groups.setdefault(find(int(src.id)), []).append(src)

    before_count = len(rows)
    notes: list[str] = []
    for group in groups.values():
        if len(group) < 2:
            continue
        counts = {
            int(src.id): int(session.exec(
                select(func.count()).select_from(NewsItem).where(NewsItem.source_id == src.id)
            ).one() or 0)
            for src in group
            if src.id is not None
        }
        group.sort(key=lambda src: (
            0 if src.enabled else 1,
            -counts.get(int(src.id), 0),
            int(src.id or 0),
        ))
        winner, losers = group[0], group[1:]
        # 保留源的名字只清空白，不改写大小写；地址只去首尾空白，避免破坏大小写敏感的路径。
        winner.name = " ".join((winner.name or "").split())
        winner.url = (winner.url or "").strip()
        moved = 0
        for loser in losers:
            for item in session.exec(
                select(NewsItem).where(NewsItem.source_id == loser.id)
            ).all():
                item.source_id = winner.id
                session.add(item)
                moved += 1
            session.flush()
            session.delete(loser)
            session.flush()
            notes.append(f"合并消息源「{loser.name}」→「{winner.name}」")
        winner.item_count = counts.get(int(winner.id), 0) + moved
        session.add(winner)
    session.flush()

    if notes:
        audit.record(
            session, actor="system", actor_kind="system", action="update",
            object_type="news_source", label="重复消息源", origin="migration",
            changes=[{
                "field": "重复源", "old": f"{before_count} 条",
                "new": f"{before_count - len(notes)} 条",
            }],
            note="；".join(notes),
        )
    session.connection().exec_driver_sql(UX_NEWS_SOURCE_NAME)


def _v9_news_real_url(session: Session) -> None:
    """news_items 加 real_url：Google News 跳转链接解析后的原文地址。

    SQLite 的 ALTER TABLE 不支持 IF NOT EXISTS，先查 PRAGMA 再决定；PostgreSQL 直接用
    ADD COLUMN IF NOT EXISTS。两边都幂等，重复升级不出错。
    """
    conn = session.connection()
    if conn.dialect.name == "sqlite":
        columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(news_items)").fetchall()
        }
        if "real_url" in columns:
            return
        conn.exec_driver_sql("ALTER TABLE news_items ADD COLUMN real_url VARCHAR(1000)")
        return
    conn.exec_driver_sql(
        "ALTER TABLE news_items ADD COLUMN IF NOT EXISTS real_url VARCHAR(1000)"
    )


def _v11_news_title_dedupe(session: Session) -> None:
    """合并同一篇稿子的重复市场消息：Google News 的链接不唯一，标题才唯一。

    Google News RSS 的 <link> 是 /rss/articles/CBMi... 跳转页，同一篇稿子反复
    被收录时会拿到不同跳转地址，v8 建立的「规范化链接」唯一索引挡不住，时间线
    里就出现多条同标题。这里先按归一化标题分组（已解析出 real_url 的再按原文
    地址并一次），每组保留一条，并把保留行的去重键改成标题键；以后新条目没有
    real_url，也只有标题键能继续挡住重复。
    """
    from .news_fetch import is_google_news, normalize_title, normalize_url, title_key

    rows = session.exec(select(NewsItem)).all()
    google = [row for row in rows if row.id is not None and is_google_news(row.url)]
    if not google:
        return

    parent = {int(row.id): int(row.id) for row in google}

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: int, right: int) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[b] = a

    by_title: dict[str, int] = {}
    by_real_url: dict[str, int] = {}
    for row in google:
        item_id = int(row.id)
        title = normalize_title(row.title)
        if title:
            if title in by_title:
                union(item_id, by_title[title])
            else:
                by_title[title] = item_id
        if row.real_url and not is_google_news(row.real_url):
            real = normalize_url(row.real_url)
            if real:
                if real in by_real_url:
                    union(item_id, by_real_url[real])
                else:
                    by_real_url[real] = item_id

    groups: dict[int, list[NewsItem]] = {}
    for row in google:
        groups.setdefault(find(int(row.id)), []).append(row)

    kept: list[NewsItem] = []
    merged = 0
    for group in groups.values():
        group.sort(
            key=lambda row: (
                0 if row.real_url else 1,
                0 if row.entity_id is not None else 1,
                int(row.id or 0),
            )
        )
        winner = group[0]
        for loser in group[1:]:
            if not winner.real_url and loser.real_url:
                winner.real_url = loser.real_url
            if winner.entity_id is None and loser.entity_id is not None:
                winner.entity_id = loser.entity_id
            if not winner.summary and loser.summary:
                winner.summary = loser.summary
            if loser.published_at is not None:
                loser_ts = loser.published_at.timestamp()
                winner_ts = (
                    winner.published_at.timestamp() if winner.published_at else None
                )
                if winner_ts is None or loser_ts < winner_ts:
                    winner.published_at = loser.published_at
            session.delete(loser)
            merged += 1
        session.add(winner)
        kept.append(winner)

    if merged:
        session.flush()

    rekeyed = 0
    for row in kept:
        key = title_key(row.title)
        if key and row.dedupe_key != key:
            row.dedupe_key = key
            session.add(row)
            rekeyed += 1
    if rekeyed:
        session.flush()

    for source_id in {int(row.source_id) for row in google}:
        source = session.get(NewsSource, source_id)
        if source is None:
            continue
        source.item_count = int(
            session.exec(
                select(func.count())
                .select_from(NewsItem)
                .where(NewsItem.source_id == source_id)
            ).one()
            or 0
        )
        session.add(source)
    session.flush()

    if merged or rekeyed:
        audit.record(
            session,
            actor="system",
            actor_kind="system",
            action="update",
            object_type="news_item",
            label="重复市场消息",
            origin="migration",
            changes=[
                {
                    "field": "市场消息",
                    "old": f"{len(google)} 条",
                    "new": f"{len(kept)} 条（{rekeyed} 条改标题键）",
                }
            ],
            note=f"合并同标题 {merged} 条",
        )


def _v12_news_title_dedupe(session: Session) -> None:
    """全源同标题去重：v11 只处理了 Google News，官方 RSS 仍会重复。

    同一篇稿子常同时出现在「官方 RSS」和「Google 检索」里，链接完全不同；
    也有官方博客自己重发、Google 跨检索源重复收录的情况。这些行的 dedupe_key
    还是链接键，标题键只在 Google 行上生效，所以时间线继续重复。

    这一版对**所有** NewsItem 按 normalize_title 分组（已解析出 real_url 的
    再按原文地址并一次），每组保留一条，并把所有有标题的行都改成标题键——
    包括非 Google 行。只改保留行不够：老行的链接键不会和新条目的标题键冲突，
    下一次重发仍会插入第二条。
    """
    from .news_fetch import is_google_news, normalize_title, normalize_url, title_key

    rows = [row for row in session.exec(select(NewsItem)).all() if row.id is not None]
    if not rows:
        return

    parent = {int(row.id): int(row.id) for row in rows}

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: int, right: int) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[b] = a

    by_title: dict[str, int] = {}
    by_real_url: dict[str, int] = {}
    for row in rows:
        item_id = int(row.id)
        title = normalize_title(row.title)
        if title:
            if title in by_title:
                union(item_id, by_title[title])
            else:
                by_title[title] = item_id
        if row.real_url and not is_google_news(row.real_url):
            real = normalize_url(row.real_url)
            if real:
                if real in by_real_url:
                    union(item_id, by_real_url[real])
                else:
                    by_real_url[real] = item_id

    groups: dict[int, list[NewsItem]] = {}
    for row in rows:
        groups.setdefault(find(int(row.id)), []).append(row)

    kept: list[NewsItem] = []
    merged = 0
    for group in groups.values():
        # 优先留「非 Google 直连地址」：来源归因更准，点进去也不经跳转；
        # 同为 Google 行时优先已解析出原文地址的。
        group.sort(
            key=lambda row: (
                0 if not is_google_news(row.url) else 1,
                0 if row.real_url else 1,
                0 if row.entity_id is not None else 1,
                int(row.id or 0),
            )
        )
        winner = group[0]
        for loser in group[1:]:
            if not winner.real_url and loser.real_url:
                winner.real_url = loser.real_url
            if winner.entity_id is None and loser.entity_id is not None:
                winner.entity_id = loser.entity_id
            if not winner.summary and loser.summary:
                winner.summary = loser.summary
            if loser.published_at is not None:
                loser_ts = loser.published_at.timestamp()
                winner_ts = (
                    winner.published_at.timestamp() if winner.published_at else None
                )
                if winner_ts is None or loser_ts < winner_ts:
                    winner.published_at = loser.published_at
            session.delete(loser)
            merged += 1
        session.add(winner)
        kept.append(winner)

    if merged:
        session.flush()

    rekeyed = 0
    for row in kept:
        key = title_key(row.title)
        if key and row.dedupe_key != key:
            row.dedupe_key = key
            session.add(row)
            rekeyed += 1
    if rekeyed:
        session.flush()

    for source_id in {int(row.source_id) for row in rows}:
        source = session.get(NewsSource, source_id)
        if source is None:
            continue
        source.item_count = int(
            session.exec(
                select(func.count())
                .select_from(NewsItem)
                .where(NewsItem.source_id == source_id)
            ).one()
            or 0
        )
        session.add(source)
    session.flush()

    if merged or rekeyed:
        audit.record(
            session,
            actor="system",
            actor_kind="system",
            action="update",
            object_type="news_item",
            label="重复市场消息",
            origin="migration",
            changes=[
                {
                    "field": "市场消息",
                    "old": f"{len(rows)} 条",
                    "new": f"{len(kept)} 条（全源标题键）",
                }
            ],
            note=f"合并同标题 {merged} 条，{rekeyed} 条改标题键",
        )


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[Session], None]


# v6：三类产品（压电风扇 / 压电气泵 / 压电液泵）的统计单位统一。
# 压力一律 kPa、流量一律 mL/min。
#
# 起因：指标字典里液泵是另一套单位（µL/min、mbar），于是气泵 0.3 L/min 与液泵
# 5000 µL/min 是两个数两个单位 —— 跨类排序、同一张流量-压力图都做不了。
# 当初单列的理由是「量级差 10⁴ 混在一起读不出」，但换成 mL/min 后全库流量落在
# 2~51500，仍在可读范围，换来的是三类可以真正放一起比。
#
# 只换算 num 型值；这三项在字典里都是 number，条件文本不动（它的作用就是留原文）。
_UNIFY_UNITS: tuple[tuple[str, str, str, float, int], ...] = (
    # (指标 key, 新单位, 旧单位, 换算系数, 新精度)
    ("flow_air", "mL/min", "L/min", 1000.0, 0),
    ("flow_liquid", "mL/min", "µL/min", 0.001, 1),
    ("pressure_liquid", "kPa", "mbar", 0.1, 1),
)


def _v6_unify_units(session: Session) -> None:
    """把流量/压力统一到 mL/min 与 kPa，并换算存量数值。

    幂等性靠 `metric.unit` 判断：已经是新单位的直接跳过，重复执行不会二次乘系数。
    空库（字典还没 seed）时一个指标都找不到，什么都不做 —— 字典由 seed 用新单位写。
    """
    notes: list[str] = []
    for key, new_unit, old_unit, factor, precision in _UNIFY_UNITS:
        metric = session.exec(
            select(SpecMetric).where(SpecMetric.key == key)
        ).first()
        if metric is None or metric.unit == new_unit:
            continue
        converted = 0
        for spec in session.exec(
            select(ProductSpec).where(ProductSpec.metric_id == metric.id)
        ).all():
            if spec.value_num is None:
                continue
            # 12 位有效数字：0.3 L/min → 300 而不是 300.00000000000006
            spec.value_num = float(f"{spec.value_num * factor:.12g}")
            session.add(spec)
            converted += 1
        metric.unit = new_unit
        metric.precision = precision
        session.add(metric)
        notes.append(f"{key}: {old_unit} → {new_unit}（换算 {converted} 条）")

    session.flush()
    if notes:
        audit.record(
            session, actor="system", actor_kind="system", action="update",
            object_type="metric", label="指标字典", origin="migration",
            changes=[{"field": "流量/压力单位", "old": "流量 L/min + µL/min、压力 kPa + mbar",
                      "new": "流量 mL/min、压力 kPa"}],
            note="；".join(notes),
        )


def _v7_idempotency_fingerprint(session: Session) -> None:
    """给幂等记录补请求体指纹，区分「合法重试」与「复用键发了另一个请求」。"""
    conn = session.connection()
    if conn.dialect.name == "sqlite":
        columns = {
            row[1] for row in conn.exec_driver_sql("PRAGMA table_info(api_idempotency)").fetchall()
        }
        if "request_hash" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE api_idempotency "
                "ADD COLUMN request_hash VARCHAR NOT NULL DEFAULT ''"
            )
        return
    conn.exec_driver_sql(
        "ALTER TABLE api_idempotency "
        "ADD COLUMN IF NOT EXISTS request_hash VARCHAR NOT NULL DEFAULT ''"
    )


def _add_column(conn, table: str, column: str, sqlite_ddl: str, pg_ddl: str) -> None:
    """幂等补列：SQLite 的 ALTER TABLE 不支持 IF NOT EXISTS，先查 PRAGMA。"""
    if conn.dialect.name == "sqlite":
        columns = {
            row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
        }
        if column in columns:
            return
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {sqlite_ddl}")
        return
    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {pg_ddl}")


def _v13_credential_lifecycle(session: Session) -> None:
    """凭据闭环：User.must_change_password + ApiToken.owner_user_id。

    - must_change_password：初始管理员密码不再进启动日志（改为一次性文件），
      登录后强制改密；没有这个字段，那条路径就永远不闭环。
    - owner_user_id：令牌挂到账号上，账号停用 / 降级 / 改密时一并吊销（P1-3）。
      历史令牌按 created_by 用户名回填：用户名唯一，能对上的就是同一个人。
    """
    conn = session.connection()
    _add_column(
        conn, "users", "must_change_password",
        "must_change_password BOOLEAN NOT NULL DEFAULT 0",
        "must_change_password BOOLEAN NOT NULL DEFAULT FALSE",
    )
    _add_column(
        conn, "api_tokens", "owner_user_id", "owner_user_id INTEGER", "owner_user_id INTEGER"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_api_tokens_owner_user_id ON api_tokens (owner_user_id)"
    )
    conn.exec_driver_sql(
        "UPDATE api_tokens SET owner_user_id = ("
        "  SELECT users.id FROM users WHERE users.username = api_tokens.created_by"
        ") WHERE owner_user_id IS NULL AND created_by IS NOT NULL"
    )


def _v14_news_image_url(session: Session) -> None:
    """news_items 加可空的 image_url：Agent 推送带图时入库，旧库升级不丢行。

    复用 _add_column：SQLite 先查 PRAGMA 再加列，PostgreSQL 用 ADD COLUMN IF NOT EXISTS；
    两边都可重复执行。
    """
    _add_column(
        session.connection(),
        "news_items",
        "image_url",
        "image_url VARCHAR(1000)",
        "image_url VARCHAR(1000)",
    )


def _v15_news_feed_fields(session: Session) -> None:
    """news_items 加副标题/分类/头像地址（均可空）；image_url 已由 v14 补齐。

    照 _add_column：SQLite 先查 PRAGMA 再加列，PostgreSQL 用 ADD COLUMN IF NOT EXISTS，
    两边幂等。旧消息新列为 NULL，不回填、不丢数据；是否显示由模板/前端按三级兜底决定。
    """
    conn = session.connection()
    for column, ddl in (
        ("kicker", "kicker VARCHAR(200)"),
        ("category", "category VARCHAR(100)"),
        ("avatar_url", "avatar_url VARCHAR(1000)"),
    ):
        _add_column(conn, "news_items", column, ddl, ddl)


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline（建表由 create_all 完成）", _v1_baseline),
    Migration(2, "型号与参数加唯一索引（先合并存量重复）", _v2_unique_indexes),
    Migration(3, "合并风量/静压两套指标、删掉真空度、客户采用关系唯一索引", _v3_adoption_index),
    Migration(4, "谐振频率/温度/寿命/噪音放宽到三个大类", _v4_widen_applies_to),
    Migration(5, "工作温度拆成下限+上限两个指标（并从原文回填下限）", _v5_temperature_range),
    Migration(6, "三类产品流量统一到 mL/min、压力统一到 kPa", _v6_unify_units),
    Migration(7, "幂等记录增加请求体指纹", _v7_idempotency_fingerprint),
    Migration(8, "市场消息：新闻源与消息表（去重键 + 翻页索引）", _v8_news_tables),
    Migration(9, "市场消息：缓存 Google News 跳转链接解析出的原文地址", _v9_news_real_url),
    Migration(10, "消息源按名称/归一化地址去重并加名称唯一索引", _dedupe_news_sources),
    Migration(11, "市场消息：Google News 同标题去重", _v11_news_title_dedupe),
    Migration(12, "市场消息：全源同标题去重", _v12_news_title_dedupe),
    Migration(13, "凭据闭环：强制改密标记 + 令牌归属账号（停止/降级/改密一并吊销）",
              _v13_credential_lifecycle),
    Migration(14, "市场消息：支持动态配图地址 image_url", _v14_news_image_url),
    Migration(15, "市场消息：副标题、分类与头像地址", _v15_news_feed_fields),
)


# ── 运行器 ─────────────────────────────────────────────────────────────────
class SchemaTooNew(RuntimeError):
    """库的表结构比当前代码新：说明镜像回退了。"""


def read_version(conn) -> int:
    row = conn.execute(
        text("SELECT value FROM schema_meta WHERE key = 'version'")
    ).fetchone()
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def _write_version(conn, version: int) -> None:
    conn.execute(
        text(
            "INSERT INTO schema_meta (key, value) VALUES ('version', :v) "
            "ON CONFLICT (key) DO UPDATE SET value = :v"
        ),
        {"v": str(version)},
    )


def migrate(engine) -> dict:
    """把库升级到 CURRENT_SCHEMA_VERSION。返回 {"from": n, "to": m, "applied": [..]}。

    全部步骤在**一个事务**里完成：要么整库升到目标版本，要么完全不动。
    启动期间的并发只有一个进程（部署是 `--workers 1`），因此不需要额外的锁。
    """
    applied: list[str] = []
    with engine.begin() as conn:
        conn.execute(text(_VERSION_TABLE))
        current = read_version(conn)
        if current > CURRENT_SCHEMA_VERSION:
            raise SchemaTooNew(
                f"数据库结构版本 {current} 高于本镜像支持的 {CURRENT_SCHEMA_VERSION}。"
                "请升级镜像（或回退到与之匹配的版本），不要用旧代码打开新库。"
            )
        if current == CURRENT_SCHEMA_VERSION:
            return {"from": current, "to": current, "applied": []}

        # 步骤跑在 savepoint 里：单步失败只回滚这一步，且不会提前提交外层事务。
        # 每步结束必须 session.commit()（释放 savepoint，把改动并入外层事务）——
        # 只 close 不 commit 会把这一步的 DDL 一起回滚掉（踩过一次：
        # 索引建了、版本号写了，事务提交后索引却不见了）。
        session = Session(bind=conn, join_transaction_mode="create_savepoint")
        try:
            for step in MIGRATIONS:
                if step.version <= current:
                    continue
                step.apply(session)
                session.commit()
                _write_version(conn, step.version)
                applied.append(f"v{step.version} {step.name}")
        finally:
            session.close()
    return {"from": current, "to": CURRENT_SCHEMA_VERSION, "applied": applied}
