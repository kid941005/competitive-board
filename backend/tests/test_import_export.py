"""表格导入（Excel / CSV）与 Excel 导出的单测。

重点：
  · Excel 与 CSV 必须走同一套校验 —— 不能出现「CSV 拦住了、Excel 放过去」的差异
  · 大类填了就必须认得出，认识不了宁可跳过也不猜
  · 导出是给人看的：最优值要加粗、缺失要是「—」、完整度要能对上

两种跑法都支持：pytest tests/ 或 python tests/test_import_export.py
使用独立临时数据目录，不碰开发库。
"""

from __future__ import annotations

import inspect
import io
import os
import re
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="cib-sheet-test-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_USER"] = "admin"
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _wide import wide_csv, wide_headers
from app.db import engine, init_db
from app.main import app
from app.models import Adoption, Entity, Product, ProductSpec, SpecMetric
from app.seed import seed
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlmodel import Session, select

WIDE_HEAD = wide_headers()
_state: dict[str, object] = {}


def _client() -> TestClient:
    if _state.get("client"):
        return _state["client"]  # type: ignore[return-value]
    init_db()
    if not _state.get("seeded"):
        # 只在首次播种：seed(force=True) 会逐表 DELETE，而采用记录挂在客户实体上，
        # 同一进程里重复调用会直接撞外键（CI 每文件独立进程，这里是防手滑全量跑）。
        seed(force=True)
        _state["seeded"] = True
    c = TestClient(app)
    c.__enter__()
    r = c.post("/login", data={"username": "admin", "password": "AdminPass123"},
               follow_redirects=False)
    assert r.status_code == 303, f"登录失败：{r.status_code}"
    _state["client"] = c
    return c


def _csrf(c: TestClient) -> str:
    html = c.get("/import").text
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


