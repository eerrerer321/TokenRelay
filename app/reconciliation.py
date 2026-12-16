"""對帳與手動餘額調整：冪等調帳（管理後台／CLI 共用）、異常請求審核佇列與人工結案。

本模組使用 app.db.Base 宣告新資料表（manual_adjustments、usage_resolutions），
不改動既有資料表結構；adjust_balance 不自行 commit，交由呼叫端控制交易邊界。
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import BigInteger, ForeignKey, Integer, String, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.accounts import iso_utc
from app.billing import accrue_referral, change_balance, format_usd
from app.db import Base, utcnow
from app.models import Ledger, UsageLog, User
from app.settlement import REVIEW_STATUSES, UsageOverage, get_usage_references

VALID_RESOLUTION_FILTERS = ("unresolved", "resolved", "all")
DEFAULT_LONG_PENDING_MINUTES = 10


class UserNotFoundError(ValueError):
    """找不到指定使用者。"""


class OperationConflictError(ValueError):
    """同一個 operation_id 被用於不同內容的調整請求。"""


class InsufficientBalanceError(ValueError):
    """扣回後餘額會變成負數。"""


class UsageNotFoundError(ValueError):
    """找不到指定的用量紀錄。"""


class ResolutionStateError(ValueError):
    """該筆用量目前的狀態不可執行結案。"""


class AlreadyResolvedError(ResolutionStateError):
    """該筆用量已經對帳結案過了。"""


class ManualAdjustment(Base):
    """手動餘額調整的冪等紀錄。operation_id 唯一，確保重試不重複記帳、衝突會被擋下。"""

    __tablename__ = "manual_adjustments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(128), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    delta_micro: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str] = mapped_column(String(64))
    resulting_balance_micro: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class UsageResolution(Base):
    """異常／待對帳用量的最終裁定紀錄。usage_id 為主鍵，保證每筆用量最多只能結案一次。"""

    __tablename__ = "usage_resolutions"

    usage_id: Mapped[int] = mapped_column(ForeignKey("usage_logs.id"), primary_key=True)
    decision: Mapped[str] = mapped_column(String(24))  # confirmed_charged / partial_refund / full_refund
    original_cost_micro: Mapped[int] = mapped_column(BigInteger)
    net_cost_micro: Mapped[int] = mapped_column(BigInteger)
    refund_micro: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str] = mapped_column(String(255))
    refund_ledger_id: Mapped[int | None] = mapped_column(ForeignKey("ledger.id"))
    resolved_at: Mapped[datetime] = mapped_column(default=utcnow)


def _match_adjustment_or_raise(existing: ManualAdjustment, user_id: int, delta: int, clean_note: str) -> int:
    if (existing.user_id, existing.delta_micro, existing.note) != (user_id, delta, clean_note):
        raise OperationConflictError("相同的 operation_id 不可用於不同的調整內容")
    return existing.resulting_balance_micro


async def adjust_balance(session: AsyncSession, user_id: int, delta: int, note: str, operation_id: str) -> int:
    """在呼叫端的交易裡冪等調整使用者餘額，回傳調整後餘額（micro-USD）。

    - 同一個 operation_id + 完全相同參數（user_id、delta、note）重試：不重複入帳／扣款，回傳原結果。
    - 同一個 operation_id 但參數不同：丟出 OperationConflictError（ValueError）。
    - 調整後不可為負數；餘額不足或參數不合法一律丟出 ValueError。
    - PostgreSQL 透過 FOR UPDATE 鎖住使用者列並以 SAVEPOINT 處理跨使用者 operation_id 競爭；
      SQLite 透過 BEGIN IMMEDIATE 序列化交易，兩邊皆可安全並發。
    - 不呼叫 session.commit()，由呼叫端管理交易。
    """
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("user_id 無效")
    if type(delta) is not int or delta == 0:
        raise ValueError("調整金額必須是非零整數")
    if not isinstance(note, str):
        raise ValueError("備註必須是文字")
    clean_note = note.strip()
    if len(clean_note) > 64:
        raise ValueError("備註最多 64 字")
    if not isinstance(operation_id, str):
        raise ValueError("operation_id 必須是文字")
    op_id = operation_id.strip()
    if not op_id or len(op_id) > 128:
        raise ValueError("operation_id 不可為空且最多 128 字")
    if any(ord(ch) < 32 for ch in op_id):
        raise ValueError("operation_id 不可包含控制字元")

    existing = (await session.execute(
        select(ManualAdjustment).where(ManualAdjustment.operation_id == op_id)
    )).scalar_one_or_none()
    if existing is not None:
        return _match_adjustment_or_raise(existing, user_id, delta, clean_note)

    # 先鎖住這名使用者，確保同使用者的多次餘額調整與同 operation_id 重試在 PostgreSQL 上依序執行
    balance_before = (await session.execute(
        select(User.balance_micro).where(User.id == user_id).with_for_update()
    )).scalar_one_or_none()
    if balance_before is None:
        raise UserNotFoundError("找不到這個使用者")

    # 取得使用者鎖之後再查一次：另一個並發同 user_id 的相同請求可能剛提交完畢
    existing = (await session.execute(
        select(ManualAdjustment).where(ManualAdjustment.operation_id == op_id)
    )).scalar_one_or_none()
    if existing is not None:
        return _match_adjustment_or_raise(existing, user_id, delta, clean_note)

    resulting_balance = balance_before + delta
    if resulting_balance < 0:
        raise InsufficientBalanceError("餘額不足，調整後不可為負數")
    if max(resulting_balance, abs(delta)) > 2**63 - 1:
        raise ValueError("調整金額超過帳本可記錄的範圍")

    adj = ManualAdjustment(
        operation_id=op_id,
        user_id=user_id,
        delta_micro=delta,
        note=clean_note,
        resulting_balance_micro=resulting_balance,
    )
    # 用 SAVEPOINT 寫入冪等鍵：跨使用者撞到同一個 operation_id 時，不會弄壞外層交易狀態
    try:
        async with session.begin_nested():
            session.add(adj)
            await session.flush()
    except IntegrityError:
        existing = (await session.execute(
            select(ManualAdjustment).where(ManualAdjustment.operation_id == op_id)
        )).scalar_one_or_none()
        if existing is not None:
            return _match_adjustment_or_raise(existing, user_id, delta, clean_note)
        raise

    ledger_ref = clean_note or "admin"
    ok = await change_balance(session, user_id, delta, "adjust", ledger_ref, require_sufficient=(delta < 0))
    if not ok:
        raise InsufficientBalanceError("餘額不足，調整後不可為負數")
    await session.flush()
    return resulting_balance


async def lookup_supplier_refs(session: AsyncSession, usage_ids: Sequence[int]) -> dict[int, str]:
    """查詢已遮蔽的上游請求代號。"""
    return await get_usage_references(session, usage_ids)


def _long_pending_cutoff(pending_minutes: int) -> datetime:
    if type(pending_minutes) is not int or pending_minutes < 1:
        raise ValueError("pending_minutes 必須是正整數")
    return utcnow() - timedelta(minutes=pending_minutes)


def _review_filters(
    *,
    status_filter: str = "all",
    resolution_filter: str = "unresolved",
    upstream: str = "",
    model: str = "",
    user_email: str = "",
    pending_minutes: int = DEFAULT_LONG_PENDING_MINUTES,
) -> list:
    if status_filter not in ("all", "pending", *REVIEW_STATUSES):
        raise ValueError(f"不支援的狀態篩選：{status_filter}")
    if resolution_filter not in VALID_RESOLUTION_FILTERS:
        raise ValueError(f"不支援的結案狀態篩選：{resolution_filter}")

    cutoff = _long_pending_cutoff(pending_minutes)
    conditions = []
    if status_filter == "all":
        conditions.append(
            or_(
                UsageLog.status.in_(REVIEW_STATUSES),
                and_(UsageLog.status == "pending", UsageLog.created_at <= cutoff),
            )
        )
    elif status_filter == "pending":
        conditions.append(and_(UsageLog.status == "pending", UsageLog.created_at <= cutoff))
    else:
        conditions.append(UsageLog.status == status_filter)

    if resolution_filter == "unresolved":
        conditions.append(UsageResolution.usage_id.is_(None))
    elif resolution_filter == "resolved":
        conditions.append(UsageResolution.usage_id.is_not(None))

    clean_upstream = upstream.strip()
    if clean_upstream:
        conditions.append(UsageLog.upstream == clean_upstream)
    clean_model = model.strip()
    if clean_model:
        conditions.append(UsageLog.model.icontains(clean_model, autoescape=True))
    clean_email = user_email.strip()
    if clean_email:
        conditions.append(User.email.icontains(clean_email, autoescape=True))
    return conditions


async def count_unresolved_reviews(
    session: AsyncSession, *, pending_minutes: int = DEFAULT_LONG_PENDING_MINUTES
) -> int:
    """統計目前待對帳的異常與久未結算請求數量。"""
    conditions = _review_filters(
        status_filter="all", resolution_filter="unresolved", pending_minutes=pending_minutes
    )
    return (await session.execute(
        select(func.count())
        .select_from(UsageLog)
        .join(User, User.id == UsageLog.user_id)
        .outerjoin(UsageResolution, UsageResolution.usage_id == UsageLog.id)
        .where(*conditions)
    )).scalar_one()


async def list_review_queue(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 20,
    status_filter: str = "all",
    resolution_filter: str = "unresolved",
    upstream: str = "",
    model: str = "",
    user_email: str = "",
    pending_minutes: int = DEFAULT_LONG_PENDING_MINUTES,
) -> dict:
    """分頁查詢需要對帳的異常／久未結算用量紀錄。"""
    if page < 1:
        raise ValueError("page 必須大於等於 1")
    if not 1 <= page_size <= 100:
        raise ValueError("page_size 必須介於 1 到 100")

    conditions = _review_filters(
        status_filter=status_filter,
        resolution_filter=resolution_filter,
        upstream=upstream,
        model=model,
        user_email=user_email,
        pending_minutes=pending_minutes,
    )
    total = (await session.execute(
        select(func.count())
        .select_from(UsageLog)
        .join(User, User.id == UsageLog.user_id)
        .outerjoin(UsageResolution, UsageResolution.usage_id == UsageLog.id)
        .where(*conditions)
    )).scalar_one()

    rows = (await session.execute(
        select(UsageLog, User.email, UsageResolution, Ledger, UsageOverage.excess_micro)
        .join(User, User.id == UsageLog.user_id)
        .outerjoin(UsageOverage, UsageOverage.usage_id == UsageLog.id)
        .outerjoin(UsageResolution, UsageResolution.usage_id == UsageLog.id)
        .outerjoin(Ledger, Ledger.id == UsageResolution.refund_ledger_id)
        .where(*conditions)
        .order_by(UsageLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all()

    supplier_refs = await lookup_supplier_refs(session, [row[0].id for row in rows])
    items = []
    for usage, email, res, ledger, excess in rows:
        original_cost = res.original_cost_micro if res is not None else usage.cost_micro
        items.append({
            "id": usage.id,
            "status": usage.status,
            "is_long_pending": usage.status == "pending",
            "resolvable": usage.status in REVIEW_STATUSES and res is None,
            "user": {"id": usage.user_id, "email": email},
            "upstream": usage.upstream,
            "upstream_status": usage.upstream_status,
            "model": usage.model,
            "stream": usage.stream,
            "hold_micro": usage.hold_micro,
            "hold_usd": format_usd(usage.hold_micro),
            "excess_usd": format_usd(excess) if excess is not None else None,
            "cost_micro": usage.cost_micro,
            "cost_usd": format_usd(usage.cost_micro),
            "original_cost_micro": original_cost,
            "original_cost_usd": format_usd(original_cost),
            "net_cost_micro": res.net_cost_micro if res is not None else None,
            "net_cost_usd": format_usd(res.net_cost_micro) if res is not None else None,
            "refund_micro": res.refund_micro if res is not None else 0,
            "refund_usd": format_usd(res.refund_micro) if res is not None else format_usd(0),
            "upstream_cost_micro": usage.upstream_cost_micro,
            "upstream_cost_usd": format_usd(usage.upstream_cost_micro) if usage.upstream_cost_micro is not None else None,
            "created_at": iso_utc(usage.created_at),
            "settled_at": iso_utc(usage.settled_at),
            "supplier_ref": supplier_refs.get(usage.id),
            "resolved": res is not None,
            "decision": res.decision if res is not None else None,
            "note": res.note if res is not None else None,
            "resolved_at": iso_utc(res.resolved_at) if res is not None else None,
            "refund_ledger_id": res.refund_ledger_id if res is not None else None,
            "refund_ledger": ({
                "id": ledger.id,
                "amount_micro": ledger.amount_micro,
                "amount_usd": format_usd(ledger.amount_micro),
                "kind": ledger.kind,
                "ref": ledger.ref,
                "created_at": iso_utc(ledger.created_at),
            } if ledger is not None else None),
        })

    total_pages = max(1, -(-total // page_size))
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "pending_minutes": pending_minutes,
        "statuses": list(REVIEW_STATUSES),
    }


async def resolve_usage(
    session: AsyncSession, usage_id: int, *, net_cost_micro: int, note: str
) -> UsageResolution:
    """在呼叫端的交易裡對單筆異常請求做唯一一次的最終結案（確認扣款／部分退款／全額退款）。

    - pending 狀態絕不可結案（只顯示不給結算）。
    - 每筆 usage_id 最多只能結案一次，重複結案會丟出 AlreadyResolvedError。
    - UsageLog.cost_micro 更新為淨實收，不改上游成本或當時的預算保留額。
    - 若有退款，透過 change_balance 寫入 Ledger（kind='refund'）並記錄 refund_ledger_id。
    """
    if type(usage_id) is not int or usage_id <= 0:
        raise ValueError("usage_id 無效")
    if type(net_cost_micro) is not int or net_cost_micro < 0:
        raise ValueError("確認扣款金額不可為負數")
    if not isinstance(note, str):
        raise ValueError("對帳備註必須是文字")
    clean_note = note.strip()
    if not clean_note or len(clean_note) > 255:
        raise ValueError("請填寫對帳備註（1～255 字）")

    usage = (await session.execute(
        select(UsageLog).where(UsageLog.id == usage_id).with_for_update()
    )).scalar_one_or_none()
    if usage is None:
        raise UsageNotFoundError(f"找不到用量紀錄 #{usage_id}")
    if usage.status == "pending":
        raise ResolutionStateError("請求仍在進行中（pending），不可結案")
    if usage.status not in REVIEW_STATUSES:
        raise ResolutionStateError(f"狀態 {usage.status} 不在異常對帳範圍內")

    existing = await session.get(UsageResolution, usage_id)
    if existing is not None:
        raise AlreadyResolvedError(f"用量 #{usage_id} 已經對帳結案過了")

    original_cost = usage.cost_micro
    if net_cost_micro > original_cost:
        raise ValueError(f"確認扣款金額不可超過原本金額（{format_usd(original_cost)} 美元）")

    refund_micro = original_cost - net_cost_micro
    if refund_micro == 0:
        decision = "confirmed_charged"
    elif net_cost_micro == 0:
        decision = "full_refund"
    else:
        decision = "partial_refund"

    refund_ledger_id: int | None = None
    if refund_micro > 0:
        ledger_ref = f"reconcile:{usage_id}"
        if not await change_balance(session, usage.user_id, refund_micro, "refund", ledger_ref):
            raise UserNotFoundError("找不到這個使用者")
        await session.flush()
        refund_ledger_id = (await session.execute(
            select(Ledger.id)
            .where(Ledger.user_id == usage.user_id, Ledger.kind == "refund", Ledger.ref == ledger_ref)
            .order_by(Ledger.id.desc())
            .limit(1)
        )).scalar_one()

    # 待核時尚未發放。只按結案後的淨實收減去原上游成本計算，不必向邀請人追扣。
    await accrue_referral(session, usage_id, invitee_id=usage.user_id, cost=net_cost_micro,
                          upstream_cost=usage.upstream_cost_micro,
                          upstream_allowance=usage.upstream_allowance_micro)

    await session.execute(
        update(UsageLog)
        .where(UsageLog.id == usage_id, UsageLog.status.in_(REVIEW_STATUSES))
        .values(cost_micro=net_cost_micro)
        .execution_options(synchronize_session=False)
    )

    resolution = UsageResolution(
        usage_id=usage_id,
        decision=decision,
        original_cost_micro=original_cost,
        net_cost_micro=net_cost_micro,
        refund_micro=refund_micro,
        note=clean_note,
        refund_ledger_id=refund_ledger_id,
        resolved_at=utcnow(),
    )
    try:
        async with session.begin_nested():
            session.add(resolution)
            await session.flush()
    except IntegrityError:
        raise AlreadyResolvedError(f"用量 #{usage_id} 已經對帳結案過了") from None
    return resolution
