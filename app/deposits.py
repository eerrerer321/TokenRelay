"""儲值（方案 B）：使用者建立訂單 → 系統給一個帶尾數的金額 → 鏈上看到完全相同的金額就入帳。"""

import secrets
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.accounts import current_user, iso_utc
from app.billing import MICRO, change_balance, format_usd
from app.config import ADDRESS_RE, Settings, TokenConfig
from app.db import utcnow
from app.deposit_targets import (  # noqa: F401
    DepositOrderTarget,
    count_legacy_pending_orders,
    migrate_legacy_pending_orders,
)
from app.models import ChainCursor, ChainTransfer, DepositOrder, User

if TYPE_CHECKING:
    from app.chain import ChainWatcher

router = APIRouter(prefix="/api", tags=["儲值"])

TAIL_STEP_MICRO = 100  # 尾數最小單位 0.0001
TAIL_SLOTS = 999  # 尾數範圍 0.0001 ~ 0.0999
# 同一個付款金額 7 天內不重複發給別張訂單。重發之後，舊單的付款人如果才匯款，錢會被新單認領；
# 拉長間隔讓這件事幾乎不會發生（每個整數金額每 7 天有 999 個尾數可用）
AMOUNT_REUSE_WINDOW = timedelta(days=7)


class DepositIn(BaseModel):
    token: str = Field(max_length=16, description="USDT 或 USDC")
    amount_usd: int = Field(description="要儲值的整數美元")


def pay_amount_str(pay_amount_micro: int) -> str:
    return f"{Decimal(pay_amount_micro) / MICRO:.4f}"


def order_out(order: DepositOrder, settings: Settings, target: DepositOrderTarget | None = None) -> dict:
    """組合回傳給使用者的訂單資料。一律以訂單建立時的目標快照為準，絕不靜默切換成目前設定。"""
    return {
        "id": order.id,
        "chain": order.chain,
        "token": order.token,
        "token_contract": target.token_contract if target is not None else None,
        "to_address": target.to_address if target is not None else None,
        "amount_usd": order.amount_usd,
        "pay_amount": pay_amount_str(order.pay_amount_micro),
        "status": order.status,
        "expires_at": iso_utc(order.expires_at),
        "paid_at": iso_utc(order.paid_at),
        "tx_hash": order.tx_hash,
        "note": "請轉帳「完全相同」的金額（含小數點後 4 位）。從交易所提領時，請確認『實際到帳』金額等於這個數字。",
    }


@router.post("/deposits", status_code=201)
async def create_deposit(body: DepositIn, request: Request, user: User = Depends(current_user)):
    settings: Settings = request.app.state.settings
    if not settings.chain_enabled:
        raise HTTPException(503, "儲值功能未啟用")
    token = body.token.upper()
    if token not in settings.token_configs():
        raise HTTPException(400, f"不支援的幣種，可用：{', '.join(settings.token_configs())}")
    if not settings.deposit_min_usd <= body.amount_usd <= settings.deposit_max_usd:
        raise HTTPException(400, f"金額需介於 {settings.deposit_min_usd} ~ {settings.deposit_max_usd} 美元")
    watcher = getattr(request.app.state, "watcher", None)
    # 單一程序內排隊建立訂單，避免兩張訂單同時抽到同一個尾數
    async with request.app.state.deposit_lock:
        order, target = await create_order_with_target(
            request.app.state.sessionmaker, settings, user.id, token, body.amount_usd, watcher=watcher
        )
    return order_out(order, settings, target)