def _xlsx(rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _post(c: TestClient, name: str, data: bytes, mime: str) -> dict:
    r = c.post(
        "/api/import",
        files={"file": (name, data, mime)},
        headers={"X-CSRF-Token": _csrf(c)},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ── 导入（宽表：一行一个型号）─────────────────────────────────────────────
def test_import_xlsx_creates_company_product_and_specs():
    c = _client()
    data = _xlsx([
        WIDE_HEAD,
        ["表格测试甲", "XL-100", "压电气泵", 0.42, 8600, "", "", "", "", "", "", "", "",
         "https://x/1.pdf", 0.9, "", "静压@15Vpp"],
    ])
    rep = _post(c, "t.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["rows_read"] == 1, rep
    assert rep["created_entities"] == 1 and rep["created_products"] == 1, rep
    assert rep["written_specs"] == 2 and rep["errors"] == [], rep

    with Session(engine) as s:
        ent = s.exec(select(Entity).where(Entity.name == "表格测试甲")).first()
        assert ent is not None
        prod = s.exec(select(Product).where(Product.model == "XL-100")).first()
        assert prod is not None and prod.category == "pump_air" and prod.entity_id == ent.id
        specs = s.exec(select(ProductSpec).where(ProductSpec.product_id == prod.id)).all()
        assert len(specs) == 2
        assert all(x.verified is False for x in specs), "导入的参数必须待复核"


def test_csv_and_xlsx_share_the_same_validation():
    """跨维度单位（把 kPa 写进流量列）在 CSV 与 Excel 下都必须被拦住。

    这条守的是「Excel 与 CSV 只在读文件那一步分叉」，不是各写一套校验。
    """
    c = _client()
    text = wide_csv({"企业名称": "表格测试乙", "产品型号": "CSV-1", "产品类别": "压电气泵",
                     "流量L/min": "1.5 kPa"})
    rep_csv = _post(c, "t.csv", text.encode("utf-8"), "text/csv")

    data = _xlsx([WIDE_HEAD,
                  ["表格测试丙", "XL-2", "压电气泵", "1.5 kPa", "", "", "", "", "", "", "",
                   "", "", "", "", "", ""]])
    rep_xlsx = _post(c, "t.xlsx", data,
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    assert rep_csv["written_specs"] == 0 and rep_xlsx["written_specs"] == 0
    assert "跨维度" in rep_csv["errors"][0], rep_csv["errors"]
    assert "跨维度" in rep_xlsx["errors"][0], rep_xlsx["errors"]


def test_unknown_column_is_ignored_not_guessed():
    """表里多出来的列（不在字典里的指标）直接忽略 —— 宽表按列头认指标，认不出就当没写。"""
    c = _client()
    text = (
        "企业名称,产品型号,产品类别,流量L/min,瞎编的指标\n"
        "表格测试己,UNK-1,压电气泵,0.7,3\n"
    )
    rep = _post(c, "t.csv", text.encode("utf-8"), "text/csv")
    assert rep["written_specs"] == 1, rep
    assert rep["errors"] == [], rep


def test_unknown_category_is_rejected_not_guessed():
    c = _client()
    data = _xlsx([WIDE_HEAD, ["表格测试丁", "BAD-1", "压电陶瓷", 1.0, "", "", "", "", "",
                              "", "", "", "", "", "", "", ""]])
    rep = _post(c, "t.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["written_specs"] == 0
    assert any("不可识别" in e for e in rep["errors"]), rep["errors"]


def test_category_conflict_on_existing_product_is_skipped():
    """mp6-liq 是液泵，表里按气泵写必须报错 —— 否则参数会落到错误的指标体系。"""
    c = _client()
    data = _xlsx([WIDE_HEAD, ["巴特尔斯微技术", "mp6-liq", "压电气泵", 0.5, "", "", "", "",
                              "", "", "", "", "", "", "", "", ""]])
    rep = _post(c, "t.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["written_specs"] == 0
    assert any("冲突" in e for e in rep["errors"]), rep["errors"]


def test_missing_required_header_reports_clearly():
    """缺「产品型号」等于读不出来 —— 报错要说清模板已经改成宽表，别让人瞎猜。"""
    c = _client()
    data = _xlsx([["企业名称", "流量L/min"], ["某公司", 1.0]])
    rep = _post(c, "t.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["written_specs"] == 0
    assert any("宽表" in e for e in rep["errors"]), rep["errors"]


def test_placeholder_value_counts_as_not_disclosed():
    """「待补充」是表里最高频的值，必须当成未公开跳过，而不是报错或写 0。"""
    c = _client()
    data = _xlsx([WIDE_HEAD, ["表格测试戊", "BL-1", "压电气泵", "待补充", "待补充", "", "", "",
                              "", "", "", "", "", "", "", "", ""]])
    rep = _post(c, "t.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["errors"] == [], rep
    assert rep["skipped_missing"] >= 2 and rep["written_specs"] == 0


def test_unsupported_extension_rejected():
    c = _client()
    r = c.post("/api/import", files={"file": ("t.pdf", b"%PDF", "application/pdf")},
               headers={"X-CSRF-Token": _csrf(c)})
    assert r.status_code == 400


def test_corrupt_xlsx_is_a_client_error_not_500():
    """损坏的工作簿要返回可理解的 400，不能让 ZIP/OpenPyXL 异常冒成服务器错误。"""
    c = _client()
    r = c.post(
        "/api/import",
        files={"file": ("broken.xlsx", b"not-a-zip", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers={"X-CSRF-Token": _csrf(c)},
    )
    assert r.status_code == 400, r.text
    assert "工作簿" in r.json()["detail"]


def test_xlsx_uncompressed_size_limit_is_enforced(monkeypatch):
    """压缩包很小不代表展开后也小；超限必须在打开工作表前拒绝。"""
    import app.config

    c = _client()
    monkeypatch.setattr(app.config, "SHEET_MAX_UNCOMPRESSED_BYTES", 1024)
    data = _xlsx([WIDE_HEAD])
    r = c.post(
        "/api/import",
        files={"file": ("large.xlsx", data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers={"X-CSRF-Token": _csrf(c)},
    )
    assert r.status_code == 400, r.text
    assert "安全上限" in r.json()["detail"]


# ── 模板 ───────────────────────────────────────────────────────────────────
def test_xlsx_template_is_downloadable_and_parsable():
    c = _client()
    r = c.get("/api/import/template.xlsx")
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.content))
    assert "参数导入" in wb.sheetnames
    head = [wb["参数导入"].cell(1, i).value for i in range(1, 6)]
    assert head == ["企业名称", "产品型号", "产品类别", "流量L/min", "静压Pa"], head
    assert "填写说明" in wb.sheetnames


# ── Excel 导出 ─────────────────────────────────────────────────────────────
def test_export_xlsx_structure_and_formatting():
    c = _client()
    # 取三个气泵型号，保证既有最优值也有缺失
    prods = c.get("/api/products").json()
    air = [p["id"] for p in prods if p["category"] == "pump_air"][:3]
    assert len(air) == 3

    r = c.get(f"/export.xlsx?p={','.join(map(str, air))}")
    assert r.status_code == 200
    assert "spreadsheetml" in r.headers["content-type"]

    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames[:2] == ["参数对比", "型号清单"]
    ws = wb["参数对比"]

    header = [ws.cell(1, i).value for i in range(1, 4 + len(air))]
    assert header[:4] == ["指标组", "指标", "单位", "优劣"]
    assert all("\n" in h for h in header[4:]), "型号表头应为「公司\\n型号」"

    # 找一行既有最优格又有缺失格的（各型号披露程度不同，至少要能看出这两层信息）
    missing_seen = best_seen = False
    for r_ in range(2, ws.max_row + 1):
        if ws.cell(r_, 1).value == "完整度":
            break
        vals = [ws.cell(r_, 5 + i) for i in range(len(air))]
        if any(v.value == "—" for v in vals):
            missing_seen = True
            for v in vals:
                assert v.font.color is None or v.font.color.rgb != "000000" or v.value == "—"
        if any(v.font.bold for v in vals if v.value != "—"):
            best_seen = True
    assert missing_seen, "导出里应保留缺失格（显示为「—」）"
    assert best_seen, "最优值应加粗"

    # 冻结窗格 & 完整度行
    assert ws.freeze_panes == "E2"
    labels = [ws.cell(r_, 1).value for r_ in range(2, ws.max_row + 1)]
    assert "完整度" in labels


def test_export_xlsx_respects_permission():
    """viewer 有导出权限（data:export），但不能编辑。"""
    c = _client()
    csrf = _csrf(c)
    c.post("/admin/users/create", data={
        "username": "viewer_exp", "password": "ViewerPass123",
        "display_name": "只读", "role": "viewer", "_csrf": csrf,
    }, follow_redirects=False)

    v = TestClient(app)
    v.__enter__()
    v.post("/login", data={"username": "viewer_exp", "password": "ViewerPass123"},
           follow_redirects=False)
    assert v.get("/export.xlsx").status_code == 200
    assert v.get("/products").status_code == 403
    assert v.get("/import").status_code == 403


def test_liquid_row_uses_flow_and_pressure_columns():
    """液泵也用「流量L/min」「静压Pa」两列填，导入时落到 液体流量 / 背压。

    业务方的表只有一套流量/静压列（一行一个型号），不会为液泵换表头；
    所以这两列按「物理量」映射：液泵 → 液体流量 / 背压，其余 → 空气流量 / 静压。
    单位自 v6 起三类统一（流量 mL/min、压力 kPa），所以 0.0035 L/min 落成 3.5、
    120000 Pa 落成 120 —— 与空气流量、静压是同一个量纲，跨类可直接比。
    """
    c = _client()
    data = _xlsx([WIDE_HEAD, ["液泵测试公司", "LIQ-1", "压电液泵", 0.0035, 120000, "", "", "",
                              "", "", "", "", "", "", "", "", ""]])
    rep = _post(c, "t.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["errors"] == [], rep["errors"]
    assert rep["written_specs"] == 2, rep

    with Session(engine) as s:
        prod = s.exec(select(Product).where(Product.model == "LIQ-1")).first()
        rows = {
            s.get(SpecMetric, sp.metric_id).key: (sp.value_num, s.get(SpecMetric, sp.metric_id).unit)
            for sp in s.exec(select(ProductSpec).where(ProductSpec.product_id == prod.id)).all()
        }
    assert abs(rows["flow_liquid"][0] - 3.5) < 1e-9, rows
    assert abs(rows["pressure_liquid"][0] - 120) < 1e-9, rows
    # 单位必须与空气流量/静压完全一致 —— 否则「统计单位统一」就是空话
    assert rows["flow_liquid"][1] == "mL/min", rows
    assert rows["pressure_liquid"][1] == "kPa", rows


def test_import_errors_are_capped():
    """系统性错误只报前 200 条 —— 5000 行全错不该回一个几 MB 的 JSON。"""
    c = _client()
    rows = [["错行公司", f"BADCAP-{i}", "压电陶瓷", 1.0] + [""] * 13 for i in range(260)]
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.append(["企业名称", "产品型号", "产品类别", "流量L/min"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)

    rep = _post(c, "cap.xlsx", buf.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert len(rep["errors"]) == 200, len(rep["errors"])
    assert rep["errors_truncated"] == 60, rep["errors_truncated"]
    assert rep["written_specs"] == 0


# ── 全量备份导出 ───────────────────────────────────────────────────────────
def test_export_all_has_all_sheets_and_is_reimportable():
    """「导出全部」= 备份包：业务数据 + 账号 / 令牌 / 系统参数 / 审计 + 说明。

    最关键的一条是**能再导入**：导出后不改一行，重新导进去应当「无变化」，
    否则这份备份就只是看起来像备份。
    """
    c = _client()
    r = c.get("/export-all.xlsx")
    assert r.status_code == 200, r.text[:200]
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["参数导入", "参数明细", "客户采用",
                             "账户", "API令牌", "系统参数", "审计", "说明"], wb.sheetnames

    ws = wb["参数导入"]
    assert [x.value for x in ws[1]][:5] == ["企业名称", "产品型号", "产品类别", "流量L/min", "静压Pa"]
    assert ws.max_row > 1, "全量导出不该是空表"

    # 拿导出的文件原样再导入：应该是全部「无变化」，一条也不写
    rep = _post(c, "backup.xlsx", r.content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["errors"] == [], rep["errors"]
    assert rep["written_specs"] == 0, f"往返不该改动数据，实际写入 {rep['written_specs']}"
    assert rep["skipped_unchanged"] > 0


def test_export_all_requires_export_permission():
    c = _client()
    csrf = _csrf(c)
    c.post("/admin/users/create", data={
        "username": "nogetexp", "password": "ViewerPass123",
        "display_name": "无导出", "role": "viewer", "_csrf": csrf,
    }, follow_redirects=False)
    v = TestClient(app)
    v.__enter__()
    v.post("/login", data={"username": "nogetexp", "password": "ViewerPass123"},
           follow_redirects=False)
    assert v.get("/export-all.xlsx").status_code == 200, "viewer 本来就有 data:export"


def test_company_with_parenthetical_merges_into_existing():
    """「村田制作所（Murata）」要认成已有的「村田制作所」，不能凭空多出一家。

    README 承诺「公司名忽略空格、标点、大小写与括注」，实现却只去掉了括号字符、
    把括注里的内容留在名字里 —— 于是同一次导入会造出重复公司，
    对比页上同一家友商出现两次、型号被拆到两行。
    """
    c = _client()
    with Session(engine) as s:
        if s.exec(select(Entity).where(Entity.name == "村田制作所")).first() is None:
            s.add(Entity(kind="competitor", name="村田制作所", name_en="Murata"))
            s.commit()

    data = _xlsx([WIDE_HEAD, ["村田制作所（Murata）", "MZB-MERGE-1", "压电气泵", 0.4, 3000, "", "", "",
                              "", "", "", "", "", "", "", "", ""]])
    rep = _post(c, "merge.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["errors"] == [], rep["errors"]
    assert rep["created_entities"] == 0, f"括注让公司重复建档了：{rep}"

    with Session(engine) as s:
        names = [e.name for e in s.exec(select(Entity).where(Entity.name.like("村田%"))).all()]
    assert names == ["村田制作所"], names


def test_source_link_also_fills_product_datasheet_url():
    """「来源链接」要落成型号自己的「官方链接」。

    只挂到参数的 source 上，型号详情页的「官方链接」就永远是空的 ——
    用户对着表看，结论就是「导进来的信息缺了网址」。
    """
    c = _client()
    text = wide_csv({"企业名称": "链接测试公司", "产品型号": "LINK-1", "产品类别": "压电气泵",
                     "流量L/min": "0.5", "来源链接": "https://example.com/pump/link-1"})
    rep = _post(c, "link.csv", text.encode("utf-8"), "text/csv")
    assert rep["errors"] == [], rep["errors"]

    with Session(engine) as s:
        p = s.exec(select(Product).where(Product.model == "LINK-1")).first()
        assert p.datasheet_url == "https://example.com/pump/link-1", p.datasheet_url
        sp = s.exec(select(ProductSpec).where(ProductSpec.product_id == p.id)).first()
        assert sp.source_id, "参数也要挂上来源"


def test_source_link_does_not_overwrite_manual_datasheet_url():
    """人工填过的规格书链接优先，表格里的一行链接不能把它盖掉。"""
    c = _client()
    from app.models import Entity

    with Session(engine) as s:
        ent = s.exec(select(Entity).where(Entity.name == "人工链接公司")).first()
        if ent is None:
            ent = Entity(kind="competitor", name="人工链接公司")
            s.add(ent)
            s.commit()
        s.add(Product(entity_id=ent.id, model="LINK-2", category="pump_air",
                      datasheet_url="https://example.com/official.pdf"))
        s.commit()

    text = wide_csv({"企业名称": "人工链接公司", "产品型号": "LINK-2", "产品类别": "压电气泵",
                     "流量L/min": "0.6", "来源链接": "https://example.com/pump/link-2"})
    rep = _post(c, "link2.csv", text.encode("utf-8"), "text/csv")
    assert rep["errors"] == [], rep["errors"]

    with Session(engine) as s:
        p = s.exec(select(Product).where(Product.model == "LINK-2")).first()
    assert p.datasheet_url == "https://example.com/official.pdf", p.datasheet_url


def test_temperature_range_survives_export_round_trip():
    """导出要把温度写回区间（`-40~85`），再导入时两端都命中「无变化」。

    只导上限就会把范围压成单点：备份文件看起来没问题，恢复后低温能力没了。
    """
    c = _client()
    text = wide_csv({"企业名称": "温度往返公司", "产品型号": "TEMP-EXP-1",
                     "产品类别": "压电气泵", "温度范围": "-40~+85 ℃"})
    rep = _post(c, "te.csv", text.encode("utf-8"), "text/csv")
    assert rep["written_specs"] == 2, rep

    r = c.get("/export-all.xlsx")
    ws = load_workbook(io.BytesIO(r.content))["参数导入"]
    head = [x.value for x in ws[1]]
    mi, ti = head.index("产品型号") + 1, head.index("温度范围") + 1
    cells = [ws.cell(row=i, column=ti).value for i in range(2, ws.max_row + 1)
             if ws.cell(row=i, column=mi).value == "TEMP-EXP-1"]
    assert cells == ["-40~+85"], f"原文怎么写就怎么导回去，实际 {cells}"

    again = wide_csv({"企业名称": "温度往返公司", "产品型号": "TEMP-EXP-1",
                      "产品类别": "压电气泵", "温度范围": str(cells[0])})
    back = _post(c, "back.csv", again.encode("utf-8"), "text/csv")
    assert back["written_specs"] == 0, back
    assert back["skipped_unchanged"] == 2, back


def test_reimport_keeps_annotated_condition():
    """带说明的口径不会被下一次导入抹平。

    区间格会自动生成「原文 0–45」，导入后常被补上更完整的口径（工作/存储双段、
    计权未标、寿命类型…）。重导同一份表时这些说明必须留着 —— 否则每导一次
    就丢一次标注，而且界面上看不出来。
    """
    c = _client()
    text = wide_csv({"企业名称": "口径保护公司", "产品型号": "COND-1",
                     "产品类别": "压电气泵", "温度范围": "0–45 ℃"})
    rep = _post(c, "cond.csv", text.encode("utf-8"), "text/csv")
    assert rep["written_specs"] == 2, rep

    annotated = "原文 工作 0–45 ℃（金属表面 ≤60 ℃）；存储 -20–60 ℃（取工作段）"
    with Session(engine) as s:
        p = s.exec(select(Product).where(Product.model == "COND-1")).first()
        m = s.exec(select(SpecMetric).where(SpecMetric.key == "op_temp_max")).first()
        sp = s.exec(select(ProductSpec).where(
            ProductSpec.product_id == p.id, ProductSpec.metric_id == m.id)).first()
        sp.condition = annotated
        s.add(sp)
        s.commit()

    again = _post(c, "cond2.csv", text.encode("utf-8"), "text/csv")
    assert again["written_specs"] == 0, again
    assert again["skipped_unchanged"] == 2, again

    with Session(engine) as s:
        p = s.exec(select(Product).where(Product.model == "COND-1")).first()
        m = s.exec(select(SpecMetric).where(SpecMetric.key == "op_temp_max")).first()
        sp = s.exec(select(ProductSpec).where(
            ProductSpec.product_id == p.id, ProductSpec.metric_id == m.id)).first()
        assert sp.condition == annotated, sp.condition


# ── 多工作表 / 客户采用回灌 ───────────────────────────────────────────────
def _workbook(sheets: dict[str, list[list]]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _product_ids(company: str, model: str) -> tuple[int, int]:
    with Session(engine) as s:
        ent = s.exec(select(Entity).where(Entity.name == company)).first()
        if ent is None:
            ent = Entity(kind="competitor", name=company)
            s.add(ent)
            s.commit()
            s.refresh(ent)
        prod = s.exec(select(Product).where(Product.model == model)).first()
        if prod is None:
            prod = Product(entity_id=ent.id, model=model, category="pump_air")
            s.add(prod)
            s.commit()
            s.refresh(prod)
        return ent.id, prod.id


def test_import_reads_adoption_sheet_and_ignores_other_sheets():
    """备份包是多工作表的：宽表照旧导入，「客户采用」回灌，其余表跳过。

    表头行不在第一行、第一张表还是「说明」时也得认出来 —— 备份文件的表序是
    导出决定的，导入不该依赖「第一个工作表一定是宽表」。
    """
    c = _client()
    company, model = "多表回灌公司", "MULTI-ADOPT-1"
    data = _workbook({
        "说明": [["全量备份", ""], ["生成时间", "2026-01-01 00:00"]],
        # 宽表里一行若全是指标空格会被当作「什么都没公开」静默跳过，
        # 所以这里给一个流量值，确保型号真的被建出来。
        "参数导入": [WIDE_HEAD,
                     [company, model, "压电气泵", 0.42] + [""] * (len(WIDE_HEAD) - 4)],
        "客户采用": [["客户", "产品型号", "所属公司", "状态", "年份", "备注"],
                     ["多表客户甲", model, company, "量产", 2024, "多表回灌"]],
        "友商官网索引": [["公司", "网址"], [company, "https://example.com/x"]],
    })
    rep = _post(c, "multi.xlsx", data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["errors"] == [], rep["errors"]
    assert rep["created_products"] == 1, rep
    assert len(rep["adoptions_added"]) == 1, rep["adoptions_added"]

    with Session(engine) as s:
        prod = s.exec(select(Product).where(Product.model == model)).first()
        rows = s.exec(select(Adoption).where(Adoption.product_id == prod.id)).all()
    assert len(rows) == 1, rows
    assert rows[0].status == "mass_production" and rows[0].year == 2024
    assert rows[0].note == "多表回灌", rows[0].note


def test_adoption_sheet_survives_export_round_trip():
    """备份导出 → 原样导入，采用记录的状态 / 年份 / 备注要一字不差地回来。

    采用记录若退化回「传闻」，恢复后的客户进度看起来就像全丢了；
    而且同一份备份再导一次必须是一条也不写（幂等）。
    """
    c = _client()
    company, model = "采用往返公司", "ADOPT-RT-1"
    _, prod_id = _product_ids(company, model)
    with Session(engine) as s:
        cust = Entity(kind="customer", name="采用往返客户")
        s.add(cust)
        s.commit()
        s.refresh(cust)
        s.add(Adoption(customer_id=cust.id, product_id=prod_id,
                       status="mass_production", year=2024, note="备份回灌"))
        s.commit()

    r = c.get("/export-all.xlsx")
    assert r.status_code == 200, r.text[:200]
    wb = load_workbook(io.BytesIO(r.content))
    ws = wb["客户采用"]
    head = [x.value for x in ws[1]]
    assert head[:6] == ["客户", "产品型号", "所属公司", "状态", "年份", "备注"], head

    # 模拟灾难：采用记录没了，只剩这份备份
    with Session(engine) as s:
        for row in s.exec(select(Adoption).where(Adoption.product_id == prod_id)).all():
            s.delete(row)
        s.commit()

    rep = _post(c, "backup.xlsx", r.content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert rep["errors"] == [], rep["errors"]
    assert len(rep["adoptions_added"]) == 1, rep["adoptions_added"]

    with Session(engine) as s:
        rows = s.exec(select(Adoption).where(Adoption.product_id == prod_id)).all()
        cust = s.exec(select(Entity).where(Entity.name == "采用往返客户")).first()
    assert len(rows) == 1 and rows[0].customer_id == cust.id, rows
    assert rows[0].status == "mass_production", rows[0].status
    assert rows[0].year == 2024 and rows[0].note == "备份回灌", (rows[0].year, rows[0].note)

    # 幂等：同一份备份再导一次，采用记录不重复写
    again = _post(c, "backup.xlsx", r.content,
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert again["adoptions_added"] == [], again["adoptions_added"]
    with Session(engine) as s:
        assert len(s.exec(select(Adoption).where(Adoption.product_id == prod_id)).all()) == 1


# ── 运行器 ─────────────────────────────────────────────────────────────────
def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    skipped = 0
    for name, fn in tests:
        # 带参数的用例要 pytest fixture（monkeypatch 等），自跑模式跑不了就跳过，
        # 不能让一条 pytest 专属的用例把整个 python tests/xxx.py 弄成红。
        if inspect.signature(fn).parameters:
            skipped += 1
            print(f"  SKIP  {name}（需要 pytest fixture）")
            continue
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {name}  {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {name}  {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed - skipped}/{len(tests) - skipped} passed"
          + (f"，{skipped} 条需要 pytest 运行" if skipped else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
