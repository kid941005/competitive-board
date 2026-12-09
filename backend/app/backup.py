"""全量备份导出：「导出全部」按钮背后的实现。

与 `exporters.matrix_xlsx` 的区别：那个是**报表**（给当前选中的几个型号，带最优高亮、
缺失灰显、未复核橙字），这个是**备份**（全部数据、无样式，目的是可读 + 可再导入）。

业务数据（可以再导入）：

1. `参数导入` —— 与导入模板同形（一行一个型号、指标是列）。**导出后可以直接再导入**，
   所以它同时是备份包和迁移包。数值按列头声明的单位导出（静压按 Pa），
   再导入时由 `importer` 换算回字典单位，往返不会漂。
2. `参数明细` —— 一行一个「型号 × 指标」，带单位、测试条件、来源链接、置信度、复核状态、
   更新时间。宽表看不出的东西全在这里；它是给人核对的，不用于再导入。
3. `客户采用` —— 客户 × 型号 × 进度 × 年份 × 备注。

系统态（灾难恢复用，由 `scripts/restore_backup.py` 装回）：

4. `账户` —— 用户名 / 显示名 / 角色 / 是否启用 / 口令哈希 / 创建时间。
5. `API令牌` —— 名称 / 前缀 / 令牌哈希 / 权限范围 / 所有者 / 创建与失效时间。
6. `系统参数` —— 改过默认值的配置项（AppSetting）。
7. `审计` —— 最近若干条变更日志（有上限，见说明）。仅供追溯，恢复时不回灌。
8. `说明` —— 本次备份包含什么、是否截断、机密性要求。

为什么账号与令牌也要进备份：只导业务表的「备份」在灾难恢复时救不回来 ——
没有账号就登不进系统，系统参数缺失则恢复后行为与原来不一致。口令与令牌本来就只存
哈希，导出的也是哈希，所以整个文件按机密件保管。

刻意不做样式与合并单元格：备份文件要能被别的工具读，花哨格式反而是负担。
"""

from __future__ import annotations

from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlmodel import func, select

from . import range_pair, units
from .adoptions import status_label
from .export_safety import append_row, xlsx_bytes
from .importer import WIDE_COLUMNS, metric_for_column
from .models import (
    Adoption,
    ApiToken,
    AppSetting,
    AuditLog,
    Entity,
    Product,
    ProductSpec,
    SpecMetric,
    SpecSource,
    User,
)
from .timeutil import fmt_local, iso_utc

HEAD_FILL = PatternFill("solid", fgColor="EEF2FF")

# 审计单次最多导多少条。导出是「给人用的备份」，不是归档：日志随使用线性增长，
# 全量塞进去会把备份撑到几百 MB，而恢复流程并不回灌审计（历史日志不能重放）。
AUDIT_EXPORT_LIMIT = 5000


def _rows(session, model) -> list:
    return list(session.exec(select(model)).all())


def _data(session) -> dict:
    """一次把要用的表全读出来，避免在双层循环里逐行查库（型号 × 指标会放大成 N+1）。"""
    entities = {e.id: e for e in _rows(session, Entity)}
    products = sorted(
        _rows(session, Product),
        key=lambda p: (entities[p.entity_id].name if p.entity_id in entities else "",
                       (p.category or ""), p.model or ""),
    )
    metrics = {m.id: m for m in _rows(session, SpecMetric)}
    specs: dict[int, dict[int, ProductSpec]] = {}
    for sp in _rows(session, ProductSpec):
        specs.setdefault(sp.product_id, {})[sp.metric_id] = sp
    sources = {s.id: s for s in _rows(session, SpecSource)}
    adoptions = _rows(session, Adoption)
    # 账号 / 令牌 / 系统参数 / 审计是「系统态」而非业务数据，但灾难恢复缺了它们系统起不来：
    # 没账号登不进，系统参数回落到默认值则恢复后的行为与备份前不一致。
    users = _rows(session, User)
    tokens = _rows(session, ApiToken)
    settings = _rows(session, AppSetting)
    # 审计只取最近 AUDIT_EXPORT_LIMIT 条（新的在前）。总数另查一次，好在「说明」里
    # 写清「导了多少 / 库里共有多少」—— 否则半年后没人知道这份备份是否完整。
    audit_total = int(session.exec(select(func.count()).select_from(AuditLog)).one() or 0)
    audit = list(session.exec(
        select(AuditLog)
        .order_by(AuditLog.at.desc(), AuditLog.id.desc())
        .limit(AUDIT_EXPORT_LIMIT)
    ).all())
    return {
        "entities": entities, "products": products, "metrics": metrics,
        "specs": specs, "sources": sources, "adoptions": adoptions,
        "users": users, "tokens": tokens, "settings": settings,
        "audit": audit, "audit_total": audit_total,
    }