async def create_order_with_target(
    sm: async_sessionmaker,
    settings: Settings,
    user_id: int,
    token: str,
    amount_usd: int,
    *,
    watcher: "ChainWatcher | None" = None,
) -> tuple[DepositOrder, DepositOrderTarget]:
    """建立儲值訂單並同步寫入目標快照。網路呼叫一律在資料庫交易外執行。"""
    # 1. 短交易先確認系統已初始化且沒有未遷移的舊版待付款訂單（不開著交易打 RPC）
    async with sm() as session:
        cursor = await session.get(ChainCursor, settings.chain_name)
        if cursor is None:
            raise HTTPException(503, "儲值系統正在初始化，請稍後再試")
        if await count_legacy_pending_orders(session, settings.chain_name) > 0:
            raise HTTPException(503, "儲值系統有未遷移的舊版待付款訂單，請先完成遷移")
        cursor_last_head = cursor.last_head
        cursor_last_block = cursor.last_block

    # 2. 向 watcher 取得「最新且可信的」鏈上高度（不可用、倒退、停滯、嚴重落後或鏈 ID 不符一律拒絕）
    if watcher is None:
        raise HTTPException(503, "儲值掃鏈服務未就緒，請稍後再試")
    try:
        head = await watcher.trusted_head(
            cursor_last_head=cursor_last_head,
            cursor_last_block=cursor_last_block,
        )
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "區塊鏈節點目前無法提供可信高度，請稍後再試") from None

    token_cfg = settings.token_configs().get(token)
    if token_cfg is None or not ADDRESS_RE.match(settings.receive_address):
        raise HTTPException(503, "儲值設定不完整，請稍後再試")

    # 3. 進資料庫交易寫入訂單與收款目標快照（交易內絕不做網路呼叫）
    async with sm.begin() as session:
        now = utcnow()
        cursor = await session.get(ChainCursor, settings.chain_name)
        if cursor is None:
            raise HTTPException(503, "儲值系統正在初始化，請稍後再試")
        if await count_legacy_pending_orders(session, settings.chain_name) > 0:
            raise HTTPException(503, "儲值系統有未遷移的舊版待付款訂單，請先完成遷移")
        if head < cursor.last_head:
            raise HTTPException(503, "區塊鏈高度倒退，暫停開單")
        safe = head - settings.chain_confirmations
        if safe - cursor.last_block > settings.effective_max_block_lag():
            raise HTTPException(503, "掃鏈進度落後過多，請稍後再試")
        if head > cursor.last_head:
            await session.execute(
                update(ChainCursor)
                .where(ChainCursor.chain == settings.chain_name, ChainCursor.last_head < head)
                .values(last_head=head)
                .execution_options(synchronize_session=False)
            )
        pending = (await session.execute(
            select(func.count()).select_from(DepositOrder)
            .where(DepositOrder.user_id == user_id, DepositOrder.status == "pending")
        )).scalar_one()
        if pending >= settings.max_pending_deposits:
            raise HTTPException(429, f"未付款的訂單最多 {settings.max_pending_deposits} 張，請先完成或等它過期")
        # 先查出這個整數金額已經用掉的尾數，再從剩下的裡面隨機挑。
        # 不能用「隨機抽、撞到再重抽」：快用完時（例如只剩 1 個）幾乎一定抽不到
        base = amount_usd * MICRO
        used = set((await session.execute(
            select(DepositOrder.pay_amount_micro).where(
                DepositOrder.chain == settings.chain_name,
                DepositOrder.token == token,
                DepositOrder.pay_amount_micro > base,
                DepositOrder.pay_amount_micro < base + MICRO,
                DepositOrder.created_at >= now - AMOUNT_REUSE_WINDOW,
            )
        )).scalars())
        free = [base + i * TAIL_STEP_MICRO for i in range(1, TAIL_SLOTS + 1)]
        free = [pay for pay in free if pay not in used]
        if not free:
            raise HTTPException(503, "這個金額目前沒有可用的尾數，請換個金額或稍後再試")
        pay = secrets.choice(free)
        order = DepositOrder(
            user_id=user_id, chain=settings.chain_name, token=token, amount_usd=amount_usd,
            pay_amount_micro=pay, min_block=head, created_at=now,
            expires_at=now + timedelta(minutes=settings.deposit_ttl_minutes),
        )
        session.add(order)
        await session.flush()
        target = DepositOrderTarget(
            order_id=order.id,
            chain=settings.chain_name,
            to_address=settings.receive_address.lower(),
            token=token,
            token_contract=token_cfg.contract.lower(),
            decimals=token_cfg.decimals,
        )
        session.add(target)
    return order, target


async def create_order(
    sm: async_sessionmaker,
    settings: Settings,
    user_id: int,
    token: str,
    amount_usd: int,
    *,
    watcher: "ChainWatcher | None" = None,
) -> DepositOrder:
    order, _ = await create_order_with_target(sm, settings, user_id, token, amount_usd, watcher=watcher)
    return order


