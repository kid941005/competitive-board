"""备份 / 恢复闭环的单测：导出侧（backup.py）与恢复侧（scripts/restore_backup.py）。

为什么单独一个文件：
  · 备份里现在有口令哈希、令牌哈希、系统参数 —— 这是「整个系统的钥匙」。
    只测「导出了几个工作表」不够：真出事了，要能证明哈希能登录、参数能生效。
  · 恢复走的是命令行脚本（运维在服务器上跑），所以这里真的起子进程，
    参数、退出码、中文摘要都按运维看到的样子验一遍，而不是把脚本函数换个名调。

两种跑法都支持：pytest tests/test_backup_restore.py 或 python tests/test_backup_restore.py
使用独立临时数据目录，不碰开发库。
"""

from __future__ import annotations

import inspect
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="cib-backup-test-")
os.environ["CIB_DATA_DIR"] = _TMP
os.environ["CIB_ADMIN_USER"] = "admin"
os.environ["CIB_ADMIN_PASSWORD"] = "AdminPass123"
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import backup, settings_store
from app.auth import hash_password, verify_password
from app.db import engine, init_db
from app.importer import import_xlsx
from app.main import app
from app.models import (
    Adoption,
    ApiToken,
    AppSetting,
    AuthSession,
    Entity,
    Product,
    User,
)
from app.seed import seed
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlmodel import Session, select

REPO_ROOT = Path(__file__).resolve().parents[2]
RESTORE_SCRIPT = REPO_ROOT / "scripts" / "restore_backup.py"
ADMIN_PASSWORD = "AdminPass123"

# 恢复脚本要恢复的账号就用这一个：名字带 probe，方便断言「备份里有、库里没有」。
PROBE_USER = "restore_probe"
PROBE_TOKEN_PREFIX = "cib_probe_tok"
PROBE_TOKEN_HASH = "5f" * 32
PROBE_PASSWORD = "ProbePass2024"

_STATE: dict[str, bool] = {"seeded": False}


def _fresh_client() -> TestClient:
    """每次都新建客户端：这些用例会整批删账号，缓存的 cookie 会指向已删除的会话。

    seed(force=True) 会清空业务表，一个进程只做一次 —— 反复清库会撞上外键
    （采用记录挂在客户实体上），而恢复用例自己会收拾账号和参数，不需要重新播种。
    """
    init_db()
    if not _STATE["seeded"]:
        seed(force=True)
        _STATE["seeded"] = True
    c = TestClient(app)
    c.__enter__()
    return c


def _export_to(tmp_path: Path) -> Path:
    """按导出页的方式生成备份文件，落到本轮用例自己的临时目录。"""
    with Session(engine) as session:
        data = backup.export_all_xlsx(session)
    path = tmp_path / "backup.xlsx"
    path.write_bytes(data)
    return path


