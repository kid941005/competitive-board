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
        ".feed {",
        ".feed-item {",
        ".feed-avatar {",
        ":focus-visible",
        "prefers-reduced-motion",
    ):
        assert needle in text, f"ui.css 缺少 {needle!r}"


def test_feed_column_matches_muse_motion_layout():
    """v1.15: 市场消息改为参考 muse.ai/feed 的单列动态信息流（谁发布了什么）。

    模板只平铺条目：左侧发布者首字头像，右侧标题+相对时间、完整正文、来源行、
    可选圆角配图与收藏/原文轻操作；筛选收紧为信息流上方常驻的一行，不再有统计卡、
    日期分组或弹层。样式核心参数与改版说明一致，全部走 feed-* 命名与语义令牌。
    """
    templates = ROOT / "backend/app/templates"
    news = (templates / "news.html").read_text(encoding="utf-8")
    card = (templates / "_news_card.html").read_text(encoding="utf-8")
    for needle in (
        '<div class="feed-page">',
        'class="filters feed-filters"',
        'id="newsWall"',
        'class="feed"',
        'data-cursor="{{ next_cursor }}"',
        'data-entity="{{ entity_id }}"',
        'data-source="{{ source_id }}"',
        'data-q="{{ keyword }}"',
        '{% for item in items %}{{ card(item) }}{% endfor %}',
        '<div class="feed-more" id="newsMore">',
        'id="newsMoreBtn"',
        'name="q"',
        'name="entity"',
        'name="source"',
        'class="btn sm feed-filter-submit">筛选</button>',
        'class="btn ghost sm feed-filter-clear" href="/news"',
    ):
        assert needle in news, f"news.html 缺少动态信息流结构 {needle!r}"
    for legacy in (
        "statrow", "news-day", "news-timeline", "news-filterbox", "news-filters",
        "data-last-day", "group[\"items\"]", "data-day-label",
    ):
        assert legacy not in news, f"news.html 仍保留旧统计/分组/弹层 {legacy!r}"

    for needle in (
        '<article class="feed-item" data-day="{{ item.day }}" data-lang="{{ item.lang }}">',
        '<div class="feed-avatar" aria-hidden="true">{{ item.avatar_text }}</div>',
        '<div class="feed-body">',
        'class="feed-title-row"',
        '<h3 class="feed-title">',
        '<time class="feed-time" datetime="{{ item.published_iso }}" title="{{ item.published_full }}">{{ item.published_rel }}</time>',
        '<p class="feed-text">{{ item.summary }}</p>',
        'class="feed-meta"',
        '{% if item.entity_name %}<b>{{ item.entity_name }}</b> · {% endif %}{% if item.category %}<span class="feed-category">{{ item.category }}</span> · {% endif %}{{ item.source_name }}',
        '{% if item.kicker %}<p class="feed-kicker">{{ item.kicker }}</p>{% endif %}',
        '{% if item.avatar_url %}',
        '<div class="feed-avatar feed-avatar-image" aria-hidden="true"><img src="{{ item.avatar_url }}" alt="" loading="lazy" referrerpolicy="no-referrer"><span class="feed-avatar-fallback">{% if item.avatar_icon %}<span class="feed-avatar-glyph">{{ item.avatar_icon }}</span>{% else %}{{ item.avatar_text }}{% endif %}</span></div>',
        '{% elif item.avatar_icon %}',
        '<div class="feed-avatar feed-avatar-icon" aria-hidden="true"><span class="feed-avatar-glyph">{{ item.avatar_icon }}</span></div>',
        '{% if item.image_url %}<a class="feed-img" href="{{ item.link or item.image_url }}" target="_blank" rel="noopener noreferrer">',
        '<img src="{{ item.image_url }}" alt="" loading="lazy" referrerpolicy="no-referrer">',
        '<div class="feed-actions">',
        '<button type="button" class="feed-act" data-fav="{{ item.id }}" aria-pressed="false">♡ 收藏</button>',
        '<a class="feed-act" href="{{ item.link }}" target="_blank" rel="noopener noreferrer">↗ 原文</a>',
    ):
        assert needle in card, f"动态卡片缺少 feed 结构/内容 {needle!r}"
    assert card.count("<img") == 2, "配图与头像图各一个条件 img（均有 if 守卫）"
    assert "|safe" not in card and "{{ item.summary |" not in card, "摘要必须保持纯文本转义"
    for legacy in (
        'class="news-', "item.published_ago", "item.source_mark", "news-body",
        "news-rail", "item.source_mark", "item.published_ago",
    ):
        assert legacy not in card, f"卡片仍带旧结构/字段 {legacy!r}"

    js = (STATIC / "news.js").read_text(encoding="utf-8")
    for needle in (
        "function formatRelative(iso, fallback)",
        "function refreshRelativeTimes(root)",
        'scope.querySelectorAll("time.feed-time")',
        "window.setInterval(function () { refreshRelativeTimes(wall); }, 60000);",
        "function appendCards(html)",
        'holder.querySelectorAll(".feed-item")',
        "wall.appendChild(fragment);",
        'fetch("/news/items?"',
        "IntersectionObserver",
        'rootMargin: "600px 0px"',
        "function syncFavorites(root)",
        'button.classList.toggle("is-favorited", on);',
        'window.localStorage.getItem(favoriteKey(id))',
        'window.localStorage.setItem(favoriteKey(id), "1")',
        'wall.addEventListener("click", function (event)',
        'wall.addEventListener("error", function (event)',
        "function hideBrokenImage(img)",
        'target.closest(".feed-img, .feed-avatar-image")',
        'img.closest(".feed-avatar-image")',
        'avatar.classList.add("is-fallback")',
        '"加载失败，请刷新页面重试（"',
    ):
        assert needle in js, f"news.js 缺少动态流行为 {needle!r}"
    for legacy in (
        "MIN_COL_WIDTH", "desiredColumns", "is-masonry", "ResizeObserver", "news-col",
        "openSection(", "currentBody", "is-collapsed", "data-day-label",
        "news-filterbox", "news-card", "news-ago", "querySelectorAll(\".news-",
    ):
        assert legacy not in js, f"news.js 仍保留旧瀑布流/时间线/弹层逻辑 {legacy!r}"

    text = _css()
    for needle in (
        ".feed {",
        "max-width: 720px;",
        "margin: 0 auto;",
        ".feed-item {",
        "display: flex;",
        "gap: 12px;",
        "padding: 18px 2px 22px;",
        "border-bottom: 1px solid var(--line);",
        ".feed-avatar {",
        "flex: 0 0 34px;",
        "border-radius: 50%;",
        ".feed-title {",
        "font-size: 16px;",
        "font-weight: 650;",
        "line-height: 1.45;",
        ".feed-time {",
        "font-size: 13px;",
        "white-space: nowrap;",
        ".feed-text {",
        "font-size: 15px;",
        "line-height: 1.65;",
        ".feed-meta {",
        "font-size: 12.5px;",
        ".feed-img img {",
        "max-height: 320px;",
        "object-fit: cover;",
        "border-radius: 16px;",
        ".feed-actions {",
        "gap: 26px;",
        "font-size: 13.5px;",
        ".feed-act {",
        ".feed-filters {",
        ".feed-avatar-image img {",
        ".feed-avatar-icon {",
        ".feed-avatar-glyph {",
        ".feed-kicker {",
        "object-fit: cover;",
        "border: 1px solid var(--line);",
    ):
        assert needle in text, f"ui.css 缺少新版动态信息流规则 {needle!r}"
    for legacy in (
        ".news-card", ".news-body", ".news-day", ".news-timeline", ".news-avatar",
        ".news-ago", ".news-filterbox", ".news-feed-page", ".news-wall",
        ".news-col {", "--news-gap:", "grid-template-columns: 44px minmax(0, 1fr);",
    ):
        assert legacy not in text, f"ui.css 仍保留已无引用的旧 news 样式 {legacy!r}"

    start = text.find(".feed-item {")
    block = text[start:text.index("}", start)]
    assert "border: 0;" not in block and "background: transparent;" in block, (
        f"动态条目应无卡片底色/外框，只用细线分隔：{block!r}"
    )
    start = text.find(".feed-text {")
    block = text[start:text.index("}", start)]
    assert "overflow: visible;" in block and "-webkit-line-clamp" not in block, (
        "动态流正文必须完整展示，不能按行截断"
    )


