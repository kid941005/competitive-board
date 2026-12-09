"""安全响应头：把「浏览器侧」的最后一层防护统一加在这里。

原实现全仓没有一个安全头（CSP / X-Frame-Options / nosniff / Referrer-Policy / HSTS）：
页面可以被任意站点嵌进 iframe，而 CSRF 令牌就躺在这个页面里 —— 点击劫持不需要
偷令牌，诱导管理员在 iframe 里点「签发 admin 令牌」即可（P1-6）。

逐页加头必然漏，所以放在唯一的响应中间件里。CSP 的 script-src 用「每请求 nonce」：
base.html 里那段主题/玻璃层首帧脚本必须内联执行（拖到外部脚本会先闪一帧白底），
nonce 是让它合法又不必开 script-src 'unsafe-inline' 的唯一办法。
模板里写 nonce="{{ request.state.csp_nonce }}"。
"""

from __future__ import annotations

import secrets

from fastapi import Request

from .clientinfo import is_https

# style-src 必须留 'unsafe-inline'：模板里有大量 style="width: N%"，改造成 class
# 收益远小于风险；样式注入的危害面也远小于脚本注入。
_CSP = (
    "default-src 'self'; "
    "base-uri 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'nonce-{nonce}'; "
    "connect-src 'self'"
)

# 这些响应里带着会话态或一次性凭据，不能被中间缓存留住
_NO_STORE_PREFIXES = ("/api/", "/admin/", "/account/")
_NO_STORE_PATHS = ("/login", "/logout")


def _should_no_store(path: str, content_type: str) -> bool:
    if path.startswith("/static/"):
        return False
    if content_type.startswith("text/html"):
        return True
    return path in _NO_STORE_PATHS or path.startswith(_NO_STORE_PREFIXES)


def install(app) -> None:
    """安装安全响应头中间件（应在 include_router 之前调用）。"""

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        nonce = secrets.token_urlsafe(16)
        # 模板渲染内联脚本时要用同一个 nonce
        request.state.csp_nonce = nonce
        response = await call_next(request)
        headers = response.headers
        # setdefault：允许个别响应（如 CSP 报告、附件下载）自行覆盖
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "same-origin")
        headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"
        )
        headers.setdefault("Content-Security-Policy", _CSP.format(nonce=nonce))
        headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if is_https(request):
            headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if _should_no_store(request.url.path, headers.get("content-type", "").lower()):
            headers.setdefault("Cache-Control", "no-store")
        return response