def _range_text(lo_spec, hi_spec) -> str:
    """范围列（工作温度）导出成区间，与导入同形 —— 否则导出一份就丢了下限。

    优先用「测试条件」里记下的原文（`原文 -40~+85` → 取 `-40~+85`）：这样导出再导入
    写出来的 condition 与原来一字不差，往返是零写入。只有在原文与当前上下限对不上
    （有人在页面上改过值）时，才按数值重新拼 —— 否则会导出一个陈旧的区间。
    """
    lo = lo_spec.value_num if lo_spec is not None else None
    hi = hi_spec.value_num if hi_spec is not None else None
    if lo is None and hi is None:
        return ""
    if lo is None:
        return f"{hi:g}"
    if hi is None:
        return f"{lo:g}"

    cond = ((hi_spec.condition if hi_spec is not None else None) or "").strip()
    if cond.startswith("原文 "):
        literal = cond[len("原文 "):].strip()
        if range_pair.parse_range(literal) == (lo, hi):
            return literal
    return f"{lo:g}~{hi:g}"


def _head(ws, headers: list[str]) -> None:
    append_row(ws, headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)


def _clip(text: str, limit: int = 2000) -> str:
    """单元格有长度上限，变更明细又可能很长（一次导入几万个差异项）。

    截断而不是丢弃：留个开头能看出改了什么，留个尾巴上「已截断」能让人知道不完整。
    """
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…（已截断）"


