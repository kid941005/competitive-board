"""抓取层护栏单测：解压体积、出站地址（SSRF）、XML 的 DTD/实体拒绝。

全部离线：DNS 打桩、opener 打桩，不碰网络。
"""

from __future__ import annotations

import gzip
import io
import ipaddress
import socket
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import egress, news_fetch
from app.egress import BLOCKED_MESSAGE
from app.news_fetch import (
    MAX_UNCOMPRESSED_BYTES,
    FeedError,
    decompress_body,
    fetch_feed,
    parse_feed,
)

PUBLIC = "93.184.216.34"

RSS_OK = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>t</title>
<item><title>hello</title><link>https://example.com/a</link><guid>1</guid></item>
</channel></rss>"""


def test_gzip_body_over_limit_is_rejected():
    payload = b"\0" * (MAX_UNCOMPRESSED_BYTES + 1024)
    bomb = gzip.compress(payload, compresslevel=9)
    assert len(bomb) < MAX_UNCOMPRESSED_BYTES // 10, "构造的压缩包应远小于解压上限"
    with pytest.raises(FeedError, match="解压后超过"):
        decompress_body(bomb, "gzip")


def test_gzip_body_within_limit_is_decoded():
    raw = b"<rss><channel><title>ok</title></channel></rss>" * 10
    assert decompress_body(gzip.compress(raw), "gzip") == raw


# ── 离线 DNS / opener 打桩 ─────────────────────────────────────────────────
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
    """默认谁都不解析；用例自己登记域名，绝不碰真实 DNS。"""
    monkeypatch.setattr(egress.socket, "getaddrinfo", _fake_getaddrinfo({}))


def _dns(monkeypatch, mapping: dict[str, list[str]]) -> None:
    monkeypatch.setattr(egress.socket, "getaddrinfo", _fake_getaddrinfo(mapping))


class FakeResponse:
    def __init__(self, *, status: int = 200, headers: dict | None = None, body: bytes = b""):
        self.status = status
        self.headers = dict(headers or {})
        self._body = body

    def read(self, n: int | None = None) -> bytes:
        return self._body if n is None or n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """按顺序吐出预置响应/异常，并记录真正发出去的 URL。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.seen: list[str] = []

    def open(self, request, timeout=None):
        self.seen.append(request.full_url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _redirect(url: str, location: str | None, code: int = 302) -> urllib.error.HTTPError:
    headers = {"Location": location} if location else {}
    return urllib.error.HTTPError(url, code, "Found", headers, io.BytesIO(b""))


def _patch_opener(monkeypatch, *responses) -> FakeOpener:
    """替掉 egress 内部建的 opener（必须是「不自动跟随重定向」的 handler）。"""
    opener = FakeOpener(*responses)

    def fake_build_opener(handler, *args, **kwargs):
        assert isinstance(handler, urllib.request.HTTPRedirectHandler)
        return opener

    monkeypatch.setattr(news_fetch.urllib.request, "build_opener", fake_build_opener)
    return opener


# ── 出站地址：内网一律拒绝，且不发请求 ─────────────────────────────────────
def test_fetch_feed_blocks_internal_ip_without_network():
    with pytest.raises(FeedError) as info:
        fetch_feed("http://169.254.169.254/latest/meta-data/")
    assert str(info.value) == BLOCKED_MESSAGE


def test_fetch_feed_blocks_hostname_resolving_to_private(monkeypatch):
    _dns(monkeypatch, {"intranet.example": ["10.1.2.3"]})
    with pytest.raises(FeedError) as info:
        fetch_feed("https://intranet.example/rss")
    assert str(info.value) == BLOCKED_MESSAGE


def test_fetch_feed_blocks_redirect_to_internal(monkeypatch):
    _dns(monkeypatch, {"feed.example": [PUBLIC]})
    opener = _patch_opener(
        monkeypatch,
        _redirect("https://feed.example/rss", "https://127.0.0.1:8080/admin"),
    )
    with pytest.raises(FeedError) as info:
        fetch_feed("https://feed.example/rss")
    assert str(info.value) == BLOCKED_MESSAGE
    assert opener.seen == ["https://feed.example/rss"], "内网那一跳不该发出去"


def test_fetch_feed_rejects_https_downgrade(monkeypatch):
    _dns(monkeypatch, {"feed.example": [PUBLIC], "second.example": [PUBLIC]})
    opener = _patch_opener(
        monkeypatch,
        _redirect("https://feed.example/rss", "http://second.example/rss"),
    )
    with pytest.raises(FeedError, match="降级"):
        fetch_feed("https://feed.example/rss")
    assert opener.seen == ["https://feed.example/rss"]


def test_fetch_feed_follows_public_redirect(monkeypatch):
    _dns(monkeypatch, {"feed.example": [PUBLIC], "cdn.example": [PUBLIC]})
    opener = _patch_opener(
        monkeypatch,
        _redirect("https://feed.example/rss", "https://cdn.example/feed.xml"),
        FakeResponse(headers={"Content-Type": "application/rss+xml"}, body=RSS_OK),
    )
    result = fetch_feed("https://feed.example/rss")
    assert result.status == 200
    assert result.body == RSS_OK
    assert [item.title for item in parse_feed(result.body)] == ["hello"]
    assert opener.seen == ["https://feed.example/rss", "https://cdn.example/feed.xml"]


# ── XML：DTD / 实体声明整篇拒绝（防 XXE） ─────────────────────────────────
def test_parse_feed_still_reads_normal_rss():
    items = parse_feed(RSS_OK)
    assert len(items) == 1
    assert items[0].title == "hello"
    assert items[0].url == "https://example.com/a"


def test_parse_feed_rejects_entity_declaration():
    body = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<rss version="2.0"><channel><item><title>&xxe;</title></item></channel></rss>'
    )
    with pytest.raises(FeedError, match="实体声明"):
        parse_feed(body)


def test_parse_feed_rejects_entity_after_long_comment():
    # 旧实现只看 body[:4096]：声明前垫一段长注释就落到窗口外了，这里必须仍被拒
    body = (
        b"<!--" + b"x" * 8000 + b"-->"
        b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<rss version="2.0"><channel><item><title>&xxe;</title></item></channel></rss>'
    )
    assert len(body) > 4096
    with pytest.raises(FeedError, match="实体声明"):
        parse_feed(body)


def test_parse_feed_rejects_external_doctype():
    body = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE rss SYSTEM "https://evil.example/x.dtd">'
        b'<rss version="2.0"><channel/></rss>'
    )
    with pytest.raises(FeedError, match="DTD 声明"):
        parse_feed(body)


def test_parse_feed_rejects_dtd_in_utf16():
    # UTF-16 下 "<!DOCTYPE" 的字节之间夹着 \x00，扫 bytes 会漏，必须先按 BOM 解码
    body = (
        '<?xml version="1.0" encoding="utf-16"?>'
        '<!DOCTYPE rss [<!ENTITY x "y">]><rss version="2.0"><channel/></rss>'
    ).encode("utf-16")
    with pytest.raises(FeedError, match="实体声明"):
        parse_feed(body)