def _run_restore(backup_path: Path, *args: str) -> subprocess.CompletedProcess:
    """真的起子进程跑恢复脚本，模拟运维在服务器上的执行方式。"""
    env = dict(os.environ)
    env["CIB_DATA_DIR"] = _TMP
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("DATABASE_URL", None)
    return subprocess.run(
        [sys.executable, str(RESTORE_SCRIPT), "--input", str(backup_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(REPO_ROOT),
        timeout=180,
    )


def _wipe_system_state() -> None:
    """模拟「灾难后空库」：账号、令牌、会话、系统参数全没，只剩业务表。

    AuthSession 要排在 User 前面删 —— 外键开着，先删账号会被会话行挡住。
    """
    with Session(engine) as session:
        for row in session.exec(select(AuthSession)).all():
            session.delete(row)
        for row in session.exec(select(ApiToken)).all():
            session.delete(row)
        for row in session.exec(select(User)).all():
            session.delete(row)
        for row in session.exec(select(AppSetting)).all():
            session.delete(row)
        session.commit()


def _add_probe_records() -> None:
    """造一个非 admin 账号 + 一枚令牌 + 一个改过的系统参数，作为恢复的验证对象。"""
    _drop_probe_records()  # 上一个用例可能刚把探针恢复回来，先清干净，保证可重复
    with Session(engine) as session:
        user = User(
            username=PROBE_USER,
            display_name="恢复探针",
            role="viewer",
            password_hash=hash_password(PROBE_PASSWORD),
            is_active=True,
            created_by="admin",
        )
        session.add(user)
        session.flush()
        session.add(
            ApiToken(
                name="恢复探针令牌",
                prefix=PROBE_TOKEN_PREFIX,
                token_hash=PROBE_TOKEN_HASH,
                scopes="read,write",
                created_by="admin",
                owner_user_id=user.id,
            )
        )
        session.commit()
    with Session(engine) as session:
        ok, err = settings_store.update(session, "audit.retention_days", "90", actor="test")
        assert ok, err
        session.commit()  # settings_store.update 只管改，提交由调用方做（与路由一致）


def _drop_probe_records() -> None:
    """把探针记录删掉，模拟「备份之后库丢了」。"""
    with Session(engine) as session:
        token = session.exec(select(ApiToken).where(ApiToken.prefix == PROBE_TOKEN_PREFIX)).first()
        if token:
            session.delete(token)
        user = session.exec(select(User).where(User.username == PROBE_USER)).first()
        if user:
            for row in session.exec(select(AuthSession).where(AuthSession.user_id == user.id)).all():
                session.delete(row)
            session.delete(user)
        setting = session.get(AppSetting, "audit.retention_days")
        if setting:
            session.delete(setting)
        session.commit()


def _setting_value(key: str) -> str:
    with Session(engine) as session:
        return str(settings_store.get_value(session, key))


def test_backup_exports_system_sheets_and_secret_notice():
    _fresh_client()
    with Session(engine) as session:
        data = backup.export_all_xlsx(session)
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == [
        "参数导入", "参数明细", "客户采用", "账户", "API令牌", "系统参数", "审计", "说明",
    ]

    account_head = [c.value for c in wb["账户"][1]]
    assert account_head == ["用户名", "显示名", "角色", "是否启用", "口令哈希", "创建时间"]
    accounts = list(wb["账户"].iter_rows(min_row=2, values_only=True))
    admin_row = next(r for r in accounts if r[0] == "admin")
    # 导的是哈希不是明文：能把密码验回来，说明恢复后 admin 还能登录。
    assert str(admin_row[4]).startswith("pbkdf2")
    assert verify_password(ADMIN_PASSWORD, str(admin_row[4])) is True

    token_head = [c.value for c in wb["API令牌"][1]]
    assert token_head[:4] == ["名称", "令牌前缀", "令牌哈希", "权限范围"]
    assert "所有者" in token_head

    assert [c.value for c in wb["系统参数"][1]][:2] == ["配置项", "值"]
    assert "变更" in [c.value for c in wb["审计"][1]]

    notes = {str(r[0]): str(r[1]) for r in wb["说明"].iter_rows(values_only=True) if r and r[0]}
    assert "本文件包含口令哈希与令牌哈希，属于机密，请按机密件保管。" == notes["机密"]
    assert "5000" in notes["审计"] or "全量" in notes["审计"]
    # 旧文案必须清干净：这句话会让人以为备份不含账号，恢复时按它操作就会踩坑。
    assert "不含" not in "".join(notes.values())


def test_restore_recovers_password_hash_token_and_settings(tmp_path: Path):
    _fresh_client()
    _add_probe_records()
    backup_path = _export_to(tmp_path)
    _drop_probe_records()
    assert _setting_value("audit.retention_days") == "180"

    proc = _run_restore(backup_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "完成" in proc.stdout

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == PROBE_USER)).first()
        token = session.exec(select(ApiToken).where(ApiToken.prefix == PROBE_TOKEN_PREFIX)).first()
    assert user is not None
    assert user.role == "viewer" and user.display_name == "恢复探针"
    assert verify_password(PROBE_PASSWORD, user.password_hash) is True
    assert token is not None and token.token_hash == PROBE_TOKEN_HASH
    assert _setting_value("audit.retention_days") == "90"

    # 端到端：用恢复后的口令真的登录一次。
    client = TestClient(app)
    client.__enter__()
    r = client.post("/login", data={"username": PROBE_USER, "password": PROBE_PASSWORD},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    client.__exit__(None, None, None)


def test_dry_run_writes_nothing(tmp_path: Path):
    _fresh_client()
    _add_probe_records()
    backup_path = _export_to(tmp_path)
    _drop_probe_records()

    proc = _run_restore(backup_path, "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[预演]" in proc.stdout

    with Session(engine) as session:
        assert session.exec(select(User).where(User.username == PROBE_USER)).first() is None
        assert session.exec(select(ApiToken).where(ApiToken.prefix == PROBE_TOKEN_PREFIX)).first() is None
    assert _setting_value("audit.retention_days") == "180"


def test_restore_is_idempotent(tmp_path: Path):
    _fresh_client()
    _add_probe_records()
    backup_path = _export_to(tmp_path)
    _drop_probe_records()

    first = _run_restore(backup_path)
    assert first.returncode == 0, first.stdout + first.stderr
    with Session(engine) as session:
        users = len(session.exec(select(User)).all())
        tokens = len(session.exec(select(ApiToken)).all())
        settings = len(session.exec(select(AppSetting)).all())

    second = _run_restore(backup_path)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "新增 0 条" in second.stdout, second.stdout
    with Session(engine) as session:
        assert len(session.exec(select(User)).all()) == users
        assert len(session.exec(select(ApiToken)).all()) == tokens
        assert len(session.exec(select(AppSetting)).all()) == settings


def test_overwrite_changes_existing_value(tmp_path: Path):
    _fresh_client()
    _add_probe_records()
    backup_path = _export_to(tmp_path)

    # 备份之后再改一次参数：库里是 30，备份里是 90 → 默认不动，--overwrite 才改。
    with Session(engine) as session:
        ok, err = settings_store.update(session, "audit.retention_days", "30", actor="test")
        assert ok, err
        session.commit()
    skip = _run_restore(backup_path)
    assert skip.returncode == 0, skip.stdout + skip.stderr
    assert _setting_value("audit.retention_days") == "30"

    force = _run_restore(backup_path, "--overwrite")
    assert force.returncode == 0, force.stdout + force.stderr
    assert _setting_value("audit.retention_days") == "90"


def test_adoption_sheet_survives_backup_and_import(tmp_path: Path):
    _fresh_client()
    with Session(engine) as session:
        customer = Entity(kind="customer", name="回灌测试客户")
        session.add(customer)
        session.flush()
        customer_id = customer.id
        product = session.exec(select(Product)).first()
        assert product is not None
        product_id = product.id
        session.add(
            Adoption(
                customer_id=customer_id,
                product_id=product_id,
                status="mass_production",
                year=2024,
                note="备份回灌",
            )
        )
        session.commit()
    backup_path = _export_to(tmp_path)

    # 删掉采用关系，再从备份的「客户采用」表回灌回来。
    with Session(engine) as session:
        for row in session.exec(select(Adoption)).all():
            session.delete(row)
        session.commit()
    with Session(engine) as session:
        report = import_xlsx(session, backup_path.read_bytes())
    assert len(report.adoptions_added) >= 1, report.as_dict()

    with Session(engine) as session:
        row = session.exec(
            select(Adoption).where(
                Adoption.customer_id == customer_id, Adoption.product_id == product_id
            )
        ).first()
    assert row is not None
    assert row.status == "mass_production"
    assert row.year == 2024
    assert row.note == "备份回灌"


def main() -> int:
    tests = [(name, obj) for name, obj in sorted(globals().items()) if name.startswith("test_")]
    # 自跑模式没有 pytest 的 tmp_path，自己造一个同样的临时目录传进去。
    workdir = Path(tempfile.mkdtemp(prefix="cib-backup-selfrun-"))
    passed = 0
    for name, fn in tests:
        try:
            if inspect.signature(fn).parameters:
                fn(workdir)
            else:
                fn()
        except Exception as exc:
            import traceback

            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"PASS {name}")
    print(f"{passed}/{len(tests)} passed")
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
