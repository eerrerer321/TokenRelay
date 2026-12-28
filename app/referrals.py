"""邀請碼與邀請關係。

每個使用者有一組自己的邀請碼；新帳號註冊時填入誰的碼，就建立一筆邀請關係。
回饋的計算與入帳在 app/billing.py（要和扣款同一個交易），這裡只放邀請碼與查詢。
"""

import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.db import utcnow
from app.models import Referral, ReferralCode, ReferralCommission, User

# 去掉容易看錯的 I、O、0、1，方便使用者手動輸入
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 12  # 32^12 ≈ 2^60，換 IP 也猜不完
_CODE_ATTEMPTS = 5
BACKFILL_WINDOW = timedelta(days=7)  # 註冊時沒填邀請碼，之後多久內可以補填


# 用站長邀請碼加入：推薦人記成自己。沒有人領回饋，折扣也不受個人碼停用影響
IS_SITE_INVITE = Referral.inviter_id == Referral.invitee_id
DISCOUNT_VALID = or_(ReferralCode.is_active, IS_SITE_INVITE)


def normalize_code(value: str) -> str:
    return value.strip().upper()


def format_rate(rate_bp: int) -> str:
    """basis point → 百分比文字：1000 → "10"、1250 → "12.5"、1050 → "10.5"、5 → "0.05"。"""
    whole, frac = divmod(rate_bp, 100)
    return f"{whole}.{frac:02d}".rstrip("0").rstrip(".")


def generate_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


async def ensure_code(session: AsyncSession, user_id: int, *, reserved: str = "") -> str:
    """取得使用者的邀請碼；沒有就產生一組。必須在呼叫端的交易裡執行。"""
    code = (await session.execute(
        select(ReferralCode.code).where(ReferralCode.user_id == user_id)
    )).scalar_one_or_none()
    if code is not None:
        return code
    for _ in range(_CODE_ATTEMPTS):
        code = generate_code()
        if code == normalize_code(reserved):
            continue
        try:
            async with session.begin_nested():
                session.add(ReferralCode(user_id=user_id, code=code))
                await session.flush()
        except IntegrityError:
            # 撞到別人已用的碼（機率極低）就換一組；若是同一個使用者被同時建立，直接讀回那一組
            existing = (await session.execute(
                select(ReferralCode.code).where(ReferralCode.user_id == user_id)
            )).scalar_one_or_none()
            if existing is not None:
                return existing
            continue
        return code
    raise RuntimeError("產生邀請碼失敗，請稍後再試")


async def code_owner(session: AsyncSession, code: str) -> int | None:
    """這組邀請碼是誰的；查不到或已停用回 None。"""
    if not code.isascii() or len(code.strip()) != CODE_LENGTH:
        return None
    return (await session.execute(
        select(ReferralCode.user_id).where(ReferralCode.code == normalize_code(code),
                                           ReferralCode.is_active.is_(True)).with_for_update(read=True)
    )).scalar_one_or_none()


async def attach(session: AsyncSession, invitee_id: int, inviter_id: int) -> None:
    """建立邀請關係。自己不能邀請自己；重複邀請由 unique 條件擋下。"""
    if inviter_id == invitee_id:
        raise ValueError("不能使用自己的邀請碼")
    session.add(Referral(invitee_id=invitee_id, inviter_id=inviter_id))


async def attach_site(session: AsyncSession, user_id: int) -> None:
    """記錄「用站長邀請碼加入」：只享折扣，沒有推薦人。"""
    session.add(Referral(invitee_id=user_id, inviter_id=user_id))


async def discount_valid(session: AsyncSession, invitee_id: int) -> bool | None:
    """用過的邀請碼現在能不能享折扣；沒用過任何邀請碼回 None。"""
    row = (await session.execute(
        select(DISCOUNT_VALID.label("valid")).select_from(Referral)
        .outerjoin(ReferralCode, ReferralCode.user_id == Referral.inviter_id)
        .where(Referral.invitee_id == invitee_id)
    )).first()
    return None if row is None else bool(row.valid)


def backfill_deadline(created_at: datetime) -> datetime | None:
    """補填邀請碼的期限（UTC）；已過期回 None。"""
    deadline = created_at + BACKFILL_WINDOW
    return deadline if utcnow() < deadline else None


async def invited_count(session: AsyncSession, inviter_id: int) -> int:
    return (await session.execute(
        select(func.count()).select_from(Referral).where(Referral.inviter_id == inviter_id, ~IS_SITE_INVITE)
    )).scalar_one()


async def earned_micro(session: AsyncSession, inviter_id: int | None = None, since=None) -> int:
    """已發出、尚未追回的回饋加總；since 有給就只算那段時間之後建立的。"""
    stmt = select(func.coalesce(func.sum(ReferralCommission.amount_micro
                                         - ReferralCommission.reversed_micro), 0))
    if inviter_id is not None:
        stmt = stmt.where(ReferralCommission.inviter_id == inviter_id)
    if since is not None:
        stmt = stmt.where(ReferralCommission.created_at >= since)
    return int((await session.execute(stmt)).scalar_one())


async def inviters(session: AsyncSession, month_start) -> list[dict]:
    """後台用：每位邀請人的邀請碼、是否停用、邀請了誰、拿了多少。只列至少邀請過一人的使用者。"""
    invitee = aliased(User)
    rows = (await session.execute(
        select(Referral.inviter_id, User.email, ReferralCode.code, ReferralCode.is_active,
               invitee.id, invitee.email, invitee.created_at)
        .join(User, User.id == Referral.inviter_id)
        .join(invitee, invitee.id == Referral.invitee_id)
        .outerjoin(ReferralCode, ReferralCode.user_id == Referral.inviter_id)
        .where(~IS_SITE_INVITE)
        .order_by(Referral.inviter_id, Referral.id)
    )).all()
    net = ReferralCommission.amount_micro - ReferralCommission.reversed_micro
    paid = dict((await session.execute(
        select(ReferralCommission.inviter_id, func.sum(net)).group_by(ReferralCommission.inviter_id)
    )).all())
    month = dict((await session.execute(
        select(ReferralCommission.inviter_id, func.sum(net))
        .where(ReferralCommission.created_at >= month_start).group_by(ReferralCommission.inviter_id)
    )).all())
    result: dict[int, dict] = {}
    for inviter_id, email, code, active, invitee_id, invitee_email, created_at in rows:
        entry = result.setdefault(inviter_id, {
            "user_id": inviter_id, "email": email, "code": code, "active": bool(active),
            "paid_micro": int(paid.get(inviter_id) or 0), "month_micro": int(month.get(inviter_id) or 0),
            "invitees": [],
        })
        entry["invitees"].append({"user_id": invitee_id, "email": invitee_email, "created_at": created_at})
    return list(result.values())


async def set_active(session: AsyncSession, user_id: int, active: bool) -> bool:
    """停用／恢復某人的邀請碼。停用後：別人不能再用這組碼註冊，已邀請的朋友之後的消費也不再發回饋。"""
    # 和 billing.accrue_referral 鎖同一列：正在發放的那筆結束後才改，之後的都看得到新狀態
    if (await session.execute(
        select(User.id).where(User.id == user_id).with_for_update()
    )).scalar_one_or_none() is None:
        return False
    result = await session.execute(
        update(ReferralCode).where(ReferralCode.user_id == user_id).values(is_active=active)
    )
    return result.rowcount == 1


async def monthly_earned_micro(session: AsyncSession, inviter_id: int, month_start) -> int:
    """這個月（台灣時間）已用掉的回饋額度，追回的部分會釋放。"""
    return max(await earned_micro(session, inviter_id, since=month_start), 0)
