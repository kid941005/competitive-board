"""抓取并解析 RSS / Atom / RDF。

为什么不用 feedparser / httpx：

- 生产镜像刻意只装必要依赖。这里只需要「拿字节」和「读标题/链接/摘要/时间」
  四件事，标准库的 urllib + xml.etree 足够，多一个包就多一条升级与漏洞面。
- 解析行为要可控。feedparser 会尽量把畸形源拼出来，而看板上宁可少一条，
  也不要错一条 —— 这里的选择是「解析不出就报错」，让源列表直接显示失败原因，
  而不是让时间线里混进半截数据。

安全：
- 抓取一律走 egress（只允许公网 http/https，重定向逐跳复验），见 fetch_feed；
- DTD / 实体声明一律拒绝（见 _reject_dtd）。标准库的 ElementTree 对 XXE 与实体
  膨胀没有开关，只能自己挡；扫描必须覆盖**整篇** —— 只看开头几 KB 时，在声明前
  垫一段注释就能绕过。合法的新闻源不需要 DTD，宁可拒。

测试通过 refresh_source(fetch=...) 注入假抓取，不碰网络。
"""

from __future__ import annotations

import codecs
import hashlib
import re
import unicodedata
import urllib.request  # noqa: F401  测试经 app.news_fetch.urllib.request 取属性打桩 opener
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

try:  # 装了 defusedxml 就优先用它的解析入口；生产镜像没装则走标准库 + 全文扫描
    from defusedxml.ElementTree import fromstring as _defused_fromstring
except ImportError:  # pragma: no cover - 取决于运行环境是否装了可选包
    _defused_fromstring = None

from .egress import EgressError, fetch_bytes
from .sanitize import safe_url

USER_AGENT = "CompetitiveBoard/1.1 (+https://github.com/kid941005/competitive-board)"
DEFAULT_TIMEOUT = 10.0
MAX_BYTES = 4 * 1024 * 1024
# 压缩包可以很小、解开却极大（gzip 炸弹）。解压时也必须设上限，否则一次抓取就能吃光内存。
MAX_UNCOMPRESSED_BYTES = MAX_BYTES * 4
MAX_ITEMS = 200
TITLE_LIMIT = 300
SUMMARY_LIMIT = 400
# 只用来认「同一篇稿子」：去掉 utm_* 这类投放参数，否则同一个链接会被当成两条。
TRACKING_KEYS = frozenset({"fbclid", "gclid", "yclid", "msclkid"})
# 标题归一化时抹掉的零宽字符：不同媒体转码时常混进这些不可见字符。
_ZERO_WIDTH = str.maketrans("", "", "\u200b\u200c\u200d\u2060\ufeff")
# 同一篇稿子的标题常多一个股票代码：欧菲光(002456.SZ) / 欧菲光。
# 只从去重键里去掉，不改展示标题。
_STOCK_CODE = re.compile(r"[（(]\d{6}(?:\.[A-Za-z]{2,4})?[)）]")


class FeedError(RuntimeError):
    """抓取或解析失败。消息会原样进新闻源的「状态」列，所以要写得让人能照着查。"""


@dataclass(frozen=True)
class FetchResult:
    status: int
    body: bytes = b""
    etag: str | None = None
    last_modified: str | None = None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


@dataclass(frozen=True)
class FeedItem:
    title: str
    url: str | None
    guid: str
    summary: str | None
    published_at: datetime | None


