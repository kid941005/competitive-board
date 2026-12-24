"""机器调用接口（/api/v1）—— 为 AI / 脚本预留的稳定接口面。

为什么要单独一层，而不是让 AI 直接调现有页面路由：
1. 现有写入路由是**表单 + 303 跳转**，返回给人看的 HTML，程序无法判断成败；
2. 现有非幂等请求强制 **CSRF 双重提交**，而 AI 调用没有浏览器会话；
3. 导入失败会留下半成品（早期每建一条就 commit），重试会写两遍。

本层因此定了五条规矩：
- 统一信封：成功 `{ok,data,meta}`，失败 `{ok:false,error:{code,message,hint,field}}`。
  `code` 是稳定枚举，供程序分支；`message/hint` 给人看。
- 令牌鉴权：`Authorization: Bearer cib_<prefix>_<secret>`，用 scope 控权限（read/write/ingest/admin）。
  令牌不走 Cookie，所以不需要 CSRF —— 也就不存在「为了机器调用而放宽浏览器安全」的问题。
- 幂等：创建公司/型号、批量写参数、JSON 导入支持 `Idempotency-Key`，重放返回首次响应。
- 预演：创建、更新、批量写与导入支持 `dry_run=true`；删除采用记录等破坏性接口需显式确认。
- 并发：资源返回 `ETag`，更新可用 `If-Match`；版本不匹配返回 409，避免覆盖别人的改动。

路由按「用途」分四组，而不是按对象分：
    查询  GET  /api/v1/{context,entities,metrics,products,matrix,changes}
    写入  POST/PATCH/DELETE /api/v1/products*, POST /api/v1/specs/batch
    摄取  POST /api/v1/import, POST /api/v1/news
    发现  GET  /api/v1/tools
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import and_, delete, func, or_
from sqlmodel import Session, select

from . import (
    adoptions,
    audit,
    auth,
    config,
    entity_names,
    logging_setup,
    lookups,
    news_fetch,
    references,
    search,
    settings_store,
    tokens,
    units,
)
from .api_schemas import (
    AdoptionIn,
    AdoptionPatch,
    EntityIn,
    EntityPatch,
    ImportIn,
    NewsPushIn,
    ProductIn,
    ProductPatch,
    SpecBatch,
    TokenIn,
)
from .compare import format_number, metrics_for_categories
from .db import get_session
from .importer import import_rows
from .models import (
    ADOPTION_STATUS,
    PRODUCT_STATUSES,
    Adoption,
    ApiIdempotency,
    Entity,
    NewsItem,
    NewsSource,
    Product,
    ProductSpec,
    SpecMetric,
    SpecSource,
)
from .numeric import clamp_confidence
from .sanitize import safe_url
from .selection import _matrix_payload, _parse_ids
from .timeutil import iso_utc

router = APIRouter(prefix="/api/v1", tags=["v1"])

# 错误码表 —— 程序分支只看 code，不要解析 message
E: dict[str, int] = {
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "VALIDATION_FAILED": 422,
    "MODEL_EXISTS": 409,
    "ENTITY_EXISTS": 409,
    "ENTITY_SIMILAR": 409,
    "CATEGORY_CONFLICT": 409,
    "CONFLICT_VERSION": 409,
    # 同一客户对同一型号只能有一条采用记录：改状态用 PATCH，不是再记一条
    "ADOPTION_EXISTS": 409,
    # 唯一索引兜底：并发提交同一型号/同一参数，或迁移后仍有重复数据
    "UNIQUE_CONFLICT": 409,
    "IDEMPOTENCY_KEY_REUSED": 409,
    "CONFIRM_REQUIRED": 400,
}

# Agent 推送的市场消息统一落在这个保留源下：它没有 feed 地址，不参与自动抓取。
NEWS_PUSH_SOURCE_NAME = "Agent 推送"
NEWS_PUSH_SOURCE_URL = "agent://push"


class ApiError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        field: str | None = None,
        details: Any = None,
        status: int | None = None,
    ):
        self.code = code
        self.message = message
        self.hint = hint
        self.field = field
        self.details = details
        self.status = status or E.get(code, 400)
        super().__init__(message)


# ── 信封 ───────────────────────────────────────────────────────────────────
def _rid() -> str:
    """同一次请求在访问日志、响应信封、审计记录里用同一个 ID。"""
    return logging_setup.current_request_id() or uuid.uuid4().hex[:12]


def _meta(**extra) -> dict:
    m = {"request_id": _rid()}
    m.update({k: v for k, v in extra.items() if v is not None})
    return m


def ok(data: Any, *, status: int = 200, headers: dict | None = None, **meta) -> JSONResponse:
    return JSONResponse(
        {"ok": True, "data": data, "meta": _meta(**meta)},
        status_code=status,
        headers=headers,
    )


def fail(error: ApiError) -> JSONResponse:
    body: dict[str, Any] = {
        "ok": False,
        "error": {"code": error.code, "message": error.message},
        "meta": _meta(),
    }
    for key in ("hint", "field", "details"):
        value = getattr(error, key)
        if value is not None:
            body["error"][key] = value
    return JSONResponse(body, status_code=error.status)


# ── 身份与 scope ───────────────────────────────────────────────────────────
@dataclass
class Principal:
    kind: str  # token / user
    name: str
    scopes: frozenset[str]
    user_id: int | None = None
    token_id: int | None = None


def _scopes_from_perms(perms) -> frozenset[str]:
    """权限位 → scope。角色与会话共用这一份折算，避免两处口径漂移。"""
    scopes: set[str] = set()
    if auth.P_VIEW in perms or auth.P_EXPORT in perms:
        scopes.add("read")
    if auth.P_WRITE in perms:
        scopes |= {"write", "ingest"}
    if auth.P_USERS in perms or auth.P_SETTINGS in perms:
        scopes.add("admin")
    return frozenset(scopes)


def _cookie_principal(request: Request, session: Session) -> Principal | None:
    """浏览器会话也能调 v1（方便手测），权限按角色折算成 scope。"""
    raw = request.cookies.get(auth.COOKIE_NAME, "")
    if not raw:
        return None
    hit = auth.resolve_session(session, raw)
    if hit is None:
        return None
    user, _ = hit
    if user.must_change_password:
        # 与会话路由同一个闸门：没改密码之前，cookie 身份也不能调 v1
        raise ApiError(
            "PASSWORD_CHANGE_REQUIRED",
            "需要先修改密码",
            hint="请在网页 /account/password 设置新密码后再调用接口。",
            status=403,
        )
    return Principal("user", user.username, _scopes_from_perms(auth.permissions_for(user)),
                     user_id=user.id)


def _check_token_owner(session: Session, row) -> None:
    """令牌必须仍然「挂在一个能用的人身上」。

    令牌原来是匿名凭据：停用账号、把管理员降成 viewer、甚至改别人密码，都只踢
    会话（AuthSession），手里那张 admin 令牌照用不误，还能签新令牌（P1-3）。
    现在令牌带 owner_user_id，每次使用都回头核对账号状态与当前角色能给的 scope。
    """
    if row.owner_user_id is None:
        # 迁移无法归属的历史令牌（created_by 对不上任何账号）：保留可用，
        # 但管理面会显示「无归属」，建议吊销重签。
        return
    owner = session.get(auth.User, row.owner_user_id)
    if owner is None or not owner.is_active:
        raise ApiError(
            "UNAUTHENTICATED",
            "令牌所属账号已停用或已删除",
            hint="请联系管理员重新签发令牌",
        )
    allowed = _scopes_from_perms(auth.ROLE_PERMISSIONS.get(owner.role, frozenset()))
    extra = tokens.scopes_of(row) - allowed
    if extra:
        raise ApiError(
            "UNAUTHENTICATED",
            "令牌权限超出所属账号当前角色",
            hint="账号被降级后旧令牌需重新签发；多出的 scope：" + ", ".join(sorted(extra)),
        )


def get_principal(request: Request, session: Session = Depends(get_session)) -> Principal:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        row = tokens.verify(session, header.split(" ", 1)[1])
        if row is None:
            raise ApiError(
                "UNAUTHENTICATED",
                "令牌无效、已撤销或已过期",
                hint="在「API 令牌」页重新签发；确认 Bearer 后没有多余空格",
            )
        _check_token_owner(session, row)
        tokens.touch(session, row)
        return Principal("token", row.name, tokens.scopes_of(row), token_id=row.id)

    principal = _cookie_principal(request, session)
    if principal is None:
        raise ApiError(
            "UNAUTHENTICATED",
            "缺少凭证",
            hint="机器调用请带 Authorization: Bearer <token>；浏览器调试请先登录",
        )
    return principal


def require_scope(scope: str):
    async def dependency(
        request: Request,
        principal: Principal = Depends(get_principal),
        session: Session = Depends(get_session),
    ) -> Principal:
        if scope not in principal.scopes and "admin" not in principal.scopes:
            raise ApiError(
                "FORBIDDEN",
                f"缺少 {scope} 权限",
                hint=f"当前 scope：{', '.join(sorted(principal.scopes)) or '无'}",
            )
        if principal.kind == "user":
            try:
                await auth.verify_csrf(request, session)
            except auth.CsrfInvalid as exc:
                raise ApiError("FORBIDDEN", "CSRF 校验失败，请刷新页面后重试",
                               field=auth.CSRF_HEADER) from exc
        return principal

    return dependency


# ── 序列化 ─────────────────────────────────────────────────────────────────
def _entity_dict(e: Entity) -> dict:
    return {
        "id": e.id, "kind": e.kind, "name": e.name, "name_en": e.name_en,
        "region": e.region, "tier": e.tier,
    }


def _adoption_dict(a: Adoption, session: Session) -> dict:
    """一条采用关系。客户名、型号名都摊平 —— 调用方拿 id 去二次查询没有意义。"""
    cust = session.get(Entity, a.customer_id)
    prod = session.get(Product, a.product_id)
    return {
        "id": a.id,
        "customer_id": a.customer_id,
        "customer": cust.name if cust else None,
        "product_id": a.product_id,
        "model": prod.model if prod else None,
        "status": a.status,
        "status_label": ADOPTION_STATUS.get(a.status, a.status),
        "year": a.year,
        "note": a.note,
        "updated_at": iso_utc(a.updated_at),
    }


def _adoptions_of(session: Session, product_id: int) -> list[Adoption]:
    """某个型号的采用记录（原始行）。用于 ETag 与响应体，两者必须同源。"""
    return list(session.exec(
        select(Adoption).where(Adoption.product_id == product_id)
    ).all())


def _adoptions_payload(
    session: Session, *, product_id: int | None = None, customer_id: int | None = None
) -> list[dict]:
    stmt = select(Adoption)
    if product_id is not None:
        stmt = stmt.where(Adoption.product_id == product_id)
    if customer_id is not None:
        stmt = stmt.where(Adoption.customer_id == customer_id)
    rows = session.exec(stmt).all()
    order = list(ADOPTION_STATUS)
    rows.sort(key=lambda a: (order.index(a.status) if a.status in order else 99,
                             -(a.year or 0), a.id or 0))
    return [_adoption_dict(a, session) for a in rows]


def _resolve_customer(
    session: Session, customer_id: int | None, customer_name: str | None
) -> Entity:
    """按 id 或按名字找客户；名字不存在就建一个 kind=customer 的公司。

    归一与建档逻辑在 app/adoptions.py —— 页面、接口、表格导入必须同一套规则，
    否则会出现「页面上复用了、接口又新建一份」的重复客户档案。
    """
    try:
        return adoptions.resolve_customer(session, customer_id, customer_name)
    except LookupError as exc:
        raise ApiError("NOT_FOUND", str(exc)) from exc
    except ValueError as exc:
        raise ApiError("VALIDATION_FAILED", str(exc), field="customer_name") from exc


def _metric_dict(m: SpecMetric) -> dict:
    return {
        "key": m.key, "name": m.name, "unit": m.unit, "value_type": m.value_type,
        "better": m.better, "precision": m.precision,
        "applies_to": [s for s in (m.applies_to or "").split(",") if s],
        "group": m.category,
    }


def _product_dict(p: Product, ent: Entity | None, filled: int | None = None,
                 total: int | None = None) -> dict:
    out = {
        "id": p.id, "model": p.model, "name": p.name, "category": p.category,
        "category_label": config.category_label(p.category), "status": p.status,
        "entity": {
            "id": p.entity_id,
            "name": ent.name if ent else None,
            "kind": ent.kind if ent else None,
        },
        "datasheet_url": p.datasheet_url,
        # 备注（口径说明、来源限制、未公开项清单）必须回给调用方。
        # 只能写、不能读的字段等于不存在 —— 与 source_url 当初「网址看不到」
        # 是同一个毛病：PATCH 收进去了，GET 却不返回，调用方只能靠猜。
        "note": p.note,
    }
    if filled is not None and total is not None:
        out["specs_filled"] = filled
        out["specs_total"] = total
        out["completeness"] = round(filled / total, 4) if total else 0.0
    return out


def _spec_dict(s: ProductSpec, m: SpecMetric, src: SpecSource | None = None) -> dict:
    """一条参数。`source_url` / `source_title` 必须给出去 —— 只回 `source_id` 等于
    让调用方拿着一个内部编号，永远看不到「这个数是从哪来的」。"""
    return {
        "metric_key": m.key, "metric_name": m.name, "unit": m.unit,
        "value_num": s.value_num, "value_text": s.value_text,
        "display": format_number(s.value_num, m.precision) if s.value_num is not None else s.value_text,
        "condition": s.condition, "verified": s.verified, "confidence": s.confidence,
        "source_id": s.source_id,
        "source_url": (src.url if src else None),
        "source_title": (src.title if src else None),
        "updated_at": iso_utc(s.updated_at),
    }


def _source_map(session: Session, specs: list[ProductSpec]) -> dict[int, SpecSource]:
    """一次取齐这批参数用到的来源（避免每条一次 SELECT）。"""
    ids = [i for i in {s.source_id for s in specs if s.source_id} if i is not None]
    if not ids:
        return {}
    rows = session.exec(select(SpecSource).where(SpecSource.id.in_(ids))).all()
    return {r.id: r for r in rows}  # type: ignore[misc]


def _actor(principal: Principal) -> tuple[str, str]:
    return principal.name, ("token" if principal.kind == "token" else "user")


def _etag(payload: dict) -> str:
    """完整资源表示的指纹；元数据与关联对象变化也会更新版本。"""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return 'W/"' + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] + '"'


def _specs_of(session: Session, product_id: int) -> list[ProductSpec]:
    return list(session.exec(
        select(ProductSpec).where(ProductSpec.product_id == product_id)
    ).all())


def _product_payload(session: Session, product: Product) -> dict:
    """GET、PATCH 和版本检查共用一种资源表示，避免字段漂移。"""
    specs = sorted(_specs_of(session, product.id), key=lambda s: s.metric_id)
    metrics = {m.id: m for m in session.exec(select(SpecMetric).order_by(
        SpecMetric.display_order, SpecMetric.id
    )).all()}
    pool = metrics_for_categories(list(metrics.values()),
                                  {product.category} if product.category else set())
    present = {metrics[s.metric_id].key for s in specs if s.metric_id in metrics}
    payload = _product_dict(product, session.get(Entity, product.entity_id), len(specs), len(pool))
    srcs = _source_map(session, specs)
    payload["specs"] = [
        _spec_dict(s, metrics[s.metric_id], srcs.get(s.source_id))
        for s in specs if s.metric_id in metrics
    ]
    payload["missing_metrics"] = [m.key for m in pool if m.key not in present]
    payload["adoptions"] = [_adoption_dict(a, session) for a in sorted(
        _adoptions_of(session, product.id), key=lambda a: a.id
    )]
    return payload


def _filled_counts(session: Session) -> dict[int, int]:
    rows = session.exec(
        select(ProductSpec.product_id, func.count()).group_by(ProductSpec.product_id)  # type: ignore[arg-type]
    ).all()
    return {int(pid): int(n) for pid, n in rows}


# ── 校验 ───────────────────────────────────────────────────────────────────
def _check_category(category: str | None) -> str:
    if not category or category not in config.CATEGORY_LABEL:
        raise ApiError(
            "VALIDATION_FAILED",
            f"未知产品大类「{category or ''}」",
            field="category",
            hint="可选：" + "、".join(f"{c}（{label}）" for c, label in config.CATEGORY_LABEL.items()),
        )
    return category


def _check_status(status: str | None) -> str:
    value = (status or "active").strip()
    if value not in PRODUCT_STATUSES:
        raise ApiError(
            "VALIDATION_FAILED",
            f"status 只能是 {' / '.join(PRODUCT_STATUSES)}",
            field="status",
        )
    return value


def _clean_model(model: str | None) -> str:
    value = (model or "").strip()
    if not value:
        raise ApiError("VALIDATION_FAILED", "型号不能为空", field="model")
    if len(value) > 64:
        raise ApiError("VALIDATION_FAILED", "型号过长（≤64 字符）", field="model")
    return value


def _norm_name(name: str) -> str:
    return entity_names.key(name)


VALID_ENTITY_KINDS = ("self", "competitor", "customer")
VALID_ENTITY_TIERS = ("A", "B", "C")


def _resolve_entity_for_create(
    session: Session,
    entity_id: int | None,
    entity_name: str | None,
    force: bool,
    *,
    kind: str = "competitor",
    name_en: str | None = None,
    region: str | None = None,
    tier: str = "C",
) -> tuple[Entity, bool]:
    """返回 (公司, 是否本次新建)。

    「命中同名就复用」对建型号是正确的（型号必须挂在已有公司下），但对
    `POST /entities` 就会误导：调用方拿到 201 以为建成了，审计里还多一条
    「新建公司」的假记录。所以要连「是不是真的新建了」一起返回。

    末尾四个关键字参数只对**新建**生效，复用时一律忽略 —— 建型号时顺便建公司
    走的是默认值（competitor / C），不该因为型号请求里带了什么就改动已有公司。
    """
    if entity_id is not None:
        ent = session.get(Entity, entity_id)
        if ent is None:
            raise ApiError("NOT_FOUND", f"公司 id={entity_id} 不存在", field="entity_id")
        if ent.kind == "customer":
            raise ApiError("VALIDATION_FAILED", "客户不是竞品来源", field="entity_id")
        return ent, False

    name = (entity_name or "").strip()
    if not name:
        raise ApiError(
            "VALIDATION_FAILED", "需要 entity_id 或 entity_name",
            hint="已有公司传 entity_id；新公司传 entity_name",
        )
    exact, similar = lookups.find_entity(session, name)
    if exact is not None:
        return exact, False
    if similar and not force:
        raise ApiError(
            "ENTITY_SIMILAR",
            f"已存在相似公司「{similar[0].name}」",
            field="entity_name",
            hint="改用它的 entity_id；若确实是另一家，传 force=true",
            details=[_entity_dict(e) for e in similar[:5]],
        )
    ent = Entity(kind=kind, name=name, name_en=name_en, region=region, tier=tier)
    session.add(ent)
    session.flush()
    return ent, True


def _find_product_ci(session: Session, entity_id: int, model: str) -> Product | None:
    """同公司内按型号查（忽略大小写与首尾空白）。

    保留这一层包装而不是直接调 lookups：并发场景的测试会替换本函数来模拟
    「查的时候还没有、插入时已被别人建好」，名字是那个测试的接缝。
    """
    return lookups.find_product(session, entity_id, model)


# ── 幂等 ───────────────────────────────────────────────────────────────────
def purge_idempotency(session: Session, keep_days: int | None = None) -> int:
    """清理过期幂等记录。首次响应只在客户端重试窗口内有用，不能永久堆积。"""
    days = config.IDEMPOTENCY_KEEP_DAYS if keep_days is None else keep_days
    if days <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    # 与 audit.purge 同理：一条 DELETE，不把过期行全载入内存
    result = session.execute(
        delete(ApiIdempotency).where(ApiIdempotency.created_at < cutoff)
    )
    return int(result.rowcount or 0)


def _idem_key(principal: Principal, header: str | None) -> str | None:
    if not header:
        return None
    # token 与 user 的 id 各自独立；只拼数字会让两类主体意外撞键。
    owner = (
        f"token:{principal.token_id}" if principal.token_id is not None
        else f"user:{principal.user_id}" if principal.user_id is not None
        else f"name:{principal.name}"
    )
    return hashlib.sha256(f"{owner}:{header}".encode("utf-8")).hexdigest()


def _request_hash(body: BaseModel | None) -> str:
    payload = body.model_dump(mode="json", exclude={"dry_run"}) if body is not None else {}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _replay(
    session: Session, key: str | None, method: str, path: str, request_hash: str
) -> JSONResponse | None:
    if not key:
        return None
    row = session.get(ApiIdempotency, key)
    if row is None:
        return None
    if row.method != method or row.path != path or row.request_hash != request_hash:
        raise ApiError(
            "IDEMPOTENCY_KEY_REUSED",
            "同一个 Idempotency-Key 已用于另一个请求",
            field="Idempotency-Key",
            hint="每次不同的写操作请使用新的键；只有完全相同请求的重试才复用原键",
        )
    body = json.loads(row.response_json)
    body.setdefault("meta", {})["replayed"] = True
    return JSONResponse(body, status_code=row.status_code)


def _remember(
    session: Session, key: str | None, method: str, path: str,
    request_hash: str, response: JSONResponse,
) -> None:
    if not key:
        return
    # 旧版本或并发写入可能在当前事务里已有一条；同请求视为重放，
    # 异请求交给唯一索引与全局异常处理给出稳定 409。
    if session.get(ApiIdempotency, key) is not None:
        return
    session.add(ApiIdempotency(
        key=key, method=method, path=path, request_hash=request_hash,
        status_code=response.status_code,
        response_json=response.body.decode("utf-8"),
    ))


def _is_dry(request: Request, body: BaseModel | None = None) -> bool:
    if request.query_params.get("dry_run", "").lower() in ("1", "true", "yes"):
        return True
    return bool(getattr(body, "dry_run", False))


# ── 请求体 ─────────────────────────────────────────────────────────────────


# ── 查询面 ─────────────────────────────────────────────────────────────────
@router.get("/health")
def health(request: Request):
    """version 是**接口版本**（v1，路径前缀就是这个）；app_version 是**应用版本**。

    两个都返回，是因为「查部署的到底是哪一版」只能靠后者 —— 前者永远等于 v1。
    """
    return ok({"status": "ok", "version": "v1", "app_version": request.app.version})


@router.get("/context")
def get_context(
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    """给模型「先看一眼全局」的入口。逐个查询代价高，这个一次拿全骨架。"""
    entities = session.exec(select(Entity)).all()
    products = session.exec(select(Product)).all()
    metrics = session.exec(select(SpecMetric).order_by(SpecMetric.display_order)).all()
    spec_count = session.exec(select(func.count()).select_from(ProductSpec)).one()
    name_by_id = {e.id: e.name for e in entities}
    return ok({
        "counts": {
            "entities": len(entities), "products": len(products),
            "metrics": len(metrics), "specs": int(spec_count or 0),
        },
        "categories": [{"code": c, "label": label} for c, label in config.CATEGORY_LABEL.items()],
        "entities": [_entity_dict(e) for e in entities],
        "products": [
            {"id": p.id, "model": p.model, "category": p.category,
             "entity": name_by_id.get(p.entity_id)}
            for p in products
        ],
        "metric_keys": [
            {"key": m.key, "name": m.name, "unit": m.unit, "applies_to": m.applies_to}
            for m in metrics
        ],
        "hint": "写参数时 metric_key 请用 key，不要用中文名 —— 名称可能改，key 不会。",
    })


@router.get("/metrics")
def list_metrics(
    category: str | None = Query(default=None, description="只看某大类适用的指标"),
    q: str | None = Query(
        default=None,
        description="关键词：指标 key / 中文名 / 识别别名（如「静压」「pressure」）",
    ),
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    metrics = list(session.exec(select(SpecMetric).order_by(SpecMetric.display_order)).all())
    if category:
        _check_category(category)
        metrics = metrics_for_categories(metrics, {category})
    keyword = search.normalize(q)
    data = []
    for m in metrics:
        if keyword and not search.hits(m.key, m.name, m.aliases, m.category, keyword=keyword):
            continue
        item = _metric_dict(m)
        if keyword:
            item["matched"] = search.matched_fields(
                keyword, key=m.key, name=m.name, aliases=m.aliases, group=m.category
            )
        data.append(item)
    return ok(data, total=len(data), q=keyword)


@router.get("/entities")
def list_entities(
    kind: str | None = Query(default=None, description="self / competitor / customer"),
    q: str | None = Query(default=None, description="公司名关键词（中英文都匹配，空格分隔多个词）"),
    limit: int = Query(default=500, ge=1, le=2000, description="最多返回多少条"),
    cursor: int | None = Query(default=None, description="上一页最后一条的 id"),
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    rows = list(session.exec(select(Entity).order_by(Entity.id)).all())
    if kind:
        rows = [e for e in rows if e.kind == kind]
    keyword = search.normalize(q)
    if keyword:
        # 公司总量很小（几十条），在内存里筛比拼 SQL 条件更好读，也顺带支持多词
        rows = [e for e in rows if search.hits(e.name, e.name_en, keyword=keyword)]
    if cursor is not None:
        rows = [e for e in rows if (e.id or 0) > cursor]
    total = len(rows)
    has_more = total > limit
    rows = rows[:limit]
    data = []
    for e in rows:
        item = _entity_dict(e)
        if keyword:
            item["matched"] = search.matched_fields(keyword, name=e.name, name_en=e.name_en)
        data.append(item)
    # 与 /products 同一套分页说法：count 是本页条数，has_more + next_cursor 说明还有没有下一页。
    # total 保留给旧调用方：默认 limit=500 远大于实际公司数，它与「本页条数」取值相同；
    # 真超过 500 时它表示「匹配总数」—— 这本来就是 total 该表达的意思。
    return ok(
        data, total=total, count=len(data), has_more=has_more,
        next_cursor=data[-1]["id"] if has_more and data else None,
        q=keyword,
    )


@router.get("/products")
def list_products(
    entity_id: int | None = None,
    category: str | None = None,
    status: str | None = None,
    q: str | None = Query(
        default=None,
        description="关键词：型号 / 产品名 / 公司名（中英文），空格分隔多个词，按 AND 匹配",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: int | None = Query(default=None, description="上一页最后一条的 id"),
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    keyword = search.normalize(q)
    stmt = select(Product)
    if entity_id is not None:
        stmt = stmt.where(Product.entity_id == entity_id)
    if category:
        stmt = stmt.where(Product.category == _check_category(category))
    if status:
        stmt = stmt.where(Product.status == status)
    if keyword:
        # 原来只匹配 model 字面量：搜「村田」或搜产品名都搜不到。
        # 现在把公司名一起纳入，代价是一次 join（entity_id 上有索引）。
        # 每个词一个 WHERE，词之间是 AND、字段之间是 OR —— 与 search.hits 的语义一致。
        stmt = stmt.join(Entity, Entity.id == Product.entity_id)  # type: ignore[arg-type]
        for word in search.tokens(keyword):
            pat = search.pattern(word)
            stmt = stmt.where(
                or_(
                    Product.model.ilike(pat, escape=search.ESCAPE),
                    Product.name.ilike(pat, escape=search.ESCAPE),
                    Entity.name.ilike(pat, escape=search.ESCAPE),
                    Entity.name_en.ilike(pat, escape=search.ESCAPE),
                )
            )
    if cursor is not None:
        stmt = stmt.where(Product.id > cursor)  # type: ignore[operator]

    rows = list(session.exec(stmt.order_by(Product.id).limit(limit + 1)).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    filled = _filled_counts(session)
    metrics = list(session.exec(select(SpecMetric)).all())
    ents = {e.id: e for e in session.exec(select(Entity)).all()}

    data = []
    for p in rows:
        pool = metrics_for_categories(metrics, {p.category} if p.category else set())
        ent = ents.get(p.entity_id)
        item = _product_dict(p, ent, filled.get(p.id or 0, 0), len(pool))
        if keyword:
            item["matched"] = search.matched_fields(
                keyword,
                model=p.model,
                name=p.name,
                company=ent.name if ent else None,
                company_en=ent.name_en if ent else None,
            )
        data.append(item)
    # total 曾是「本页条数」，调用方据此以为库里只有 3 条。分开说清楚：
    # count = 本页条数，has_more + next_cursor = 还有没有下一页。
    return ok(
        data,
        count=len(data),
        has_more=has_more,
        next_cursor=rows[-1].id if has_more and rows else None,
        q=keyword,
    )


@router.get("/products/{product_id}")
def get_product(
    product_id: int,
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    product = session.get(Product, product_id)
    if product is None:
        raise ApiError("NOT_FOUND", f"型号 id={product_id} 不存在")
    payload = _product_payload(session, product)
    etag = _etag(payload)
    return ok(payload, etag=etag, headers={"ETag": etag})


@router.get("/products/{product_id}/specs")
def get_specs(
    product_id: int,
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    if session.get(Product, product_id) is None:
        raise ApiError("NOT_FOUND", f"型号 id={product_id} 不存在")
    metrics = {m.id: m for m in session.exec(select(SpecMetric)).all()}
    specs = _specs_of(session, product_id)
    srcs = _source_map(session, specs)
    return ok([_spec_dict(s, metrics[s.metric_id], srcs.get(s.source_id))
               for s in specs if s.metric_id in metrics])


@router.get("/adoptions")
def list_adoptions(
    product_id: int | None = Query(default=None),
    customer_id: int | None = Query(default=None),
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    """客户采用关系。按型号或按客户查都行 —— 两个方向都是真实需求。"""
    return ok(_adoptions_payload(session, product_id=product_id, customer_id=customer_id))


@router.post("/adoptions")
def create_adoption(
    body: AdoptionIn,
    request: Request,
    principal: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
):
    """记一条「某客户用了某款泵」。客户不存在会顺手建档（kind=customer）。"""
    if body.status not in ADOPTION_STATUS:
        raise ApiError("VALIDATION_FAILED",
                       f"status 只能是 {' / '.join(ADOPTION_STATUS)}", field="status")
    product = session.get(Product, body.product_id)
    if product is None:
        raise ApiError("NOT_FOUND", f"型号 id={body.product_id} 不存在")

    year, year_err = adoptions.validate_year(body.year)
    if year_err:
        raise ApiError("VALIDATION_FAILED", year_err, field="year")

    customer = _resolve_customer(session, body.customer_id, body.customer_name)
    if (why := adoptions.reject_self_adoption(product, customer)) is not None:
        raise ApiError("VALIDATION_FAILED", why, field="customer_id")
    dup = session.exec(
        select(Adoption).where(
            Adoption.customer_id == customer.id, Adoption.product_id == product.id
        )
    ).first()
    if dup is not None:
        raise ApiError(
            "ADOPTION_EXISTS",
            f"{customer.name} 对 {product.model} 已有记录",
            hint=f"用 PATCH /api/v1/adoptions/{dup.id} 改状态，而不是再记一条",
        )

    row = Adoption(
        customer_id=customer.id, product_id=product.id, status=body.status,
        year=year, note=(body.note or "").strip() or None,
    )
    session.add(row)
    session.flush()
    data = _adoption_dict(row, session)
    if _is_dry(request, body):
        session.rollback()
        return ok(data, dry_run=True, hint="预演：未落库")

    actor, kind = _actor(principal)
    audit.record(
        session, actor=actor, actor_kind=kind, action="create", object_type="adoption",
        object_id=row.id, label=f"{customer.name} · {product.model}", origin="api",
        changes=[{"field": "采用", "old": None, "new": ADOPTION_STATUS[body.status]}],
        request_id=_rid(),
    )
    session.commit()
    return ok(_adoption_dict(row, session), status=201)


@router.patch("/adoptions/{adoption_id}")
def patch_adoption(
    adoption_id: int,
    body: AdoptionPatch,
    _p: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
):
    row = session.get(Adoption, adoption_id)
    if row is None:
        raise ApiError("NOT_FOUND", f"采用记录 id={adoption_id} 不存在")
    if body.status is not None and body.status not in ADOPTION_STATUS:
        raise ApiError("VALIDATION_FAILED",
                       f"status 只能是 {' / '.join(ADOPTION_STATUS)}", field="status")

    year_err_msg = None
    if body.year is not None:
        _, year_err_msg = adoptions.validate_year(body.year)
        if year_err_msg:
            raise ApiError("VALIDATION_FAILED", year_err_msg, field="year")

    before = _adoption_dict(row, session)
    if body.status is not None:
        row.status = body.status
    if body.year is not None:
        row.year = body.year or None
    if body.note is not None:
        row.note = body.note.strip() or None
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.flush()
    after = _adoption_dict(row, session)
    changed = [{"field": k, "old": before.get(k), "new": after.get(k)}
               for k in ("status", "year", "note") if before.get(k) != after.get(k)]
    if not changed:
        session.rollback()
        return ok(after, hint="没有变化")
    actor, kind = _actor(_p)
    audit.record(
        session, actor=actor, actor_kind=kind, action="update", object_type="adoption",
        object_id=row.id, label=f"{after.get('customer')} · {after.get('model')}",
        origin="api", changes=changed, request_id=_rid(),
    )
    session.commit()
    return ok(after)


@router.delete("/adoptions/{adoption_id}")
def delete_adoption(
    adoption_id: int,
    _p: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
):
    row = session.get(Adoption, adoption_id)
    if row is None:
        raise ApiError("NOT_FOUND", f"采用记录 id={adoption_id} 不存在")
    data = _adoption_dict(row, session)
    source_ids = {row.source_id} if row.source_id is not None else set()
    session.delete(row)
    actor, kind = _actor(_p)
    audit.record(
        session, actor=actor, actor_kind=kind, action="delete", object_type="adoption",
        object_id=adoption_id, label=f"{data.get('customer')} · {data.get('model')}",
        origin="api", changes=[{"field": "采用", "old": "存在", "new": "已删除"}],
        request_id=_rid(),
    )
    session.flush()
    references.delete_unreferenced_sources(session, source_ids)
    session.commit()
    return ok({"deleted": adoption_id})


@router.get("/matrix")
def get_matrix(
    p: str | None = Query(default=None, description="型号 id，逗号分隔；省略则按默认选择"),
    _principal: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    """复用页面那套矩阵计算，保证「AI 看到的」与「人看到的」是同一份数据。"""
    products = list(session.exec(select(Product)).all())
    sset = settings_store.all_values(session)
    ids = _parse_ids(
        p, products,
        preferred_cat=sset["ui.default_category"],
        limit=sset["compare.max_products"],
    )
    data = _matrix_payload(session, ids, sset)
    return ok({
        "products": [
            {"id": pr.id, "model": pr.model, "category": pr.category,
             "entity": data["ent_by_id"][pr.entity_id].name if pr.entity_id in data["ent_by_id"] else None,
             "completeness": data["completeness"].get(pr.id, 0)}
            for pr in data["products"]
        ],
        "rows": [
            {
                "metric_key": r.metric.key, "metric": r.metric.name, "unit": r.metric.unit,
                "better": r.metric.better, "differs": r.differs, "has_missing": r.has_missing,
                "values": {
                    str(pid): {
                        "display": cell.display, "missing": cell.is_missing,
                        "best": pid in r.best, "verified": cell.verified,
                        "source_id": cell.source_id,
                    }
                    for pid, cell in r.cells.items()
                },
            }
            for r in data["rows"]
        ],
        "diff_total": data["diff_total"],
    })


@router.get("/changes")
def get_changes(
    since: str = Query(description="ISO 时间，如 2026-10-20T08:00:00Z"),
    limit: int = Query(default=200, ge=1, le=1000),
    cursor: str | None = Query(default=None, max_length=128, description="上一页 meta.next_cursor，原样传回"),
    _p: Principal = Depends(require_scope("read")),
    session: Session = Depends(get_session),
):
    """增量同步：给 AI 一次只拉「上次之后变过的东西」，不必全量重读。"""
    try:
        ts = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(
            "VALIDATION_FAILED", "since 不是合法 ISO 时间",
            field="since", hint="示例：2026-10-20T08:00:00Z",
        ) from None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)

    ts = ts.astimezone(timezone.utc)
    stmt = select(ProductSpec).where(ProductSpec.updated_at >= ts)
    if cursor is not None:
        try:
            cursor_time, raw_id = cursor.rsplit("|", 1)
            cursor_ts = datetime.fromisoformat(cursor_time.replace("Z", "+00:00"))
            cursor_id = int(raw_id)
            if cursor_ts.tzinfo is None or cursor_id < 1 or cursor_id > 2**63 - 1:
                raise ValueError()
            cursor_ts = cursor_ts.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise ApiError("VALIDATION_FAILED", "cursor 无效，请使用上次返回的 next_cursor",
                           field="cursor") from None
        stmt = stmt.where(or_(ProductSpec.updated_at > cursor_ts, and_(
            ProductSpec.updated_at == cursor_ts, ProductSpec.id > cursor_id
        )))
    specs = list(session.exec(
        stmt
        .order_by(ProductSpec.updated_at, ProductSpec.id)
        .limit(limit + 1)
    ).all())
    has_more = len(specs) > limit
    specs = specs[:limit]
    metrics = {m.id: m for m in session.exec(select(SpecMetric)).all()}
    products = {p.id: p for p in session.exec(select(Product)).all()}
    srcs = _source_map(session, specs)

    items = []
    for s in specs:
        p = products.get(s.product_id)
        if p is None:
            continue
        items.append({
            "product_id": p.id, "model": p.model, "category": p.category,
            "spec": (_spec_dict(s, metrics[s.metric_id], srcs.get(s.source_id))
                     if s.metric_id in metrics else None),
        })
    next_since = (iso_utc(specs[-1].updated_at) or since) if specs else since
    next_cursor = f"{iso_utc(specs[-1].updated_at)}|{specs[-1].id}" if specs else cursor
    return ok(items, total=len(items), next_since=next_since, next_cursor=next_cursor, has_more=has_more,
              hint="继续同步请保留 since 并传回 next_cursor；产品元信息及删除不在本接口范围内")


# ── 写入面 ─────────────────────────────────────────────────────────────────
@router.post("/entities")
def create_entity(
    body: EntityIn,
    request: Request,
    principal: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    key = _idem_key(principal, idempotency_key)
    request_hash = _request_hash(body)
    if (replayed := _replay(
        session, key, "POST", "/api/v1/entities", request_hash
    )) is not None:
        return replayed

    if body.kind not in VALID_ENTITY_KINDS:
        raise ApiError("VALIDATION_FAILED",
                       f"kind 只能是 {' / '.join(VALID_ENTITY_KINDS)}", field="kind")
    if body.tier not in VALID_ENTITY_TIERS:
        raise ApiError("VALIDATION_FAILED",
                       f"tier 只能是 {' / '.join(VALID_ENTITY_TIERS)}", field="tier")

    # 以前这里只传了名字，kind/name_en/region/tier 全部被丢弃 —— EntityIn 声明了
    # 这些字段却不生效，调用方传 kind=self 建出来的仍是 competitor。
    ent, created = _resolve_entity_for_create(
        session, None, body.name, body.force,
        kind=body.kind, name_en=body.name_en, region=body.region, tier=body.tier,
    )
    dry = _is_dry(request, body)
    data = _entity_dict(ent)
    if dry:
        session.rollback()
        resp = ok(data, dry_run=True, created=created, hint="预演：未落库")
    elif not created:
        # 同名公司已存在：不是错误，但也不能报 201「已创建」并记一条假的新建日志
        session.rollback()
        resp = ok(
            data, created=False,
            hint="同名公司已存在，直接复用；要改名称请用已有 id 建型号",
        )
    else:
        actor, kind = _actor(principal)
        audit.record(
            session, actor=actor, actor_kind=kind, action="create", object_type="entity",
            object_id=ent.id, label=ent.name, origin="api",
            changes=[{"field": "公司", "old": None, "new": ent.name}],
            request_id=_rid(),
        )
        resp = ok(data, status=201, created=True)
    if not dry and created:
        _remember(session, key, "POST", "/api/v1/entities", request_hash, resp)
        session.commit()
    return resp


@router.patch("/entities/{entity_id}")
def patch_entity(
    entity_id: int,
    body: EntityPatch,
    request: Request,
    principal: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
):
    """改公司元信息：名称、类型（本方/友商/客户）、英文名、地区、档位。

    存在的理由很实际：`POST /entities` 曾经把 kind/name_en/region/tier 全部丢弃
    （建出来一律是 competitor / C），而没有这个接口，已经建错的公司就只能靠改库。
    """
    ent = session.get(Entity, entity_id)
    if ent is None:
        raise ApiError("NOT_FOUND", f"公司 id={entity_id} 不存在")

    if body.kind is not None and body.kind not in VALID_ENTITY_KINDS:
        raise ApiError("VALIDATION_FAILED",
                       f"kind 只能是 {' / '.join(VALID_ENTITY_KINDS)}", field="kind")
    if body.tier is not None and body.tier not in VALID_ENTITY_TIERS:
        raise ApiError("VALIDATION_FAILED",
                       f"tier 只能是 {' / '.join(VALID_ENTITY_TIERS)}", field="tier")

    before = _entity_dict(ent)

    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise ApiError("VALIDATION_FAILED", "公司名不能为空", field="name")
        key = _norm_name(name)
        for other in session.exec(select(Entity)).all():
            if other.id != ent.id and _norm_name(other.name) == key:
                raise ApiError("ENTITY_EXISTS", f"公司名 {name} 已被占用", field="name")
        ent.name = name

    if body.kind is not None and body.kind != ent.kind:
        if body.kind == "customer":
            # 客户不是竞品来源：名下还有型号时改成客户，会让那些型号失去归属
            owned = session.exec(
                select(func.count()).select_from(Product).where(Product.entity_id == ent.id)
            ).one()
            if owned:
                raise ApiError(
                    "VALIDATION_FAILED",
                    f"该公司下有 {int(owned)} 个型号，不能改成客户",
                    field="kind",
                    hint="客户不是竞品来源；要保留型号就不能改成 customer",
                )
        ent.kind = body.kind

    if body.name_en is not None:
        ent.name_en = body.name_en.strip() or None
    if body.region is not None:
        ent.region = body.region.strip() or None
    if body.tier is not None:
        ent.tier = body.tier

    session.add(ent)
    after = _entity_dict(ent)
    changes = [
        {"field": label, "old": before[key], "new": after[key]}
        for key, label in (
            ("name", "名称"), ("kind", "类型"), ("name_en", "英文名"),
            ("region", "地区"), ("tier", "档位"),
        )
        if before[key] != after[key]
    ]

    if _is_dry(request, body):
        session.rollback()
        return ok(after, dry_run=True, hint="预演：未落库")
    if not changes:
        session.rollback()
        return ok(after, hint="没有变化")

    actor, actor_kind = _actor(principal)
    audit.record(
        session, actor=actor, actor_kind=actor_kind, action="update", object_type="entity",
        object_id=ent.id, label=before["name"], changes=changes, origin="api",
        note="改公司元信息", request_id=_rid(),
    )
    session.commit()
    return ok(after)


@router.post("/products")
def create_product(
    body: ProductIn,
    request: Request,
    principal: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    key = _idem_key(principal, idempotency_key)
    request_hash = _request_hash(body)
    if (replayed := _replay(
        session, key, "POST", "/api/v1/products", request_hash
    )) is not None:
        return replayed

    category = _check_category(body.category)
    model = _clean_model(body.model)
    status = _check_status(body.status)
    ent, _created = _resolve_entity_for_create(session, body.entity_id, body.entity_name, body.force)

    existing = _find_product_ci(session, ent.id, model)  # type: ignore[arg-type]
    if existing is not None:
        raise ApiError(
            "MODEL_EXISTS",
            f"{ent.name} 下已存在型号 {existing.model}",
            field="model",
            hint=f"用 PATCH /api/v1/products/{existing.id} 更新，或用 /api/v1/specs/batch 写参数",
            details={"product_id": existing.id},
        )

    product = Product(
        entity_id=ent.id,  # type: ignore[arg-type]
        model=model, name=(body.name or model).strip(), category=category,
        status=status,
    )
    session.add(product)
    session.flush()

    dry = _is_dry(request, body)
    data = _product_dict(product, ent, 0, len(metrics_for_categories(
        list(session.exec(select(SpecMetric)).all()), {category})))
    if dry:
        session.rollback()
        resp = ok(data, dry_run=True, hint="预演：未落库")
    else:
        actor, kind = _actor(principal)
        audit.record(
            session, actor=actor, actor_kind=kind, action="create", object_type="product",
            object_id=product.id, label=product.model, origin="api",
            changes=audit.diff({}, audit.product_snapshot(product), audit.PRODUCT_LABELS),
            request_id=_rid(),
        )
        resp = ok(data, status=201)
    if not dry:
        _remember(session, key, "POST", "/api/v1/products", request_hash, resp)
        session.commit()
    return resp


@router.patch("/products/{product_id}")
def patch_product(
    product_id: int,
    body: ProductPatch,
    request: Request,
    if_match: str | None = Header(default=None, alias="If-Match"),
    _p: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
):
    product = session.get(Product, product_id)
    if product is None:
        raise ApiError("NOT_FOUND", f"型号 id={product_id} 不存在")
    before_meta = audit.product_snapshot(product)

    specs = _specs_of(session, product_id)
    current_etag = _etag(_product_payload(session, product))
    if if_match and if_match.strip() != current_etag:
        raise ApiError(
            "CONFLICT_VERSION",
            "资源已被他人修改",
            hint="重新 GET 取最新 ETag 后再改；不要用旧数据覆盖新数据",
            details={"current_etag": current_etag},
        )

    if body.model is not None:
        model = _clean_model(body.model)
        other = _find_product_ci(session, product.entity_id, model)
        if other is not None and other.id != product.id:
            raise ApiError("MODEL_EXISTS", f"型号 {model} 已被同公司另一条记录占用", field="model")
        product.model = model
    if body.name is not None:
        product.name = body.name.strip() or product.model
    if body.status is not None:
        product.status = _check_status(body.status)
    if body.datasheet_url is not None:
        product.datasheet_url = safe_url(body.datasheet_url)
    if body.note is not None:
        product.note = body.note.strip() or None
    if body.category is not None and body.category != product.category:
        category = _check_category(body.category)
        if specs:
            raise ApiError(
                "CATEGORY_CONFLICT",
                f"该型号已有 {len(specs)} 条参数，不能更换大类",
                field="category",
                hint="先清空参数，或另建一个型号",
            )
        product.category = category

    session.add(product)
    dry = _is_dry(request, body)
    data = _product_payload(session, product)
    if dry:
        session.rollback()
        return ok(data, dry_run=True, hint="预演：未落库")
    actor, kind = _actor(_p)
    audit.record(
        session, actor=actor, actor_kind=kind, action="update", object_type="product",
        object_id=product.id, label=product.model, origin="api",
        changes=audit.diff(before_meta, audit.product_snapshot(product), audit.PRODUCT_LABELS),
        request_id=_rid(),
    )
    session.commit()
    return ok(
        data,
        headers={"ETag": _etag(data)},
    )


@router.delete("/products/{product_id}")
def delete_product(
    product_id: int,
    confirm: bool = Query(default=False, description="必须显式传 true"),
    _p: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
):
    product = session.get(Product, product_id)
    if product is None:
        raise ApiError("NOT_FOUND", f"型号 id={product_id} 不存在")
    if not confirm:
        raise ApiError(
            "CONFIRM_REQUIRED", "删除不可撤销，需要 confirm=true",
            hint=f"将删除型号 {product.model}、全部参数及客户采用记录",
        )
    specs = _specs_of(session, product_id)
    adoptions_rows = session.exec(
        select(Adoption).where(Adoption.product_id == product_id)
    ).all()
    snapshot = audit.spec_snapshot(session, product_id)
    actor, kind = _actor(_p)
    audit.record(
        session, actor=actor, actor_kind=kind, action="delete", object_type="product",
        object_id=product_id, label=product.model, origin="api",
        changes=[{"field": k, "old": v, "new": None} for k, v in snapshot.items()],
        note=(
            f"删除型号、{len(specs)} 项参数及 {len(adoptions_rows)} 条客户采用记录"
        ),
        request_id=_rid(),
    )
    source_ids = {s.source_id for s in specs if s.source_id is not None}
    source_ids.update(a.source_id for a in adoptions_rows if a.source_id is not None)
    for row in adoptions_rows:
        session.delete(row)
    for s in specs:
        session.delete(s)
    session.flush()  # 无 relationship 时，先删子表再删父表，避免外键报错
    removed_sources = references.delete_unreferenced_sources(session, source_ids)
    session.delete(product)
    session.commit()
    return ok({
        "deleted_product_id": product_id,
        "deleted_specs": len(specs),
        "deleted_adoptions": len(adoptions_rows),
        "deleted_sources": removed_sources,
    })


@router.post("/specs/batch")
def batch_specs(
    body: SpecBatch,
    request: Request,
    principal: Principal = Depends(require_scope("write")),
    session: Session = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """批量写参数。逐项返回状态 —— 部分成功必须显式，不能让调用方以为全成了。"""
    key = _idem_key(principal, idempotency_key)
    request_hash = _request_hash(body)
    if (replayed := _replay(
        session, key, "POST", "/api/v1/specs/batch", request_hash
    )) is not None:
        return replayed
    if not body.items:
        raise ApiError("VALIDATION_FAILED", "items 不能为空", field="items")
    if len(body.items) > config.IMPORT_MAX_ROWS:
        raise ApiError(
            "VALIDATION_FAILED",
            f"单次最多写入 {config.IMPORT_MAX_ROWS} 项",
            field="items",
        )

    metrics = {m.key: m for m in session.exec(select(SpecMetric)).all()}
    metric_by_id = {m.id: m for m in metrics.values()}
    touched = {item.product_id for item in body.items}

    # 一次性取齐，别在循环里逐项查：50 项原本要 174 条 SQL（实测）
    products_by_id: dict[int, Product] = {
        p.id: p for p in session.exec(
            select(Product).where(Product.id.in_(touched))  # type: ignore[attr-defined]
        ).all()
    }
    specs_by_key: dict[tuple[int, int], ProductSpec] = {
        (s.product_id, s.metric_id): s for s in session.exec(
            select(ProductSpec).where(ProductSpec.product_id.in_(touched))  # type: ignore[attr-defined]
        ).all()
    }
    specs_by_pid: dict[int, list[ProductSpec]] = {}
    for s in specs_by_key.values():
        specs_by_pid.setdefault(s.product_id, []).append(s)
    before_by_pid = {
        pid: audit.spec_snapshot(session, pid, metric_by_id, specs_by_pid.get(pid, []))
        for pid in touched
    }
    results: list[dict] = []
    applied = 0
    dry = _is_dry(request, body)
    rid = _rid()
    actor, kind = _actor(principal)
    old_source_ids: set[int] = set()
    source_holder: list[SpecSource] = []

    def api_source() -> SpecSource | None:
        """只在确有成功写入时建来源，整批全被拒时不留下空来源。"""
        if dry:
            return None
        if not source_holder:
            src = SpecSource(
                kind="api",
                title=f"{actor} 批量写入参数",
                captured_at=datetime.now(timezone.utc),
                note=f"API {kind} {actor}；请求 {rid}",
            )
            session.add(src)
            session.flush()
            source_holder.append(src)
        return source_holder[0]

    for idx, item in enumerate(body.items):
        base = {"index": idx, "product_id": item.product_id, "metric_key": item.metric_key}
        product = products_by_id.get(item.product_id)
        if product is None:
            results.append({**base, "ok": False, "code": "NOT_FOUND", "message": "型号不存在"})
            continue
        metric = metrics.get(item.metric_key)
        if metric is None:
            results.append({
                **base, "ok": False, "code": "VALIDATION_FAILED",
                "message": f"指标 {item.metric_key} 不在字典中",
                "hint": "GET /api/v1/metrics 取可用 key",
            })
            continue
        scope = {s.strip() for s in (metric.applies_to or "").split(",") if s.strip()}
        if scope and product.category and product.category not in scope:
            results.append({
                **base, "ok": False, "code": "CATEGORY_CONFLICT",
                "message": f"{metric.key} 不适用于 {config.category_label(product.category)}",
            })
            continue

        existing = specs_by_key.get((product.id, metric.id))  # type: ignore[arg-type]

        if item.action == "delete":
            if existing is None:
                results.append({**base, "ok": True, "action": "noop", "message": "原本就没有该项"})
            else:
                if existing.source_id is not None:
                    old_source_ids.add(existing.source_id)
                session.delete(existing)
                specs_by_key.pop((product.id, metric.id), None)  # type: ignore[arg-type]
                applied += 1
                results.append({**base, "ok": True, "action": "deleted"})
            continue

        if item.action != "upsert":
            results.append({
                **base, "ok": False, "code": "VALIDATION_FAILED",
                "message": "action 只能是 upsert 或 delete",
            })
            continue

        num, text = item.value_num, item.value_text
        if metric.value_type == "number":
            if num is None:
                results.append({
                    **base, "ok": False, "code": "VALIDATION_FAILED",
                    "message": f"{metric.name} 需要数值，请传 value_num",
                })
                continue
            conv = units.convert(num, item.unit or metric.unit, metric.unit)
            if not conv.ok:
                results.append({
                    **base, "ok": False, "code": "VALIDATION_FAILED", "message": conv.reason,
                })
                continue
            if conv.converted:
                base["converted"] = f"{num} {item.unit} → {conv.value} {metric.unit}"
            num = conv.value
            text = None
        else:
            if not (text or "").strip():
                results.append({
                    **base, "ok": False, "code": "VALIDATION_FAILED",
                    "message": f"{metric.name} 需要文本，请传 value_text",
                })
                continue
            # 文本型电压（驱动电压）统一「数值 + 口径」写法；口径不明就不动，标出来
            vt = units.normalize_voltage_text(text) if units.is_voltage_unit(metric.unit) else None
            if vt is not None:
                if vt.converted:
                    base["converted"] = f"{text} → {vt.text}"
                if vt.needs_review:
                    base["needs_review"] = vt.note
                text = vt.text
            num = None

        if existing:
            if not dry and existing.source_id is not None:
                old_source_ids.add(existing.source_id)
            src = api_source()
            existing.value_num, existing.value_text = num, text
            existing.condition = item.condition
            existing.verified = item.verified
            existing.confidence = clamp_confidence(item.confidence)
            if src is not None:
                existing.source_id = src.id
            existing.updated_at = datetime.now(timezone.utc)
            session.add(existing)
            action = "updated"
        else:
            src = api_source()
            created = ProductSpec(
                product_id=product.id, metric_id=metric.id,
                value_num=num, value_text=text, condition=item.condition,
                source_id=src.id if src is not None else None,
                confidence=clamp_confidence(item.confidence),
                verified=item.verified,
            )
            session.add(created)
            # 同一批里重复提交同一 (型号, 指标) 时，第二项应更新第一项，
            # 否则会撞上 (product_id, metric_id) 唯一索引，整批 500。
            specs_by_key[(product.id, metric.id)] = created  # type: ignore[index]
            specs_by_pid.setdefault(product.id, []).append(created)  # type: ignore[arg-type]
            action = "created"
        applied += 1
        results.append({**base, "ok": True, "action": action})

    if dry:
        session.rollback()
        resp = ok({"results": results, "applied": applied}, dry_run=True,
                  hint="预演：未落库，results 为「将会发生」的结果")
    else:
        session.flush()   # 新增项要先落库，否则「改后」快照看不到它们
        for pid in touched:
            product = products_by_id.get(pid)
            if product is None:
                continue
            changes = audit.diff(before_by_pid.get(pid, {}),
                                 audit.spec_snapshot(session, pid, metric_by_id))
            audit.record(
                session, actor=actor, actor_kind=kind, action="update", object_type="spec",
                object_id=pid, label=product.model, origin="api",
                changes=changes, note=f"批量写入 {applied} 项", request_id=rid,
            )
        references.delete_unreferenced_sources(session, old_source_ids)
        resp = ok({"results": results, "applied": applied},
                  failed=sum(1 for r in results if not r.get("ok")))
    if not dry:
        _remember(session, key, "POST", "/api/v1/specs/batch", request_hash, resp)
        session.commit()
    return resp


@router.post("/import")
def api_import_rows(
    body: ImportIn,
    request: Request,
    principal: Principal = Depends(require_scope("ingest")),
    session: Session = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """与页面上的 Excel/CSV 导入共用同一套校验，只是输入换成 JSON 行。"""
    key = _idem_key(principal, idempotency_key)
    request_hash = _request_hash(body)
    if (replayed := _replay(
        session, key, "POST", "/api/v1/import", request_hash
    )) is not None:
        return replayed
    if not body.rows:
        raise ApiError("VALIDATION_FAILED", "rows 不能为空", field="rows")
    if len(body.rows) > config.IMPORT_MAX_ROWS:
        raise ApiError(
            "VALIDATION_FAILED",
            f"单次最多导入 {config.IMPORT_MAX_ROWS} 行",
            field="rows",
        )
    headers: list[str] = []
    for row in body.rows:
        for column in row:
            if column not in headers:
                headers.append(column)
    dry = _is_dry(request, body)
    report = import_rows(
        session, body.rows, headers,
        batch_note=body.note or "API 导入",
        commit=False,
    )
    if not dry:
        actor, kind = _actor(principal)
        audit.log_import(session, report, actor=actor, actor_kind=kind, origin="api",
                         request_id=_rid())
        resp = ok(report.as_dict(), dry_run=False)
        _remember(session, key, "POST", "/api/v1/import", request_hash, resp)
        session.commit()
    else:
        session.rollback()
        resp = ok(report.as_dict(), dry_run=True)
    return resp


# ── 市场消息推送（Agent → /news 时间线）────────────────────────────────────
def _news_push_source(session: Session) -> NewsSource:
    """取或建 Agent 推送的保留源。所有推送消息都挂在它下面，便于统一清理。"""
    row = session.exec(
        select(NewsSource).where(NewsSource.url == NEWS_PUSH_SOURCE_URL)
    ).first()
    if row is None:
        row = NewsSource(
            name=NEWS_PUSH_SOURCE_NAME,
            url=NEWS_PUSH_SOURCE_URL,
            kind="push",
            lang="zh",
            enabled=True,
        )
        session.add(row)
        session.flush()
    else:
        # 早前若被手工停用或改过 kind，推送仍应可用；这里只纠正，不动名称。
        if row.kind != "push":
            row.kind = "push"
        if not row.enabled:
            row.enabled = True
        session.add(row)
    return row


def _news_push_entity(
    session: Session, item, index: int
) -> Entity | None:
    """按 entity_id / entity_name 找公司；找不到就报错，不隐式新建档案。"""
    if item.entity_id is not None:
        ent = session.get(Entity, item.entity_id)
        if ent is None:
            raise ApiError(
                "NOT_FOUND",
                f"公司 id={item.entity_id} 不存在",
                field=f"items[{index}].entity_id",
            )
        return ent
    name = (item.entity_name or "").strip()
    if not name:
        return None
    exact, similar = lookups.find_entity(session, name)
    if exact is None:
        hint = (
            f"相近的公司是「{similar[0].name}」，改用它的 entity_id"
            if similar
            else "先用公司接口建好公司档案，再推送；或省略 entity 字段表示不归属"
        )
        raise ApiError(
            "NOT_FOUND",
            f"公司「{name}」不存在",
            field=f"items[{index}].entity_name",
            hint=hint,
        )
    return exact


_NEWS_PUSH_MEDIA_FIELDS = ("image_url", "kicker", "category", "avatar_url")


def _news_push_url(raw: str | None) -> str | None:
    """可选媒体外链：只收 http(s)，非法或超长就拒绝该字段（None），不拖累整批。"""
    text = (raw or "").strip()
    if not text:
        return None
    url = safe_url(text)
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    if len(url) > 1000:
        return None
    return url


def _news_push_text(raw: str | None, limit: int) -> str | None:
    """kicker/category：去首尾空白，空字符串存 NULL，超长截断到列宽。"""
    text = (raw or "").strip()
    if not text:
        return None
    return text[:limit].strip() or None


@router.post("/news")
def push_news(
    body: NewsPushIn,
    request: Request,
    principal: Principal = Depends(require_scope("ingest")),
    session: Session = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Agent 批量把市场消息推进 /news 动态流。

    收标题、链接、摘要、配图、发布时间与归属公司；链接按规范化地址去重，
    同一条消息重复推送不会写两遍。首次写入会创建保留源「Agent 推送」。
    """
    key = _idem_key(principal, idempotency_key)
    request_hash = _request_hash(body)
    if (replayed := _replay(
        session, key, "POST", "/api/v1/news", request_hash
    )) is not None:
        return replayed

    source = _news_push_source(session)
    source_id, source_name = source.id, source.name
    default_lang = (settings_store.get_value(session, "news.default_lang") or "zh").strip().lower()
    if default_lang not in ("zh", "en"):
        default_lang = "zh"
    now = datetime.now(timezone.utc)
    prepared: list[dict] = []
    for index, item in enumerate(body.items):
        title = news_fetch.clean_text(item.title, news_fetch.TITLE_LIMIT)
        if not title:
            raise ApiError(
                "VALIDATION_FAILED", "标题不能为空", field=f"items[{index}].title"
            )
        summary = news_fetch.clean_text(item.summary, news_fetch.SUMMARY_LIMIT) or None
        raw_url = (item.url or "").strip()
        url: str | None = None
        if raw_url:
            url = safe_url(raw_url)
            if not url or not url.lower().startswith(("http://", "https://")):
                raise ApiError(
                    "VALIDATION_FAILED",
                    "链接必须是 http(s) 地址",
                    field=f"items[{index}].url",
                )
        # 媒体字段按说明宽松处理：非法/超长 URL 只丢该字段，kicker/category 清洗后存 NULL。
        image_url = _news_push_url(item.image_url)
        kicker = _news_push_text(item.kicker, 200)
        category = _news_push_text(item.category, 100)
        avatar_url = _news_push_url(item.avatar_url)
        published = item.published_at or now
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        published = published.astimezone(timezone.utc)
        entity = _news_push_entity(session, item, index)
        lang = (item.lang or default_lang).strip().lower()
        if lang not in ("zh", "en"):
            raise ApiError(
                "VALIDATION_FAILED",
                "lang 只能是 zh 或 en",
                field=f"items[{index}].lang",
            )
        guid = (item.guid or "").strip()
        if not guid and not url:
            guid = "push:" + hashlib.sha1(
                f"{title}|{published.isoformat()}".encode("utf-8")
            ).hexdigest()
        dedupe = news_fetch.dedupe_key_for(url, source.id or 0, guid or (url or ""), title)
        prepared.append({
            "title": title,
            "url": url,
            "image_url": image_url,
            "kicker": kicker,
            "category": category,
            "avatar_url": avatar_url,
            "summary": summary,
            "published_at": published,
            "entity": entity,
            "entity_id": entity.id if entity else None,
            "entity_name": entity.name if entity else None,
            "lang": lang,
            "guid": guid or (url or ""),
            "dedupe_key": dedupe,
        })

    keys = [p["dedupe_key"] for p in prepared]
    existing_rows = {
        row.dedupe_key: row
        for row in session.exec(select(NewsItem).where(NewsItem.dedupe_key.in_(keys))).all()
    }
    seen: set[str] = set()
    aligned: list[tuple[dict, NewsItem | None, str, dict[str, str | None]]] = []
    created = updated = duplicated = 0
    for rec in prepared:
        dedupe = rec["dedupe_key"]
        if dedupe in seen:
            duplicated += 1
            aligned.append((rec, None, "duplicated", {f: rec[f] for f in _NEWS_PUSH_MEDIA_FIELDS}))
            continue
        seen.add(dedupe)
        row = existing_rows.get(dedupe)
        if row is not None:
            # 重复推送不重写标题/摘要/链接/时间，只给原来为空的媒体字段补值；已有值不覆盖。
            changed = False
            for field in _NEWS_PUSH_MEDIA_FIELDS:
                incoming = rec[field]
                if incoming is not None and not getattr(row, field):
                    setattr(row, field, incoming)
                    changed = True
            if changed:
                session.add(row)
                updated += 1
                outcome = "updated"
            else:
                duplicated += 1
                outcome = "duplicated"
            aligned.append((rec, row, outcome, {f: getattr(row, f) for f in _NEWS_PUSH_MEDIA_FIELDS}))
            continue
        row = NewsItem(
            source_id=source.id,
            entity_id=rec["entity_id"],
            guid=rec["guid"],
            url=rec["url"],
            image_url=rec["image_url"],
            kicker=rec["kicker"],
            category=rec["category"],
            avatar_url=rec["avatar_url"],
            title=rec["title"],
            summary=rec["summary"],
            lang=rec["lang"],
            published_at=rec["published_at"],
            fetched_at=now,
            dedupe_key=dedupe,
        )
        session.add(row)
        aligned.append((rec, row, "created", {f: rec[f] for f in _NEWS_PUSH_MEDIA_FIELDS}))
        created += 1
    dry = _is_dry(request, body)
    if dry:
        session.rollback()
    else:
        session.flush()
        if created:
            actor, kind = _actor(principal)
            audit.record(
                session,
                actor=actor,
                actor_kind=kind,
                action="create",
                object_type="news_item",
                label=f"{created} 条市场消息",
                origin="api",
                changes=[{"field": "推送", "old": None, "new": f"{created} 条"}],
                note=f"来源 {source.name}，补全 {updated} 条，重复 {duplicated} 条",
                request_id=_rid(),
            )
        if updated:
            actor, kind = _actor(principal)
            audit.record(
                session,
                actor=actor,
                actor_kind=kind,
                action="update",
                object_type="news_item",
                label=f"{updated} 条市场消息补齐媒体字段",
                origin="api",
                changes=[{"field": "补字段", "old": None, "new": f"{updated} 条"}],
                note=f"来源 {source.name}，重复推送只补空字段",
                request_id=_rid(),
            )

    data_items = [
        {
            "id": row.id if row is not None else None,
            "title": rec["title"],
            "url": rec["url"],
            "image_url": shown["image_url"],
            "kicker": shown["kicker"],
            "category": shown["category"],
            "avatar_url": shown["avatar_url"],
            "published_at": iso_utc(rec["published_at"]),
            "entity": rec["entity_name"],
            "status": status,
        }
        for rec, row, status, shown in aligned
    ]
    data = {
        "source": {"id": source_id, "name": source_name},
        "items": data_items,
        "created": created,
        "updated": updated,
        "duplicated": duplicated,
    }
    if dry:
        return ok(data, dry_run=True, hint="预演：未落库，status=created/updated 表示将会写入")
    resp = ok(data, status=201 if created else 200)
    _remember(session, key, "POST", "/api/v1/news", request_hash, resp)
    session.commit()
    return resp


