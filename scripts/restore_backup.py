"""从备份 xlsx 恢复「账户 / API 令牌 / 系统参数」。

存在理由：导出页（/export-all.xlsx）里除了业务宽表，还有账号、令牌哈希和系统参数，
而「导入」页只认业务宽表 —— 灾难恢复时如果没有这一步，系统装回去也没人能登录。
业务数据仍然走导入页恢复（备份文件本身就是导入模板的列形），见 README「备份与恢复」。

用法（在仓库根执行）：
    .venv/Scripts/python.exe scripts/restore_backup.py --input backup.xlsx --dry-run
    .venv/Scripts/python.exe scripts/restore_backup.py --input backup.xlsx
    .venv/Scripts/python.exe scripts/restore_backup.py --input backup.xlsx --overwrite

规则：
- 幂等：账户按 username、令牌按 prefix、系统参数按 key 对齐。已存在且值相同 → 跳过；
  值不同 → 默认跳过并计入「冲突」，加 --overwrite 才覆盖。
- 只增不删：恢复不是同步，备份之后新加 / 停用过的账号不能因为「备份里没有」就被删掉。
- --dry-run 只读库、只打印计划，一条都不写。
- 数据目录与线上一致：默认 backend/data，可用 CIB_DATA_DIR 指向真实数据目录。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# 表头别名：导出侧写什么、人工改过什么，都要认得出来。比较前统一去掉空白并转小写。
ACCOUNT_COLUMNS: dict[str, tuple[str, ...]] = {
    "username": ("用户名", "账号", "username"),
    "display_name": ("显示名", "姓名", "display_name"),
    "role": ("角色", "role"),
    "is_active": ("是否启用", "启用", "is_active"),
    "password_hash": ("口令哈希", "密码哈希", "password_hash"),
    "created_at": ("创建时间", "created_at"),
}
TOKEN_COLUMNS: dict[str, tuple[str, ...]] = {
    "name": ("名称", "name"),
    "prefix": ("令牌前缀", "前缀", "prefix"),
    "token_hash": ("令牌哈希", "token_hash"),
    "scopes": ("权限范围", "scopes"),
    "owner": ("所有者", "owner"),
    "created_by": ("创建人", "created_by"),
    "created_at": ("创建时间", "created_at"),
    "expires_at": ("过期时间", "expires_at"),
    "revoked_at": ("吊销时间", "revoked_at"),
}
SETTING_COLUMNS: dict[str, tuple[str, ...]] = {
    "key": ("配置项", "键", "key"),
    "value": ("值", "value"),
}

TRUE_WORDS = {"是", "启用", "true", "1", "yes", "y", "on"}
FALSE_WORDS = {"否", "停用", "false", "0", "no", "n", "off", ""}


@dataclass
class Action:
    """一条恢复动作，用于预演与摘要。kind = new / skip / update / conflict / fail。"""

    table: str
    kind: str
    label: str
    detail: str = ""


@dataclass
class Result:
    actions: list[Action] = field(default_factory=list)

    def add(self, table: str, kind: str, label: str, detail: str = "") -> None:
        self.actions.append(Action(table, kind, label, detail))

    def count(self, table: str, kind: str) -> int:
        return sum(1 for a in self.actions if a.table == table and a.kind == kind)

    @property
    def failed(self) -> int:
        return sum(1 for a in self.actions if a.kind == "fail")


def _norm(text: object) -> str:
    return str("" if text is None else text).strip().lower().replace(" ", "")


def _aliases_map(aliases: dict[str, tuple[str, ...]]) -> dict[str, str]:
    return {_norm(alias): field_name for field_name, names in aliases.items() for alias in names}


def _sheet_rows(ws, aliases: dict[str, tuple[str, ...]], required: tuple[str, ...]) -> list[dict] | None:
    """读一张表，返回行字典列表；表头（required 各列）认不出来返回 None。"""
    lookup = _aliases_map(aliases)
    mapping: dict[int, str] = {}
    rows: list[dict] = []
    for values in ws.iter_rows(values_only=True):
        cells = ["" if v is None else str(v).strip() for v in values]
        if not any(cells):
            continue
        if not mapping:
            found: dict[int, str] = {}
            for i, cell in enumerate(cells):
                field_name = lookup.get(_norm(cell))
                if field_name and field_name not in found.values():
                    found[i] = field_name
            if not set(required) <= set(found.values()):
                # 表头没认全：可能这行是标题行，接着往下找
                continue
            mapping = found
            continue
        row: dict[str, str] = {}
        for i, cell in enumerate(cells):
            field_name = mapping.get(i)
            if field_name and cell:
                row[field_name] = cell
        if row:
            rows.append(row)
    return rows if mapping else None


def _parse_bool(raw: object, *, default: bool, what: str) -> bool:
    text = _norm(raw)
    if text in TRUE_WORDS:
        return True
    if text in FALSE_WORDS:
        return False
    raise ValueError(f"{what}「{raw}」无法判断是 / 否（应填 是 / 否）")


def _parse_local(raw: object) -> datetime | None:
    """本地时间文本（导出用的 %Y-%m-%d %H:%M）→ 带时区的 datetime。"""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.astimezone()
    text = str("" if raw is None else raw).strip()
    if not text:
        return None
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).astimezone()
        except ValueError:
            continue
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _parse_utc(raw: object) -> datetime | None:
    """ISO UTC 文本（令牌的过期 / 吊销时间）→ 带时区的 datetime。"""
    if isinstance(raw, datetime):
        value = raw
    else:
        text = str("" if raw is None else raw).strip()
        if not text:
            return None
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utc_naive(value: object) -> datetime | None:
    """比较用：统一成 UTC 的 naive datetime（SQLite 读回来就是 naive UTC）。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _restore_accounts(session, models, select, rows, *, overwrite: bool, dry_run: bool, out: Result) -> None:
    users = {u.username: u for u in session.exec(select(models.User)).all()}
    for row in rows:
        username = (row.get("username") or "").strip()
        if not username:
            out.add("账户", "fail", "（空用户名）", "缺少用户名，跳过")
            continue
        password_hash = (row.get("password_hash") or "").strip()
        if not password_hash:
            out.add("账户", "fail", username, "没有口令哈希，恢复后无法登录 —— 请检查备份是否完整")
            continue
        role = (row.get("role") or "viewer").strip() or "viewer"
        if role not in ("admin", "viewer"):
            out.add("账户", "fail", username, f"角色「{role}」不认识（只有 admin / viewer）")
            continue
        try:
            is_active = _parse_bool(row.get("is_active"), default=True, what="是否启用")
        except ValueError as exc:
            out.add("账户", "fail", username, str(exc))
            continue
        display_name = (row.get("display_name") or "").strip() or None
        created_at = _parse_local(row.get("created_at"))
        current = users.get(username)
        if current is None:
            out.add("账户", "new", username, f"{role} / {'启用' if is_active else '停用'}")
            if dry_run:
                continue
            user = models.User(
                username=username, display_name=display_name, password_hash=password_hash,
                role=role, is_active=is_active,
            )
            if created_at is not None:
                user.created_at = created_at
            session.add(user)
            users[username] = user
            continue
        diffs: list[str] = []
        if (current.display_name or "") != (display_name or ""):
            diffs.append("显示名")
        if current.role != role:
            diffs.append(f"角色 {current.role} → {role}")
        if bool(current.is_active) != is_active:
            diffs.append("启用状态")
        if (current.password_hash or "") != password_hash:
            diffs.append("口令哈希")
        if not diffs:
            out.add("账户", "skip", username)
            continue
        if not overwrite:
            out.add("账户", "conflict", username, "；".join(diffs) + "（加 --overwrite 覆盖）")
            continue
        out.add("账户", "update", username, "；".join(diffs))
        if dry_run:
            continue
        current.display_name = display_name
        current.role = role
        current.is_active = is_active
        current.password_hash = password_hash
    if not dry_run:
        session.flush()


