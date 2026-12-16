"""儲值：尾數訂單、掃鏈入帳，以及假幣、重複入帳、金額不符、掃鏈延遲等情境。"""

import time
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app import chain as chain_mod
from app import deposits
from app.chain import ChainWatcher, RpcError
from app.config import TokenConfig
from app.db import utcnow
from app.deposit_targets import DepositOrderTarget, migrate_legacy_pending_orders
from app.deposits import assign_transfer, record_transfer
from app.models import ChainCursor, ChainTransfer, DepositOrder, User
from tests.conftest import FAKE_USDT, RECEIVE, USDC, USDT, auth


async def create_order(h, session_token: str, token: str = "USDT", amount: int = 10):
    return await h.client.post("/api/deposits", json={"token": token, "amount_usd": amount},
                               headers=auth(session_token))


def to_raw(pay_amount: str, decimals: int = 18) -> int:
    return int(Decimal(pay_amount) * 10**decimals)


def to_micro(pay_amount: str) -> int:
    return int(Decimal(pay_amount) * 10**6)


async def order_status(h, order_id: int) -> str:
    async with h.sm() as s:
        return (await s.execute(select(DepositOrder.status).where(DepositOrder.id == order_id))).scalar_one()


async def test_orders_are_blocked_until_chain_watcher_has_run(h):
    """掃鏈程式還沒跑過就開單，第一次掃描會從當下開始，之前的付款會被整個跳過。"""
    session_token = await h.register_login()
    assert (await create_order(h, session_token)).status_code == 503
    await h.chain_ready()
    assert (await create_order(h, session_token)).status_code == 201


async def test_orders_get_distinct_tails_and_pending_limit(h):
    await h.chain_ready()
    session_token = await h.register_login()
    amounts = []
    for _ in range(3):
        r = await create_order(h, session_token)
        assert r.status_code == 201, r.text
        order = r.json()
        assert order["to_address"] == RECEIVE and order["token_contract"] == USDT
        assert Decimal("10.0001") <= Decimal(order["pay_amount"]) <= Decimal("10.0999")
        amounts.append(order["pay_amount"])
    assert len(set(amounts)) == 3
    assert (await create_order(h, session_token)).status_code == 429  # 未付款訂單上限 3 張


@pytest.mark.parametrize("first_order_state", ["pending", "paid", "expired"])
@pytest.mark.parametrize("age, reusable", [(timedelta(days=7) - timedelta(minutes=1), False),
                                           (timedelta(days=7) + timedelta(minutes=1), True)])
async def test_same_pay_amount_is_never_reissued_within_window(h, monkeypatch, first_order_state, age, reusable):
    """不管前一張同金額的訂單是待付、已付還是已作廢，7 天內都不能再發給別人；超過 7 天才可以。"""
    await h.chain_ready()
    monkeypatch.setattr(deposits, "TAIL_SLOTS", 1)  # 只有一個尾數可用 → 兩張單一定搶同一個金額
    alice = await h.register_login("alice@example.com")
    bob = await h.register_login("bob@example.com")
    first = (await create_order(h, alice)).json()
    assert first["pay_amount"] == "10.0001"
    async with h.sm.begin() as s:
        await s.execute(update(DepositOrder).values(status=first_order_state, created_at=utcnow() - age))
    r = await create_order(h, bob)
    if reusable:
        assert r.status_code == 201 and r.json()["pay_amount"] == "10.0001"
    else:
        assert r.status_code == 503  # 寧可拒絕，也不發出重複金額


async def test_last_free_tail_is_still_found(h):
    """999 個尾數只剩 1 個時，仍然要能開單（「隨機抽、撞到重抽」的寫法這時幾乎一定失敗）。"""
    await h.chain_ready()
    session_token = await h.register_login()
    now = utcnow()
    async with h.sm.begin() as s:
        user_id = (await s.execute(select(User.id))).scalar_one()
        s.add_all(DepositOrder(user_id=user_id, chain="bsc-test", token="USDT", amount_usd=10,
                               pay_amount_micro=10_000_000 + i * 100, min_block=0, status="expired",
                               created_at=now, expires_at=now)
                  for i in range(1, 1000) if i != 500)
    r = await create_order(h, session_token)
    assert r.status_code == 201, r.text
    assert r.json()["pay_amount"] == "10.0500"


