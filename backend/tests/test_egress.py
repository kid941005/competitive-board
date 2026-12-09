"""出站地址校验（SSRF）与抓取护栏的回归测试：全程离线，DNS 一律打桩。

覆盖：scheme/ userinfo/ 内网字面量/ 域名解析到内网/ IPv4-mapped/ 不可解析、
重定向逐跳复验（最多 3 跳、https 降级）、体积截断、错误文案不泄露内网细节、
以及「原文跳转」与「RSS 源保存」两个接入点的行为。

只支持 pytest 跑法（用到 monkeypatch fixture）：
    pytest tests/test_egress.py
"""

from __future__ import annotations

import io
import ipaddress
import os
import socket
import sys
import tempfile
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

os.environ["CIB_DATA_DIR"] = tempfile.mkdtemp(prefix="cib-egress-")
os.environ["CIB_ADMIN_PASSWORD"] = "{{SECRET_e91atc4f}}"
os.environ.pop("DATABASE_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import egress, routes_news
from app.db import engine, init_db
from app.egress import (
    BLOCKED_MESSAGE,
    MAX_REDIRECTS,
    EgressBlocked,
    EgressError,
    fetch_bytes,
    header_charset,
    safe_outbound_url,
)
from app.main import app
from app.models import NewsItem, NewsSource
from fastapi.testclient import TestClient
from sqlmodel import Session

ADMIN_PW = "{{SECRET_e91atc4f}}"
PUBLIC = "93.184.216.34"
PUBLIC_2 = "8.8.8.8"


# ── 离线 DNS 打桩 ───────────────────────────────────────────────────────────
def _fake_getaddrinfo(mapping: dict[str, list[str]]):
    def fake(host, port, *args, **kwargs):
        if host not in mapping:
            raise OSError(f"离线打桩：未登记的主机名 {host}")
        rows = []
        for ip in mapping[host]:
            address = ipaddress.ip_address(ip)
            if address.version == 4:
                rows.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)))
            else:
                rows.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, port, 0, 0)))
        return rows

    return fake


@pytest.fixture(autouse=True)
def _offline_dns(monkeypatch):
    """默认谁都不解析；用例自己登记要放行的域名，绝不碰真实 DNS。"""
    monkeypatch.setattr(egress.socket, "getaddrinfo", _fake_getaddrinfo({}))


def _dns(monkeypatch, mapping: dict[str, list[str]]) -> None:
    monkeypatch.setattr(egress.socket, "getaddrinfo", _fake_getaddrinfo(mapping))


# ── 解析与校验 ──────────────────────────────────────────────────────────────
def test_public_url_passes_unchanged(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    url = "https://example.com/a?b=1#frag"
    # 返回原字符串：调用方会拿它拼 <a href>/Location，不能「校验 A、展示 B」
    assert safe_outbound_url(url) == url
    assert safe_outbound_url("http://example.com:80/") == "http://example.com:80/"


@pytest.mark.parametrize("url", ["", "   ", "\n"])
def test_empty_url_rejected(url):
    with pytest.raises(EgressBlocked, match="链接地址为空"):
        safe_outbound_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/a",
        "gopher://example.com/1",
        "javascript:alert(1)",
        "data:text/html,<b>x</b>",
        "ws://example.com/socket",
    ],
)
def test_scheme_whitelist(url):
    with pytest.raises(EgressBlocked, match="只支持 http"):
        safe_outbound_url(url)


def test_whitespace_inside_url_rejected():
    with pytest.raises(EgressBlocked, match="空格或换行"):
        safe_outbound_url("https://example.com/a b")


@pytest.mark.parametrize(
    "url",
    [
        "https://user@example.com/",
        "https://user:{{PASSWORD}}@example.com/",
        # 真正的主机在 @ 后面，朴素实现会把 example.com 当主机放过
        "https://example.com@127.0.0.1/admin",
    ],
)
def test_userinfo_rejected(monkeypatch, url):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    with pytest.raises(EgressBlocked) as info:
        safe_outbound_url(url)
    assert str(info.value) == BLOCKED_MESSAGE


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:8080/admin",
        "http://10.0.0.5/",
        "http://172.16.0.9/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/",
        "http://100.64.0.1/",
        "http://224.0.0.1/",
        "http://255.255.255.255/",
        "http://[::1]/",
        "http://[::]/",
        "http://[fe80::1]/",
        "http://[fd00::1]/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_literal_internal_addresses_rejected(url):
    with pytest.raises(EgressBlocked) as info:
        safe_outbound_url(url)
    assert str(info.value) == BLOCKED_MESSAGE