def _restore_tokens(session, models, select, rows, *, overwrite: bool, dry_run: bool, out: Result) -> None:
    tokens = {t.prefix: t for t in session.exec(select(models.ApiToken)).all()}
    user_ids = {u.username: u.id for u in session.exec(select(models.User)).all()}
    for row in rows:
        prefix = (row.get("prefix") or "").strip()
        if not prefix:
            out.add("API令牌", "fail", "（空前缀）", "缺少令牌前缀，跳过")
            continue
        token_hash = (row.get("token_hash") or "").strip()
        if not token_hash:
            out.add("API令牌", "fail", prefix, "没有令牌哈希，跳过")
            continue
        name = (row.get("name") or "").strip() or prefix
        scopes = (row.get("scopes") or "read").strip() or "read"
        owner_name = (row.get("owner") or "").strip()
        owner_id = user_ids.get(owner_name) if owner_name else None
        created_at = _parse_local(row.get("created_at"))
        expires_at = _parse_utc(row.get("expires_at"))
        revoked_at = _parse_utc(row.get("revoked_at"))
        current = tokens.get(prefix)
        if current is None:
            detail = f"{name}（{scopes}）"
            if owner_name and owner_id is None:
                detail += f"；所有者「{owner_name}」不在库里，先留空"
            out.add("API令牌", "new", prefix, detail)
            if dry_run:
                continue
            token = models.ApiToken(
                name=name, prefix=prefix, token_hash=token_hash, scopes=scopes,
                owner_user_id=owner_id, created_by=(row.get("created_by") or None),
                expires_at=expires_at, revoked_at=revoked_at,
            )
            if created_at is not None:
                token.created_at = created_at
            session.add(token)
            tokens[prefix] = token
            continue
        diffs: list[str] = []
        if current.name != name:
            diffs.append("名称")
        if (current.token_hash or "") != token_hash:
            diffs.append("令牌哈希")
        if (current.scopes or "") != scopes:
            diffs.append("权限范围")
        if owner_id is not None and current.owner_user_id != owner_id:
            diffs.append("所有者")
        if _utc_naive(current.expires_at) != _utc_naive(expires_at):
            diffs.append("过期时间")
        if _utc_naive(current.revoked_at) != _utc_naive(revoked_at):
            diffs.append("吊销时间")
        if not diffs:
            out.add("API令牌", "skip", prefix)
            continue
        if not overwrite:
            out.add("API令牌", "conflict", prefix, "；".join(diffs) + "（加 --overwrite 覆盖）")
            continue
        out.add("API令牌", "update", prefix, "；".join(diffs))
        if dry_run:
            continue
        current.name = name
        current.token_hash = token_hash
        current.scopes = scopes
        if owner_id is not None:
            current.owner_user_id = owner_id
        current.expires_at = expires_at
        current.revoked_at = revoked_at
    if not dry_run:
        session.flush()