async def test_confirmed_transfer_is_credited_exactly_once(h):
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=5)
    h.chain.head = 10

    result = await h.app.state.watcher.poll_once()
    assert result["matched"] == 1
    assert await h.balance() == to_micro(order["pay_amount"])
    assert await order_status(h, order["id"]) == "paid"

    # 模擬「入帳後、更新掃鏈進度前」當機：進度倒回去重掃，同一筆不可以再入帳一次
    async with h.sm.begin() as s:
        await s.execute(update(ChainCursor).values(last_block=0))
    result = await h.app.state.watcher.poll_once()
    assert result["duplicate"] == 1 and result["matched"] == 0
    assert await h.balance() == to_micro(order["pay_amount"])


async def test_unconfirmed_transfer_waits_for_confirmations(h):
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token, token="USDC")).json()
    h.chain.add_transfer(contract=USDC, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=9)
    h.chain.head = 10  # 確認數 3 → 只處理到區塊 7

    await h.app.state.watcher.poll_once()
    assert await h.balance() == 0
    h.chain.head = 12
    result = await h.app.state.watcher.poll_once()
    assert result["matched"] == 1
    assert await h.balance() == to_micro(order["pay_amount"])


async def test_fake_token_with_same_amount_is_ignored(h):
    """攻擊者自己發一個叫 USDT 的代幣轉過來。就算 RPC 沒照合約地址過濾，也不能入帳。"""
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    h.chain.ignore_address_filter = True
    h.chain.add_transfer(contract=FAKE_USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=5)
    h.chain.head = 10

    result = await h.app.state.watcher.poll_once()
    assert result["matched"] == 0 and result["ignored"] >= 1
    assert await h.balance() == 0


async def test_payment_older_than_the_order_is_not_matched(h):
    """掃鏈落後時，開單前就發生的同金額轉帳（例如很久以前別人的付款）不能拿來付這張單。"""
    h.chain.head = 100
    await h.chain_ready()  # 記下目前鏈高 100
    async with h.sm.begin() as s:  # 模擬掃鏈進度落後在區塊 0
        await s.execute(update(ChainCursor).values(last_block=0))
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()  # 開單高度 = 100
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=50)
    # 區塊 100 在開單時就已經存在（開單高度就是它），裡面的轉帳也一定早於開單
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=100)
    h.chain.head = 103  # 確認數 3 → 這一輪處理到區塊 100

    result = await h.app.state.watcher.poll_once()
    assert result["unmatched"] == 2
    assert await h.balance() == 0
    assert await order_status(h, order["id"]) == "pending"

    # 開單之後的區塊才算數
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=101)
    h.chain.head = 110
    result = await h.app.state.watcher.poll_once()
    assert result["matched"] == 1
    assert await order_status(h, order["id"]) == "paid"


async def test_chain_head_seen_at_order_time_never_goes_backwards(h):
    """RPC 節點落後、或兩個掃描同時跑時，記下的鏈高不能倒退（倒退 = 開單高度變低 = 舊款可能對上新單）。"""
    h.chain.head = 100
    await h.chain_ready()
    h.chain.head = 90
    await h.app.state.watcher.poll_once()
    async with h.sm() as s:
        assert (await s.get(ChainCursor, "bsc-test")).last_head == 100


async def test_future_start_block_does_not_skip_payments(h):
    """[chain] start_block 設在未來：建單已經開放，起點之前的付款也必須掃得到。"""
    h.app.state.settings.chain_start_block = 120
    h.chain.head = 100
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=105)
    h.chain.head = 130
    while await h.app.state.watcher.poll_once() is not None:
        pass
    assert await order_status(h, order["id"]) == "paid"