# ── 令牌管理 ───────────────────────────────────────────────────────────────
@router.get("/tokens")
def list_tokens(
    _p: Principal = Depends(require_scope("admin")),
    session: Session = Depends(get_session),
):
    return ok([
        {
            "id": t.id, "name": t.name, "prefix": t.prefix, "scopes": t.scopes,
            "created_at": iso_utc(t.created_at),
            "last_used_at": iso_utc(t.last_used_at),
            "expires_at": iso_utc(t.expires_at),
            "revoked": t.revoked_at is not None,
        }
        for t in tokens.list_tokens(session)
    ])


@router.post("/tokens")
def create_token(
    body: TokenIn,
    principal: Principal = Depends(require_scope("admin")),
    session: Session = Depends(get_session),
):
    raw, row = tokens.create_token(
        session, name=body.name, scopes=body.scopes,
        created_by=principal.name, expires_days=body.expires_days,
    )
    audit.record(
        session, actor=principal.name, actor_kind="token" if principal.kind == "token" else "user",
        action="create", object_type="token", object_id=row.id, label=row.name,
        changes=[{"field": "scope", "old": None, "new": row.scopes}],
        note="通过 API 签发令牌", request_id=_rid(),
    )
    session.commit()
    return ok({
        "id": row.id, "name": row.name, "scopes": row.scopes,
        "token": raw,
        "hint": "明文令牌只显示这一次，请立刻保存",
    }, status=201)