def _restore_settings(session, models, select, settings_store, rows, *,
                      overwrite: bool, dry_run: bool, out: Result) -> None:
    known = set(settings_store.SPEC_INDEX)
    current = {s.key: s.value for s in session.exec(select(models.AppSetting)).all()}
    for row in rows:
        key = (row.get("key") or "").strip()
        if not key:
            out.add("系统参数", "fail", "（空配置项）", "缺少配置项，跳过")
            continue
        raw = "" if row.get("value") is None else str(row.get("value"))
        if key not in known:
            out.add("系统参数", "fail", key, "本版本没有这个配置项，跳过（不写未知键）")
            continue
        if key not in current:
            out.add("系统参数", "new", key, repr(raw))
        elif current[key] == raw:
            out.add("系统参数", "skip", key)
            continue
        elif not overwrite:
            out.add("系统参数", "conflict", key, f"{current[key]!r} → {raw!r}（加 --overwrite 覆盖）")
            continue
        else:
            out.add("系统参数", "update", key, f"{current[key]!r} → {raw!r}")
        if dry_run:
            continue
        ok, message = settings_store.update(session, key, raw, actor="restore_backup")
        if not ok:
            out.add("系统参数", "fail", key, message or "写入失败")
            continue
        current[key] = raw
    if not dry_run:
        session.flush()