async def test_on_time_payment_is_not_lost_while_watcher_catches_up(h):
    """掃鏈積壓時，不能因為「還沒掃到」就先把準時付款的訂單作廢。"""
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=50)
    h.chain.head = 100
    h.app.state.settings.chain_max_block_range = 10  # 一次只掃 10 個區塊 → 要掃好幾輪才追得上
    async with h.sm.begin() as s:  # 依牆上時鐘，這張單早就過期又過了寬限期
        await s.execute(update(DepositOrder).values(expires_at=utcnow() - timedelta(hours=2)))

    first = await h.app.state.watcher.poll_once()
    assert first["to_block"] < first["safe_block"]  # 還在補掃
    assert await order_status(h, order["id"]) == "pending"  # 還沒追上 → 不作廢
    while (result := await h.app.state.watcher.poll_once()) is not None:
        pass
    assert await order_status(h, order["id"]) == "paid"
    assert await h.balance() == to_micro(order["pay_amount"])


@pytest.mark.parametrize("delta_raw, reason", [
    (None, "找不到對應訂單"),  # 忘了打尾數，只轉 10 整
    (1, "金額小數位數太多"),  # 多轉了 1 wei
])
async def test_mismatched_amount_is_held_for_manual_review(h, delta_raw, reason):
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    raw = to_raw("10") if delta_raw is None else to_raw(order["pay_amount"]) + delta_raw
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=raw, block=5)
    h.chain.head = 10

    result = await h.app.state.watcher.poll_once()
    assert result["unmatched"] == 1
    assert await h.balance() == 0
    async with h.sm() as s:
        transfer = (await s.execute(select(ChainTransfer))).scalar_one()
    assert transfer.note == reason

    # 之後就算設定檔裡的精度被改錯，人工入帳也要用入帳當時記下的精度（18 位）
    h.app.state.settings.tokens = {"USDT": TokenConfig(symbol="USDT", contract=USDT, decimals=6),
                                   "USDC": TokenConfig(symbol="USDC", contract=USDC)}
    await assign_transfer(h.sm, h.app.state.settings, transfer.id, "alice@example.com")
    assert await h.balance() == raw // 10**12  # 捨去 micro 以下的位數
    with pytest.raises(ValueError):  # 只能處理一次
        await assign_transfer(h.sm, h.app.state.settings, transfer.id, "alice@example.com")


async def test_expired_order_is_not_credited(h):
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    async with h.sm.begin() as s:  # 讓訂單過期而且超過寬限期
        await s.execute(update(DepositOrder).values(expires_at=utcnow() - timedelta(hours=2)))
    h.chain.head = 4
    await h.app.state.watcher.poll_once()  # 已追上最新區塊 → 作廢過期訂單
    assert await order_status(h, order["id"]) == "expired"

    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=5)
    h.chain.head = 10
    result = await h.app.state.watcher.poll_once()
    assert result["unmatched"] == 1
    assert await h.balance() == 0


async def test_integrity_error_counts_as_duplicate_only_if_transfer_really_exists(h, monkeypatch):
    token = h.app.state.settings.token_configs()["USDT"]
    kwargs = dict(tx_hash="0x" + "aa" * 32, log_index=0, block_number=5, from_address="0x" + "11" * 20,
                  amount_raw=to_raw("1"))
    assert await record_transfer(h.sm, "bsc-test", token, **kwargs) == "unmatched"

    real_exists = deposits._transfer_exists
    calls = []

    async def skip_first_check(session, *args):
        calls.append(1)
        return False if len(calls) == 1 else await real_exists(session, *args)

    # 模擬兩個程序同時通過「是否已存在」的檢查 → 撞到唯一限制 → 確認真的存在 → 算重複
    monkeypatch.setattr(deposits, "_transfer_exists", skip_first_check)
    assert await record_transfer(h.sm, "bsc-test", token, **kwargs) == "duplicate"

    # 撞到唯一限制、但查不到既有紀錄（代表是別的資料庫錯誤）→ 不能默默當成重複跳過
    async def never_exists(*_args):
        return False

    monkeypatch.setattr(deposits, "_transfer_exists", never_exists)
    with pytest.raises(IntegrityError):
        await record_transfer(h.sm, "bsc-test", token, **kwargs)


async def test_users_only_see_their_own_orders(h):
    await h.chain_ready()
    alice = await h.register_login("alice@example.com")
    bob = await h.register_login("bob@example.com")
    await create_order(h, alice)
    assert (await h.client.get("/api/deposits", headers=auth(bob))).json() == []


