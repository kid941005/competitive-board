"""pytest 全局约定：测试不依赖真实 DNS。

为什么需要这个：抓取链路会先把域名解析成 IP、再判断是不是公网
（app/egress.py 的 _resolve / _check_host）。CI runner 和不少沙箱环境没有
可用 DNS，而用例里的 https://example.com/… 这类地址会先死在解析上——
那是环境问题，不是被测代码的问题。这里默认把任意主机名解析成一个公网
地址，校验逻辑照常执行。

需要精确控制解析结果的用例（tests/test_egress.py 自己 monkeypatch
egress.socket.getaddrinfo）会覆盖本桩，不受影响。
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

# example.com 的历史公网地址：只当「像公网」的占位，测试不会真的去连它
_STUB_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def stub_offline_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        # IP 字面量（含 127.0.0.1 这类本地地址）本来就不走 DNS，交回真实实现，
        # 免得把「连本机代理」之类的用例改成连公网
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return real_getaddrinfo(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_STUB_ADDRESS, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