def _print_summary(out: Result, *, dry_run: bool) -> None:
    tables = ("账户", "API令牌", "系统参数")
    kinds = (("new", "新增"), ("update", "覆盖"), ("skip", "跳过"),
             ("conflict", "冲突未改"), ("fail", "失败"))
    print()
    if dry_run:
        print("[预演] 只打印计划，没有写库。去掉 --dry-run 才会真正恢复。")
    for table in tables:
        parts = [f"{label} {out.count(table, kind)}" for kind, label in kinds
                 if out.count(table, kind)]
        if parts:
            print(f"{table:<8} " + " / ".join(parts))
    details = [a for a in out.actions if a.kind in ("new", "update", "conflict", "fail")]
    if details:
        print()
        for action in details:
            mark = {"new": "+", "update": "~", "conflict": "!", "fail": "×"}[action.kind]
            tail = f"  {action.detail}" if action.detail else ""
            print(f"  {mark} {action.table} {action.label}{tail}")
    print()
    if out.failed:
        print(f"有 {out.failed} 条没能恢复，请看上面的 × 行。")
    added = sum(out.count(t, "new") for t in tables)
    updated = sum(out.count(t, "update") for t in tables)
    print(("计划" if dry_run else "完成") + f"：新增 {added} 条，覆盖 {updated} 条。")
    print("业务数据（公司 / 型号 / 参数 / 客户采用）请打开「导入」页导入同一个备份文件恢复。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="从备份 xlsx 恢复账户、API 令牌与系统参数（业务数据走导入页）"
    )
    parser.add_argument("--input", "-i", required=True, help="备份文件（/export-all.xlsx 导出的 xlsx）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不写库")
    parser.add_argument("--overwrite", action="store_true",
                        help="已存在的记录值不同时覆盖（默认跳过并计入冲突）")
    args = parser.parse_args(argv)

    source = Path(args.input)
    if not source.is_file():
        print(f"找不到备份文件：{source}")
        return 2

    sys.path.insert(0, str(REPO_ROOT / "backend"))
    from app import config, db, models, settings_store
    from openpyxl import load_workbook
    from sqlmodel import Session, select

    try:
        wb = load_workbook(source, read_only=True, data_only=True)
    except Exception as exc:
        print(f"读不了备份文件（不是有效 xlsx？）：{exc}")
        return 2
    try:
        sheets: dict[str, list[dict]] = {}
        for name, aliases, required in (
            ("账户", ACCOUNT_COLUMNS, ("username", "password_hash")),
            ("API令牌", TOKEN_COLUMNS, ("prefix", "token_hash")),
            ("系统参数", SETTING_COLUMNS, ("key", "value")),
        ):
            if name not in wb.sheetnames:
                continue
            rows = _sheet_rows(wb[name], aliases, required)
            if rows is None:
                print(f"警告：工作簿里「{name}」的表头认不出来，跳过这张表。")
                continue
            sheets[name] = rows
    finally:
        wb.close()

    if not sheets:
        print("备份文件里没有「账户 / API令牌 / 系统参数」三张表。")
        print("这多半是旧版备份（那时还不导账号与设置）；业务数据仍可用导入页恢复。")
        return 2

    db.init_db()
    out = Result()
    print(f"备份文件：{source}")
    print(f"数据目录：{config.DATA_DIR}")
    with Session(db.engine) as session:
        _restore_accounts(session, models, select, sheets.get("账户", []),
                          overwrite=args.overwrite, dry_run=args.dry_run, out=out)
        _restore_tokens(session, models, select, sheets.get("API令牌", []),
                        overwrite=args.overwrite, dry_run=args.dry_run, out=out)
        _restore_settings(session, models, select, settings_store, sheets.get("系统参数", []),
                          overwrite=args.overwrite, dry_run=args.dry_run, out=out)
        if not args.dry_run:
            session.commit()
    _print_summary(out, dry_run=args.dry_run)
    return 1 if out.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
