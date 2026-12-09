"""客户端地址解析：把「TCP 对端」与「真实来源」分开。

为什么要单独一个模块：限流（throttle）与访问日志（logging_setup）都要这个值，
而它取决于唯一一个部署事实 —— 是否信任反向代理头。原实现两处各自读
request.client.host，在 README 推荐的「统一走反向代理」部署下，全员共享代理地址：
限流退化成一个桶（匿名者 20 次错密码锁死全站），日志也无法溯源到真实来源（P1-4）。

信任规则与 docker-entrypoint.sh 完全同源：只有 CIB_FORWARDED_ALLOW_IPS 非空，
且 TCP 对端落在其中某个网段时，才读取 X-Forwarded-For。默认不信任任何头 ——
伪造 X-Forwarded-For 因此只能影响自己的请求，无法冒充别人。
"""

from __future__ import annotations

import ipaddress

from fastapi import Request

from . import config


def trusted_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """解析 CIB_FORWARDED_ALLOW_IPS（逗号分隔的 IP 或 CIDR）。非法项直接忽略。

    忽略而不是抛错：这是启动期不可控的部署配置，配错一个字符就让整个服务起不来
    代价太大；忽略的结果是「不信任」，失败方向是安全的。
    """
    raw = config.FORWARDED_ALLOW_IPS
    nets = []
    for item in raw.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return nets


def _parse_ip(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address((value or "").strip()))
    except ValueError:
        return None


def peer_ip(request: Request) -> str | None:
    """TCP 对端地址。反代部署下这是代理地址，不是用户地址。"""
    return request.client.host if request.client else None


def is_trusted_peer(request: Request) -> bool:
    peer = peer_ip(request)
    if not peer:
        return False
    nets = trusted_networks()
    if not nets:
        return False
    addr = _parse_ip(peer)
    if addr is None:
        return False
    parsed = ipaddress.ip_address(addr)
    return any(parsed in net for net in nets)


def client_ip(request: Request) -> str | None:
    """尽力取真实客户端地址；取不到就退回 TCP 对端。"""
    peer = peer_ip(request)
    if not is_trusted_peer(request):
        return peer
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        # 取最左一个合法地址 = 最初发起者；代理链里越往右越接近代理本身
        for part in xff.split(","):
            found = _parse_ip(part)
            if found:
                return found
    real = _parse_ip(request.headers.get("x-real-ip", ""))
    return real or peer


def is_shared_address(request: Request) -> bool:
    """当前拿到的地址是否可能代表「不止一个用户」。

    拿不到真实地址（未配 CIB_FORWARDED_ALLOW_IPS、而对端是私有/回环地址）时返回 True：
    这种部署下的地址更可能是代理或网关，按它分桶限流会误伤全站。
    直连公网地址时返回 False，按 IP 限流是准确的。
    """
    peer = peer_ip(request)
    if not peer:
        return True
    if is_trusted_peer(request):
        return False
    addr = _parse_ip(peer)
    if addr is None:
        # TestClient 之类非 IP 的对端：当作共享地址，宁可不按它分桶
        return True
    return not ipaddress.ip_address(addr).is_global


def is_https(request: Request) -> bool:
    """是否处于 HTTPS 链路上（含反代终止 TLS 的情况）。"""
    if request.url.scheme == "https":
        return True
    if is_trusted_peer(request):
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return proto == "https"
    return False
