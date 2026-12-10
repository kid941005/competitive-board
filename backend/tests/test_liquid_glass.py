"""液态玻璃样式层：链接顺序、令牌与组件覆盖必须真的存在。

为什么单开：视觉层没有 Python 行为可测，一旦 base.html 忘记引入、或新文件
被误清空，全站会静默退回旧样式，页面不会报错。这里钉住「引入了、内容在」。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="cib-glass-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import app
from fastapi.testclient import TestClient

ADMIN_PW = "AdminPass123"


def _boot() -> TestClient:
    client = TestClient(app)
    client.__enter__()
    r = client.post("/login", data={"username": "admin", "password": ADMIN_PW},
                    follow_redirects=False)
    assert r.status_code in (302, 303), r.status_code
    return client


def test_glass_layer_is_linked_after_app_css():
    c = _boot()
    html = c.get("/news").text
    app_pos = html.find("/static/app.css")
    glass_pos = html.find("/static/liquid-glass.css")
    assert app_pos >= 0 and glass_pos >= 0, "base.html 必须同时引入 app.css 与 liquid-glass.css"
    assert app_pos < glass_pos, "材质层必须排在 app.css 之后，才能覆盖设计令牌"
    assert "/static/glass.js" in html, "base.html 必须引入流畅模式脚本"
    assert "lg-distort" not in html and "lg-defs" not in html, (
        "v1.10 起不再内联 SVG 折射滤镜：feDisplacementMap 当 backdrop-filter 会在"
        "无 GPU 环境把滚动从 60fps 拖到 12fps，材质改由 Glisse 令牌 + blur/saturate 实现"
    )


def test_glass_css_contains_tokens_and_component_overrides():
    css = Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css"
    text = css.read_text(encoding="utf-8")
    for needle in (
        # 令牌层：替换 app.css 的设计令牌，组件只认这一套
        "--lg-glass:",
        "--lg-h-sm:",
        "--lg-r-xl:",
        "--lg-wall:",
        ":root[data-theme=\"dark\"]",
        "@media (prefers-color-scheme: dark)",
        # 材质层：固定壁纸层 + 统一的 blur/saturate 面板
        "body::before",
        "backdrop-filter: blur(var(--lg-blur))",
        # 组件层：胶囊导航、分段控件、iOS 开关、字段玻璃、圆角 chip
        ".mainnav a {",
        ".tabs {",
        ".switch input[type=\"checkbox\"]",
        ".chip {",
        "--lg-field-glass",
        # 时间线与表格的既有几何不能丢
        ".news-timeline {",
        ".news-day::before",
        "10px 70px",
        ".table-wrap.compare-table",
        ".panel + .panel",
        "grid-template-areas: \"meta input\" \"note input\"",
        ".userform > .ds-field",
        ".logfilters > .ds-field",
        # 可访问性与降级
        "prefers-reduced-motion",
        "prefers-reduced-transparency",
        "@supports not",
        # 响应式宽屏：导航单行
        "@media (max-width: 640px)",
        "@media (min-width: 1200px)",
        "@media (min-width: 1600px)",
        "flex-wrap: nowrap",
        "max-width: none",
        # v1.8.9 流畅模式必须保留
        "data-glass=\"lite\"",
        "--lg-lite-bg",
        "background-attachment: scroll",
    ):
        assert needle in text, f"liquid-glass.css 缺少 {needle!r}"
    assert "url(#lg-distort" not in text, "CSS 不应再引用 SVG 折射滤镜"
    assert len(text) > 20000, "材质层文件被误清空？"


def test_wide_nav_stays_single_line_without_absolute_placeholder():
    css = Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css"
    text = css.read_text(encoding="utf-8")
    start = text.find("@media (min-width: 1200px)")
    assert start >= 0
    block = text[start:text.find("@media (min-width: 1600px)", start)]
    assert "flex-wrap: nowrap" in block
    assert "flex: 1 1 auto" in block
    wide = text[text.find("@media (min-width: 1600px)"):]
    assert "position: absolute" not in wide
    assert "calc(50% - 540px)" not in wide
    assert "padding-left: 10px" in wide


def test_glass_script_is_served_and_handles_lite_mode():
    c = _boot()
    js = c.get("/static/glass.js").text
    for needle in (
        "cib-glass",
        "glassToggle",
        "WEBGL_debug_renderer_info",
        "swiftshader",
        "setAttribute(\"data-glass\"",
        "requestAnimationFrame",
    ):
        assert needle in js, f"glass.js 缺少 {needle!r}"
    assert "--lg-mx" not in js, "指针镜面高光已取消，脚本不应再写这些自定义属性"


def test_lite_mode_disables_every_backdrop_filter():
    css = Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css"
    text = css.read_text(encoding="utf-8")
    start = text.find(":root[data-glass=\"lite\"]")
    assert start >= 0
    lite = text[start:]
    assert "-webkit-backdrop-filter: none !important" in lite
    assert "backdrop-filter: none !important" in lite
    for sel in (".table-wrap", ".news-body", ".topbar", ".panel"):
        assert sel in lite, f"流畅模式必须覆盖 {sel}"


def test_reduced_transparency_falls_back_to_solid():
    css = Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css"
    text = css.read_text(encoding="utf-8")
    start = text.find("prefers-reduced-transparency")
    assert start >= 0
    block = text[start:start + 900]
    assert "backdrop-filter: none" in block
    assert "background-color: var(--lg-panel-solid)" in block
