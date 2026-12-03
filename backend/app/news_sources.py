"""内置新闻源清单：空库时预置，用户可在「消息源管理」里增删改。

选源的三条标准（不满足就别往里加）：

1. **官方优先**。友商官网的新闻/产品公告是最权威的一手信息。
2. **必须真的能解析**。下面每条都在 2026-11-26 实抓验证过（状态 200 + 有条目）。
   宁可少一个源，也不要让用户第一次打开就看一排「失败」。
3. **宁缺毋滥**。行业媒体的通稿（EE Times / EDN / IT之家 这类）不进预置：
   它们每天几十条，会把友商消息挤出第一屏。需要时在「消息源管理」里自己加，
   已验证可用的地址见 README。

官网没有 feed 的友商（Frore Systems 是 Webflow 站、Bartels 官方站无新闻栏目），
用 Google News 的检索 RSS 兜底 —— 免费、无需 key、中英文都覆盖。

kind 只用于展示（rss / atom / rdf），真实格式由解析器按内容判定。
entity 写公司名，seed 时按 name / name_en 匹配现有档案，匹配不上就留空
（消息仍在时间线上，只是不归属任何公司）。
"""

from __future__ import annotations

from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

# Google News 检索 RSS。hl / gl / ceid 三个参数要一起改，否则语言和地区会错位。
GOOGLE_NEWS_ZH = "https://news.google.com/rss/search?q={query}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
GOOGLE_NEWS_EN = "https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"


def google_news(query: str, *, lang: str = "en") -> str:
    """按关键词生成 Google News 检索地址。加引号即精确短语，+ 即「且」。"""
    template = GOOGLE_NEWS_ZH if lang == "zh" else GOOGLE_NEWS_EN
    return template.format(query=quote_plus(query))


def normalize_source_name(name: str | None) -> str:
    """消息源名称的去重口径：忽略大小写、首尾和连续空白。"""
    return " ".join((name or "").split()).casefold()


_TRACKING_QUERY_KEYS = {
    "fbclid", "gclid", "yclid", "mc_cid", "mc_eid", "igshid", "spm",
}


def normalize_source_url(url: str | None) -> str:
    """消息源地址的去重口径。

    同一份 feed 常以 `.../feed`、`.../feed/`、带 utm 参数或大小写不同的形式被
    重复添加。这里统一按「小写 + 去首尾空白 + 去掉末尾斜杠 + 去掉 fragment +
    去掉跟踪参数 + query 排序」比较，避免列表里出现两条实际相同的源。
    """
    text = (url or "").strip().lower()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.scheme and not parts.netloc:
        return text.rstrip("/")
    path = parts.path.rstrip("/") or "/"
    query = sorted(
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.startswith("utm_") and key not in _TRACKING_QUERY_KEYS
    )
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query), ""))


BUILTIN_SOURCES: list[dict] = [
    # ── 友商官方源 ────────────────────────────────────────────────────────
    {
        "name": "村田制作所 · 官方新闻",
        # 注意是 /en-us/news/rssfeed，页面上 <link rel=alternate> 暴露的就是它；
        # /en-global/rss/news、/rss/news 都是 404（2026-11-26 实测）
        "url": "https://www.murata.com/en-us/news/rssfeed",
        "kind": "rss",
        "lang": "en",
        "entity": "Murata",
    },
    {
        "name": "xMEMS · 官方博客",
        "url": "https://xmems.com/feed/",
        "kind": "rss",
        "lang": "en",
        "entity": "xMEMS",
    },
    # ── 友商检索（官网无 feed 或只有英文源时补中文/补全量）──────────────
    {
        "name": "村田 · 中文检索",
        "url": google_news("村田 压电", lang="zh"),
        "kind": "rss",
        "lang": "zh",
        "entity": "Murata",
    },
    {
        "name": "Murata · 英文检索",
        "url": google_news('"Murata" piezoelectric'),
        "kind": "rss",
        "lang": "en",
        "entity": "Murata",
    },
    {
        "name": "xMEMS · 英文检索",
        "url": google_news("xMEMS"),
        "kind": "rss",
        "lang": "en",
        "entity": "xMEMS",
    },
    {
        "name": "Frore Systems · 英文检索",
        "url": google_news('"Frore Systems"'),
        "kind": "rss",
        "lang": "en",
        "entity": "Frore Systems",
    },
    {
        "name": "Bartels · 英文检索",
        "url": google_news('"Bartels Mikrotechnik"'),
        "kind": "rss",
        "lang": "en",
        "entity": "Bartels Mikrotechnik",
    },
    # ── 品类动态（不归属具体公司，用来接住行业里的新玩家）──────────────
    {
        "name": "压电泵 · 中文检索",
        "url": google_news("压电泵", lang="zh"),
        "kind": "rss",
        "lang": "zh",
    },
    {
        "name": "压电风扇 · 中文检索",
        "url": google_news("压电风扇", lang="zh"),
        "kind": "rss",
        "lang": "zh",
    },
    {
        "name": "微泵 · 中文检索",
        "url": google_news("微泵", lang="zh"),
        "kind": "rss",
        "lang": "zh",
    },
    {
        "name": "压电散热 · 英文检索",
        "url": google_news("piezoelectric cooling"),
        "kind": "rss",
        "lang": "en",
    },
]


def company_source(name: str, name_en: str | None, *, lang: str) -> dict | None:
    """把一家友商的公司名变成一条 Google News 检索源。

    英文用 name_en（没有就退回中文名），中文用 name；检索词加引号当精确短语，
    避免「Murata」这种短词把无关结果也捞进来。公司名本身就是用户要的关键词。
    """
    if lang == "en":
        term = (name_en or name or "").strip()
        suffix = "英文检索"
    else:
        term = (name or "").strip()
        suffix = "中文检索"
    if not term:
        return None
    return {
        "name": f"{term} · {suffix}",
        "url": google_news(f'"{term}"', lang=lang),
        "kind": "rss",
        "lang": lang,
    }
