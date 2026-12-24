"""数据模型。

设计取舍（P0）：一条 ProductSpec 对应 (产品, 指标) 一个值，测试条件以文本形式随值保存。
原因是「多维条件基数」会让横向对比的最优值计算复杂化，而 P0 阶段更需要结果可读、可校验。
需要多条件时，先把条件并入指标定义（如「插入损耗 @2.4GHz」），P1 再引入 condition_json 做透视。
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Entity(SQLModel, table=True):
    """公司实体：本方 / 友商 / 客户。"""

    __tablename__ = "entities"

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(index=True, description="self / competitor / customer")
    name: str = Field(index=True)
    name_en: str | None = None
    region: str | None = None
    tier: str = Field(default="B", description="A / B / C，威胁或重要度分级")
    website: str | None = None
    note: str | None = None


class Product(SQLModel, table=True):
    """产品型号。竞品的每一个型号对应一行。"""

    __tablename__ = "products"

    id: int | None = Field(default=None, primary_key=True)
    entity_id: int = Field(foreign_key="entities.id", index=True)
    model: str = Field(index=True, description="型号，如 SX-1200")
    name: str | None = None
    category: str | None = Field(default=None, index=True, description="产品大类代码，如 pump_air")
    status: str = Field(default="active", description="active / eol / rumored")
    launch_date: date | None = None
    datasheet_url: str | None = None
    note: str | None = None


class SpecMetric(SQLModel, table=True):
    """指标字典 —— 本项目的核心资产。

    better 决定「最优值」的方向：
      higher = 越大越好，lower = 越小越好，target = 无优劣（不标最优），na = 纯文本不参与比较
    """

    __tablename__ = "spec_metrics"

    id: int | None = Field(default=None, primary_key=True)
    key: str = Field(index=True, unique=True, description="稳定标识，导入时优先按此匹配")
    category: str = Field(index=True, description="指标组，用于页面分组与筛选")
    name: str
    unit: str = Field(default="")
    value_type: str = Field(default="number", description="number / text")
    better: str = Field(default="na", description="higher / lower / target / na")
    precision: int = Field(default=2, description="数值显示小数位")
    display_order: int = Field(default=100)
    is_key_metric: bool = Field(default=False, description="关键指标，对比页默认置顶")
    # 该指标适用于哪些产品大类（逗号分隔，如 "pump_air,pump_liquid"）。留空 = 全类别通用。
    # 气泵与风扇看空气流量/静压，液泵看液体流量/背压 —— 单位已统一（mL/min、kPa），
    # 但介质与适用大类不同。不按类别过滤会让同类别名（流量/压力）互相串味，
    # 一处文本产出两条互斥候选。
    applies_to: str = Field(default="", description="适用产品大类，逗号分隔；空=通用")
    # 规格书里可能出现的其他写法，供自动识别用（逗号分隔）
    aliases: str = Field(default="", description="识别别名，逗号分隔")
    description: str | None = None


class SpecSource(SQLModel, table=True):
    """参数出处。每条参数都应能指回这里 —— 内部信任的基础。"""

    __tablename__ = "spec_sources"

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(default="datasheet", description="datasheet / webpage / manual / api")
    url: str | None = None
    title: str | None = None
    captured_at: datetime = Field(default_factory=utcnow)
    note: str | None = None


class ProductSpec(SQLModel, table=True):
    """参数矩阵的一格。"""

    __tablename__ = "product_specs"

    id: int | None = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="products.id", index=True)
    metric_id: int = Field(foreign_key="spec_metrics.id", index=True)
    value_num: float | None = None
    value_text: str | None = None
    condition: str | None = Field(default=None, description="测试条件，如 @2.4GHz / 25℃")
    source_id: int | None = Field(default=None, foreign_key="spec_sources.id")
    confidence: float = Field(default=1.0, description="0~1，机器抽取低于阈值应进人工复核")
    verified: bool = Field(default=False, description="是否已人工确认")
    captured_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# 产品状态的合法取值与中文名。原来这一组在 web_shared 里定义了两遍、
# api_v1 里又写了一遍 —— 同一个枚举三份副本，加一个状态必然漏改一处。
PRODUCT_STATUSES: tuple[str, ...] = ("active", "eol", "rumored")
PRODUCT_STATUS_LABELS: dict[str, str] = {
    "active": "在售",
    "eol": "停产",
    "rumored": "传闻",
}

# 客户采用的进度档位。放在模型层：页面（routes_products）、接口（api_v1）、
# 导出都要用同一套中文名，各写一份必然会漂。
ADOPTION_STATUS: dict[str, str] = {
    "rumored": "传闻",
    "sample": "送样",
    "design_in": "导入设计",
    "mass_production": "量产",
    "eol": "已停用",
}


class Adoption(SQLModel, table=True):
    """客户采用关系：某家客户在自己的产品里用了哪一款微泵。

    为什么要单独一张表而不是给 Product 加个「客户」字段：一款泵会被多家客户采用，
    一家客户也会用多款泵，是多对多。挂在 Product 上只能记第一家，挂在 Entity 上
    只能记一款 —— 两种都不够用。

    客户不另建主数据表：客户就是 `kind="customer"` 的 Entity。同一家既可能是友商
    又可能是客户（买了你的泵同时自己也做），一个 kind 只能选一个，这是已知取舍；
    真要两种身份并存，再加 `roles` 表，这里不提前设计。

    status 取值：rumored 传闻 / sample 送样 / design_in 导入设计 / mass_production 量产 /
    eol 已停用。不设 better 之类的大小关系 —— 它表达的是进度，不是优劣。
    """

    __tablename__ = "adoptions"

    id: int | None = Field(default=None, primary_key=True)
    customer_id: int = Field(foreign_key="entities.id", index=True, description="客户（Entity.kind=customer）")
    product_id: int = Field(foreign_key="products.id", index=True, description="被采用的型号")
    status: str = Field(default="sample", index=True,
                        description="rumored / sample / design_in / mass_production / eol")
    year: int | None = Field(default=None, description="采用年份，只知道年份就够，不必编月日")
    note: str | None = Field(default=None, description="如「用在血压计气路」")
    source_id: int | None = Field(default=None, foreign_key="spec_sources.id")
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# ── 账号与权限 ─────────────────────────────────────────────────────────────
class User(SQLModel, table=True):
    """系统账号。role 只有 admin / viewer 两种，权限映射见 auth.ROLE_PERMISSIONS。"""

    __tablename__ = "users"

    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True)
    display_name: str | None = None
    password_hash: str
    role: str = Field(default="viewer", index=True, description="admin / viewer")
    is_active: bool = Field(default=True, description="停用后无法登录，会话立即失效")
    must_change_password: bool = Field(
        default=False,
        description="下次登录必须先改密码（初始管理员 / 管理员重置密码后）",
    )
    created_at: datetime = Field(default_factory=utcnow)
    created_by: str | None = None
    last_login_at: datetime | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class AuthSession(SQLModel, table=True):
    """登录会话。只存 token 的哈希，泄库也无法直接冒用。"""

    __tablename__ = "auth_sessions"

    id: int | None = Field(default=None, primary_key=True)
    token_hash: str = Field(index=True, unique=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    csrf: str
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime = Field(index=True)
    user_agent: str | None = None


class AppSetting(SQLModel, table=True):
    """运行期可调的系统参数。未写入的行回落 SettingSpec.default。"""

    __tablename__ = "app_settings"

    key: str = Field(primary_key=True)
    value: str
    updated_at: datetime = Field(default_factory=utcnow)
    updated_by: str | None = None


# ── 机器调用（AI / 脚本）──────────────────────────────────────────────────
class ApiToken(SQLModel, table=True):
    """API 令牌。给 AI / 脚本用，不依赖 Cookie 会话，因此也不需要 CSRF。

    只存 secret 的 sha256；prefix 用于定位（避免全表比对），secret 只在签发时显示一次。
    scopes 决定能做什么：read / write / ingest / admin。
    """

    __tablename__ = "api_tokens"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, description="用途标识，如「情报助手」")
    prefix: str = Field(index=True, unique=True, description="明文前缀，便于定位与展示")
    token_hash: str = Field(unique=True, description="sha256(secret)")
    scopes: str = Field(default="read", description="逗号分隔：read/write/ingest/admin")
    created_by: str | None = None
    owner_user_id: int | None = Field(
        default=None,
        foreign_key="users.id",
        index=True,
        description="归属账号：账号停用 / 降级 / 改密时随账号一并吊销",
    )
    created_at: datetime = Field(default_factory=utcnow)
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None


class ApiIdempotency(SQLModel, table=True):
    """幂等键 → 首次响应。AI 调用可能重试，重试不能再写一遍数据。"""

    __tablename__ = "api_idempotency"

    key: str = Field(primary_key=True, description="sha256(token_id + 客户端 Idempotency-Key)")
    method: str
    path: str
    request_hash: str = Field(default="", description="请求体指纹，同键异请求必须拒绝")
    status_code: int
    response_json: str
    created_at: datetime = Field(default_factory=utcnow)


# ── 审计日志 ───────────────────────────────────────────────────────────────
class AuditLog(SQLModel, table=True):
    """数据变更日志：谁、什么时候、从哪个入口、把什么改成了什么。

    刻意记「旧值 → 新值」而不是只记「改过了」：事后追查时，
    「谁把它改成 0.7 的」和「它原来是 0.72」是两个必须答得上的问题。
    删除操作同样留快照，否则删完就再也说不清丢了什么。
    """

    __tablename__ = "audit_logs"

    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=utcnow, index=True)
    actor: str = Field(index=True, description="操作者：用户名或令牌名")
    actor_kind: str = Field(default="user", description="user / token / system")
    action: str = Field(index=True, description="create / update / delete / import / login")
    object_type: str = Field(index=True, description="product / spec / entity / token / setting")
    object_id: int | None = Field(default=None, index=True)
    object_label: str = Field(default="", description="便于阅读的标识，如「MZB1001T02 · 静压」")
    origin: str = Field(default="web", description="web / api / datasheet / import")
    request_id: str | None = Field(default=None, index=True, description="同一次请求的多行共享")
    changes: str = Field(default="[]", description="JSON：[{field, old, new}]")
    note: str | None = None


# ── 市场消息（友商新闻动态）────────────────────────────────────────────────
class NewsSource(SQLModel, table=True):
    """一个 RSS / Atom / RDF 新闻源。

    归属公司可以为空 —— 行业媒体的消息不挂在任何一家友商名下。
    etag / last_modified 是条件请求用的：源没更新时回 304，既省带宽也省解析。
    """

    __tablename__ = "news_sources"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(index=True, description="显示名称，唯一（大小写与首尾空白不计）")
    url: str = Field(description="RSS / Atom / RDF 地址，唯一（大小写、首尾空格与跟踪参数不计）")
    kind: str = Field(default="rss", description="rss / atom / rdf，仅供展示，解析按实际内容判定")
    entity_id: int | None = Field(default=None, foreign_key="entities.id", index=True)
    lang: str = Field(default="zh", description="zh / en")
    enabled: bool = Field(default=True, index=True)
    last_fetch_at: datetime | None = None
    last_status: str | None = Field(default=None, description="ok / empty / error")
    last_error: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    item_count: int = Field(default=0, description="该源当前入库的条数，列表页直接用")
    created_at: datetime = Field(default_factory=utcnow)


class NewsItem(SQLModel, table=True):
    """一条市场消息。

    dedupe_key 是全局唯一去重键：同一篇稿子被两个源同时收录时只留一条，
    否则时间线里会出现两条一模一样的标题。**所有源**都优先用规范化标题，
    标题为空时才退回规范化链接或「源 + guid」；键的算法见
    news_fetch.dedupe_key_for。官方 RSS 与 Google 检索会同时收录同一篇稿子，
    只按链接去重挡不住。
    published_at 统一 UTC（源里没给时间就落抓取时间），展示时再转本地时区。
    """

    __tablename__ = "news_items"

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = Field(foreign_key="news_sources.id", index=True)
    entity_id: int | None = Field(default=None, foreign_key="entities.id", index=True)
    guid: str = Field(default="", description="源里的 guid / id，没有就留空")
    url: str | None = None
    # Google News 的 <link> 是跳转页（news.google.com/rss/articles/...），浏览器打开
    # 常只看到一个需要 JS 的空白页。这里缓存解析出的原文地址，模板优先用它。
    real_url: str | None = Field(default=None, max_length=1000)
    # Agent 推送可带的配图地址；RSS 暂不提取，为空时页面不占位。
    image_url: str | None = Field(default=None, max_length=1000)
    # Agent 推送可带的副标题/眉题、分类与头像图（均可空；旧消息 NULL，不回填）。
    kicker: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    avatar_url: str | None = Field(default=None, max_length=1000)
    title: str
    summary: str | None = None
    lang: str = Field(default="zh")
    published_at: datetime = Field(index=True)
    fetched_at: datetime = Field(default_factory=utcnow)
    dedupe_key: str = Field(description="sha1(规范化标题)，标题为空才 sha1(链接) / sha1(源 + guid)，全局唯一")

