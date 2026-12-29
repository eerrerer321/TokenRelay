"""計費：費用計算、預扣、結算、帳本。金額單位一律 micro-USD（1 = 0.000001 美元）。"""

import logging
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import taiwan_day_start, taiwan_month_start, utcnow
from app.models import (
    ApiKey,
    Ledger,
    Referral,
    ReferralCode,
    ReferralCommission,
    ReferralMonth,
    ReferralTerms,
    UsageLog,
    User,
)
from app.referrals import monthly_earned_micro
from app.settlement import (
    DailyBudgetReserve,
    UsageOverage,
    clear_settlement_intent,
    load_settlement_intents,
    quarantine_corrupt_intent,
    save_usage_reference,
)

log = logging.getLogger("relay.billing")

MICRO = 1_000_000
DAILY_BUDGET_LOCK_ID = 70829104123456  # PostgreSQL 每日上限檢查專用交易鎖 ID
INPUT_MARGIN_TOKENS = 64  # 上游套對話模板時額外加的少量 token
# 請求帶工具時，上游會自動加一段看不到的「工具使用說明」並算進輸入（Anthropic 約 300～500 tokens），
# 請求的 byte 數裡沒有它，所以預扣另外加這麼多
TOOLS_MARGIN_TOKENS = 1024


def calc_cost(prompt_tokens: int, completion_tokens: int, input_price_micro: int, output_price_micro: int, *,
              cached_tokens: int = 0, cached_input_price_micro: int | None = None) -> int:
    """價格單位是「每 1M tokens 幾 micro-USD」。

    cached_tokens 是 prompt_tokens 裡「快取命中」的部分，改用快取價；沒設定快取價就照輸入價收。
    無條件進位：如果用四捨五入或捨去，「每次只送 1 個 token」的請求會被算成 0 元，可以無限白嫖。
    """
    cached = min(cached_tokens, prompt_tokens)
    cached_price = input_price_micro if cached_input_price_micro is None else cached_input_price_micro
    total = ((prompt_tokens - cached) * input_price_micro + cached * cached_price
             + completion_tokens * output_price_micro)
    return -(-total // MICRO)


def apply_discount(amount: int, discount_bp: int) -> int:
    """打折後的金額，不足 1 micro-USD 無條件進位（同 calc_cost，避免極小的請求變成免費）。"""
    return -(-amount * (10_000 - discount_bp) // 10_000)


def estimate_hold(
    body_bytes: int, image_count: int, image_tokens: int, output_cap: int, input_price_micro: int,
    output_price_micro: int, *, has_tools: bool = False,
) -> int:
    """這個請求「最貴可能花多少」。

    輸入：主流 tokenizer 一個 token 至少 1 byte，所以請求的 byte 數一定 ≥ 文字 token 數。
    圖片：請求裡只佔一個網址，上游卻按圖片大小收費，所以每張再加上該模型設定的最壞 token 數。
    工具：上游加的工具使用說明不在請求裡，帶工具時再加 TOOLS_MARGIN_TOKENS。
    輸出：上限欄位已經被站方改寫成模型上限以內，上游最多只會生成這麼多。
    """
    input_upper = (body_bytes + INPUT_MARGIN_TOKENS + image_count * image_tokens
                   + (TOOLS_MARGIN_TOKENS if has_tools else 0))
    return calc_cost(input_upper, output_cap, input_price_micro, output_price_micro)


def format_usd(micro: int) -> str:
    return f"{Decimal(micro) / MICRO:.6f}"


def usd_to_micro(text: str) -> int:
    """「1.23」這種美元字串 → micro 整數。最多 6 位小數（比 micro 更小的單位無法表示）。"""
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"不是數字：{text}") from None
    if not amount.is_finite():
        raise ValueError(f"不是數字：{text}")
    if not amount:
        return 0
    # 先檢查量級，避免異常指數在乘法溢位或把極小的對帳金額變成全退。
    if amount.adjusted() > 12:
        raise ValueError("金額超過儲存上限")
    if amount.adjusted() < -6:
        raise ValueError("最多 6 位小數")
    micro = int(amount * MICRO)
    if not -(2**63) <= micro < 2**63:
        raise ValueError("金額超過儲存上限")
    if Decimal(micro) / MICRO != amount:
        raise ValueError("最多 6 位小數")
    return micro


async def change_balance(
    session: AsyncSession, user_id: int, delta: int, kind: str, ref: str, *, require_sufficient: bool = False
) -> bool:
    """改餘額並寫帳本，必須在呼叫端的交易裡執行。

    require_sufficient=True 時，「檢查餘額夠不夠」和「扣款」是同一句 SQL，
    資料庫保證不會有兩個請求同時通過檢查（這就是防透支的關鍵）。
    """
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(balance_micro=User.balance_micro + delta)
        .execution_options(synchronize_session=False)
    )
    if require_sufficient:
        stmt = stmt.where(User.balance_micro >= -delta)
    result = await session.execute(stmt)
    if result.rowcount != 1:
        return False
    session.add(Ledger(user_id=user_id, amount_micro=delta, kind=kind, ref=ref))
    return True


