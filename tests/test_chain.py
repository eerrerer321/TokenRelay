"""掃鏈（ChainWatcher）：就緒狀態、鏈 ID 驗證、目標去重、舊目標防跳過與獨立輪詢。"""

import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app import chain as chain_mod
from app.chain import ChainWatcher, RpcError, address_topic
from app.models import ChainCursor, DepositOrder
from tests.conftest import RECEIVE, USDT, auth


async def test_watcher_is_ready_tracks_scan_freshness_and_backlog(h, monkeypatch):
    watcher: ChainWatcher = h.app.state.watcher
    assert not watcher.is_ready()

    await watcher.poll_once()
    assert watcher.is_ready()
    assert watcher.backlog_blocks == 0

    # 有未追上的積壓區塊時，is_ready() 必須回 False，直到追上為止
    h.app.state.settings.chain_max_block_range = 10
    h.chain.head = 50
    res = await watcher.poll_once()
    assert res is not None and res["to_block"] < res["safe_block"]
    assert watcher.backlog_blocks > 0
    assert not watcher.is_ready()

    while await watcher.poll_once() is not None:
        pass
    assert watcher.backlog_blocks == 0
    assert watcher.is_ready()

    # RPC 失敗後立即變為未就緒，恢復並成功掃描後回到就緒
    h.chain.unavailable = True
    with pytest.raises(RpcError, match="eth_chainId"):
        await watcher.poll_once()
    assert not watcher.is_ready()

    h.chain.unavailable = False
    await watcher.poll_once()
    assert watcher.is_ready()

    # 距離上次成功掃描過久 → 未就緒
    future = watcher.last_scan_at + timedelta(seconds=h.app.state.settings.effective_max_scan_age_seconds() + 1)
    monkeypatch.setattr(chain_mod, "utcnow", lambda: future)
    assert not watcher.is_ready()


async def test_watcher_rejects_wrong_chain_id_before_polling_and_balances(h):
    watcher: ChainWatcher = h.app.state.watcher
    h.chain.chain_id = 56  # 設定期待 bsc-test (97)，但節點回正式網 56

    with pytest.raises(RpcError, match="鏈 ID 不符"):
        await watcher.poll_once()
    with pytest.raises(RpcError, match="鏈 ID 不符"):
        await watcher.wallet_balances()
    assert not watcher.is_ready()

    async with h.sm() as s:
        assert await s.get(ChainCursor, "bsc-test") is None


async def test_poll_deduplicates_targets_and_never_advances_cursor_past_failed_old_address(h):
    h.chain.head = 5
    await h.chain_ready()
    token = await h.register_login()

    # 同一個 (收款地址, 合約) 建兩張單，eth_getLogs 只應查詢一次
    r1 = await h.client.post("/api/deposits", json={"token": "USDT", "amount_usd": 10}, headers=auth(token))
    r2 = await h.client.post("/api/deposits", json={"token": "USDT", "amount_usd": 11}, headers=auth(token))
    assert r1.status_code == 201 and r2.status_code == 201
    old_order = r1.json()

    h.chain.get_logs_calls.clear()
    h.chain.head = 10
    await h.app.state.watcher.poll_once()
    usdt_calls = [
        c for c in h.chain.get_logs_calls
        if c["address"].lower() == USDT.lower() and c["topics"][2] == address_topic(RECEIVE)
    ]
    assert len(usdt_calls) == 1

    # 更換新收款地址，舊單仍在待付款中
    new_receive = "0x" + "cd" * 20
    h.app.state.settings.receive_address = new_receive
    h.chain.head = 15
    await h.app.state.watcher.poll_once()
    async with h.sm() as s:
        before_last_block = (await s.get(ChainCursor, "bsc-test")).last_block
    assert before_last_block == 12

    # 模擬「掃到新地址成功，但掃舊地址 RECEIVE 的 eth_getLogs 失敗」→ 游標絕不可前進
    old_topic = address_topic(RECEIVE)

    def fail_on_old_target(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "eth_getLogs" and payload["params"][0]["topics"][2] == old_topic:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"],
                                             "error": {"code": -32000, "message": "temporary failure"}})
        return h.chain.handle(request)

    failing_http = httpx.AsyncClient(transport=httpx.MockTransport(fail_on_old_target))
    failing_watcher = ChainWatcher(h.app.state.settings, h.sm, failing_http)
    try:
        h.chain.add_transfer(
            contract=USDT, to=RECEIVE, amount_raw=int(Decimal(old_order["pay_amount"]) * 10**18), block=14
        )
        h.chain.head = 20
        with pytest.raises(RpcError, match="eth_getLogs"):
            await failing_watcher.poll_once()
        assert not failing_watcher.is_ready()
    finally:
        await failing_http.aclose()

    async with h.sm() as s:
        assert (await s.get(ChainCursor, "bsc-test")).last_block == before_last_block

    # 恢復後重跑輪詢 → 補掃區塊 13..17，舊單成功入帳
    res = await h.app.state.watcher.poll_once()
    assert res["matched"] == 1
    async with h.sm() as s:
        assert (await s.get(ChainCursor, "bsc-test")).last_block == 17
        assert (await s.get(DepositOrder, old_order["id"])).status == "paid"


async def test_standalone_cli_watcher_polling_works(h):
    """獨立建立 ChainWatcher 執行單次輪詢（模擬 CLI poll-chain），不依賴背景 run_forever。"""
    await h.chain_ready()
    token = await h.register_login()
    order = (await h.client.post("/api/deposits", json={"token": "USDT", "amount_usd": 10}, headers=auth(token))).json()
    h.chain.add_transfer(
        contract=USDT, to=RECEIVE, amount_raw=int(Decimal(order["pay_amount"]) * 10**18), block=5
    )
    h.chain.head = 10

    cli_http = httpx.AsyncClient(transport=httpx.MockTransport(h.chain.handle))
    cli_watcher = ChainWatcher(h.app.state.settings, h.sm, cli_http)
    try:
        res = await cli_watcher.poll_once()
        assert res is not None and res["matched"] == 1
        assert cli_watcher.is_ready()
        assert await h.balance() == int(Decimal(order["pay_amount"]) * 10**6)
    finally:
        await cli_http.aclose()