async def test_create_order_uses_fresh_trusted_head_and_ignores_earlier_transfer(h):
    """開單必須即時詢問可信鏈高作為 min_block，避免開單前剛發生在較高區塊的同金額轉帳被誤認。"""
    h.chain.head = 10
    await h.chain_ready()
    session_token = await h.register_login()

    # 尚未再次輪詢前，鏈上已前進到 50；開單必須取得最新高度 50 而非舊游標 10
    h.chain.head = 50
    order = (await create_order(h, session_token)).json()

    # 區塊 45（介於 10 與 50 之間）與區塊 50 本身的轉帳都早於／等於開單高度，不能對上
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=45)
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=50)
    # 第 51 塊已有新款，但此時僅確認到 50。
    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=51)
    h.chain.head = 53
    result = await h.app.state.watcher.poll_once()
    assert result["unmatched"] == 2 and result["matched"] == 0
    assert await order_status(h, order["id"]) == "pending"

    # 只有區塊 > 50 的轉帳才會入帳
    h.chain.head = 56
    result = await h.app.state.watcher.poll_once()
    assert result["matched"] == 1
    assert await order_status(h, order["id"]) == "paid"


async def test_create_order_refuses_untrusted_rpc_states(h, monkeypatch):
    """RPC 不可用、高度倒退、區塊過舊、停滯、落後過多或鏈 ID 不符時，一律拒絕開單。"""
    h.chain.head = 100
    await h.chain_ready()
    session_token = await h.register_login()

    # 1. RPC 不可用
    h.chain.unavailable = True
    assert (await create_order(h, session_token)).status_code == 503
    h.chain.unavailable = False

    # 2. 高度倒退
    h.chain.head = 95
    assert (await create_order(h, session_token)).status_code == 503
    h.chain.head = 100

    # 3. 區塊時間戳記過舊（嚴重延遲的節點）
    h.chain.head_timestamp = int(time.time()) - 3600
    assert (await create_order(h, session_token)).status_code == 503
    h.chain.head_timestamp = None

    # 4. 鏈 ID 不符
    h.chain.chain_id = 56
    assert (await create_order(h, session_token)).status_code == 503
    h.chain.chain_id = 97

    # 5. 掃鏈嚴重落後（超過 max_block_lag）
    h.chain.head = 2000
    assert (await create_order(h, session_token)).status_code == 503
    h.chain.head = 100

    # 6. 鏈高長時間停滯
    future = utcnow() + timedelta(seconds=300)
    monkeypatch.setattr(chain_mod, "utcnow", lambda: future)
    assert (await create_order(h, session_token)).status_code == 503


async def test_self_payment_is_never_credited(h):
    """收款地址自己轉給自己的轉帳不可折抵任何訂單或加餘額，也不得人工入帳。"""
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()

    h.chain.add_transfer(
        contract=USDT, to=RECEIVE, sender=RECEIVE, amount_raw=to_raw(order["pay_amount"]), block=5
    )
    h.chain.head = 10
    result = await h.app.state.watcher.poll_once()
    assert result["matched"] == 0 and result["ignored"] == 1
    assert await h.balance() == 0
    assert await order_status(h, order["id"]) == "pending"

    async with h.sm() as s:
        transfer = (await s.execute(select(ChainTransfer))).scalar_one()
    assert transfer.status == "ignored"
    with pytest.raises(ValueError):
        await assign_transfer(h.sm, h.app.state.settings, transfer.id, "alice@example.com")

    # 直接呼叫 record_transfer 也必須擋下自我轉帳
    token = h.app.state.settings.token_configs()["USDT"]
    outcome = await record_transfer(
        h.sm, "bsc-test", token, tx_hash="0x" + "cc" * 32, log_index=0, block_number=6,
        from_address=RECEIVE, amount_raw=to_raw(order["pay_amount"]), to_address=RECEIVE,
    )
    assert outcome == "ignored"
    assert await h.balance() == 0