# ── 网络 ────────────────────────────────────────────────────────────────────
def fetch_feed(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_BYTES,
    etag: str | None = None,
    last_modified: str | None = None,
    proxy: str | None = None,
) -> FetchResult:
    """取一个源。304 原样返回（body 为空），由调用方决定「没更新」怎么记。

    抓取走 egress.fetch_bytes：内网地址在解析后就被挡下，重定向逐跳复验，
    因此这里只会拿到公网 http(s) 的字节。
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": (
            "application/rss+xml, application/atom+xml, application/xml;q=0.9, "
            "text/xml;q=0.8, */*;q=0.5"
        ),
        "Accept-Encoding": "gzip",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    try:
        # 地址校验、逐跳重定向复验、体积截断、超时都在 egress 里统一做。
        # 代理只由调用方按目标站点决定（目前只给 news.google.com 用），
        # 这里不读全局配置，避免把国内官方源也送进代理。
        response = fetch_bytes(
            url,
            timeout=timeout,
            max_bytes=max_bytes,
            headers=headers,
            proxy=proxy,
        )
    except EgressError as exc:
        # egress 抛的是中性文案（不含内网地址/端口），可直接进「状态」列
        raise FeedError(str(exc)) from exc
    if response.status == 304:
        return FetchResult(304, etag=etag, last_modified=last_modified)
    return FetchResult(
        status=response.status,
        body=decompress_body(response.body, response.header("content-encoding")),
        etag=response.header("etag"),
        last_modified=response.header("last-modified"),
    )


def decompress_body(body: bytes, encoding: str | None) -> bytes:
    """按 Content-Encoding 解压，并给解压后的体积设上限（防 gzip 炸弹）。

    news_link 解析 Google 文章页时也复用这里，保证两条网络通道口径一致。
    """
    name = (encoding or "").lower()
    if "gzip" not in name and "deflate" not in name:
        return body
    try:
        decoder = (
            zlib.decompressobj(16 + zlib.MAX_WBITS)
            if "gzip" in name
            else zlib.decompressobj()
        )
        out = decoder.decompress(body, MAX_UNCOMPRESSED_BYTES + 1)
        # unconsumed_tail 非空说明还有输入没解，已经到上限了
        if len(out) > MAX_UNCOMPRESSED_BYTES or decoder.unconsumed_tail:
            raise FeedError(
                f"解压后超过 {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB，已跳过"
            )
        out += decoder.flush()
    except (OSError, zlib.error) as exc:
        raise FeedError("响应解压失败") from exc
    if len(out) > MAX_UNCOMPRESSED_BYTES:
        raise FeedError(
            f"解压后超过 {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB，已跳过"
        )
    return out


# ── XML 安全 ────────────────────────────────────────────────────────────────
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def _decode_for_scan(body: bytes) -> str:
    """把整篇字节解成文本再扫。

    UTF-16/32 的 XML 里 "<!DOCTYPE" 的字节之间夹着 \x00，直接对 bytes 做 lower()
    找不到；扫描前必须先按 BOM 解码，否则换个编码就成了绕过口。
    """
    for bom, encoding in _BOMS:
        if body.startswith(bom):
            try:
                return body.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                break
    # 非 UTF-8 的源（GBK 等）里 DTD 标记仍是 ASCII 字节，replace 解码不影响判别
    return body.decode("utf-8", errors="replace")


def _reject_dtd(body: bytes) -> None:
    """整篇扫描 DTD / 实体声明，命中就拒绝解析。

    早先只看 body[:4096]：在真正的声明前垫一段长注释，声明就落到窗口之外，
    ElementTree 照样解析、照样展开实体。窗口式检查本质可绕过，所以扫全文；
    源本身已被 MAX_BYTES 与解压上限封住（4 MB / 16 MB），扫一遍的代价可忽略。
    """
    lowered = _decode_for_scan(body).lower()
    if "<!entity" in lowered:
        raise FeedError("源里带实体声明，为防 XXE 已拒绝解析")
    if "<!doctype" in lowered:
        raise FeedError("源里带 DTD 声明，为防 XXE 已拒绝解析")


def _parse_xml(body: bytes) -> ElementTree.Element:
    """有 defusedxml 就用它的入口（防护更彻底），否则标准库 + 上面的全文扫描兜底。"""
    if _defused_fromstring is not None:
        return _defused_fromstring(body)
    return ElementTree.fromstring(body)


# ── 解析 ────────────────────────────────────────────────────────────────────
def parse_feed(body: bytes, *, base_url: str = "") -> list[FeedItem]:
    """把 RSS 2.0 / Atom / RSS 1.0（RDF）解析成统一结构。

    三种格式的条目元素分别是 item / entry / item，字段名不同但语义一致，
    所以按「本地名」匹配，一套逻辑覆盖三种，不写三份分支。
    """
    if not body.strip():
        raise FeedError("响应为空")
    _reject_dtd(body)
    try:
        root = _parse_xml(body)
    except ElementTree.ParseError as exc:
        raise FeedError(f"不是合法的 XML：{exc}") from exc
    except ValueError as exc:
        # defusedxml 装了就优先用它，它的 DTD/实体拦截抛 DefusedXmlException(ValueError)
        raise FeedError("源里带 DTD / 实体声明，为防 XXE 已拒绝解析") from exc

    items: list[FeedItem] = []
    for entry in root.iter():
        if _local(entry.tag) not in ("item", "entry"):
            continue
        item = _parse_entry(entry, base_url)
        if item is not None:
            items.append(item)
        if len(items) >= MAX_ITEMS:
            break
    return items


def _parse_entry(entry: ElementTree.Element, base_url: str) -> FeedItem | None:
    fields = _child_map(entry)
    title = clean_text(_text(_first(fields, "title")), TITLE_LIMIT)
    summary = clean_text(
        _text(_first(fields, "description"))
        or _text(_first(fields, "summary"))
        or _text(_first(fields, "encoded"))
        or _text(_first(fields, "content")),
        SUMMARY_LIMIT,
    )
    if not title:
        # 没有标题的条目用摘要开头兜底；两样都没有就丢掉，不值得进时间线
        if not summary:
            return None
        title = summary[:60]

    link = _entry_link(fields)
    if link and base_url and not link.lower().startswith(("http://", "https://")):
        link = urljoin(base_url, link)
    url = safe_url(link) if link else None
    if url and not url.startswith(("http://", "https://")):
        # 站内相对路径对「外部新闻链接」没有意义（会指向本看板），当作没有
        url = None

    published: datetime | None = None
    for key in ("pubdate", "published", "date", "updated", "created"):
        published = parse_datetime(_text(_first(fields, key)))
        if published is not None:
            break

    guid = clean_text(_text(_first(fields, "guid")) or _text(_first(fields, "id")), 200)
    return FeedItem(
        title=title,
        url=url,
        guid=guid or (url or ""),
        summary=summary or None,
        published_at=published,
    )


def _child_map(entry: ElementTree.Element) -> dict[str, list[ElementTree.Element]]:
    """子元素按本地名分组。同名多次出现的（如 Atom 的多个 <link>）要全留着。"""
    out: dict[str, list[ElementTree.Element]] = {}
    for child in entry:
        out.setdefault(_local(child.tag), []).append(child)
    return out


def _first(fields: dict[str, list[ElementTree.Element]], name: str) -> ElementTree.Element | None:
    values = fields.get(name)
    return values[0] if values else None


def _local(tag: str) -> str:
    """去掉 {namespace} 前缀并小写：dc:date、<date>、{http://purl.org/dc/...}date 都归一。"""
    return str(tag).rsplit("}", 1)[-1].lower()


def _text(element: ElementTree.Element | None) -> str:
    if element is None:
        return ""
    return "".join(element.itertext()).strip()


def _entry_link(fields: dict[str, list[ElementTree.Element]]) -> str:
    """Atom 用 <link href>（可能多个 rel），RSS 用 <link> 文本。"""
    for element in fields.get("link", []):
        href = (element.get("href") or "").strip()
        rel = (element.get("rel") or "alternate").strip().lower()
        if href and rel == "alternate":
            return href
    return _text(_first(fields, "link"))


class _TextOnly(HTMLParser):
    """只收正文、丢掉标签。convert_charrefs 顺手把 &amp; 这类实体解回来。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def clean_text(raw: str | None, limit: int) -> str:
    """摘要里常常是整段 HTML，进库前去掉标签并压掉多余空白。"""
    text = (raw or "").strip()
    if not text:
        return ""
    parser = _TextOnly()
    try:
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    except Exception:  # 畸形 HTML 不该让整条源失败，退回原文
        pass
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def parse_datetime(raw: str | None) -> datetime | None:
    """RSS 用 RFC 822，Atom 用 ISO 8601；两种都试，取不到就返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    value: datetime | None = None
    try:
        value = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        value = None
    if value is None:
        candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            value = datetime.fromisoformat(candidate)
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ── 去重键 ──────────────────────────────────────────────────────────────────
def normalize_url(url: str) -> str:
    """认「同一篇稿子」用的规范化链接：忽略协议/域名大小写、末尾斜杠、投放参数、锚点。"""
    parts = urlsplit(url.strip())
    query = "&".join(
        f"{key}={value}"
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_KEYS
    )
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/") or "/", query, "")
    )