def test_feed_narrow_viewport_rules_and_semantic_tokens():
    """≤640px：信息流满宽、标题 15px、配图限高 240px；颜色只走语义令牌以自动跟随深浅色。"""
    text = _css()
    section = text[text.find("── 18.13"):]
    assert section, "ui.css 缺少 18.13 动态信息流章节"
    for token in (
        "var(--surface)", "var(--line)", "var(--text)", "var(--text-2)",
        "var(--text-3)", "var(--accent)", "var(--accent-soft)",
    ):
        assert token in section, f"feed 样式没有使用语义令牌 {token}"
    mobile = section[section.index("@media (max-width: 640px) {"):]
    for needle in (".feed-item {", ".feed-title {", "font-size: 15px;", ".feed-img img {", "max-height: 240px;", ".feed {", "max-width: none;"):
        assert needle in mobile, f"≤640px 缺少动态流适配规则 {needle!r}"
    desktop_filters = section[
        section.index(".feed-filters {"):section.index(".feed-filter-search {")
    ]
    assert "flex-wrap: nowrap;" in desktop_filters, "桌面筛选应收紧为一行"
    assert "flex-wrap: wrap;" in mobile, "窄屏筛选应允许折行避免溢出"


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
    """v1.12 页面头四段保持；v1.15 起市场消息不再显示四格统计带，统计组件改由消息源管理页守住。"""
    c = _boot()
    html = c.get("/news").text
    for needle in (
        'class="pagebar-main"',
        'class="pagebar-eyebrow"',
        'class="pagebar-title"',
        'class="pagebar-meta"',
        'class="pagebar-actions"',
        'class="usercard"',
        'class="iconbtn"',
        'class="sidefoot"',
    ):
        assert needle in html, f"页面头/用户区缺少 {needle!r}"
    assert 'class="statrow"' not in html, "市场消息页已去掉统计行，避免重复占位"
    stats = c.get("/admin/news").text
    for needle in ('class="statrow"', 'class="stat-label"', 'class="stat-value"'):
        assert needle in stats, f"其它页面仍应保留共享统计组件 {needle!r}"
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
        ".feed-item",
        "th.prod-col",
        ".sidenav a.on",
        ".feed-avatar",
    ):
        assert needle in text, f"ui.css 缺少 v2 皮肤 {needle!r}"
    assert "backdrop-filter" not in text, "v2 不用毛玻璃，避免掉帧"