async def test_expire_only_current_chain_and_never_when_head_retreats_or_stale(h):
    """高度倒退或節點過舊時絕不作廢訂單；正常作廢也只影響目前設定的鏈。"""
    h.chain.head = 100
    await h.chain_ready()
    session_token = await h.register_login()
    order = (await create_order(h, session_token)).json()
    now = utcnow()
    async with h.sm.begin() as s:
        user_id = (await s.execute(select(User.id))).scalar_one()
        other_order = DepositOrder(
            user_id=user_id, chain="bsc-mainnet", token="USDT", amount_usd=10,
            pay_amount_micro=10_000_200, min_block=0, status="pending",
            created_at=now - timedelta(hours=3), expires_at=now - timedelta(hours=2),
        )
        s.add(other_order)
        await s.execute(
            update(DepositOrder).where(DepositOrder.id == order["id"]).values(expires_at=now - timedelta(hours=2))
        )
        other_id = other_order.id

    # 高度倒退 → 不作廢
    h.chain.head = 90
    await h.app.state.watcher.poll_once()
    assert await order_status(h, order["id"]) == "pending"
    assert not h.app.state.watcher.is_ready()

    # 區塊時間過舊 → 不作廢
    h.chain.head = 101
    h.chain.head_timestamp = int(time.time()) - 3600
    await h.app.state.watcher.poll_once()
    assert await order_status(h, order["id"]) == "pending"

    # 節點恢復新鮮 → 只作廢目前鏈 bsc-test 的過期單，不動別條鏈 bsc-mainnet
    h.chain.head_timestamp = None
    h.chain.head = 105
    while await h.app.state.watcher.poll_once() is not None:
        pass
    assert await order_status(h, order["id"]) == "expired"
    assert await order_status(h, other_id) == "pending"


async def test_assign_transfer_rejects_other_chain(h):
    """人工入帳不得把其他鏈的未配對轉帳加給目前鏈的帳號。"""
    await h.register_login("alice@example.com")
    async with h.sm.begin() as s:
        t = ChainTransfer(
            chain="bsc-mainnet", token="USDT", token_contract=USDT, decimals=18,
            tx_hash="0x" + "dd" * 32, log_index=0, block_number=1,
            from_address="0x" + "11" * 20, amount_raw=str(to_raw("10")), status="unmatched",
        )
        s.add(t)
        await s.flush()
        tid = t.id
    with pytest.raises(ValueError, match="bsc-mainnet"):
        await assign_transfer(h.sm, h.app.state.settings, tid, "alice@example.com")
    assert await h.balance() == 0


async def test_order_snapshots_keep_historical_targets_and_scan_across_restarts(h):
    """換收款地址與合約／精度後，舊單顯示並繼續掃描舊目標（重啟後亦然），且不會跨目標錯配。"""
    h.chain.head = 10
    await h.chain_ready()
    session_token = await h.register_login()

    old_order = (await create_order(h, session_token, token="USDT", amount=10)).json()
    assert old_order["to_address"] == RECEIVE.lower()
    assert old_order["token_contract"] == USDT.lower()

    # 同鏈內更換收款地址、USDT 合約與小數位數（模擬改 config.ini 後重啟 ChainWatcher）
    new_receive = "0x" + "cd" * 20
    new_usdt = "0x" + "03" * 20
    h.app.state.settings.receive_address = new_receive
    h.app.state.settings.tokens = {"USDT": TokenConfig(symbol="USDT", contract=new_usdt, decimals=6)}
    restarted_watcher = ChainWatcher(
        h.app.state.settings, h.sm, httpx.AsyncClient(transport=httpx.MockTransport(h.chain.handle))
    )
    h.app.state.watcher = restarted_watcher
    try:
        h.chain.head = 15
        await restarted_watcher.poll_once()
        new_order = (await create_order(h, session_token, token="USDT", amount=10)).json()
        assert new_order["to_address"] == new_receive.lower()
        assert new_order["token_contract"] == new_usdt.lower()

        # 查詢列表時，兩張單各自顯示建單當時的目標
        listed = {item["id"]: item for item in (await h.client.get("/api/deposits", headers=auth(session_token))).json()}
        assert listed[old_order["id"]]["to_address"] == RECEIVE.lower()
        assert listed[old_order["id"]]["token_contract"] == USDT.lower()
        assert listed[new_order["id"]]["to_address"] == new_receive.lower()
        assert listed[new_order["id"]]["token_contract"] == new_usdt.lower()

        # 錯把舊單金額打到新地址＋新合約（6 位小數）→ 不可匹配舊單
        h.chain.add_transfer(
            contract=new_usdt, to=new_receive, amount_raw=to_raw(old_order["pay_amount"], decimals=6), block=20
        )
        # 錯把新單金額打到舊地址＋舊合約（18 位小數）→ 不可匹配新單
        h.chain.add_transfer(
            contract=USDT, to=RECEIVE, amount_raw=to_raw(new_order["pay_amount"], decimals=18), block=20
        )
        h.chain.head = 25
        res = await restarted_watcher.poll_once()
        assert res["matched"] == 0 and res["unmatched"] == 2

        # 打到各自正確的地址、合約與精度 → 分別入帳
        h.chain.add_transfer(
            contract=USDT, to=RECEIVE, amount_raw=to_raw(old_order["pay_amount"], decimals=18), block=26
        )
        h.chain.add_transfer(
            contract=new_usdt, to=new_receive, amount_raw=to_raw(new_order["pay_amount"], decimals=6), block=26
        )
        h.chain.head = 30
        res = await restarted_watcher.poll_once()
        assert res["matched"] == 2
        assert await order_status(h, old_order["id"]) == "paid"
        assert await order_status(h, new_order["id"]) == "paid"
        assert await h.balance() == to_micro(old_order["pay_amount"]) + to_micro(new_order["pay_amount"])

        # 舊單結案後，下一輪掃描不再查詢舊目標
        h.chain.get_logs_calls.clear()
        h.chain.head = 35
        await restarted_watcher.poll_once()
        queried_contracts = {c["address"].lower() for c in h.chain.get_logs_calls}
        assert queried_contracts == {new_usdt.lower()}
    finally:
        await restarted_watcher.http.aclose()