class HoldRejected(Exception):
    """預扣失敗。reason：insufficient_balance（餘額不足）/ key_revoked（key 在請求途中被停用）/
    daily_limit（全站今天的上游花費到上限了）。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


async def upstream_spend_today(session: AsyncSession) -> int:
    """台灣時間今天 00:00 起，站方付給上游的錢（含進行中請求的保留額度），micro-USD。

    已結算：優先採用上游花費。成本不明時仍保留原預算，不因退給客戶就低估站方支出。
    進行中：即使請求跨過台灣午夜尚未結算，仍計入其每日預算保留額度（max(預扣, 最壞進價)）。
    上游回報花費是 0 的（例如 opencode Go 的方案額度內）就是 0：這個上限只管真的要付的錢。
    """
    day_start = taiwan_day_start(utcnow())
    spend = case(
        (UsageLog.status == "pending", func.coalesce(DailyBudgetReserve.reserve_micro, UsageLog.hold_micro)),
        # 上游明確拒絕就是 0；只有免費上游先收了錢才失敗時，這裡才會有數字
        (UsageLog.status.in_(("upstream_error", "upstream_unreachable")), func.coalesce(UsageLog.upstream_cost_micro, 0)),
        else_=func.coalesce(UsageLog.upstream_cost_micro, DailyBudgetReserve.reserve_micro, UsageLog.cost_micro, 0),
    )
    stmt = (
        select(func.coalesce(func.sum(spend), 0))
        .select_from(UsageLog)
        .outerjoin(DailyBudgetReserve, DailyBudgetReserve.usage_id == UsageLog.id)
        .where(
            or_(
                UsageLog.status == "pending",
                UsageLog.created_at >= day_start,
                UsageLog.settled_at >= day_start,
            )
        )
    )
    return int((await session.execute(stmt)).scalar_one())


async def accrue_referral(
    session: AsyncSession, usage_id: int, *, invitee_id: int, cost: int,
) -> int:
    """呼叫端已鎖住用量。正常結算或待核結案擇一，依朋友最終實付（折扣後）及預扣時的條件發放。

    不看上游成本：比例必須小於站方的利潤率，否則會賠錢，由站長設定時自己把關。
    """
    if cost <= 0:
        return 0
    terms = await session.get(ReferralTerms, usage_id)
    if terms is None or not 0 < terms.rate_bp <= 10_000:
        return 0
    inviter_id = await session.scalar(select(Referral.inviter_id).where(Referral.invitee_id == invitee_id))
    if inviter_id is None or inviter_id == invitee_id:
        return 0
    # 鎖住邀請人：同一位邀請人的多筆結算會排隊，每月上限才不會同時通過檢查
    if (await session.execute(
        select(User.id).where(User.id == inviter_id).with_for_update()
    )).scalar_one_or_none() is None:
        return 0
    # 站長停用邀請碼 = 停權：新註冊和回饋一起停，連已在進行中的請求也不發。
    # 放在鎖之後讀，後台停用時也先鎖同一列，停用一完成就不會再有回饋漏發出去。
    if not await session.scalar(select(ReferralCode.is_active).where(ReferralCode.user_id == inviter_id)):
        return 0
    now = utcnow()
    start = taiwan_month_start(now)
    month = await session.get(ReferralMonth, (inviter_id, start))
    if month is None:
        # 從舊版升級的當月可能已有支出，只在首次入帳時加總一次。
        paid = await monthly_earned_micro(session, inviter_id, start)
        month = ReferralMonth(inviter_id=inviter_id, month_start=start, paid_micro=paid, remainder=0)
        session.add(month)
    amount, remainder = divmod(cost * terms.rate_bp + month.remainder, 10_000)
    if terms.monthly_cap_micro is not None:
        remaining = terms.monthly_cap_micro - month.paid_micro
        if remaining <= 0:
            return 0
        if amount >= remaining:
            amount, remainder = remaining, 0
    month.remainder = remainder
    if not amount:
        return 0
    month.paid_micro += amount
    session.add(ReferralCommission(usage_id=usage_id, inviter_id=inviter_id, invitee_id=invitee_id,
                                   base_micro=cost, rate_bp=terms.rate_bp, amount_micro=amount, created_at=now))
    if not await change_balance(session, inviter_id, amount, "referral", f"usage:{usage_id}"):
        raise RuntimeError("找不到邀請人，無法發放邀請回饋")
    return amount


async def save_referral_terms(
    session: AsyncSession, usage_id: int, user_id: int, rate_bp: int, monthly_cap_micro: int | None,
) -> None:
    """記下這筆預扣適用的回饋條件。邀請碼停用時不記：停用期間的消費，恢復後才結案也不補發。"""
    if rate_bp and await session.scalar(
        select(Referral.id).join(ReferralCode, ReferralCode.user_id == Referral.inviter_id)
        .where(Referral.invitee_id == user_id, ReferralCode.is_active.is_(True))
    ):
        session.add(ReferralTerms(usage_id=usage_id, rate_bp=rate_bp, monthly_cap_micro=monthly_cap_micro))


async def awaiting_review(session: AsyncSession, upstream: str, model: str) -> bool:
    """這個上游的這個模型有超額（over_hold）還沒對帳結案：結案前先不要再用，重啟也不能繞過。"""
    from app.reconciliation import UsageResolution

    return await session.scalar(
        select(UsageLog.id).outerjoin(UsageResolution, UsageResolution.usage_id == UsageLog.id)
        .where(UsageLog.status == "over_hold", UsageLog.upstream == upstream,
               UsageLog.model == model, UsageResolution.usage_id.is_(None)).limit(1)
    ) is not None


async def place_hold(
    sm: async_sessionmaker, *, user_id: int, api_key_id: int, model: str, stream: bool, hold: int,
    upstream: str = "", daily_limit: int | None = None, budget_reserve: int | None = None,
    referral_rate_bp: int = 0, referral_monthly_cap_micro: int | None = None,
) -> int:
    """建立 pending 的用量紀錄並預扣，回傳用量紀錄 id。失敗時整個交易撤銷，什麼都沒寫入。

    預扣成功 = 站方正式接受這個請求，所以「key 仍然啟用」也在同一個交易裡再確認一次：
    驗證 key 之後、讀完請求內容之前被停用的 key，不能再花到錢。
    daily_limit：全站每天的上游花費上限，加上這次的保留額度會超過就拒絕。
    SQLite 交易透過 BEGIN IMMEDIATE 排隊；PostgreSQL 則透過交易層級 advisory lock 序列化預算檢查。
    budget_reserve：選填的每日預算保留額度（通常為 max(hold, 最壞進價估算)），未傳入時沿用 hold。
    """
    if hold < 0:  # 只有站長把模型設定填錯才會發生；負的預扣等於先送使用者額度
        raise ValueError(f"預扣金額不可為負：{hold}")
    if budget_reserve is not None and budget_reserve < 0:
        raise ValueError(f"預算保留金額不可為負：{budget_reserve}")
    effective_reserve = max(hold, budget_reserve) if budget_reserve is not None else hold
    async with sm.begin() as session:
        if await awaiting_review(session, upstream, model):
            raise HoldRejected("over_hold")
        if daily_limit is not None:
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": DAILY_BUDGET_LOCK_ID},
                )
            if await upstream_spend_today(session) + effective_reserve > daily_limit:
                raise HoldRejected("daily_limit")
        # FOR SHARE 鎖住這把 key 直到預扣提交：停用 key 的 UPDATE 會等這裡結束，
        # 所以「停用成功」之後不會再有請求預扣成功。SQLite 會略過這個語法（它本來就整筆交易排隊）
        active = (await session.execute(
            select(ApiKey.is_active).where(ApiKey.id == api_key_id, ApiKey.user_id == user_id)
            .with_for_update(read=True)
        )).scalar_one_or_none()
        if not active:
            raise HoldRejected("key_revoked")
        usage = UsageLog(user_id=user_id, api_key_id=api_key_id, model=model, upstream=upstream, stream=stream,
                         hold_micro=hold)
        session.add(usage)
        await session.flush()
        if effective_reserve != hold or daily_limit is not None:
            session.add(DailyBudgetReserve(usage_id=usage.id, reserve_micro=effective_reserve))
        if not await change_balance(session, user_id, -hold, "hold", f"usage:{usage.id}", require_sufficient=True):
            raise HoldRejected("insufficient_balance")
        await save_referral_terms(session, usage.id, user_id, referral_rate_bp, referral_monthly_cap_micro)
        return usage.id


async def settle(
    sm: async_sessionmaker,
    usage_id: int,
    *,
    cost: int,
    status: str,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    upstream_status: int | None = None,
    cached_tokens: int | None = None,
    upstream_cost: int | None = None,
    upstream_cost_estimated: bool | None = None,
    upstream_allowance: int | None = None,
    request_id: str | None = None,
    referral_rate_bp: int = 0,
    referral_monthly_cap_micro: int | None = None,
    upstream: str | None = None,
) -> bool:
    """結算一筆預扣：最多扣到 hold（絕不透支，超出預扣時狀態改記為 over_hold），退回 hold - effective_cost。

    upstream：實際服務的上游跟預扣時記的不同（改由免費上游回答）才給。
    保證只會結算一次；upstream_* 獨立保存真實供應商花費，不影響客戶端實扣金額（cost_micro）。
    """
    if cost < 0:
        raise ValueError(f"結算金額不可為負：{cost}")
    async with sm.begin() as session:
        row = (
            await session.execute(
                select(UsageLog.user_id, UsageLog.hold_micro, UsageLog.status)
                .where(UsageLog.id == usage_id)
                .with_for_update()
            )
        ).first()
        if row is None or row.status != "pending":
            return False
        user_id, hold, _current_status = row
        effective_cost = min(cost, hold)
        effective_status = "over_hold" if cost > hold else status
        result = await session.execute(
            update(UsageLog)
            .where(UsageLog.id == usage_id, UsageLog.status == "pending")
            .values(
                status=effective_status,
                cost_micro=effective_cost,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                upstream_status=upstream_status,
                cached_tokens=cached_tokens,
                upstream_cost_micro=upstream_cost,
                upstream_cost_estimated=upstream_cost_estimated,
                upstream_allowance_micro=upstream_allowance,
                settled_at=utcnow(),
                **({"upstream": upstream} if upstream else {}),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            return False
        refund = hold - effective_cost
        if cost > hold:
            session.add(UsageOverage(usage_id=usage_id, excess_micro=cost - hold))
        if refund > 0:
            await change_balance(session, user_id, refund, "settle", f"usage:{usage_id}")
        if request_id:
            await save_usage_reference(session, usage_id, request_id)
        # 僅舊版復原檔帶有比例；新版一律從預扣交易讀取，避免套用重啟後的新比例。
        if referral_rate_bp and await session.get(ReferralTerms, usage_id) is None:
            await save_referral_terms(session, usage_id, user_id, referral_rate_bp, referral_monthly_cap_micro)
            await session.flush()
        if effective_status == "ok":
            await accrue_referral(session, usage_id, invitee_id=user_id, cost=effective_cost)
    return True


async def settle_abandoned_holds(sm: async_sessionmaker) -> int:
    """伺服器啟動（取得獨占服務鎖後）呼叫：
    1. 先將本地持久復原佇列中已知的結算意圖僅重放一次；
    2. 再把其餘仍停在 pending 的未知預扣轉為 'abandoned'（維持保留全額預扣，待人工複核）。
    """
    settled_count = 0
    for path, intent in load_settlement_intents(sm):
        if intent is None:
            quarantine_corrupt_intent(path)
            continue
        kwargs: dict = {
            "cost": intent.cost,
            "status": intent.status,
            "prompt_tokens": intent.prompt_tokens,
            "completion_tokens": intent.completion_tokens,
            "upstream_status": intent.upstream_status,
            "cached_tokens": intent.cached_tokens,
            "upstream_cost": intent.upstream_cost,
            "upstream_cost_estimated": intent.upstream_cost_estimated,
            "upstream_allowance": intent.upstream_allowance,
            "referral_rate_bp": intent.referral_rate_bp or 0,
            "referral_monthly_cap_micro": intent.referral_monthly_cap_micro,
            "upstream": intent.upstream,
        }
        if intent.request_id is not None:
            kwargs["request_id"] = intent.request_id
        if await settle(sm, intent.usage_id, **kwargs):
            settled_count += 1
        else:
            log.info("復原佇列中的用量 #%s 已非 pending 或不存在，略過重複結算", intent.usage_id)
        clear_settlement_intent(path)

    async with sm() as session:
        rows = (await session.execute(
            select(UsageLog.id, UsageLog.hold_micro).where(UsageLog.status == "pending")
        )).all()
    for usage_id, hold in rows:
        if await settle(sm, usage_id, cost=hold, status="abandoned"):
            settled_count += 1
    return settled_count


class ConcurrencyLimiter:
    """每個使用者同時進行中的請求數上限。存在記憶體裡，只適用單一程序。"""

    def __init__(self, limit: int):
        self.limit = limit
        self._active: dict[int, int] = defaultdict(int)

    def try_acquire(self, user_id: int) -> bool:
        if self._active[user_id] >= self.limit:
            return False
        self._active[user_id] += 1
        return True

    def release(self, user_id: int) -> None:
        self._active[user_id] -= 1
        if self._active[user_id] <= 0:
            del self._active[user_id]
