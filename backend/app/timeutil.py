"""时间显示：库里统一存 UTC，界面统一按部署时区渲染。

为什么单独成模块：数据库里所有时间都是 UTC（`models.utcnow()`），但模板里到处
`strftime` 直出 —— 于是 19:27 做的改动在变更日志里显示成 11:27。存 UTC 是对的，
错在「存了 UTC 却当本地时间打印」。

约定：
- 写入侧永远存 UTC，不改成 naive，也不改表结构；
- 读取侧只经这里转成本地时区再显示，展示格式由调用方给；
- 取不到 `TZ` 对应的时区数据时回落固定 +08:00（中国无夏令时，等价）。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone


def _resolve_tz():
    name = (os.getenv("TZ") or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # pragma: no cover - 缺 tzdata 的 Windows 环境
        return timezone(timedelta(hours=8))


APP_TZ = _resolve_tz()


def as_aware(value: datetime | None) -> datetime | None:
    """SQLite 读回来的时间是 naive 的，按既定约定视为 UTC。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def to_local(value: datetime | None) -> datetime | None:
    dt = as_aware(value)
    return dt.astimezone(APP_TZ) if dt else None


def fmt_local(value: datetime | None, pattern: str = "%Y-%m-%d %H:%M") -> str:
    """转本地时区后格式化；空值返回空串，模板里用 `or '—'` 兜底。"""
    dt = to_local(value)
    return dt.strftime(pattern) if dt else ""


def relative_time(value: datetime | None, *, now: datetime | None = None) -> str:
    """动态流发布时间：刚刚 / N分钟前 / N小时前 / 昨天 HH:MM / M月D日 / 跨年带年份。

    库里是 UTC，先转成本地时区再判断日历上的「昨天」；不足 24 小时仍按小时取整。
    时钟偏差导致的未来时间按「刚刚」处理，不向页面输出负数。now 可注入，便于测试。
    """
    dt = as_aware(value)
    if dt is None:
        return ""
    current = as_aware(now) if now is not None else datetime.now(timezone.utc)
    seconds = max(0, int((current - dt).total_seconds()))
    if seconds < 60:
        return "刚刚"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}分钟前"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}小时前"
    local = to_local(dt)
    current_local = to_local(current)
    assert local is not None and current_local is not None
    if local.date() == current_local.date() - timedelta(days=1):
        return f"昨天 {local.strftime('%H:%M')}"
    if local.year == current_local.year:
        return f"{local.month}月{local.day}日"
    return f"{local.year}年{local.month}月{local.day}日"


def iso_utc(value: datetime | None) -> str | None:
    """带 +00:00 的 ISO 串，供接口对外输出（客户端才不用猜时区）。"""
    dt = as_aware(value)
    return dt.isoformat() if dt else None
