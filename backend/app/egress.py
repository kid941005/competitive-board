"""出站请求的唯一入口：先判定「这个地址该不该访问」，再抓字节。

SSRF 的典型打法，是让服务端替攻击者去访问一个攻击者给的地址：

    http://169.254.169.254/latest/meta-data/     云主机元数据（临时凭据）
    http://127.0.0.1:8080/admin                  只监听回环的管理后台
    http://10.0.0.5:6379/                        内网数据库/缓存

看板里有两条「用户给链接、服务端去取」的通道：RSS 源地址和手工补录。
两条都从这里走，规则只写一份。三道闸：

1. **字面量**：只认 http/https、不带 userinfo；file:、ftp:、javascript: 一律拒。
2. **解析后**：把主机名解析成地址，**每一条**都必须是公网地址 —— 回环、私网、
   链路本地（含 169.254.169.254）、保留、组播、未指定一律拒绝；IPv4-mapped IPv6
   （::ffff:127.0.0.1）先还原成 IPv4 再判，否则会被 is_global 放过。
3. **重定向逐跳复验**：不交给 urllib 自动跟随（默认 handler 会一路跟到底，等于把
   第 2 步绕开），自己跟，最多 3 跳，每跳重新走 1、2；https 掉到 http 直接拒。

**已知取舍（本轮不修）**：校验用解析结果，但建连仍由 urllib 自己再解析一次主机名，
理论上存在 DNS rebinding 窗口（第一次返回公网、第二次返回内网）。彻底修要「按校验过
的 IP 建连 + 保留 Host/SNI」，代理和 HTTPS 都要特例，本轮先做「解析后阻断 + 每跳复验」，
把面收窄。别误以为已经防住 rebinding —— 要防，就得改建连方式。

**错误文案**：EgressError / EgressBlocked 的消息会原样进源的「状态」列、补录失败列表
和页面提示，所以里面**不带**被拒的内网地址、端口或解析结果 —— 否则消息本身就是
一个「这个内网地址存在 / 这个端口开着」的探测 oracle。细节只写日志。
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urljoin, urlsplit

log = logging.getLogger("cib.egress")

ALLOWED_SCHEMES = frozenset({"http", "https"})
MAX_REDIRECTS = 3
DEFAULT_TIMEOUT = 10.0
MAX_BYTES = 4 * 1024 * 1024
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
# 被拒时统一用这一句：不写地址、不写端口、不写原因，避免变成内网探测 oracle
BLOCKED_MESSAGE = "地址不允许访问"
_CHARSET = re.compile(r"""charset\s*=\s*["']?([\w.-]+)""", re.I)


class EgressError(RuntimeError):
    """出站请求失败。消息会展示给用户，不允许携带内网地址/端口等细节。"""


class EgressBlocked(EgressError):
    """地址被出站策略拒绝（SSRF 防护）。"""