def dedupe_key(url: str | None, source_id: int, guid: str) -> str:
    """有链接就按链接认（跨源合并同一篇稿子），没有链接才退到「源 + guid」。"""
    basis = normalize_url(url) if url else f"src:{source_id}|{guid}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


def is_google_news(url: str | None) -> bool:
    """是不是 Google News 的文章跳转链接。

    Google News RSS 的 <link> 是 news.google.com/rss/articles/... 的跳转页。
    同一篇稿子反复被收录时会拿到不同跳转地址，所以去重不能只看链接。
    """
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        host == "news.google.com" or host.endswith(".news.google.com")
    ) and "/articles/" in parts.path


def normalize_title(title: str) -> str:
    """标题归一化：全半角、大小写、零宽字符、股票代码和所有空白都抹平。

    空白全去掉而不是折叠成一个：中文标题里的「华为 Mate 90」和「华为Mate 90」
    在视觉上是同一条，只折叠空格仍会得到两个键。
    """
    text = unicodedata.normalize("NFKC", title or "")
    text = text.translate(_ZERO_WIDTH)
    text = _STOCK_CODE.sub("", text)
    return "".join(text.casefold().split())


def title_key(title: str) -> str:
    """内容型去重键：同一篇稿子无论从哪个源进来，只留一条。

    链接会变（Google News 跳转页、媒体改版、同一篇文章的多个入口），标题不会。
    标题为空时返回空串，调用方退回链接键。
    """
    normalized = normalize_title(title)
    if not normalized:
        return ""
    return hashlib.sha1(("news-title:" + normalized).encode("utf-8")).hexdigest()


def dedupe_key_for(
    url: str | None, source_id: int, guid: str, title: str | None = None
) -> str:
    """有标题就用标题键，没有标题才退回链接/源 + guid。

    标题去重必须覆盖所有源，不只 Google News：官方 RSS 与 Google 检索会同时
    收录同一篇稿子，只按链接去重时两边各留一条，时间线上仍是重复。
    """
    if title:
        key = title_key(title)
        if key:
            return key
    return dedupe_key(url, source_id, guid)
