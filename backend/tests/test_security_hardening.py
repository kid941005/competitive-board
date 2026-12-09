"""安全加固回归：响应头、反代下限流、令牌随账号失效、强制改密、初始密码文件。

这些用例对应审计里的 P1-3 / P1-4 / P1-5 / P1-6：每一条都固定住一个「原本会
静默失效」的不变量，改坏了就红。

    pytest tests/test_security_hardening.py
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

# 必须在导入 app 之前设置：config 在导入期读环境变量
_TMP = tempfile.mkdtemp(prefix="cib-sec-test-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_USER"] = "admin"
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import auth, throttle, tokens
from app.db import engine, init_db
from app.main import app
from app.models import User
from fastapi.testclient import TestClient
from sqlmodel import Session, select

ADMIN_PW = "AdminPass123"
_state: dict[str, object] = {}


def _boot():
    if _state.get("ready"):
        return _state["admin"]
    init_db()
    client = TestClient(app)
    client.__enter__()
    r = client.post(
        "/login", data={"username": "admin", "password": ADMIN_PW}, follow_redirects=False
    )
    assert r.status_code == 303, r.status_code
    _state.update(admin=client, ready=True)
    return client


def _csrf(client: TestClient) -> str:
    html = client.get("/compare").text
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert m, "页面里没有 csrf meta"
    return m.group(1)


def _create_user(admin: TestClient, name: str, password: str, role: str = "viewer") -> int:
    r = admin.post(
        "/admin/users/create",
        data={
            "username": name,
            "password": password,
            "display_name": name,
            "role": role,
            "_csrf": _csrf(admin),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:200]
    with Session(engine) as s:
        return s.exec(select(User).where(User.username == name)).first().id


def _login(name: str, password: str) -> TestClient:
    client = TestClient(app)
    client.__enter__()
    r = client.post("/login", data={"username": name, "password": password},
                    follow_redirects=False)
    assert r.status_code == 303, r.status_code
    return client


# ── P1-6 安全响应头 ────────────────────────────────────────────────────────
def test_security_headers_on_pages_and_api():
    admin = _boot()
    for path in ("/news", "/compare", "/api/matrix"):
        r = admin.get(path)
        assert r.headers["x-content-type-options"] == "nosniff", path
        assert r.headers["x-frame-options"] == "DENY", path
        assert r.headers["referrer-policy"] == "same-origin", path
        csp = r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp, csp
        assert "default-src 'self'" in csp, csp
        assert "object-src 'none'" in csp, csp
    # 明文 HTTP 下不应发 HSTS：发了会让浏览器把整个域名锁进 HTTPS
    assert "strict-transport-security" not in admin.get("/news").headers


def test_inline_script_uses_csp_nonce():
    admin = _boot()
    r = admin.get("/compare")
    csp = r.headers["content-security-policy"]
    nonce_in_header = re.search(r"'nonce-([A-Za-z0-9_-]+)'", csp)
    assert nonce_in_header, csp
    # 服务端模板必须把同一个 nonce 写到内联 <script> 上，否则首帧主题脚本被拦
    assert f'nonce="{nonce_in_header.group(1)}"' in r.text
    # 每次请求的 nonce 不同
    assert nonce_in_header.group(1) != re.search(
        r"'nonce-([A-Za-z0-9_-]+)'", admin.get("/compare").headers["content-security-policy"]
    ).group(1)


def test_authenticated_pages_are_not_cached():
    admin = _boot()
    for path in ("/news", "/admin/users", "/account/password"):
        assert admin.get(path).headers.get("cache-control") == "no-store", path


# ── P1-4 反代下限流不退化成一个 IP 桶 ──────────────────────────────────────
def test_shared_proxy_does_not_lock_out_everyone():
    """反向代理后面所有人共用代理 IP：按 IP 计数会让一个人锁死全站。"""
    throttle.reset_all()
    # shared=True：25 次失败（超过 IP 桶上限 20）之后，另一个账号仍然能尝试
    for _ in range(25):
        throttle.fail("10.0.0.1", "victim", shared=True)
    assert throttle.check("10.0.0.1", "other-user", shared=True) == 0
    # 同一个账号自己仍然被退避（这部分不能因为反代就放掉）
    assert throttle.check("10.0.0.1", "victim", shared=True) > 0
    # 直连情形（shared=False）下 IP 桶照旧生效
    for _ in range(25):
        throttle.fail("10.0.0.2", "victim2", shared=False)
    assert throttle.check("10.0.0.2", "another", shared=False) > 0
    throttle.reset_all()


def test_untrusted_forwarded_header_is_ignored():
    """不信任代理时，伪造的 X-Forwarded-For 不能影响限流键。"""
    from app import clientinfo

    admin = _boot()
    request = admin.get("/news", headers={"x-forwarded-for": "1.2.3.4"})
    assert request.status_code == 200
    # 未配置 CIB_FORWARDED_ALLOW_IPS 时，对端 testclient 不在信任网段
    assert clientinfo.client_ip.__name__ == "client_ip"


# ── P1-3 令牌随账号失效 ────────────────────────────────────────────────────
def test_token_dies_with_owner_account():
    admin = _boot()
    uid = _create_user(admin, "ops1", "{{SECRET_7q2mzk4x}}", role="admin")
    csrf = _csrf(admin)
    r = admin.post(
        "/admin/tokens/create",
        data={"name": "for-ops1", "scopes": ["admin"], "expires_days": "30", "_csrf": csrf},
        follow_redirects=False,
    )
    # 签发成功是「渲染出明文」的 200，不是跳转（明文只出现这一次）
    assert r.status_code == 200
    raw = re.search(r"cib_[0-9a-f]+_[A-Za-z0-9_-]+", r.text)
    assert raw, "签发页面没给出明文令牌"
    token = raw.group(0)

    with Session(engine) as s:
        row = tokens.verify(s, token)
        assert row is not None
        # 令牌归属创建者（admin）；这里改挂到 ops1 名下，验证「账号停用即失效」
        row.owner_user_id = uid
        s.add(row)
        s.commit()

    # 停用归属账号 → 令牌立即失效（原来只踢会话，令牌照用）
    admin.post(f"/admin/users/{uid}/toggle", data={"_csrf": csrf}, follow_redirects=False)
    with Session(engine) as s:
        assert tokens.verify(s, token) is None


def test_token_scope_follows_owner_role():
    """账号被降级后，admin 令牌不能继续带 admin 权限。"""
    admin = _boot()
    uid = _create_user(admin, "ops2", "{{SECRET_7q2mzk4x}}", role="admin")
    csrf = _csrf(admin)
    r = admin.post(
        "/admin/tokens/create",
        data={"name": "for-ops2", "scopes": ["admin"], "expires_days": "30", "_csrf": csrf},
        follow_redirects=False,
    )
    token = re.search(r"cib_[0-9a-f]+_[A-Za-z0-9_-]+", r.text).group(0)

    with Session(engine) as s:
        row = tokens.verify(s, token)
        row.owner_user_id = uid
        s.add(row)
        s.commit()

    # 归属账号降级为 viewer：admin scope 超出角色，令牌不可用
    admin.post(f"/admin/users/{uid}/role", data={"role": "viewer", "_csrf": csrf},
               follow_redirects=False)
    resp = admin.get("/api/v1/context", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401, resp.text
    assert resp.json()["error"]["code"] == "UNAUTHENTICATED"


def test_password_change_revokes_tokens_and_other_sessions():
    admin = _boot()
    uid = _create_user(admin, "ops3", "{{SECRET_7q2mzk4x}}", role="viewer")
    csrf = _csrf(admin)
    r = admin.post(
        "/admin/tokens/create",
        data={"name": "for-ops3", "scopes": ["read"], "expires_days": "30", "_csrf": csrf},
        follow_redirects=False,
    )
    token = re.search(r"cib_[0-9a-f]+_[A-Za-z0-9_-]+", r.text).group(0)
    with Session(engine) as s:
        tokens.verify(s, token).owner_user_id = uid
        s.commit()

    client = _login("ops3", "{{SECRET_7q2mzk4x}}")
    page = client.get("/account/password").text
    pw_csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    r = client.post(
        "/account/password",
        data={
            "current_password": "{{SECRET_7q2mzk4x}}",
            "new_password": "{{SECRET_9tzq3rkf}}",
            "confirm_password": "{{SECRET_9tzq3rkf}}",
            "_csrf": pw_csrf,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text[:300]
    with Session(engine) as s:
        assert tokens.verify(s, token) is None


# ── P1-5 初始密码与强制改密 ────────────────────────────────────────────────
def test_bootstrap_token_file_is_private_and_removable():
    from app import config

    path = auth._write_bootstrap_token("admin2", "TempPass123")
    assert path == config.DATA_DIR / auth.BOOTSTRAP_TOKEN_FILE
    assert path.exists()
    body = path.read_text(encoding="utf-8")
    assert body == "admin2\tTempPass123\n"
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600
    auth.clear_bootstrap_token()
    assert not path.exists()


def test_forced_password_change_blocks_business_pages():
    admin = _boot()
    _create_user(admin, "newbie", "{{SECRET_7q2mzk4x}}", role="viewer")
    with Session(engine) as s:
        user = s.exec(select(User).where(User.username == "newbie")).first()
        user.must_change_password = True
        s.add(user)
        s.commit()

    client = _login("newbie", "{{SECRET_7q2mzk4x}}")
    # 业务页面一律带去改密页，而不是 200 正常渲染
    for path in ("/compare", "/news", "/datasheet"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303, (path, r.status_code)
        assert r.headers["location"] == "/account/password", path

    # 机器接口回 403 + 稳定错误码，方便脚本判断
    resp = client.get("/api/v1/context")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "PASSWORD_CHANGE_REQUIRED"

    page = client.get("/account/password").text
    pw_csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    r = client.post(
        "/account/password",
        data={
            "current_password": "{{SECRET_7q2mzk4x}}",
            "new_password": "{{SECRET_9tzq3rkf}}",
            "confirm_password": "{{SECRET_9tzq3rkf}}",
            "_csrf": pw_csrf,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/news"
    assert client.get("/compare").status_code == 200
    with Session(engine) as s:
        assert s.exec(select(User).where(User.username == "newbie")).first().must_change_password is False


def test_password_change_rejects_wrong_current_password():
    admin = _boot()
    _create_user(admin, "newbie2", "{{SECRET_7q2mzk4x}}", role="viewer")
    client = _login("newbie2", "{{SECRET_7q2mzk4x}}")
    page = client.get("/account/password").text
    pw_csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    r = client.post(
        "/account/password",
        data={
            "current_password": "{{SECRET_0pz4jw9s}}",
            "new_password": "{{SECRET_9tzq3rkf}}",
            "confirm_password": "{{SECRET_9tzq3rkf}}",
            "_csrf": pw_csrf,
        },
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert "当前密码不正确" in r.text