@router.get("/deposits/options")
async def deposit_options(request: Request, _user: User = Depends(current_user)):
    """儲值頁要顯示的設定：收哪些幣、金額範圍、在哪條鏈。"""
    settings: Settings = request.app.state.settings
    return {
        "enabled": settings.chain_enabled,
        "chain": settings.chain_name,
        "to_address": settings.receive_address,
        "tokens": [{"symbol": t.symbol, "contract": t.contract} for t in settings.token_configs().values()],
        "min_usd": settings.deposit_min_usd,
        "max_usd": settings.deposit_max_usd,
        "ttl_minutes": settings.deposit_ttl_minutes,
        "confirmations": settings.chain_confirmations,
    }


@router.get("/deposits")
async def list_deposits(request: Request, user: User = Depends(current_user)):
    async with request.app.state.sessionmaker() as session:
        rows = (await session.execute(
            select(DepositOrder, DepositOrderTarget)
            .outerjoin(DepositOrderTarget, DepositOrderTarget.order_id == DepositOrder.id)
            .where(DepositOrder.user_id == user.id)
            .order_by(DepositOrder.id.desc())
            .limit(50)
        )).all()
    return [order_out(order, request.app.state.settings, target) for order, target in rows]


# ---------------------------------------------------------------- 入帳


def raw_to_micro(amount_raw: int, decimals: int, *, exact: bool = True) -> int | None:
    """鏈上原始整數 → micro 單位。

    exact=True：小數位比 micro 還細（不可能是我們開出的金額）就回 None。
    exact=False：直接捨去多餘的位數（人工入帳用）。
    """
    if decimals < 6:
        return amount_raw * 10 ** (6 - decimals)
    factor = 10 ** (decimals - 6)
    if exact and amount_raw % factor:
        return None
    return amount_raw // factor


