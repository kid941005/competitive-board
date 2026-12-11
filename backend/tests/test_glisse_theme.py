"""glisse 材质层：引入顺序、令牌、材质公式与降级分支必须真的存在。

为什么单开：视觉层没有 Python 行为可测，一旦 base.html 忘记引入、或新文件
被误清空，全站会静默退回旧样式，页面不会报错。这里钉住「引入了、内容在」。

设计来源：https://github.com/0kzh/glisse（v1.0.2, MIT）的 src/styles.css 与
skills/glisse/{SKILL.md,theming.md,rules/*}。本项目是服务端渲染 + 原生 CSS，
移植的是令牌与材质公式，不引入 React 组件。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="cib-glisse-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import app
from fastapi.testclient import TestClient

ADMIN_PW = "AdminPass123"
CSS_PATH = Path(__file__).resolve().parent.parent / "app" / "static" / "glisse.css"


def _boot() -> TestClient:
    client = TestClient(app)
    client.__enter__()
    r = client.post("/login", data={"username": "admin", "password": ADMIN_PW},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.status_code
    return client


def _css() -> str:
    assert CSS_PATH.exists(), "材质层文件 glisse.css 不存在"
    return CSS_PATH.read_text(encoding="utf-8")


def test_glisse_layer_is_linked_after_app_css():
    c = _boot()
    html = c.get("/news").text
    app_pos = html.find("/static/app.css")
    glisse_pos = html.find("/static/glisse.css")
    assert app_pos >= 0 and glisse_pos >= 0, "base.html 必须同时引入 app.css 与 glisse.css"
    assert app_pos < glisse_pos, "材质层必须排在 app.css 之后，才能覆盖设计令牌"
    assert "/static/glass.js" in html, "base.html 必须引入流畅模式脚本"
    assert "liquid-glass.css" not in html, "旧材质层已被 glisse.css 取代"
    assert "lg-distort" not in html and "lg-defs" not in html, (
        "不再内联 SVG 折射滤镜：feDisplacementMap 当 backdrop-filter 会在"
        "无 GPU 环境把滚动从 60fps 拖到 12fps，材质改由 blur/brightness/saturate 实现"
    )


def test_tokens_cover_light_and_dark():
    text = _css()
    for needle in (
        # glisse 令牌：颜色 / 材质 / 控件尺寸 / 壁纸，light 与 dark 都要有
        "--lg-glass:",
        "--lg-surface:",
        "--lg-fill:",
        "--lg-field-glass:",
        "--lg-blur:",
        "--lg-control-sm:",
        "--lg-control-md:",
        "--lg-control-lg:",
        "--lg-wall-1:",
        "--lg-wall-2:",
        "--lg-wall-3:",
        "--lg-wall-base:",
        'data-theme="dark"',
        "@media (prefers-color-scheme: dark)",
        # 旧令牌映射：组件只认 app.css 的变量名，材质层负责把它们指到 glisse
        "--bg:",
        "--surface:",
        "--accent:",
    ):
        assert needle in text, f"glisse.css 缺少 {needle!r}"
    # 控件高度必须是 glisse 的 28/32/40 三档
    assert "28px" in text and "32px" in text and "40px" in text, "控件高度阶丢失"


def test_material_formula_and_components():
    text = _css()
    for needle in (
        # 壁纸：固定定位的极光层，玻璃必须背后有可采样内容
        "body::before",
        # 玻璃材质公式 = 半透明底 + 顶光渐变 + blur/brightness/saturate + inset 发丝
        "background-color: var(--lg-glass)",
        "backdrop-filter: blur(var(--lg-blur))",
        "saturate(var(--lg-saturate))",
        "inset 0 0 0 0.5px var(--lg-edge)",
        # 组件层
        ".mainnav a",
        ".mainnav a.on",
        ".tabs {",
        ".tab.on",
        '.switch input[type="checkbox"]',
        ".chip {",
        ".panel {",
        ".panel + .panel",
        ".matrix thead th",
        ".table-wrap.compare-table",
        # 市场消息：卡片浮在壁纸上，工具条独立成条
        ".news-timeline {",
        ".news-body",
        ".news-filters",
        ".panel:has(> .news-timeline)",
        # 表单与登录
        ".ds-input",
        ".logincard",
        # 可访问性
        ":focus-visible",
        "prefers-reduced-motion",
        "prefers-contrast",
    ):
        assert needle in text, f"glisse.css 缺少 {needle!r}"
    assert "url(#lg-distort" not in text, "CSS 不应再引用 SVG 折射滤镜"
    assert text.find("--lg-fill: #0088ff") >= 0, "浅色主色必须与 glisse 一致（#0088ff）"
    assert text.find("--lg-fill: #0091ff") >= 0, "深色主色必须与 glisse 一致（#0091ff）"
    assert len(text) > 25000, "材质层文件被误清空？"


def test_degraded_modes_keep_the_wallpaper():
    """降级只关模糊，不关壁纸：没有可采样的底色，所有玻璃会退化成白纸。"""
    text = _css()
    lite_at = text.find(':where([data-glass="lite"]) body::before')
    assert lite_at >= 0, "流畅模式必须覆盖 body::before"
    lite_rule = text[lite_at:lite_at + 300]
    assert "linear-gradient" not in lite_rule, "流畅模式不应把壁纸换成平渐变"
    assert "filter: saturate" in lite_rule, "流畅模式应只压低饱和度"

    rt_at = text.find("@media (prefers-reduced-transparency: reduce)")
    assert rt_at >= 0
    body_at = text.find("body::before", rt_at)
    assert body_at >= 0, "降低透明偏好也必须覆盖 body::before"
    assert "linear-gradient" not in text[body_at:body_at + 300], (
        "降低透明偏好不应把壁纸换成平渐变"
    )


def test_lite_mode_disables_every_backdrop_filter():
    text = _css()
    start = text.find(':where([data-glass="lite"]) :is(')
    assert start >= 0, "流畅模式必须有一组统一覆盖"
    tail = text[start:]
    assert "backdrop-filter: none" in tail, "流畅模式必须关掉 backdrop-filter"
    for sel in (".panel", ".table-wrap", ".news-body", ".mainnav", ".chip"):
        assert sel in tail, f"流畅模式必须覆盖 {sel}"
    # 降低透明偏好同理
    rt = text[text.find("@media (prefers-reduced-transparency: reduce)"):]
    assert "backdrop-filter: none" in rt


def test_glass_script_is_served_and_handles_lite_mode():
    c = _boot()
    js = c.get("/static/glass.js").text
    for needle in (
        "cib-glass",
        "glassToggle",
        "WEBGL_debug_renderer_info",
        "swiftshader",
        'setAttribute("data-glass"',
        "requestAnimationFrame",
    ):
        assert needle in js, f"glass.js 缺少 {needle!r}"
    assert "--lg-mx" not in js, "指针镜面高光已取消，脚本不应再写这些自定义属性"


def test_responsive_breakpoints_present():
    text = _css()
    for bp in ("@media (max-width: 640px)", "@media (max-width: 900px)",
               "@media (max-width: 1200px)"):
        assert bp in text, f"glisse.css 缺少断点 {bp!r}"
    # 窄屏不能出现固定像素宽撑破视口
    narrow = text[text.find("@media (max-width: 640px)"):]
    assert "min-width: 240px" not in narrow, "窄屏不应保留桌面字段最小宽度"
