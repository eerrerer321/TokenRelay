"""台幣銀行轉帳儲值（人工確認）：使用者轉帳後回報金額與末五碼 → 站長核對網銀 → 按確認才入帳。

回報內容只是使用者的說法，任何人都能亂填；錢有沒有進來一律以網銀為準。
額度用海關每旬匯率（買入與賣出的平均）換算，回報當下鎖定；沒有有效匯率就暫停回報。
入帳只有 decide() 一個入口（Telegram 按鈕與本機後台共用），同一筆最多入帳一次。
"""

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, ForeignKey, String, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.accounts import current_user, iso_utc
from app.billing import MICRO, change_balance, format_usd
from app.config import Settings
from app.db import Base, utcnow
from app.models import User

router = APIRouter(prefix="/api/bank-topups", tags=["銀行轉帳儲值"])

LEDGER_KIND = "deposit_bank"
SIMILAR_WINDOW = timedelta(days=7)
NO_RATE = "目前查不到有效匯率，銀行轉帳暫停，請先不要匯款"


class BankTopUp(Base):
    __tablename__ = "bank_topups"

    id: Mapped[int] = mapped_column(primary_key=True)
    review_token: Mapped[str] = mapped_column(String(32), unique=True, default=lambda: secrets.token_hex(16))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amount_twd: Mapped[int]
    twd_per_usd: Mapped[str] = mapped_column(String(16))  # 回報當下的匯率；之後匯率變動不影響這一筆
    credit_micro: Mapped[int] = mapped_column(BigInteger)
    last5: Mapped[str] = mapped_column(String(5))
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending / approved / rejected
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    decided_at: Mapped[datetime | None]
    decided_via: Mapped[str] = mapped_column(String(16), default="")  # telegram / admin


class TopUpError(ValueError):
    """訊息可以直接給使用者看。"""


@dataclass(frozen=True)
class Decision:
    topup: BankTopUp
    changed: bool  # False = 之前就處理過了，這次什麼都沒做


def twd_to_micro(amount_twd: int, twd_per_usd: Decimal) -> int:
    return int((Decimal(amount_twd) * MICRO / twd_per_usd).to_integral_value(rounding=ROUND_DOWN))


def topup_out(t: BankTopUp) -> dict:
    return {"id": t.id, "amount_twd": t.amount_twd, "last5": t.last5, "credit_usd": format_usd(t.credit_micro),
            "status": t.status, "created_at": iso_utc(t.created_at), "decided_at": iso_utc(t.decided_at)}


async def create_topup(
    sm: async_sessionmaker, settings: Settings, user_id: int, amount_twd: int, last5: str, twd_per_usd: Decimal
) -> BankTopUp:
    if not settings.bank_min_twd <= amount_twd <= settings.bank_max_twd:
        raise TopUpError(f"金額需介於 {settings.bank_min_twd} ~ {settings.bank_max_twd} 元")
    async with sm.begin() as session:
        # 先鎖使用者列，同一人同時送出多次時依序檢查
        await session.execute(select(User.id).where(User.id == user_id).with_for_update())
        pending = (await session.execute(
            select(BankTopUp).where(BankTopUp.user_id == user_id, BankTopUp.status == "pending")
        )).scalars().all()
        if any(p.amount_twd == amount_twd and p.last5 == last5 for p in pending):
            raise TopUpError("這筆轉帳已經回報過了，請等站長確認")
        if len(pending) >= settings.bank_max_pending:
            raise TopUpError(f"還有 {len(pending)} 筆待確認，處理完才能再回報")
        topup = BankTopUp(
            user_id=user_id, amount_twd=amount_twd, last5=last5, twd_per_usd=str(twd_per_usd),
            credit_micro=twd_to_micro(amount_twd, twd_per_usd),
        )
        session.add(topup)
    return topup