def test_hostname_resolving_to_loopback_rejected(monkeypatch):
    _dns(monkeypatch, {"localhost": ["127.0.0.1", "::1"]})
    with pytest.raises(EgressBlocked) as info:
        safe_outbound_url("http://localhost:8080/admin")
    assert str(info.value) == BLOCKED_MESSAGE


def test_hostname_with_any_internal_answer_rejected(monkeypatch):
    # 一条公网一条内网：不能因为「有一条像公网」就放行
    _dns(monkeypatch, {"rebind.example": [PUBLIC, "127.0.0.1"]})
    with pytest.raises(EgressBlocked) as info:
        safe_outbound_url("https://rebind.example/x")
    assert str(info.value) == BLOCKED_MESSAGE


def test_hostname_with_all_public_answers_allowed(monkeypatch):
    _dns(monkeypatch, {"multi.example": [PUBLIC, PUBLIC_2]})
    assert safe_outbound_url("https://multi.example/x") == "https://multi.example/x"


def test_ipv4_mapped_ipv6_unwrapped(monkeypatch):
    # 同一个公网地址，IPv4 放行、mapped 进 IPv6 也必须按 IPv4 规则判断
    _dns(monkeypatch, {"v4.example": [PUBLIC]})
    with pytest.raises(EgressBlocked):
        safe_outbound_url("http://[::ffff:127.0.0.1]/")
    assert safe_outbound_url("http://[::ffff:93.184.216.34]/") == "http://[::ffff:93.184.216.34]/"


def test_unresolvable_host_rejected(monkeypatch):
    with pytest.raises(EgressBlocked, match="无法解析链接地址"):
        safe_outbound_url("https://no-such-host.example/x")


@pytest.mark.parametrize(
    "url",
    ["http://2130706433/", "http://0x7f000001/", "http://0177.0.0.1/"],
)
def test_numeric_host_tricks_do_not_bypass(monkeypatch, url):
    # 十进制/十六进制/八进制写法的 127.0.0.1：解析交给 getaddrinfo，未知即拒
    with pytest.raises(EgressBlocked):
        safe_outbound_url(url)


def test_invalid_port_rejected():
    with pytest.raises(EgressBlocked) as info:
        safe_outbound_url("http://example.com:99999/")
    assert str(info.value) == BLOCKED_MESSAGE


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:6379/", "http://169.254.169.254/latest/meta-data/", "http://[::1]:5432/"],
)
def test_blocked_message_carries_no_internal_details(url):
    # 文案会进源的「状态」列和页面提示，不能变成内网探测 oracle
    with pytest.raises(EgressBlocked) as info:
        safe_outbound_url(url)
    message = str(info.value)
    assert message == BLOCKED_MESSAGE
    assert "127.0.0.1" not in message
    assert "169.254" not in message
    assert "6379" not in message and "5432" not in message


