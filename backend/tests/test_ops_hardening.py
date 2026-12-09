"""运维加固的回归：数据库 URL 归一 与 容器入口的等待判据。

为什么单独一个文件：这两处都只在**镜像里**才咬人 ——

  1. 镜像只装 psycopg3（requirements.txt: psycopg[binary]）。SQLAlchemy 遇到裸
     `postgres://` / `postgresql://` 会去找默认驱动 psycopg2，启动直接
     `ModuleNotFoundError: No module named 'psycopg2'`，而本机开发用 SQLite 永远碰不到。
  2. 入口脚本只在 `DATABASE_URL` 以 postgres 开头时才等库就绪。判据漏掉一种写法，
     容器就会在数据库还没起来时灌示例数据 / 建表，表现为随机启动失败。

这里把「哪些写法必须被改写、哪些必须原样保留」固定下来：改写多了会破坏带驱动的 URL
（如 asyncpg），改写少了就是上面两个坑。

两种跑法都支持：pytest tests/test_ops_hardening.py 或 python tests/test_ops_hardening.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# import app.config 时就会建 DATA_DIR，先指到临时目录，避免污染仓库里的 backend/data
os.environ["CIB_DATA_DIR"] = tempfile.mkdtemp(prefix="cib-ops-test-")
os.environ.pop("DATABASE_URL", None)

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app import config

ENTRYPOINT = BACKEND_DIR / "docker-entrypoint.sh"


class _env:
    """临时设置/清除环境变量，退出时还原（不引入 pytest 的 monkeypatch）。"""

    def __init__(self, **values: str | None):
        self.values = values
        self.saved: dict[str, str | None] = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return self

    def __exit__(self, *_exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


def _url(value: str | None) -> str:
    with _env(DATABASE_URL=value):
        return config.database_url()


# ── 1. 两种旧写法都要归一成显式 psycopg3 ──────────────────────────────────
def test_postgres_scheme_becomes_psycopg3():
    """`postgres://` 是 SQLAlchemy 的老简写，必须补上 +psycopg。"""
    assert _url("postgres://ciboard:pw@db:5432/ciboard") == \
        "postgresql+psycopg://ciboard:pw@db:5432/ciboard"


def test_bare_postgresql_scheme_becomes_psycopg3():
    """裸 `postgresql://` 是本次修的坑：以前原样返回，镜像里就会找 psycopg2。"""
    assert _url("postgresql://ciboard:pw@db:5432/ciboard") == \
        "postgresql+psycopg://ciboard:pw@db:5432/ciboard"


def test_query_and_port_survive_rewrite():
    """改写只换 scheme，端口、参数、库名一个字符都不能丢。"""
    src = "postgresql://u:p@db:6543/ciboard?sslmode=require"
    assert _url(src) == "postgresql+psycopg://u:p@db:6543/ciboard?sslmode=require"


# ── 2. 已带驱动的 URL 不能被二次改写 ──────────────────────────────────────
def test_explicit_driver_is_left_alone():
    """已经写了 +psycopg / +asyncpg 的 URL 说明调用方自己选了驱动，不能动。"""
    for src in (
        "postgresql+psycopg://u:p@db:5432/ciboard",
        "postgresql+asyncpg://u:p@db:5432/ciboard",
        "postgresql+psycopg2://u:p@db:5432/ciboard",
    ):
        assert _url(src) == src, f"{src} 被改写了"


# ── 3. SQLite 分支不受影响 ────────────────────────────────────────────────
def test_sqlite_url_is_untouched():
    src = "sqlite:////app/data/ciboard.db"
    assert _url(src) == src


def test_missing_database_url_falls_back_to_data_dir():
    """没设 DATABASE_URL 时用 DATA_DIR 下的 SQLite，且路径要能直接用。"""
    url = _url(None)
    assert url.startswith("sqlite:///"), url
    assert "ciboard.db" in url


def test_blank_database_url_falls_back_to_sqlite():
    """空串/空白不能当成「已配置」—— 否则会拿到一个连不上的空 URL。"""
    for blank in ("", "   "):
        assert _url(blank).startswith("sqlite:///"), repr(blank)


# ── 4. 入口脚本的等待判据要覆盖三种写法 ───────────────────────────────────
def test_entrypoint_waits_for_every_pg_scheme():
    """判据漏一种写法，容器就会在库没起来时建表 —— 表现为随机启动失败。"""
    text = ENTRYPOINT.read_text(encoding="utf-8")
    for pattern in ("postgres://*", "postgresql://*", "postgresql+psycopg://*"):
        assert pattern in text, f"入口脚本的等待判据缺少 {pattern}"


def test_entrypoint_keeps_sqlite_path():
    """加了 PG 判据不能顺手把 SQLite 分支（示例数据 / CMD 直启）改坏。"""
    text = ENTRYPOINT.read_text(encoding="utf-8")
    assert "CIB_SEED_DEMO" in text, "示例数据分支不见了"
    assert "exec \"$@\"" in text, "交给 CMD 的那行不见了"


# ── 运行器 ─────────────────────────────────────────────────────────────────
def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {name}  {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {name}  {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