@router.delete("/tokens/{token_id}")
def revoke_token(
    token_id: int,
    _p: Principal = Depends(require_scope("admin")),
    session: Session = Depends(get_session),
):
    if not tokens.revoke(session, token_id):
        raise ApiError("NOT_FOUND", "令牌不存在或已撤销")
    audit.record(
        session, actor=_p.name, actor_kind="token" if _p.kind == "token" else "user",
        action="delete", object_type="token", object_id=token_id, label=f"令牌 #{token_id}",
        changes=[{"field": "状态", "old": "有效", "new": "已吊销"}],
        note="通过 API 吊销令牌", request_id=_rid(),
    )
    session.commit()
    return ok({"id": token_id, "revoked": True})


# ── 审计日志（只读）────────────────────────────────────────────────────────
@router.get("/audit")
def get_audit_log(
    since: str | None = Query(default=None, description="ISO 时间，含"),
    until: str | None = Query(default=None, description="ISO 时间，含"),
    actor: str | None = None,
    action: str | None = None,
    object_type: str | None = None,
    origin: str | None = None,
    q: str | None = Query(default=None, description="型号 / 指标 / 值 / 备注 关键词"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _p: Principal = Depends(require_scope("admin")),
    session: Session = Depends(get_session),
):
    """「谁改了什么」的机器可读版本。要求 admin scope —— 日志本身是敏感数据。"""

    def _ts(value: str | None, field: str) -> datetime | None:
        if not value:
            return None
        try:
            ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ApiError("VALIDATION_FAILED", f"{field} 不是合法 ISO 时间", field=field) from None
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)

    rows, total = audit.query(
        session,
        since=_ts(since, "since"),
        until=_ts(until, "until"),
        actor=actor, action=action, object_type=object_type, origin=origin, q=q,
        limit=limit, offset=offset,
    )
    return ok(
        [
            {
                "id": r.id,
                "at": iso_utc(r.at),
                "actor": r.actor,
                "actor_kind": r.actor_kind,
                "action": r.action,
                "object_type": r.object_type,
                "object_id": r.object_id,
                "object_label": r.object_label,
                "origin": r.origin,
                "request_id": r.request_id,
                "changes": audit.parse_changes(r),
                "note": r.note,
            }
            for r in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


# ── 发现面：给 AI 的工具清单 ───────────────────────────────────────────────
@router.get("/tools")
def tool_manifest(_p: Principal = Depends(require_scope("read"))):
    """按 OpenAI function-calling 的形态描述关键操作。

    单独维护而不从 OpenAPI 自动生成：OpenAPI 的 schema 是给代码生成器看的，
    这里的 descriptions 是给模型看的，两者关注点不同，硬合并会两头都不好用。
    """
    tools = [
        {
            "name": "get_context",
            "method": "GET", "path": "/api/v1/context",
            "description": "一次拿到库里的骨架：公司、型号、指标 key 与数量。动手前先调它。",
            "scope": "read",
        },
        {
            "name": "search_products",
            "method": "GET", "path": "/api/v1/products",
            "description": (
                "检索型号：q 同时匹配型号、产品名、公司名（中英文），空格分隔多个词按 AND；"
                "可再叠加 entity_id/category/status。每条结果带 matched 说明命中了哪个字段。"
            ),
            "scope": "read",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "integer"},
                    "category": {"type": "string", "enum": list(config.CATEGORY_LABEL)},
                    "status": {"type": "string", "enum": list(PRODUCT_STATUSES)},
                    "q": {"type": "string",
                          "description": "型号 / 产品名 / 公司名关键词，空格分隔多个词"},
                    "limit": {"type": "integer", "maximum": 200, "default": 50},
                    "cursor": {"type": "integer", "description": "上一页最后一条 id"},
                },
            },
        },
        {
            "name": "search_companies",
            "method": "GET", "path": "/api/v1/entities",
            "description": "按名称检索公司（中文名与英文名都匹配），可按 kind 过滤自研/友商/客户。",
            "scope": "read",
            "parameters": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "公司名关键词"},
                    "kind": {"type": "string", "enum": list(VALID_ENTITY_KINDS)},
                },
            },
        },
        {
            "name": "update_entity",
            "method": "PATCH", "path": "/api/v1/entities/{entity_id}",
            "description": (
                "改公司元信息：名称、类型（self 本方 / competitor 友商 / customer 客户）、"
                "英文名、地区、档位。只传要改的字段。名下有型号的公司不能改成客户。"
            ),
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["entity_id"],
                "properties": {
                    "entity_id": {"type": "integer"},
                    "name": {"type": "string"},
                    "kind": {"type": "string", "enum": list(VALID_ENTITY_KINDS)},
                    "name_en": {"type": "string"},
                    "region": {"type": "string"},
                    "tier": {"type": "string", "enum": list(VALID_ENTITY_TIERS)},
                    "dry_run": {"type": "boolean"},
                },
            },
        },
        {
            "name": "create_entity",
            "method": "POST", "path": "/api/v1/entities",
            "description": (
                "新建公司（self 本方 / competitor 友商 / customer 客户）。"
                "名称与已有公司相近时返回 409；确认是另一家再传 force=true。"
            ),
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["name"],
                "properties": {
                    "name": {"type": "string", "description": "公司名称"},
                    "kind": {"type": "string", "enum": list(VALID_ENTITY_KINDS)},
                    "name_en": {"type": "string"},
                    "region": {"type": "string"},
                    "tier": {"type": "string", "enum": list(VALID_ENTITY_TIERS)},
                    "force": {"type": "boolean", "description": "名称相近时仍新建"},
                    "dry_run": {"type": "boolean"},
                },
            },
        },
        {
            "name": "search_metrics",
            "method": "GET", "path": "/api/v1/metrics",
            "description": (
                "检索指标字典：q 匹配 key / 中文名 / 识别别名 / 指标组；"
                "写参数前用它确认 key 与适用范围。"
            ),
            "scope": "read",
            "parameters": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "如「静压」「pressure」「flow」"},
                    "category": {"type": "string", "enum": list(config.CATEGORY_LABEL)},
                },
            },
        },
        {
            "name": "get_product",
            "method": "GET", "path": "/api/v1/products/{product_id}",
            "description": "型号详情：全部参数、缺失项、完整度、ETag。",
            "scope": "read",
            "parameters": {
                "type": "object", "required": ["product_id"],
                "properties": {"product_id": {"type": "integer"}},
            },
        },
        {
            "name": "list_adoptions",
            "method": "GET", "path": "/api/v1/adoptions",
            "description": "客户采用关系：谁在用哪款泵。可按 product_id 或 customer_id 过滤。",
            "scope": "read",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer", "description": "被采用的型号"},
                    "customer_id": {"type": "integer", "description": "客户公司 id"},
                },
            },
        },
        {
            "name": "create_adoption",
            "method": "POST", "path": "/api/v1/adoptions",
            "description": "记一条客户采用（客户名不存在会顺手建档）。同一客户+型号重复会返回 409。",
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["product_id"],
                "properties": {
                    "product_id": {"type": "integer"},
                    "customer_id": {"type": "integer"},
                    "customer_name": {"type": "string", "description": "客户名；与 customer_id 二选一"},
                    "status": {"type": "string", "enum": list(ADOPTION_STATUS)},
                    "year": {"type": "integer"},
                    "note": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                },
            },
        },
        {
            "name": "update_adoption",
            "method": "PATCH", "path": "/api/v1/adoptions/{adoption_id}",
            "description": "改进度（传闻→送样→导入设计→量产→已停用）、年份、备注。",
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["adoption_id"],
                "properties": {
                    "adoption_id": {"type": "integer"},
                    "status": {"type": "string", "enum": list(ADOPTION_STATUS)},
                    "year": {"type": "integer"},
                    "note": {"type": "string"},
                },
            },
        },
        {
            "name": "delete_adoption",
            "method": "DELETE", "path": "/api/v1/adoptions/{adoption_id}",
            "description": "删除一条客户采用记录。删除前建议先 list_adoptions 确认是哪一条。",
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["adoption_id"],
                "properties": {"adoption_id": {"type": "integer"}},
            },
        },
        {
            "name": "compare_products",
            "method": "GET", "path": "/api/v1/matrix",
            "description": "横向对比：返回指标行与各型号的值、是否缺失、是否最优。",
            "scope": "read",
            "parameters": {
                "type": "object",
                "properties": {"p": {"type": "string", "description": "型号 id，逗号分隔"}},
            },
        },
        {
            "name": "get_changes",
            "method": "GET", "path": "/api/v1/changes",
            "description": "增量同步：拉取 since 之后变更过的参数。",
            "scope": "read",
            "parameters": {
                "type": "object", "required": ["since"],
                "properties": {"since": {"type": "string", "format": "date-time"},
                               "limit": {"type": "integer", "maximum": 1000},
                               "cursor": {"type": "string", "description": "上一页 meta.next_cursor，原样传回"}},
            },
        },
        {
            "name": "create_product",
            "method": "POST", "path": "/api/v1/products",
            "description": "新建型号；公司可传 entity_id 或 entity_name。建议先 dry_run=true 预演。",
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["model", "category"],
                "properties": {
                    "entity_id": {"type": "integer"},
                    "entity_name": {"type": "string"},
                    "model": {"type": "string"},
                    "category": {"type": "string", "enum": list(config.CATEGORY_LABEL)},
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": list(PRODUCT_STATUSES)},
                    "force": {"type": "boolean", "description": "公司名相似时强制新建"},
                    "dry_run": {"type": "boolean"},
                },
            },
        },
        {
            "name": "update_product",
            "method": "PATCH", "path": "/api/v1/products/{product_id}",
            "description": (
                "改型号元信息（只传要改的字段，未传的不动）。已有参数时不能换大类。"
                "HTTP 调用用 If-Match 头；MCP 调用用 if_match 参数传回 GET 的 meta.etag。"
            ),
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["product_id"],
                "properties": {
                    "product_id": {"type": "integer"},
                    "model": {"type": "string", "description": "型号；同公司内必须唯一"},
                    "name": {"type": "string", "description": "产品名"},
                    "category": {"type": "string", "enum": list(config.CATEGORY_LABEL)},
                    "status": {"type": "string", "enum": list(PRODUCT_STATUSES)},
                    "datasheet_url": {"type": "string", "description": "规格书链接，只收 http(s)"},
                    "note": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                },
            },
        },
        {
            "name": "write_specs",
            "method": "POST", "path": "/api/v1/specs/batch",
            "description": "批量写参数。metric_key 用 key 不用中文名；逐项返回成败。",
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["items"],
                "properties": {
                    "dry_run": {"type": "boolean"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["product_id", "metric_key"],
                            "properties": {
                                "product_id": {"type": "integer"},
                                "metric_key": {"type": "string"},
                                "action": {"type": "string", "enum": ["upsert", "delete"]},
                                "value_num": {"type": "number"},
                                "value_text": {"type": "string"},
                                "unit": {
                                    "type": "string",
                                    "description": "值的原始单位，如 mL/min、Vp、mbar。"
                                                   "传了就换算到指标字典的单位；不传视为已是字典单位",
                                },
                                "condition": {"type": "string", "description": "如 @15Vpp"},
                                "verified": {"type": "boolean"},
                            },
                        },
                    },
                },
            },
        },
        {
            "name": "bulk_import",
            "method": "POST", "path": "/api/v1/import",
            "description": (
                "按行导入型号与参数（宽表：一行一个型号），与页面上的 Excel/CSV 导入共用"
                "同一套校验（列头单位会换算、指标必须适用该大类、值不变则跳过）。"
                "支持 dry_run 预演。"
            ),
            "scope": "ingest",
            "parameters": {
                "type": "object", "required": ["rows"],
                "properties": {
                    "rows": {
                        "type": "array",
                        "description": (
                            "每行一个型号。键用中文表头：企业名称、产品型号、产品类别、"
                            "流量L/min、静压Pa、驱动电压……来源链接、置信度、"
                            "关联客户（有公开证据）、口径与备注。列头带单位就按单位换算"
                            "（静压Pa 的 50000 → 50 kPa）；空值或「待补充」= 未公开。"
                        ),
                        "items": {"type": "object"},
                    },
                    "note": {"type": "string", "description": "写进来源记录的批次说明"},
                    "dry_run": {"type": "boolean"},
                },
            },
        },
        {
            "name": "push_news",
            "method": "POST", "path": "/api/v1/news",
            "description": (
                "把市场消息批量推进「市场消息」动态流（/news）。每条只需标题；"
                "有链接就按规范化地址去重，重复推送不会写两遍。"
                "可带配图 image_url、副标题 kicker、分类 category、头像 avatar_url（可选，http(s)）；"
                "重复推送命中去重键时只补为空的媒体字段、不覆盖已有值，回执 updated。"
                "公司可传 entity_id 或 entity_name（必须是已有公司，不会隐式建档）。"
                "支持 dry_run 与 Idempotency-Key。"
            ),
            "scope": "ingest",
            "parameters": {
                "type": "object", "required": ["items"],
                "properties": {
                    "dry_run": {"type": "boolean"},
                    "items": {
                        "type": "array",
                        "maxItems": 50,
                        "items": {
                            "type": "object", "required": ["title"],
                            "properties": {
                                "title": {"type": "string", "description": "消息标题"},
                                "url": {"type": "string", "description": "原文链接，http(s)"},
                                "image_url": {"type": "string", "description": "可选配图链接，http(s)"},
                                "kicker": {"type": "string", "description": "可选副标题/眉题；去首尾空白，空串存 NULL"},
                                "category": {"type": "string", "description": "可选分类（如 压电风扇）；用于分类头像图标"},
                                "avatar_url": {"type": "string", "description": "可选头像图链接，http(s)；为空时按分类图标/首字兜底"},
                                "summary": {"type": "string", "description": "摘要；可带简单 HTML，会清洗"},
                                "published_at": {"type": "string", "format": "date-time",
                                                 "description": "发布时间，ISO 8601；省略为当前时间"},
                                "entity_id": {"type": "integer", "description": "归属公司 id"},
                                "entity_name": {"type": "string", "description": "归属公司名；与 entity_id 二选一"},
                                "lang": {"type": "string", "enum": ["zh", "en"]},
                                "guid": {"type": "string", "description": "原站唯一 id；没有链接时用于去重"},
                            },
                        },
                    },
                },
            },
        },
        {
            "name": "get_change_log",
            "method": "GET", "path": "/api/v1/audit",
            "description": "查变更日志：谁在什么时候把哪个型号的哪项参数从多少改成了多少。需 admin scope。",
            "scope": "admin",
            "parameters": {
                "type": "object",
                "properties": {
                    "since": {"type": "string", "format": "date-time"},
                    "until": {"type": "string", "format": "date-time"},
                    "actor": {"type": "string"},
                    "action": {"type": "string", "enum": ["create", "update", "delete", "import"]},
                    "object_type": {"type": "string", "enum": [
                        "product", "spec", "entity", "adoption", "metric",
                        "user", "token", "setting", "news_source", "news_item",
                    ]},
                    "q": {"type": "string", "description": "型号 / 指标 / 值关键词"},
                    "limit": {"type": "integer", "maximum": 500},
                    "offset": {"type": "integer"},
                },
            },
        },
        {
            "name": "delete_product",
            "method": "DELETE", "path": "/api/v1/products/{product_id}?confirm=true",
            "description": "删除型号及其全部参数，不可撤销。删除前建议先 GET 确认是哪个型号。",
            "scope": "write",
            "parameters": {
                "type": "object", "required": ["product_id"],
                "properties": {"product_id": {"type": "integer"}},
            },
        },
    ]
    return ok({
        "tools": tools,
        "auth": "Authorization: Bearer <token>",
        "conventions": [
            "所有响应都是 {ok,data,meta}；失败看 error.code，不要解析 message。",
            "写操作先 dry_run=true 预演，确认后再落库。",
            "重试写操作时带同一个 Idempotency-Key，不会写两遍。",
            "metric_key 用稳定的 key，不要用中文指标名（名称可能改）。",
            "status 只会是 active / eol / rumored。",
        ],
    })