async def similar_count(session: AsyncSession, t: BankTopUp) -> int:
    """同金額＋末五碼的其他回報（不分帳號）。大於 0 時要小心：同一筆匯款只能入帳一次。"""
    return (await session.execute(
        select(func.count()).select_from(BankTopUp).where(
            BankTopUp.id != t.id, BankTopUp.amount_twd == t.amount_twd, BankTopUp.last5 == t.last5,
            BankTopUp.status != "rejected", BankTopUp.created_at > t.created_at - SIMILAR_WINDOW,
            BankTopUp.created_at < t.created_at + SIMILAR_WINDOW,
        )
    )).scalar_one()


async def decide(sm: async_sessionmaker, topup_id: int, *, review_token: str, approve: bool, via: str) -> Decision | None:
    """確認或退回。改狀態與入帳在同一個交易；只有 pending 改得動。找不到回 None。"""
    async with sm.begin() as session:
        result = await session.execute(
            update(BankTopUp).where(
                BankTopUp.id == topup_id, BankTopUp.review_token == review_token, BankTopUp.status == "pending"
            )
            .values(status="approved" if approve else "rejected", decided_at=utcnow(), decided_via=via)
        )
        topup = await session.get(BankTopUp, topup_id, populate_existing=True)
        if topup is None or topup.review_token != review_token:
            return None
        changed = result.rowcount == 1
        if changed and approve:
            if not await change_balance(session, topup.user_id, topup.credit_micro, LEDGER_KIND, f"bank:{topup.id}"):
                raise RuntimeError("入帳失敗：找不到使用者")  # 整個交易回滾，維持 pending
    return Decision(topup, changed)


# ---------------------------------------------------------------- 使用者 API


class TopUpIn(BaseModel):
    amount_twd: int = Field(strict=True, description="實際轉帳的台幣金額")
    last5: str = Field(pattern=r"^[0-9]{5}$", description="轉出帳號末五碼")


def _require_enabled(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    if not settings.bank_enabled:
        raise HTTPException(503, "銀行轉帳儲值未啟用")
    return settings


@router.get("/options")
async def options(request: Request, _user: User = Depends(current_user)):
    s: Settings = request.app.state.settings
    if not s.bank_enabled:
        return {"enabled": False}
    rate = await request.app.state.exchange_rate.get_current()
    if rate is None:
        return {"enabled": False, "message": NO_RATE}
    return {"enabled": True, "bank_name": s.bank_name, "account_number": s.bank_account_number,
            "account_name": s.bank_account_name, "twd_per_usd": rate["usd_twd"],
            "rate_start": rate["start"], "rate_end": rate["end"],
            "min_twd": s.bank_min_twd, "max_twd": s.bank_max_twd, "max_pending": s.bank_max_pending}


@router.get("")
async def list_mine(request: Request, user: User = Depends(current_user)):
    async with request.app.state.sessionmaker() as session:
        recent = (select(BankTopUp.id)
                  .where(BankTopUp.user_id == user.id, BankTopUp.status != "pending")
                  .order_by(BankTopUp.decided_at.desc(), BankTopUp.id.desc()).limit(20))
        rows = (await session.execute(
            select(BankTopUp).where(
                BankTopUp.user_id == user.id, (BankTopUp.status == "pending") | BankTopUp.id.in_(recent)
            ).order_by(BankTopUp.id.desc())
        )).scalars().all()
    return [topup_out(t) for t in rows]


@router.post("", status_code=201)
async def create(body: TopUpIn, request: Request, background: BackgroundTasks, user: User = Depends(current_user)):
    settings = _require_enabled(request)
    rate = await request.app.state.exchange_rate.get_current()
    if rate is None:
        raise HTTPException(503, NO_RATE)
    try:
        topup = await create_topup(
            request.app.state.sessionmaker, settings, user.id, body.amount_twd, body.last5, Decimal(rate["usd_twd"])
        )
    except TopUpError as exc:
        raise HTTPException(400, str(exc)) from None
    bot = request.app.state.topup_bot
    if bot is not None:  # 通知失敗不影響回報；本機後台照樣看得到
        background.add_task(bot.notify, topup.id)
    return topup_out(topup)
