"""登录、登出、强制改密与首页跳转。"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session, select

from . import auth, clientinfo, config, settings_store, throttle
from .auth import COOKIE_NAME, P_VIEW, User
from .db import get_session
from .web_shared import _perm, _safe_next, templates

router = APIRouter()

# 用户不存在时也走一次哈希校验，避免通过响应时间枚举账号
_DUMMY_HASH = auth.hash_password("__nonexistent__")


def _login_response(
    request: Request,
    next_value: str,
    *,
    error: str | None = None,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"next": next_value, "error": error},
        status_code=status_code,
        headers=headers,
    )


def _same_origin(request: Request) -> bool:
    """登录表单的来源校验（登录 CSRF）。

    登录页没有会话，也就没有 CSRF 令牌可发；这里退一步比对 Origin / Referer 的
    主机是否就是本站。缺了这道校验，攻击者可以让受害者登录进**攻击者**的账号
    （浏览器照样带 Cookie），之后受害者做的每一件事都落在攻击者账号里。
    两个头都没有时放行：命令行、老浏览器本来就不带，挡它们没有收益。
    """
    host = request.headers.get("host", "")
    for header in ("origin", "referer"):
        raw = request.headers.get(header)
        if not raw:
            continue
        try:
            netloc = urlsplit(raw).netloc
        except ValueError:
            return False
        if netloc and netloc != host:
            return False
    return True


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = Query(default="/news")):
    return _login_response(request, _safe_next(next))


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(default="/news"),
    session: Session = Depends(get_session),
):
    name = username.strip()
    if not _same_origin(request):
        return _login_response(
            request, _safe_next(next), error="请求来源校验失败，请从本站登录页重新提交", status_code=403
        )

    # 真实客户端地址只在信任反向代理时才取转发头；否则只能拿到代理 IP。
    # shared=True 时 throttle 会跳过 IP 桶，只按「账号 + 全局」限流 —— 反代后面
    # 所有登录共用同一个 IP，按 IP 计数等于让任何人 20 次错密码锁死全站（P1-4）。
    client = clientinfo.client_ip(request)
    shared = clientinfo.is_shared_address(request)

    # 先看是否在退避窗口里：命中就直接回 429，连密码哈希都不算（省 CPU 也是防刷的一环）
    wait = throttle.check(client, name, shared=shared)
    if wait:
        return _login_response(
            request,
            _safe_next(next),
            error=f"尝试过于频繁，请 {wait} 秒后再试",
            status_code=429,
            headers={"Retry-After": str(wait)},
        )

    user = session.exec(select(User).where(User.username == name)).first()

    # 无论账号是否存在都做一次校验，抹平时间差
    ok = auth.verify_password(password, user.password_hash if user else _DUMMY_HASH)
    if user is None or not ok or not user.is_active:
        throttle.fail(client, name, shared=shared)
        return _login_response(
            request, _safe_next(next), error="账号或密码错误，或账号已停用", status_code=401
        )

    throttle.succeed(client, name, shared=shared)

    hours = int(settings_store.get_value(session, "security.session_hours"))
    token, _csrf = auth.create_session(session, user, hours, request.headers.get("user-agent"))
    session.commit()

    # 初始密码 / 管理员重置后的密码：先改密，改完才进业务页面
    target = "/account/password" if user.must_change_password else _safe_next(next)
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=hours * 3600,
        httponly=True,
        samesite="lax",
        secure=config.COOKIE_SECURE,
        path="/",
    )
    return response


@router.get("/account/password", response_class=HTMLResponse)
def password_page(request: Request, pair=Depends(_perm(P_VIEW))):
    user, session_row = pair
    return templates.TemplateResponse(
        request=request,
        name="change_password.html",
        context={
            "csrf": session_row.csrf,
            "error": None,
            "forced": bool(user.must_change_password),
        },
    )


@router.post("/account/password", response_class=HTMLResponse)
def password_submit(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    _csrf: None = Depends(auth.verify_csrf),
    pair=Depends(_perm(P_VIEW)),
    session: Session = Depends(get_session),
):
    user, current_session = pair

    def reject(message: str) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="change_password.html",
            context={
                "csrf": current_session.csrf,
                "error": message,
                "forced": bool(user.must_change_password),
            },
            status_code=400,
        )

    if not auth.verify_password(current_password, user.password_hash):
        return reject("当前密码不正确")
    if new_password != confirm_password:
        return reject("两次输入的新密码不一致")
    problem = auth.check_password_policy(new_password)
    if problem:
        return reject(problem)
    if auth.verify_password(new_password, user.password_hash):
        return reject("新密码不能与当前密码相同")

    user.password_hash = auth.hash_password(new_password)
    user.must_change_password = False
    session.add(user)
    # 改密后其它会话与名下 API 令牌一律作废，只保留当前这一个会话
    others = session.exec(select(auth.AuthSession).where(auth.AuthSession.user_id == user.id)).all()
    for row in others:
        if row.id != current_session.id:
            session.delete(row)
    auth.tokens.revoke_all_for_user(session, user.id)
    if user.created_by == "bootstrap":
        auth.clear_bootstrap_token()
    session.commit()
    return RedirectResponse("/news", status_code=303)


@router.post("/logout")
def logout(
    request: Request,
    _csrf: None = Depends(auth.verify_csrf),
    session: Session = Depends(get_session),
):
    auth.revoke_session(session, request.cookies.get(COOKIE_NAME, ""))
    session.commit()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


# ── 页面 ───────────────────────────────────────────────────────────────────


@router.get("/", include_in_schema=False)
def index(request: Request, pair=Depends(_perm(P_VIEW))) -> RedirectResponse:
    # 首页 = 市场消息：普通账号只有 data:view，落地就能看到友商动态
    return RedirectResponse(url="/news")
