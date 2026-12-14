"""界面层 ui.css 与应用外壳：引入顺序、令牌、组件规则必须真的存在。

为什么单开：视觉层没有 Python 行为可测，一旦 base.html 忘记引入、或样式文件
被误清空，全站会静默退回旧样式，页面不会报错。这里钉住「引入了、内容在」。

设计方向：中性灰画布 + 白色面板 + 1px 发丝边框 + 靛蓝强调色，信息密度优先，
不用渐变、不用 backdrop-filter（软件渲染下会把长列表滚动拖到 12fps）。
取值参考 D:/dsh/codex/.ui-research/（shadcn/ui 语义令牌、Geist 灰阶、Primer 边框）。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="cib-ui-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import app
from fastapi.testclient import TestClient

ADMIN_PW = "AdminPass123"
STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
CSS_PATH = STATIC / "ui.css"
ROOT = Path(__file__).resolve().parent.parent.parent


def _boot() -> TestClient:
    client = TestClient(app)
    client.__enter__()
    r = client.post("/login", data={"username": "admin", "password": ADMIN_PW},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.status_code
    return client


def _css() -> str:
    assert CSS_PATH.exists(), "界面层文件 ui.css 不存在"
    return CSS_PATH.read_text(encoding="utf-8")


def test_ui_layer_is_linked_after_app_css():
    c = _boot()
    html = c.get("/news").text
    app_pos = html.find("/static/app.css")
    ui_pos = html.find("/static/ui.css")
    assert app_pos >= 0 and ui_pos >= 0, "base.html 必须同时引入 app.css 与 ui.css"
    assert app_pos < ui_pos, "界面层必须排在 app.css 之后，才能覆盖设计令牌"
    for gone in ("glisse.css", "liquid-glass.css", "/static/glass.js"):
        assert gone not in html, f"旧材质层残留：{gone}"


def test_app_shell_has_sidebar_and_pagebar():
    c = _boot()
    html = c.get("/news").text
    for needle in (
        'class="shell',
        'class="sidebar"',
        'class="sidenav"',
        "看板",
        "系统",
        'class="pagebar"',
        'class="pane"',
        "参数对比",
        'id="themeSelect"',
    ):
        assert needle in html, f"页面缺少应用外壳元素 {needle!r}"
    assert 'class="topbar"' not in html, "顶部胶囊导航已被侧边栏取代"
    assert "data-glass" not in html, "玻璃降级开关已随玻璃层一起移除"


def test_login_page_uses_bare_shell():
    c = TestClient(app)
    with c:
        html = c.get("/login").text
    assert 'class="shell shell-bare"' in html, "登录页必须用无侧栏的外壳"
    assert 'class="sidebar"' not in html


def test_tokens_cover_light_and_dark():
    text = _css()
    for needle in (
        "--bg:",
        "--surface:",
        "--surface-2:",
        "--surface-3:",
        "--line:",
        "--line-strong:",
        "--text-2:",
        "--text-3:",
        "--accent:",
        "--best-bg:",
        'data-theme="dark"',
        "@media (prefers-color-scheme: dark)",
        "--sidebar-w:",
        "--pagebar-h:",
        "--radius:",
        "--control-h:",
        "--ui-shadow-sm:",
        "--ui-ring:",
    ):
        assert needle in text, f"ui.css 缺少 {needle!r}"
    # 浅/深两套主色都必须写实值，不能让深色用户拿到浅色强调
    assert "--accent: #4f46e5" in text
    assert "--accent: #8b8ff8" in text


def test_dense_table_rules():
    text = _css()
    for needle in (
        ".table-wrap {",
        ".matrix thead th {",
        ".matrix thead th.metric-col",
        ".metric-col {",
        ".cell.best",
        "border-collapse: separate",
        "font-variant-numeric: tabular-nums",
        "var(--pagebar-h)",
    ):
        assert needle in text, f"表格规则缺少 {needle!r}"


def test_shell_and_component_rules():
    text = _css()
    for needle in (
        ".shell {",
        ".sidebar {",
        ".sidenav a",
        ".sidenav a.on",
        ".pagebar {",
        ".appfoot",
        ".panel {",
        ".btn",
        ".ds-input",
        ".ds-select",
        ".tabs {",
        ".tab.on",
        '.switch input[type=\"checkbox\"]',
        ".chip",
        ".news-timeline {",
        ".news-body",
        ".news-day-head",
        ":focus-visible",
        "prefers-reduced-motion",
    ):
        assert needle in text, f"ui.css 缺少 {needle!r}"


def test_news_timeline_has_no_width_cap():
    """时间线必须随内容列铺满。

    v1.6.1 就把 max-width 上限去掉了（宽屏两侧不再留画布空白），v1.14 换皮时又加了
    1000px 回来，1914 视口实测只剩 828px 宽、两侧各留 250px 空白。这里钉住：
    最后一条 .news-timeline 规则必须是 width:100% + max-width:none。
    只写 margin:0 auto 不够 —— .pane 是 flex 列，auto 外边距会让它退化成 fit-content。
    """

    text = _css()
    start = text.rfind(".news-timeline {")
    assert start != -1, "ui.css 缺少 .news-timeline 规则"
    block = text[start:text.index("}", start)]
    assert "width: 100%" in block, f"时间线没有铺满：{block!r}"
    assert "max-width: none" in block, f"时间线仍有宽度上限：{block!r}"


def test_sidebar_sits_on_viewport_edge():
    """侧栏恒为 --sidebar-w 一列且贴视口左缘，内容区独占剩余宽度。

    v1.14.2 用 --side-bleed 负外边距把深色底「糊」到视口左边，副作用是深色块随视口线性
    变宽（1914 → 389px、2560 → 712px），宽屏下左半边是一整块深色。现在改成整帧铺满：
    body 去掉 1680 上限与左右内边距，侧栏是栅格里的 240px 一列，内容区靠 --measure 收口。
    """

    text = _css()
    assert "var(--side-bleed)" not in text, "旧的 --side-bleed 负外边距方案还在"
    assert "body:has(.sidebar)" in text, "带侧栏的页面没有整帧铺满"
    assert "--measure: 1400px" in text, "整帧铺满后内容区缺少可读宽度上限"
    assert ".pane > :not(.pagebar):not(.appfoot) {" in text, "内容区没有按 --measure 收口"


def test_no_blur_or_gradient_layers():
    text = _css()
    assert "backdrop-filter" not in text, (
        "中性数据看板不走玻璃：backdrop-filter 在软件渲染下会把长列表滚动拖到 12fps"
    )
    assert "url(#lg-distort" not in text, "不应再引用 SVG 折射滤镜"
    assert "lg-distort" not in text
    assert len(text) > 25000, "界面层文件被误清空？"


def test_responsive_breakpoints_present():
    text = _css()
    for bp in ("@media (min-width: 1500px)", "@media (max-width: 1100px)",
               "@media (max-width: 900px)", "@media (max-width: 640px)"):
        assert bp in text, f"ui.css 缺少断点 {bp!r}"
    narrow = text[text.find("@media (max-width: 640px)"):]
    assert "min-width: 240px" not in narrow, "窄屏不应保留桌面字段最小宽度"
    assert "mask-image" in text, "窄屏横滑导航需要右缘渐隐"


def test_assets_are_served():
    c = _boot()
    assert c.get("/static/ui.css").status_code == 200
    assert "--sidebar-w" in c.get("/static/ui.css").text
    assert c.get("/static/theme.js").status_code == 200
    assert c.get("/static/glisse.css").status_code == 404
    assert c.get("/static/glass.js").status_code == 404

def test_page_header_system_and_stats():
    """v1.12: 页面头分成 区块标签 / 标题 / 元信息 / 操作区，市场消息多一条统计带。"""
    c = _boot()
    html = c.get("/news").text
    for needle in (
        'class="pagebar-main"',
        'class="pagebar-eyebrow"',
        'class="pagebar-title"',
        'class="pagebar-meta"',
        'class="pagebar-actions"',
        'class="statrow"',
        'class="stat-label"',
        'class="stat-value"',
        'class="usercard"',
        'class="iconbtn"',
        'class="sidefoot"',
    ):
        assert needle in html, f"v1.12 页面头/统计条缺少 {needle!r}"
    compare = c.get("/compare").text
    assert 'class="pagebar-meta"' in compare, "对比页也要有页头元信息"
    assert not (ROOT/"backend/app/templates/_pagebar.html").exists(), "旧页面条模板应已删除"
    text = _css()
    for needle in (".pagebar-eyebrow", ".pagebar-title", ".statrow {", ".stat-value",
                   ".usercard", ".iconbtn", ".pagebar-actions"):
        assert needle in text, f"ui.css 缺少 v1.12 规则 {needle!r}"


def test_admin_pages_adopt_header_system():
    """v1.13: 数据源 / 导入 / 规格书 / 设置四页也套页面头，列表与表单按同一套规范排。"""
    c = _boot()
    news = c.get("/admin/news").text
    for needle in (
        'class="pagebar-meta"',
        'class="pagebar-actions"',
        'class="statrow"',
        'class="formgrid"',
        'id="add-source"',
        'class="source-form"',
        'srcform-',
    ):
        assert needle in news, f"数据源页缺少 {needle!r}"
    imp = c.get("/import").text
    assert 'class="pagebar-actions"' in imp
    assert "/api/import/template.xlsx" in imp, "模板下载应移到页头操作区"
    assert "下载模板</h2>" not in imp, "「下载模板」面板应已并入页头"
    ds = c.get("/datasheet").text
    assert 'class="statrow"' in ds and "已建档型号" in ds
    st = c.get("/admin/settings").text
    assert 'class="pagebar-meta"' in st
    assert 'id="settingsForm"' in st and 'form="settingsForm"' in st, "保存全部要能挂在页头"
    text = _css()
    for needle in (".formgrid {", ".source-form {", ".pane > .pagebar {", ".pane > .appfoot"):
        assert needle in text, f"ui.css 缺少 v1.13 规则 {needle!r}"
    shell = c.get("/news").text
    assert "scrollLeft += r.left - b.left" in shell, "窄屏要把当前导航滚进可视区"


def test_auth_and_state_pages_use_shell():
    """v1.13: 登录页、403 与错误页也套同一套外壳与卡片规范。"""
    anon = TestClient(app)
    anon.__enter__()
    login = anon.get("/login").text
    for needle in ('class="auth"', 'class="auth-aside"', 'auth-lead', 'authcard',
                   'id="themeSelect"', 'class="auth-points"'):
        assert needle in login, f"登录页缺少 {needle!r}"
    assert 'class="pagebar"' not in login, "未登录页不应有侧栏外壳"

    err = anon.get("/no-such-page", headers={"accept": "text/html"})
    assert err.status_code == 404, err.status_code
    page = err.text
    for needle in ('class="state-card"', 'state-code', "页面不存在", "状态码", "请求 ID",
                   'class="state-actions"'):
        assert needle in page, f"错误页缺少 {needle!r}"
    assert "shell-bare" in page, "未登录错误页要退成无侧栏外壳"

    forbidden = (ROOT / "backend/app/templates/forbidden.html").read_text(encoding="utf-8")
    for needle in ("state-card", "state-code", "没有权限执行这个操作", "需要权限"):
        assert needle in forbidden, f"403 模板缺少 {needle!r}"

    text = _css()
    for needle in (".auth {", ".authcard {", ".auth-points", ".statepage",
                   ".state-card", ".state-code", ".state-rows", ".state-actions",
                   ".shell-bare .statepage"):
        assert needle in text, f"ui.css 缺少状态页规则 {needle!r}"

def test_dashboard_v2_skin_tokens_and_surfaces():
    """v2: 深色侧栏 + 色相模块 + 分层卡片的驾驶舱皮肤（取代纯中性灰）。"""
    c = _boot()
    for path in ("/news", "/compare", "/products", "/admin/settings"):
        assert c.get(path).status_code == 200, path
    text = _css()
    for needle in (
        "--accent-grad:",
        "--side-bg:",
        "--hue-1:",
        "--hue-4:",
        "--hue-8:",
        "--hue-12:",
        "--stat-h:",
        "linear-gradient(180deg, var(--side-bg)",
        ".news-card",
        "th.prod-col",
        ".sidenav a.on",
        ".news-body::before",
    ):
        assert needle in text, f"ui.css 缺少 v2 皮肤 {needle!r}"
    assert "backdrop-filter" not in text, "v2 不用毛玻璃，避免掉帧"