async def record_transfer(
    sm: async_sessionmaker,
    chain: str,
    token: TokenConfig,
    *,
    tx_hash: str,
    log_index: int,
    block_number: int,
    from_address: str,
    amount_raw: int,
    to_address: str = "",
) -> str:
    """記錄一筆鏈上轉入並嘗試對上訂單。回傳 duplicate / matched / unmatched / ignored。

    同一個資料庫交易裡完成「記錄轉帳 + 標記訂單已付 + 加餘額 + 寫帳本」，
    任何一步失敗就全部撤銷，不會出現「訂單標成已付但錢沒加」的半套狀態。
    """
    tx_hash_norm = tx_hash.lower()
    from_addr_norm = from_address.lower()
    to_addr_norm = to_address.lower()
    contract_norm = token.contract.lower()

    try:
        async with sm.begin() as session:
            if await _transfer_exists(session, chain, tx_hash_norm, log_index):
                return "duplicate"
            transfer = ChainTransfer(
                chain=chain, token=token.symbol, token_contract=contract_norm, decimals=token.decimals,
                tx_hash=tx_hash_norm, log_index=log_index, block_number=block_number,
                from_address=from_addr_norm, amount_raw=str(amount_raw), status="unmatched",
            )
            session.add(transfer)
            await session.flush()  # 唯一限制在這裡生效：兩個程序同時處理同一筆，其中一個會失敗

            # 禁止自我轉帳入帳（收款地址自己轉給自己）
            if to_addr_norm and from_addr_norm == to_addr_norm:
                transfer.status = "ignored"
                transfer.note = "收款地址自我轉帳"
                return "ignored"

            if not to_addr_norm:
                transfer.note = "缺少收款地址資訊"
                return "unmatched"

            # 僅比對「建立當下收款目標（地址、合約）」完全符合且區塊晚於開單高度的待付款訂單
            rows = (await session.execute(
                select(DepositOrder, DepositOrderTarget)
                .join(DepositOrderTarget, DepositOrderTarget.order_id == DepositOrder.id)
                .where(
                    DepositOrder.chain == chain,
                    DepositOrder.status == "pending",
                    DepositOrder.min_block < block_number,
                    DepositOrderTarget.chain == chain,
                    DepositOrderTarget.to_address == to_addr_norm,
                    DepositOrderTarget.token_contract == contract_norm,
                )
            )).all()

            matched_pairs: list[tuple[DepositOrder, DepositOrderTarget, int]] = []
            any_valid_micro = False
            for order, target in rows:
                cand_micro = raw_to_micro(amount_raw, target.decimals)
                if cand_micro is not None:
                    any_valid_micro = True
                    if order.pay_amount_micro == cand_micro:
                        matched_pairs.append((order, target, cand_micro))

            if not matched_pairs:
                if raw_to_micro(amount_raw, token.decimals) is None and not any_valid_micro:
                    transfer.note = "金額小數位數太多"
                else:
                    transfer.note = "找不到對應訂單"
                return "unmatched"
            if len(matched_pairs) > 1:
                transfer.note = "多張訂單金額相同"
                return "unmatched"

            order, target, micro = matched_pairs[0]
            if from_addr_norm == target.to_address.lower():
                transfer.status = "ignored"
                transfer.note = "收款地址自我轉帳"
                return "ignored"

            result = await session.execute(
                update(DepositOrder)
                .where(DepositOrder.id == order.id, DepositOrder.status == "pending")
                .values(status="paid", paid_at=utcnow(), tx_hash=tx_hash_norm)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                transfer.note = "訂單狀態已改變"
                return "unmatched"
            await change_balance(session, order.user_id, micro, "deposit", f"deposit:{order.id}")
            transfer.token = target.token
            transfer.decimals = target.decimals
            transfer.status, transfer.order_id = "matched", order.id
            return "matched"
    except IntegrityError:
        # 只有「同一筆轉帳已經被另一個程序寫入」才算重複；其他資料庫錯誤要往上拋，
        # 讓這一輪掃描中止、進度不推進，下次重掃，而不是默默跳過一筆真的付款
        async with sm() as session:
            if await _transfer_exists(session, chain, tx_hash_norm, log_index):
                return "duplicate"
        raise


async def _transfer_exists(session, chain: str, tx_hash: str, log_index: int) -> bool:
    found = (await session.execute(
        select(ChainTransfer.id).where(
            ChainTransfer.chain == chain, ChainTransfer.tx_hash == tx_hash, ChainTransfer.log_index == log_index
        )
    )).scalar_one_or_none()
    return found is not None


async def expire_stale_orders(sm: async_sessionmaker, settings: Settings) -> int:
    """過期 + 寬限期都過了的訂單才作廢（只處理目前設定的這條鏈）。寬限期內晚到的轉帳仍然可以對上。

    只能在掃鏈追上最新的已確認區塊且鏈上高度可信後呼叫（見 ChainWatcher.poll_once）。
    """
    cutoff = utcnow() - timedelta(minutes=settings.deposit_grace_minutes)
    async with sm.begin() as session:
        result = await session.execute(
            update(DepositOrder)
            .where(
                DepositOrder.chain == settings.chain_name,
                DepositOrder.status == "pending",
                DepositOrder.expires_at < cutoff,
            )
            .values(status="expired")
            .execution_options(synchronize_session=False)
        )
    return result.rowcount


async def assign_transfer(sm: async_sessionmaker, settings: Settings, transfer_id: int, email: str) -> str:
    """站長人工處理對不上的轉帳（例如金額打錯）：把這筆錢加給指定帳號。回傳入帳金額（美元字串）。"""
    async with sm.begin() as session:
        transfer = await session.get(ChainTransfer, transfer_id)
        if transfer is None or transfer.status != "unmatched":
            raise ValueError("找不到這筆轉帳，或它已經處理過")
        if transfer.chain != settings.chain_name:
            raise ValueError(
                f"這筆轉帳屬於鏈 {transfer.chain}，不能在目前設定的鏈 {settings.chain_name} 人工入帳"
            )
        user = (await session.execute(select(User).where(User.email == email.lower()))).scalar_one_or_none()
        if user is None:
            raise ValueError(f"找不到使用者 {email}")
        micro = raw_to_micro(int(transfer.amount_raw), transfer.decimals, exact=False)  # 用入帳當時記下的精度
        result = await session.execute(
            update(ChainTransfer)
            .where(ChainTransfer.id == transfer_id, ChainTransfer.status == "unmatched")
            .values(status="manual", note=f"人工入帳：{email}"[:64])
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise ValueError("這筆轉帳剛剛被處理過了")
        await change_balance(session, user.id, micro, "deposit_manual", f"transfer:{transfer_id}")
    return format_usd(micro)
