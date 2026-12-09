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
    assert app_pos < glass_pos, "液态玻璃层必须排在 app.css 之后，才能覆盖设计令牌"
    assert 'id="lg-distort"' in html and 'id="lg-distort-soft"' in html, "base.html 必须内联两个折射 SVG defs"
    assert "/static/glass.js" in html, "base.html 必须引入指针高光脚本"


def test_glass_css_contains_tokens_and_component_overrides():
    css = Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css"
    text = css.read_text(encoding="utf-8")
    for needle in (
        "--glass-bg:",
        ":root[data-theme=\"dark\"]",
        "--glass-blur:",
        ".news-body",
        ".logincard",
        "@supports not",
        "prefers-reduced-motion",
        "@media (max-width: 640px)",
        "@media (min-width: 1200px)",
        "max-width: none",
        ".news-timeline { width: 100%; max-width: none; margin: 0; }",
        ".news-day::before",
        "padding-left: 70px",
        ".userform > .ds-field",
        ".logfilters > .ds-field",
        "grid-template-areas: \"meta input\" \"note input\"",
        "@media (min-width: 1600px)",
        ".panel + .panel { margin-top: 20px; }",
        ".table-wrap { top: 84px; max-height: calc(100vh - 130px); }",
        ".table-wrap.compare-table { min-height: min(calc(100vh - 130px), 760px); }",
        "--lg-refract: url(#lg-distort)",
        "url(#lg-distort-soft)",
        "backdrop-filter: blur(var(--glass-blur)) saturate(180%)",
        "body:has(.topbar)::before",
        "backdrop-filter: url(#lg-distort) saturate(200%) brightness(1.05)",
        "backdrop-filter: url(#lg-distort-soft) saturate(190%)",
        "repeating-linear-gradient(104deg",
        "radial-gradient(260px circle at var(--lg-mx, 16%)",
        ".lg-defs",
    ):
        assert needle in text, f"liquid-glass.css 缺少 {needle}"
    assert len(text) > 4000, "液态玻璃层不应是空壳"


def test_wide_nav_stays_single_line_without_absolute_placeholder():
    """宽屏导航必须单行，不能再用绝对定位/固定占位宽度换行。

    回归：@media(min-width:1200px) 只改 flex 值却保留 flex-wrap:wrap，
    1280/1366 时「变更日志/系统设置」会掉到第二行；1600 档用
    position:absolute + brand max-width:calc(50% - 540px) 遮住问题。
    """
    css = Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css"
    text = css.read_text(encoding="utf-8")
    start = text.index("@media (min-width: 1200px) {")
    mid = text.index("@media (min-width: 1600px) {", start)
    end = text.index("@media (prefers-reduced-motion", mid)
    block1200 = text[start:mid]
    block1600 = text[mid:end]
    assert "flex-wrap: nowrap" in block1200, ">=1200px 导航必须禁止折行"
    assert "flex: 1 1 auto" in block1200, ">=1200px 导航应占满品牌与用户区之间的空间"
    assert "position: absolute" not in block1600, "超宽屏导航不应再用绝对定位占位"
    assert "calc(50% - 540px)" not in block1600, "品牌区不应保留固定占位宽度"
    assert "padding-left: 10px" in block1600, ">=1600px 应恢复较宽松的菜单内边距"


def test_glass_css_is_served():
    c = _boot()
    r = c.get("/static/liquid-glass.css")
    assert r.status_code == 200
    assert "--glass-bg:" in r.text
    assert ".topbar" in r.text
    assert "url(#lg-distort)" in r.text


def test_glass_script_is_served():
    c = _boot()
    r = c.get("/static/glass.js")
    assert r.status_code == 200
    assert "lg-mx" in r.text


def test_glass_performance_mode_is_wired():
    """流畅模式必须能从模板、CSS、脚本三处完整走通。

    回归背景：无 GPU/软件渲染时 60 个 backdrop-filter 面把 /news 滚动
    打到 12fps；data-glass="lite" 需要模板按钮、CSS 覆盖与 glass.js 的
    自动检测同时存在，缺一处就会静默退化成完整玻璃。
    """
    c = _boot()
    html = c.get("/news").text
    assert 'id="glassToggle"' in html, "顶栏必须提供流畅模式开关"
    assert "cib-glass" in html, "base.html 必须按已存偏好预设 data-glass"
    assert "glassToggle" in html

    css = (Path(__file__).resolve().parent.parent / "app" / "static" / "liquid-glass.css").read_text(encoding="utf-8")
    assert ':root[data-glass="lite"]' in css, "liquid-glass.css 缺少流畅模式选择器"
    assert "backdrop-filter: none !important" in css, "流畅模式必须关闭 backdrop-filter"
    assert "background-attachment: scroll !important" in css, "流畅模式必须取消固定背景"
    assert ".glass-toggle" in css, "缺少开关按钮样式"

    js = (Path(__file__).resolve().parent.parent / "app" / "static" / "glass.js").read_text(encoding="utf-8")
    for needle in (
        "cib-glass",
        "glassToggle",
        "WEBGL_debug_renderer_info",
        "swiftshader",
        "requestAnimationFrame",
    ):
        assert needle in js, f"glass.js 缺少 {needle}"


if __name__ == "__main__":
    failed = 0
    for fn in (
        test_glass_layer_is_linked_after_app_css,
        test_glass_css_contains_tokens_and_component_overrides,
        test_wide_nav_stays_single_line_without_absolute_placeholder,
        test_glass_css_is_served,
        test_glass_script_is_served,
        test_glass_performance_mode_is_wired,
    ):
        try:
            fn(); print(f"  PASS  {fn.__name__}")
        except Exception as exc:
            failed += 1; print(f"  FAIL  {fn.__name__}  {exc}")
    raise SystemExit(1 if failed else 0)
