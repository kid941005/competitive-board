"""登录失败限速（F-13）。

pbkdf2 24 万次迭代只能把单次尝试拖到 ~100ms —— 挡不住「慢一点但一直试」的
账号枚举。这里用三个桶：

- **账号桶**（IP + 账号）：失败 5 次后指数退避（30s 起，封顶 15 分钟），登录成功即清零。
  这是主防线，任何部署下都生效。
- **IP 总量桶**：同一来源换着账号名扫。**只在地址可信时启用** —— 反代部署下
  request.client.host 是代理地址，按它计数等于给攻击者一个「20 次错密码锁死全站」的
  开关（P1-4）；那种情况改由全局突发桶兜底。
- **全局突发桶**：不论来源，60 秒内失败次数超过 120 时统一退避 30 秒。它只做速率
  上限（约 2 次/秒），不做长期封锁，因此不会变成新的全站 DoS 开关。

为什么放内存：这是「几台机器、单进程（--workers 1）」的内网部署，重启一次就清空
完全可接受；落库反而要给认证路径加写操作。代价写清楚：**多副本部署时每个副本各算各的**，
要跨副本生效得换 Redis，deploy/ 里那个 Redis 就是给这种情况准备的。

不按「只按账号」限速：那等于给攻击者一个「把管理员账号锁死」的开关。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

# 连续失败多少次开始退避
MAX_FAILURES = 5
# 第一次退避的秒数，之后每多失败一次翻倍，直到封顶
BASE_DELAY = 30
MAX_DELAY = 15 * 60
# 超过这么久没有新的失败，计数自然作废（避免陈年失败把正常用户越积越久）
WINDOW = 15 * 60
# 同一 IP 对所有账号的失败总量上限（防换着用户名扫）。只在地址可信时启用。
IP_MAX_FAILURES = 20
IP_WINDOW = 10 * 60
# 拿不到真实来源时的全局突发上限：60 秒内超过这个失败数就统一短暂退避
GLOBAL_MAX_FAILURES = 120
GLOBAL_WINDOW = 60
GLOBAL_DELAY = 30
# 表比这个大就顺手清理一遍，内存不会随扫描无限涨
MAX_ENTRIES = 2000

# 全局桶在字典里的键；用控制字符前缀，不会与 "ip|账号" 形式冲突
_GLOBAL_KEY = "\x00global"


@dataclass
class _Bucket:
    failures: int = 0
    locked_until: float = 0.0
    touched: float = field(default_factory=time.monotonic)


_lock = threading.Lock()
_buckets: dict[str, _Bucket] = {}


def _key(ip: str | None, username: str | None = None) -> str:
    return f"{ip or '-'}|{(username or '*').strip().casefold()}"


def _now() -> float:
    return time.monotonic()


def _prune(now: float) -> None:
    """惰性清理：只在表变大时真正遍历，正常流量下零成本。"""
    if len(_buckets) <= MAX_ENTRIES:
        return
    expired = now - max(WINDOW, GLOBAL_WINDOW)
    for key in [k for k, b in _buckets.items() if now - b.touched > expired]:
        _buckets.pop(key, None)


def _touch_bucket(key: str, now: float, window: int) -> _Bucket:
    bucket = _buckets.setdefault(key, _Bucket())
    if now - bucket.touched > window:
        bucket.failures = 0
        bucket.locked_until = 0.0
    bucket.touched = now
    return bucket


def check(ip: str | None, username: str, *, shared: bool = False) -> int:
    """还要等多少秒才能再试；0 表示可以尝试。

    shared=True 表示 ip 可能是共享地址（反向代理 / 网关 / 未知），此时不按它分桶，
    避免「一个人打错密码，全站被锁」。
    """
    now = _now()
    waits: list[float] = []
    with _lock:
        _prune(now)
        keys = [_key(ip, username)]
        if ip and not shared:
            keys.append(_key(ip))
        keys.append(_GLOBAL_KEY)
        for key in keys:
            bucket = _buckets.get(key)
            if bucket is None:
                continue
            window = GLOBAL_WINDOW if key == _GLOBAL_KEY else WINDOW
            if now - bucket.touched > max(window, WINDOW):
                _buckets.pop(key, None)
                continue
            waits.append(bucket.locked_until - now)
    return max(0, int(max(waits, default=0.0) + 0.999))


def fail(ip: str | None, username: str, *, shared: bool = False) -> int:
    """记一次失败，返回本次触发的等待秒数（0 = 还没到退避阈值）。"""
    now = _now()
    wait = 0.0
    with _lock:
        _prune(now)

        account = _touch_bucket(_key(ip, username), now, WINDOW)
        account.failures += 1
        if account.failures >= MAX_FAILURES:
            delay = min(BASE_DELAY * (2 ** (account.failures - MAX_FAILURES)), MAX_DELAY)
            account.locked_until = now + delay
            wait = max(wait, delay)

        # 共享地址不按 IP 锁（那会锁死所有人），改由下面的全局桶限速
        if ip and not shared:
            ip_bucket = _touch_bucket(_key(ip), now, IP_WINDOW)
            ip_bucket.failures += 1
            if ip_bucket.failures >= IP_MAX_FAILURES:
                delay = min(
                    BASE_DELAY * (ip_bucket.failures - IP_MAX_FAILURES + 1), MAX_DELAY
                )
                ip_bucket.locked_until = now + delay
                wait = max(wait, delay)

        global_bucket = _touch_bucket(_GLOBAL_KEY, now, GLOBAL_WINDOW)
        global_bucket.failures += 1
        if global_bucket.failures >= GLOBAL_MAX_FAILURES:
            global_bucket.locked_until = now + GLOBAL_DELAY
            wait = max(wait, GLOBAL_DELAY)
    return int(wait + 0.999)


def succeed(ip: str | None, username: str, *, shared: bool = False) -> None:
    """登录成功：清掉该账号的计数，并把 IP / 全局的失败数衰减一次。

    衰减而不是清零：成功后仍保留最近的少量失败痕迹，避免「攻破一个账号就把
    针对同一来源的计数抹平」；但也不会让正常用户偶尔打错几次就被越积越久。
    """
    now = _now()
    with _lock:
        _buckets.pop(_key(ip, username), None)
        decay_keys = [_GLOBAL_KEY]
        if ip and not shared:
            decay_keys.append(_key(ip))
        for key in decay_keys:
            bucket = _buckets.get(key)
            if bucket is None:
                continue
            bucket.failures = max(0, bucket.failures - 1)
            bucket.touched = now
            if bucket.failures == 0:
                _buckets.pop(key, None)


def reset_all() -> None:
    """仅供测试与运维排查使用。"""
    with _lock:
        _buckets.clear()