# ── fetch_bytes：抓取与逐跳复验 ─────────────────────────────────────────────
class FakeResponse:
    """够用的假响应：status/headers/read/上下文管理。"""

    def __init__(self, *, status: int = 200, headers: dict | None = None, body: bytes = b""):
        self.status = status
        self.headers = dict(headers or {})
        self._body = body
        self.read_n: int | None = None

    def read(self, n: int | None = None) -> bytes:
        self.read_n = n
        return self._body if n is None or n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """按顺序吐出预置响应/异常，并记录真正发出去的 URL 与超时。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.seen: list[str] = []
        self.timeouts: list[float | None] = []

    def open(self, request, timeout=None):
        self.seen.append(request.full_url)
        self.timeouts.append(timeout)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _redirect(url: str, location: str | None, code: int = 302) -> urllib.error.HTTPError:
    headers = {"Location": location} if location else {}
    return urllib.error.HTTPError(url, code, "Found", headers, io.BytesIO(b""))


def test_fetch_bytes_returns_body_headers_and_bounded_read(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    response = FakeResponse(
        headers={"Content-Type": "text/html; charset=gbk", "ETag": '"abc"'},
        body=b"<html>ok</html>",
    )
    opener = FakeOpener(response)
    result = fetch_bytes("https://example.com/page", opener=opener, timeout=3, max_bytes=1024)
    assert result.status == 200
    assert result.url == "https://example.com/page"
    assert result.body == b"<html>ok</html>"
    assert result.header("etag") == '"abc"'
    assert opener.seen == ["https://example.com/page"]
    assert opener.timeouts == [3]
    # 只读 max_bytes + 1：超限能立刻发现，不必等整包下载
    assert response.read_n == 1025


def test_fetch_bytes_blocks_redirect_to_internal(monkeypatch):
    _dns(monkeypatch, {"first.example": [PUBLIC]})
    opener = FakeOpener(
        _redirect("https://first.example/a", "https://127.0.0.1:8080/admin"),
        FakeResponse(body=b"not-fetched"),
    )
    with pytest.raises(EgressBlocked) as info:
        fetch_bytes("https://first.example/a", opener=opener)
    assert str(info.value) == BLOCKED_MESSAGE
    # 内网那一跳根本没发出去
    assert opener.seen == ["https://first.example/a"]


def test_fetch_bytes_revalidates_redirect_hostname(monkeypatch):
    _dns(monkeypatch, {"first.example": [PUBLIC], "localhost": ["127.0.0.1"]})
    opener = FakeOpener(_redirect("https://first.example/a", "https://localhost:9000/x"))
    with pytest.raises(EgressBlocked):
        fetch_bytes("https://first.example/a", opener=opener)
    assert opener.seen == ["https://first.example/a"]


def test_fetch_bytes_rejects_https_downgrade(monkeypatch):
    _dns(monkeypatch, {"first.example": [PUBLIC], "second.example": [PUBLIC]})
    opener = FakeOpener(_redirect("https://first.example/a", "http://second.example/b"))
    with pytest.raises(EgressBlocked, match="降级"):
        fetch_bytes("https://first.example/a", opener=opener)
    # 降级目标虽然是公网，也不跟：安全优先
    assert opener.seen == ["https://first.example/a"]


def test_fetch_bytes_follows_up_to_three_redirects(monkeypatch):
    _dns(monkeypatch, {f"h{i}.example": [PUBLIC] for i in range(1, 5)})
    opener = FakeOpener(
        _redirect("https://h1.example/a", "https://h2.example/b"),
        _redirect("https://h2.example/b", "https://h3.example/c"),
        _redirect("https://h3.example/c", "https://h4.example/d"),
        FakeResponse(body=b"done"),
    )
    result = fetch_bytes("https://h1.example/a", opener=opener)
    assert result.body == b"done"
    assert result.url == "https://h4.example/d"
    assert opener.seen == [
        "https://h1.example/a",
        "https://h2.example/b",
        "https://h3.example/c",
        "https://h4.example/d",
    ]


def test_fetch_bytes_stops_on_fourth_redirect(monkeypatch):
    _dns(monkeypatch, {f"h{i}.example": [PUBLIC] for i in range(1, 6)})
    opener = FakeOpener(
        _redirect("https://h1.example/a", "https://h2.example/b"),
        _redirect("https://h2.example/b", "https://h3.example/c"),
        _redirect("https://h3.example/c", "https://h4.example/d"),
        _redirect("https://h4.example/d", "https://h5.example/e"),
        FakeResponse(body=b"not-fetched"),
    )
    with pytest.raises(EgressError, match="重定向次数过多"):
        fetch_bytes("https://h1.example/a", opener=opener)
    assert MAX_REDIRECTS == 3
    assert opener.seen == [
        "https://h1.example/a",
        "https://h2.example/b",
        "https://h3.example/c",
        "https://h4.example/d",
    ]


def test_fetch_bytes_redirect_without_location(monkeypatch):
    _dns(monkeypatch, {"first.example": [PUBLIC]})
    opener = FakeOpener(_redirect("https://first.example/a", None))
    with pytest.raises(EgressError, match="重定向缺少目标地址"):
        fetch_bytes("https://first.example/a", opener=opener)


def test_fetch_bytes_follows_302_response_object(monkeypatch):
    # 注入的 opener 若直接返回 3xx（不抛 HTTPError），同样要走逐跳校验
    _dns(monkeypatch, {"first.example": [PUBLIC], "second.example": [PUBLIC]})
    opener = FakeOpener(
        FakeResponse(status=302, headers={"Location": "https://second.example/b"}),
        FakeResponse(body=b"second"),
    )
    result = fetch_bytes("https://first.example/a", opener=opener)
    assert result.body == b"second"
    assert result.url == "https://second.example/b"


def test_fetch_bytes_body_over_limit_rejected(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    opener = FakeOpener(FakeResponse(body=b"x" * 17))
    with pytest.raises(EgressError, match="响应超过"):
        fetch_bytes("https://example.com/x", opener=opener, max_bytes=16)


def test_fetch_bytes_http_error_is_neutral(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    opener = FakeOpener(urllib.error.HTTPError("https://example.com/x", 500, "err", {}, io.BytesIO(b"")))
    with pytest.raises(EgressError) as info:
        fetch_bytes("https://example.com/x", opener=opener)
    assert str(info.value) == "HTTP 500"
    assert "example.com" not in str(info.value)


def test_fetch_bytes_network_error_is_neutral(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    opener = FakeOpener(urllib.error.URLError("connection refused to 10.0.0.5:80"))
    with pytest.raises(EgressError) as info:
        fetch_bytes("https://example.com/x", opener=opener)
    assert str(info.value) == "网络请求失败或超时"
    assert "10.0.0.5" not in str(info.value)


def test_fetch_bytes_304_is_not_modified(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    opener = FakeOpener(urllib.error.HTTPError("https://example.com/x", 304, "same", {}, io.BytesIO(b"")))
    result = fetch_bytes("https://example.com/x", opener=opener)
    assert result.not_modified is True
    assert result.status == 304


def test_header_charset():
    assert header_charset({"content-type": "text/html; charset=GBK"}) == "GBK"
    assert header_charset({"content-type": 'application/xml; charset="utf-8"'}) == "utf-8"
    assert header_charset({"content-type": "text/html"}) is None
    assert header_charset(None) is None


# ── 接入点：「原文」跳转与 RSS 源保存 ───────────────────────────────────────
_SEQ = [0]


def _boot() -> TestClient:
    init_db()
    client = TestClient(app)
    client.__enter__()
    resp = client.post("/login", data={"username": "admin", "password": ADMIN_PW})
    assert resp.status_code in (200, 303)
    return client


def _new_item(*, url: str, real_url: str | None = None) -> int:
    _SEQ[0] += 1
    seq = _SEQ[0]
    with Session(engine) as session:
        source = NewsSource(
            name=f"出站测试源{seq}",
            url=f"https://example.com/feed/{seq}/",
            kind="rss",
            lang="zh",
        )
        session.add(source)
        session.commit()
        session.refresh(source)
        item = NewsItem(
            source_id=source.id,
            guid=f"egress-{seq}",
            url=url,
            real_url=real_url,
            title="出站测试",
            summary="摘要",
            lang="zh",
            published_at=datetime(2025, 11, 20, 8, 0, tzinfo=timezone.utc),
            dedupe_key=f"egress-{seq}",
        )
        session.add(item)
        session.commit()
        session.refresh(item)
        return item.id


def test_go_route_does_not_redirect_to_internal():
    client = _boot()
    item_id = _new_item(
        url="https://news.example/x",
        real_url="http://169.254.169.254/latest/meta-data/",
    )
    response = client.get(f"/news/item/{item_id}/go", follow_redirects=False)
    # 不回 302 到内网，而是回看板并给中性提示
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/news")
    assert "169.254.169.254" not in location
    assert "latest" not in location


def test_go_route_redirects_to_public(monkeypatch):
    _dns(monkeypatch, {"wallstreetcn.com": [PUBLIC]})
    client = _boot()
    real = "https://wallstreetcn.com/articles/3775491"
    item_id = _new_item(url="https://news.example/x", real_url=real)
    response = client.get(f"/news/item/{item_id}/go", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == real


def test_source_form_rejects_internal_url():
    data, error = routes_news._parse_form(
        None, name="某内网源", url="http://127.0.0.1:8080/rss", lang="zh", entity_id="", enabled=True
    )
    assert data is None
    assert error and "地址不允许访问" in error


def test_source_form_accepts_public_url(monkeypatch):
    _dns(monkeypatch, {"example.com": [PUBLIC]})
    data, error = routes_news._parse_form(
        None, name="某公网源", url="https://example.com/feed", lang="zh", entity_id="", enabled=True
    )
    assert error is None
    assert data and data["url"] == "https://example.com/feed"