# ── 地址判定 ────────────────────────────────────────────────────────────────
def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """只有「明确是公网」才放行；不认识的情况一律按拒绝处理（fail closed）。"""
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            # ::ffff:127.0.0.1 在 IPv6 视角下是「普通地址」，必须按 IPv4 规则重判
            return _is_public(mapped)
        if address.scope_id:  # fe80::1%eth0 这类带 zone 的地址只出现在本链路
            return False
    if (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        return False
    return address.is_global


def _literal_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _resolve(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """解析主机名。失败也抛 EgressBlocked：解析不了的域名同样不该被服务端去碰。"""
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        # 具体原因（DNS 服务器、超时）只进日志，不进用户可见文案
        log.warning("出站地址解析失败：%s", exc, extra={"event": "egress_resolve_failed"})
        raise EgressBlocked("无法解析链接地址") from None
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for row in rows:
        try:
            addresses.append(ipaddress.ip_address(row[4][0]))
        except (IndexError, ValueError):
            continue
    if not addresses:
        raise EgressBlocked("无法解析链接地址")
    return addresses


def _check_host(host: str, port: int) -> None:
    literal = _literal_address(host)
    if literal is not None:
        if not _is_public(literal):
            log.warning("出站地址是内网/保留地址，已拒绝", extra={"event": "egress_blocked"})
            raise EgressBlocked(BLOCKED_MESSAGE)
        return
    for address in _resolve(host, port):
        if not _is_public(address):
            log.warning("出站域名解析到内网/保留地址，已拒绝", extra={"event": "egress_blocked"})
            raise EgressBlocked(BLOCKED_MESSAGE)


def safe_outbound_url(url: str) -> str:
    """校验一条待抓取的外部地址；被拒抛 EgressBlocked，消息可直接给用户看。

    返回去掉首尾空白后的**原地址**，不做改写：这个值常被直接写进 <a href> 或
    Location，展示的地址必须与校验的是同一个字符串，否则「校验 A、跳转 B」。
    """
    text = (url or "").strip()
    if not text:
        raise EgressBlocked("链接地址为空")
    if any(ch.isspace() for ch in text):
        raise EgressBlocked("链接里有空格或换行，无法访问")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise EgressBlocked(BLOCKED_MESSAGE) from None
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise EgressBlocked("只支持 http(s) 链接")
    if parts.username is not None or parts.password is not None:
        # userinfo 既能把真正的主机藏到后面（http://good.com@evil/），也是塞凭据的老路
        raise EgressBlocked(BLOCKED_MESSAGE)
    host = (parts.hostname or "").strip()
    if not host:
        raise EgressBlocked(BLOCKED_MESSAGE)
    try:
        port = parts.port
    except ValueError:
        raise EgressBlocked(BLOCKED_MESSAGE) from None
    _check_host(host, port or (443 if scheme == "https" else 80))
    return text


# ── 抓取 ────────────────────────────────────────────────────────────────────
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """把 3xx 交回调用方，而不是自己跟到底。

    urllib 默认的 HTTPRedirectHandler 会连续跟随，且跟随过程中不再走任何校验 ——
    这正是「首跳是公网、第二跳是内网」的绕过口。这里让 redirect_request 返回 None，
    3xx 就变成 HTTPError 回到 fetch_bytes，由自己逐跳复验。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _ProxyNoRedirect(urllib.request.ProxyHandler, _NoRedirect):
    """一次构造里既走代理、又不自动跟随重定向（news.google.com 走代理时才用）。"""


def build_opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    """建一个「不跟随重定向」的 opener；给了代理就顺带走代理。"""
    if proxy:
        return urllib.request.build_opener(
            _ProxyNoRedirect({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener(_NoRedirect())


@dataclass(frozen=True)
class OutboundResponse:
    status: int
    url: str
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def not_modified(self) -> bool:
        return self.status == 304

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


def _header(headers, name: str) -> str | None:
    """同时兼容 urllib 的 email.Message（大小写不敏感）与普通 dict。"""
    if headers is None:
        return None
    for key in (name, name.lower(), name.title()):
        try:
            value = headers.get(key)
        except AttributeError:
            return None
        if value is not None:
            return str(value)
    return None


def _next_hop(current: str, location: str) -> str:
    """算出下一跳并复验。https → http 的降级直接拒（安全优先，宁可少跟一跳）。"""
    target = urljoin(current, location.strip())
    if urlsplit(current).scheme.lower() == "https" and urlsplit(target).scheme.lower() != "https":
        raise EgressBlocked("不允许从 https 降级到 http 的重定向")
    return safe_outbound_url(target)


def fetch_bytes(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_BYTES,
    headers: Mapping[str, str] | None = None,
    proxy: str | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> OutboundResponse:
    """抓一个外部地址并返回原始字节，全程按 safe_outbound_url 的规则走。

    与 urllib 默认行为的三点差别：
    - 不自动跟随重定向：3xx 由这里自己跟，每跳重新校验，最多 MAX_REDIRECTS 跳；
    - 响应体最多读 max_bytes + 1 字节，超了立刻报错，不等整包下载；
    - 失败消息中性（不含内网地址/端口），原因只写日志。

    opener 参数只给测试/特殊调用方注入用；正常路径由 url 与 proxy 决定。
    """
    current = safe_outbound_url(url)
    gateway = opener or build_opener(proxy)
    redirects = 0
    while True:
        request = urllib.request.Request(current, headers=dict(headers or {}))
        try:
            response_ctx = gateway.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            code = exc.code
            location = _header(exc.headers, "Location")
            exc.close()
            if code in REDIRECT_CODES:
                if not location:
                    raise EgressError("重定向缺少目标地址，已停止") from None
                redirects += 1
                if redirects > MAX_REDIRECTS:
                    raise EgressError("重定向次数过多，已停止") from None
                current = _next_hop(current, location)
                continue
            if code == 304:
                return OutboundResponse(status=304, url=current)
            raise EgressError(f"HTTP {code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            log.warning("出站请求失败：%s", exc, extra={"event": "egress_request_failed"})
            raise EgressError("网络请求失败或超时") from None
        with response_ctx as response:
            body = response.read(max_bytes + 1)
            status = int(getattr(response, "status", 200) or 200)
            response_headers = {
                str(key).lower(): str(value) for key, value in dict(response.headers or {}).items()
            }
        if len(body) > max_bytes:
            raise EgressError(f"响应超过 {max_bytes // (1024 * 1024)} MB，已跳过")
        if status in REDIRECT_CODES:
            # opener 若自己返回了 3xx（比如注入的假 opener），同样走逐跳校验
            location = response_headers.get("location")
            if not location:
                raise EgressError("重定向缺少目标地址，已停止")
            redirects += 1
            if redirects > MAX_REDIRECTS:
                raise EgressError("重定向次数过多，已停止")
            current = _next_hop(current, location)
            continue
        return OutboundResponse(status=status, url=current, body=body, headers=response_headers)


def header_charset(headers: Mapping[str, str] | None) -> str | None:
    """从 Content-Type 里取 charset；取不到返回 None，由调用方按 utf-8 兜底。"""
    value = (headers or {}).get("content-type")
    if not value:
        return None
    match = _CHARSET.search(value)
    return match.group(1) if match else None
