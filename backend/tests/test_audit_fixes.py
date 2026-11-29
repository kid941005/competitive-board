"""审计修复回归：把「看起来能用、其实没生效」的模板契约钉住。

这些断言不启动应用，只读模板/脚本源码，因此可以在任何测试进程里单独跑。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TPL = ROOT / "app" / "templates"
STATIC = ROOT / "app" / "static"


def test_import_form_has_csrf_fallback():
    """无 JS 时表单会原生提交，必须带隐藏 _csrf，否则 403。"""
    html = (TPL / "import.html").read_text(encoding="utf-8")
    assert 'name="_csrf"' in html
    assert 'action="/api/import"' in html


def test_compare_cells_are_keyboard_reachable():
    """来源弹层不能只靠鼠标：单元格可聚焦，Enter/Space 打开，关闭还焦点。"""
    html = (TPL / "compare.html").read_text(encoding="utf-8")
    assert 'scope="col"' in html
    assert 'scope="row"' in html
    assert 'tabindex="0"' in html
    assert 'role="button"' in html
    js = (STATIC / "compare.js").read_text(encoding="utf-8")
    assert '"Enter"' in js
    assert "closePopover(true)" in js
    assert "lastCell" in js


def test_theme_auto_is_css_driven():
    """auto 不能被 JS 解析成 light/dark，否则无 JS 深色用户永远浅色。"""
    base = (TPL / "base.html").read_text(encoding="utf-8")
    assert 'el.setAttribute("data-theme", pref)' in base
    js = (STATIC / "theme.js").read_text(encoding="utf-8")
    assert 'el.setAttribute("data-theme", pref)' in js
    assert "function resolve(" not in js


def test_product_edit_blocks_protocol_relative_url():
    """来源链接白名单要挡 //evil，不能只判断 startswith('/')。"""
    html = (TPL / "product_edit.html").read_text(encoding="utf-8")
    assert "startswith('//')" in html