def export_all_xlsx(session, *, generated_at: datetime | None = None) -> bytes:
    data = _data(session)
    entities, products = data["entities"], data["products"]
    metrics, specs = data["metrics"], data["specs"]
    metrics_by_key = {m.key: m for m in metrics.values()}
    sources, adoptions = data["sources"], data["adoptions"]
    users, tokens = data["users"], data["tokens"]
    settings, audit = data["settings"], data["audit"]
    audit_total = data["audit_total"]

    wb = Workbook()

    # ── 1. 参数导入（宽表，与模板同形，可再导入）───────────────────────────
    ws = wb.active
    ws.title = "参数导入"
    _head(ws, [c.header for c in WIDE_COLUMNS])

    for p in products:
        ent = entities.get(p.entity_id)
        row_specs = specs.get(p.id, {})
        values: list[object] = [ent.name if ent else "", p.model, p.category or ""]
        for col in WIDE_COLUMNS[3:]:
            if col.kind == "meta":
                values.append(_meta_value(col.field, p, row_specs, metrics, sources, entities,
                                          adoptions))
                continue
            # 与导入同一套映射：液泵的流量在宽表里也走「流量L/min」这一列
            metric = metric_for_column(col, metrics_by_key, p.category)
            spec = row_specs.get(metric.id) if metric else None
            if col.range_min_key:
                lo_metric = metrics_by_key.get(col.range_min_key)
                lo_spec = row_specs.get(lo_metric.id) if lo_metric else None
                values.append(_range_text(lo_spec, spec))
                continue
            values.append(_cell_value(spec, metric, col.unit))
        append_row(ws, values)

    for i, col in enumerate(WIDE_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = col.width
    ws.freeze_panes = "C2"

    # ── 2. 参数明细（一行一个 型号 × 指标）───────────────────────────────
    ws2 = wb.create_sheet("参数明细")
    _head(ws2, ["企业名称", "产品型号", "产品类别", "指标 key", "指标名", "数值", "文本",
                "单位", "测试条件", "来源链接", "置信度", "复核", "更新时间"])
    for p in products:
        ent = entities.get(p.entity_id)
        for mid, spec in sorted(specs.get(p.id, {}).items()):
            metric = metrics.get(mid)
            if metric is None:
                continue
            src = sources.get(spec.source_id) if spec.source_id else None
            append_row(ws2, [
                ent.name if ent else "", p.model, p.category or "",
                metric.key, metric.name,
                spec.value_num if spec.value_num is not None else "",
                spec.value_text or "", metric.unit, spec.condition or "",
                (src.url or "") if src else "", spec.confidence,
                "是" if spec.verified else "否",
                # 备份里的时间也要是本地时区：与页面、日志同一口径，否则对不上
                fmt_local(spec.updated_at),
            ])
    for i, width in enumerate([22, 18, 12, 16, 12, 10, 22, 10, 20, 44, 8, 6, 16], start=1):
        ws2.column_dimensions[get_column_letter(i)].width = width
    ws2.freeze_panes = "A2"

    # ── 3. 客户采用 ────────────────────────────────────────────────────
    ws3 = wb.create_sheet("客户采用")
    _head(ws3, ["客户", "产品型号", "所属公司", "状态", "年份", "备注", "更新时间"])
    prod_by_id = {p.id: p for p in products}
    for a in adoptions:
        cust = entities.get(a.customer_id)
        prod = prod_by_id.get(a.product_id)
        owner = entities.get(prod.entity_id) if prod else None
        append_row(ws3, [
            cust.name if cust else f"#{a.customer_id}",
            prod.model if prod else f"#{a.product_id}",
            owner.name if owner else "",
            status_label(a.status), a.year or "", a.note or "",
            fmt_local(a.updated_at),
        ])
    for i, width in enumerate([24, 20, 20, 10, 8, 40, 16], start=1):
        ws3.column_dimensions[get_column_letter(i)].width = width
    ws3.freeze_panes = "A2"

    # ── 4. 账户 ────────────────────────────────────────────────────────
    # 只导口令哈希：系统里本来也只有哈希，导不出可冒用的明文。
    # 灾难恢复后可以直接用原密码登录，不必给全员重设密码。
    ws5 = wb.create_sheet("账户")
    _head(ws5, ["用户名", "显示名", "角色", "是否启用", "口令哈希", "创建时间"])
    for u in sorted(users, key=lambda u: u.username or ""):
        append_row(ws5, [u.username, u.display_name or "", u.role,
                         "是" if u.is_active else "否", u.password_hash,
                         fmt_local(u.created_at)])
    for i, width in enumerate([20, 20, 8, 8, 66, 18], start=1):
        ws5.column_dimensions[get_column_letter(i)].width = width
    ws5.freeze_panes = "A2"

    # ── 5. API 令牌 ────────────────────────────────────────────────────
    # 过期 / 吊销时间按 ISO UTC 导出：恢复脚本要据此判断令牌是否还有效，
    # 本地时间不带时区，跨时区恢复会算错一天（而那正好是「令牌还活着吗」的分界）。
    ws6 = wb.create_sheet("API令牌")
    _head(ws6, ["名称", "令牌前缀", "令牌哈希", "权限范围", "所有者", "创建人",
                "创建时间", "过期时间", "吊销时间"])
    owner_names = {u.id: u.username for u in users}
    for t in sorted(tokens, key=lambda t: t.prefix or ""):
        append_row(ws6, [
            t.name, t.prefix, t.token_hash, t.scopes,
            owner_names.get(t.owner_user_id, "") if t.owner_user_id else "",
            t.created_by or "", fmt_local(t.created_at),
            iso_utc(t.expires_at) or "", iso_utc(t.revoked_at) or "",
        ])
    for i, width in enumerate([24, 16, 70, 18, 16, 16, 18, 22, 22], start=1):
        ws6.column_dimensions[get_column_letter(i)].width = width
    ws6.freeze_panes = "A2"

    # ── 6. 系统参数 ────────────────────────────────────────────────────
    # 只导真正改过的行：AppSetting 里没有的配置项就是默认值，不必导（也就不会
    # 在恢复时把「当年默认值」固化成「改过的值」）。
    ws7 = wb.create_sheet("系统参数")
    _head(ws7, ["配置项", "值", "更新时间", "修改人"])
    for row in sorted(settings, key=lambda r: r.key):
        append_row(ws7, [row.key, row.value, fmt_local(row.updated_at), row.updated_by or ""])
    for i, width in enumerate([28, 44, 18, 16], start=1):
        ws7.column_dimensions[get_column_letter(i)].width = width
    ws7.freeze_panes = "A2"

    # ── 7. 审计（最近 N 条）──────────────────────────────────────────────
    # 单条变更明细可能很长（一次导入几千行），截断后再落格：Excel 单元格有长度上限，
    # 整段塞进去会让文件在别的工具里直接打不开。
    ws8 = wb.create_sheet("审计")
    _head(ws8, ["时间", "操作人", "身份", "动作", "对象类型", "对象 ID", "对象名称",
                "来源", "请求 ID", "变更", "备注"])
    for row in audit:
        append_row(ws8, [
            fmt_local(row.at), row.actor, row.actor_kind, row.action,
            row.object_type, row.object_id if row.object_id is not None else "",
            row.object_label, row.origin, row.request_id or "",
            _clip(row.changes or "", 2000), _clip(row.note or "", 500),
        ])
    for i, width in enumerate([18, 14, 8, 10, 12, 10, 30, 10, 20, 60, 30], start=1):
        ws8.column_dimensions[get_column_letter(i)].width = width
    ws8.freeze_panes = "A2"

    # ── 8. 说明 ────────────────────────────────────────────────────────
    ws4 = wb.create_sheet("说明")
    ts = (generated_at or datetime.now()).strftime("%Y-%m-%d %H:%M")
    verified_count = sum(1 for p in products for s in specs.get(p.id, {}).values() if s.verified)
    audit_note = (
        f"最近 {len(audit)} 条，库中共 {audit_total} 条（按上限 {AUDIT_EXPORT_LIMIT} 条导出，"
        f"更早的未包含）；仅供追溯，恢复不回灌"
        if audit_total > len(audit)
        else f"最近 {len(audit)} 条（全量）；仅供追溯，恢复不回灌"
    )
    lines = [
        ("全量备份", ""),
        ("生成时间", ts),
        ("公司 / 型号 / 参数", f"{len(entities)} / {len(products)} / "
                              f"{sum(len(v) for v in specs.values())}"),
        ("客户采用", str(len(adoptions))),
        ("账户 / API 令牌", f"{len(users)} / {len(tokens)}"),
        ("系统参数", f"{len(settings)} 项（只含改过默认值的）"),
        ("审计", audit_note),
        ("", ""),
        ("参数导入", "与导入模板同形，可直接再导入（覆盖同名型号的同名参数，值没变的不动）。"),
        ("参数明细", "一行一个「型号 × 指标」，含单位 / 测试条件 / 来源 / 置信度 / 复核状态，"
                    "用于核对，不用于再导入。"),
        ("客户采用", "可直接再导入：按「客户 + 产品型号」回灌，已有且没变的跳过。"),
        ("账户 / 令牌 / 参数", "恢复用：先跑 scripts/restore_backup.py 装回账号、令牌与系统参数，"
                             "再打开「导入」页导入本文件恢复业务数据（见 README「备份与恢复」）。"),
        ("单位", "参数导入表按列头单位导出（流量按 L/min、压力按 Pa），"
                "再导入时会换算回系统口径（流量 mL/min、压力 kPa），往返不会漂。"),
        ("复核", f"当前有 {verified_count} 个参数已人工复核；导入会把被覆盖的参数重置为未复核。"),
        ("机密", "本文件包含口令哈希与令牌哈希，属于机密，请按机密件保管。"),
    ]
    for row in lines:
        append_row(ws4, list(row))
    ws4["A1"].font = Font(bold=True, size=13)
    for cell in ws4["A"]:
        if cell.row > 1:
            cell.font = Font(bold=True)
    ws4.column_dimensions["A"].width = 18
    ws4.column_dimensions["B"].width = 88
    for row in ws4.iter_rows(min_row=2):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")

    return xlsx_bytes(wb)


def _cell_value(spec: ProductSpec | None, metric: SpecMetric | None, column_unit: str) -> object:
    """一个指标格导成什么。数值按列头单位导出，保证往返一致。"""
    if spec is None or metric is None:
        return ""
    if metric.value_type == "number":
        if spec.value_num is None:
            return ""
        out = spec.value_num
        if column_unit:
            conv = units.convert(spec.value_num, metric.unit, column_unit)
            if conv.ok:
                out = conv.value
        return round(out, 6)
    return spec.value_text or ""


def _meta_value(field_name, product, row_specs, metrics, sources, entities, adoptions) -> object:
    """宽表里的非指标列。"""
    if field_name == "note":
        return product.note or ""
    if field_name == "confidence":
        confs = [s.confidence for s in row_specs.values() if s.confidence is not None]
        return round(max(confs), 2) if confs else ""
    if field_name == "source":
        for spec in row_specs.values():
            src = sources.get(spec.source_id) if spec.source_id else None
            if src and src.url:
                return src.url
        return ""
    if field_name == "customers":
        names = []
        for a in adoptions:
            if a.product_id != product.id:
                continue
            cust = entities.get(a.customer_id)
            label = cust.name if cust else f"#{a.customer_id}"
            names.append(f"{label}（{a.note}）" if a.note else label)
        return "；".join(names)
    return ""