async def test_legacy_pending_orders_require_safe_migration_and_never_silently_switch(h):
    """沒有快照的舊版待付款訂單不得靜默套用新設定，須先明確安全遷移才能繼續掃鏈與開單。"""
    await h.chain_ready()
    session_token = await h.register_login()
    now = utcnow()
    async with h.sm.begin() as s:
        user_id = (await s.execute(select(User.id))).scalar_one()
        legacy = DepositOrder(
            user_id=user_id, chain="bsc-test", token="USDT", amount_usd=10,
            pay_amount_micro=10_000_900, min_block=0, status="pending",
            created_at=now, expires_at=now + timedelta(minutes=30),
        )
        s.add(legacy)
        await s.flush()
        legacy_id = legacy.id

    # 先改成新收款地址
    new_receive = "0x" + "cd" * 20
    h.app.state.settings.receive_address = new_receive

    # 歷史查詢不能靜默顯示新地址
    listed = (await h.client.get("/api/deposits", headers=auth(session_token))).json()
    assert listed[0]["id"] == legacy_id
    assert listed[0]["to_address"] is None and listed[0]["token_contract"] is None

    # 掃鏈與開單都必須拒絕
    with pytest.raises(RpcError, match="安全遷移"):
        await h.app.state.watcher.poll_once()
    assert not h.app.state.watcher.is_ready()
    assert (await create_order(h, session_token)).status_code == 503

    # 缺漏幣種的遷移會失敗並回滾
    with pytest.raises(ValueError, match="USDT"):
        await migrate_legacy_pending_orders(
            h.sm, chain="bsc-test", receive_address=RECEIVE,
            tokens={"USDC": TokenConfig(symbol="USDC", contract=USDC)},
        )

    # 明確提供舊目標進行遷移
    migrated = await migrate_legacy_pending_orders(
        h.sm, chain="bsc-test", receive_address=RECEIVE,
        tokens={"USDT": TokenConfig(symbol="USDT", contract=USDT, decimals=18)},
    )
    assert migrated == 1

    # 遷移後可正常開新單、且舊單仍對得上打往舊地址的付款
    h.chain.head = 5
    await h.app.state.watcher.poll_once()
    assert h.app.state.watcher.is_ready()
    assert (await create_order(h, session_token)).status_code == 201

    h.chain.add_transfer(contract=USDT, to=RECEIVE, amount_raw=to_raw("10.0009"), block=6)
    h.chain.head = 10
    res = await h.app.state.watcher.poll_once()
    assert res["matched"] == 1
    assert await order_status(h, legacy_id) == "paid"
    assert await h.balance() == to_micro("10.0009")
