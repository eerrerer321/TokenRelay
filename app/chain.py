"""掃鏈：定期用 JSON-RPC 的 eth_getLogs 查「轉進收款地址的 USDT/USDC」。

只需要收款地址，不需要私鑰：伺服器就算被攻破，攻擊者也動不了錢包裡的錢。
注意：這裡完全信任 RPC 節點回傳的資料。RPC 被冒充的話可以偽造入帳，所以只用可信的 RPC 網址。
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import ADDRESS_RE, Settings, TokenConfig
from app.db import utcnow
from app.deposit_targets import (
    DepositOrderTarget,
    count_legacy_pending_orders,
    pending_targets_for_chain,
)
from app.deposits import expire_stale_orders, record_transfer
from app.models import ChainCursor

log = logging.getLogger("chain")

# keccak256("Transfer(address,address,uint256)")：ERC-20 轉帳事件的固定識別碼
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def address_topic(address: str) -> str:
    """地址放在 topic 裡時，會在前面補 0 補滿 32 bytes。"""
    return "0x" + "0" * 24 + address.lower()[2:]


def format_units(raw: int, decimals: int) -> str:
    """鏈上的整數金額 → 人看的數字，例如 1500000000000000000（18 位小數）→ 1.5"""
    text = f"{Decimal(raw) / (Decimal(10) ** decimals):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


class RpcError(Exception):
    pass


@dataclass(frozen=True)
class _ScanTarget:
    to_address: str
    to_topic: str
    token: TokenConfig


class ChainWatcher:
    def __init__(self, settings: Settings, sm: async_sessionmaker, http: httpx.AsyncClient):
        if not ADDRESS_RE.match(settings.receive_address):
            raise ValueError(f"config.ini [chain] receive_address 格式錯誤：{settings.receive_address}")
        if settings.resolved_chain_id() is None:
            raise ValueError("使用自訂鏈時必須設定 [chain] chain_id")
        self.settings, self.sm, self.http = settings, sm, http
        self.chain = settings.chain_name

        self._last_scan_at: datetime | None = None
        self._last_poll_ok: bool = False
        self._backlog_blocks: int = 0
        self._last_head_value: int | None = None
        self._last_head_changed_at: datetime | None = None

    @property
    def tokens(self) -> dict[str, TokenConfig]:
        return self.settings.token_configs()

    @property
    def to_topic(self) -> str:
        return address_topic(self.settings.receive_address)

    @property
    def last_scan_at(self) -> datetime | None:
        return self._last_scan_at

    @property
    def backlog_blocks(self) -> int:
        return self._backlog_blocks

    def is_ready(self) -> bool:
        """同步回傳掃鏈是否處於健康且無積壓的就緒狀態，供健康檢查使用。"""
        if not self._last_poll_ok or self._last_scan_at is None:
            return False
        if self._backlog_blocks > 0:
            return False
        age = (utcnow() - self._last_scan_at).total_seconds()
        return age <= self.settings.effective_max_scan_age_seconds()

    async def _rpc(self, method: str, params: list):
        try:
            resp = await self.http.post(
                self.settings.chain_rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise RpcError(f"{method} 失敗：{type(exc).__name__}") from None
        if not isinstance(data, dict) or data.get("error") or "result" not in data:
            # 很多公開 RPC 不開放 eth_getLogs（回 limit exceeded），新手很容易卡在這裡
            hint = "（這個 RPC 可能不支援 eth_getLogs，請換一個，見 config.example.ini 的 rpc_url 說明）" \
                if method == "eth_getLogs" else ""
            raise RpcError(f"{method} 失敗{hint}")
        return data["result"]

    async def _verify_chain_id(self) -> int:
        """每次輪詢／開單前向 RPC 確認 eth_chainId，防止節點指錯鏈（例如把測試網 RPC 指到正式網）。"""
        expected = self.settings.resolved_chain_id()
        if expected is None:
            raise RpcError("未設定預期的 chain_id")
        actual = int(await self._rpc("eth_chainId", []), 16)
        if actual != expected:
            raise RpcError(f"RPC 鏈 ID 不符：預期 {expected}（{self.chain}），實際回傳 {actual}")
        return actual

    async def _fetch_head_info(self) -> tuple[int, int, datetime]:
        head = int(await self._rpc("eth_blockNumber", []), 16)
        block = await self._rpc("eth_getBlockByNumber", [hex(head), False])
        if not isinstance(block, dict) or block.get("number") is None or block.get("timestamp") is None:
            raise RpcError(f"RPC 無法取得區塊 #{head} 的完整資訊")
        block_number = int(block["number"], 16)
        if block_number != head:
            raise RpcError(f"RPC 區塊高度不一致：eth_blockNumber={head}，eth_getBlockByNumber={block_number}")
        block_ts = int(block["timestamp"], 16)
        return head, block_ts, utcnow()

    def _check_head_trust(
        self, head: int, block_ts: int, now: datetime, *, baseline_head: int | None
    ) -> str | None:
        if baseline_head is not None and head < baseline_head:
            return f"鏈上高度倒退：目前 {head} < 已知 {baseline_head}"
        if self._last_head_value is not None and head < self._last_head_value:
            return f"鏈上高度倒退：目前 {head} < 曾見 {self._last_head_value}"
        now_ts = int(now.replace(tzinfo=timezone.utc).timestamp())
        block_age = now_ts - block_ts
        if block_age < -30:
            return "RPC 區塊時間異常超前"
        if block_age > self.settings.chain_max_head_age_seconds:
            return f"RPC 區塊時間過舊（落後 {block_age} 秒）"
        if self._last_head_value is not None and head == self._last_head_value and self._last_head_changed_at is not None:
            stalled_for = (now - self._last_head_changed_at).total_seconds()
            if stalled_for > self.settings.chain_head_stall_seconds:
                return f"RPC 鏈高停滯在 #{head} 已達 {stalled_for:.1f} 秒"
        return None

    def _record_head_observation(self, head: int, now: datetime) -> None:
        if self._last_head_value is None or head > self._last_head_value:
            self._last_head_value = head
            self._last_head_changed_at = now

    async def trusted_head(self, *, cursor_last_head: int, cursor_last_block: int) -> int:
        """給建立訂單使用：即時向 RPC 確認鏈 ID 與可信的最新高度，不開著資料庫交易打網路。"""
        if not self._last_poll_ok or self._last_scan_at is None:
            raise RpcError("掃鏈尚未完成最近一次健康掃描")
        scan_age = (utcnow() - self._last_scan_at).total_seconds()
        if scan_age > self.settings.effective_max_scan_age_seconds():
            raise RpcError("掃鏈狀態已過期")

        await self._verify_chain_id()
        head, block_ts, now = await self._fetch_head_info()
        reason = self._check_head_trust(head, block_ts, now, baseline_head=cursor_last_head)
        if reason is not None:
            raise RpcError(reason)

        safe = head - self.settings.chain_confirmations
        lag = safe - cursor_last_block
        max_lag = self.settings.effective_max_block_lag()
        if lag > max_lag or self._backlog_blocks > max_lag:
            raise RpcError(f"掃鏈進度落後過多（落後 {max(lag, self._backlog_blocks)} 個區塊）")

        self._record_head_observation(head, now)
        return head

    async def wallet_balances(self) -> dict[str, str]:
        """收款地址目前的餘額（給後台看）。BNB 是付手續費（gas）用的：要把代幣轉出去，錢包裡得有一點 BNB。"""
        await self._verify_chain_id()
        address = self.settings.receive_address
        balances = {"BNB": format_units(int(await self._rpc("eth_getBalance", [address, "latest"]), 16), 18)}
        for symbol, token in self.settings.token_configs().items():
            data = "0x70a08231" + address_topic(address)[2:]  # ERC-20 的 balanceOf(地址)
            raw = await self._rpc("eth_call", [{"to": token.contract, "data": data}, "latest"])
            balances[symbol] = format_units(int(raw, 16), token.decimals)
        return balances

    def _collect_scan_targets(self, pending_targets: list[DepositOrderTarget]) -> list[_ScanTarget]:
        """合併目前設定與尚未結案的歷史訂單目標，依 (收款地址, 合約地址) 去重。"""
        if not ADDRESS_RE.match(self.settings.receive_address):
            raise ValueError(f"config.ini [chain] receive_address 格式錯誤：{self.settings.receive_address}")
        current_addr = self.settings.receive_address.lower()
        targets: dict[tuple[str, str], _ScanTarget] = {}
        for token in self.settings.token_configs().values():
            key = (current_addr, token.contract.lower())
            targets[key] = _ScanTarget(to_address=current_addr, to_topic=address_topic(current_addr), token=token)
        for snap in pending_targets:
            addr = snap.to_address.lower()
            contract = snap.token_contract.lower()
            key = (addr, contract)
            if key not in targets:
                targets[key] = _ScanTarget(
                    to_address=addr,
                    to_topic=address_topic(addr),
                    token=TokenConfig(symbol=snap.token, contract=contract, decimals=snap.decimals),
                )
        return list(targets.values())

    def _is_expected_log(
        self, entry: dict, contract: str, expected_to_topic: str, from_block: int, to_block: int
    ) -> bool:
        """再檢查一次 RPC 回來的資料。正常節點已經幫我們過濾過，這是多一層保險。"""
        topics = [t.lower() for t in entry.get("topics", [])]
        return (
            entry.get("address", "").lower() == contract  # 只認官方合約，假 USDT 在這裡被擋掉
            and len(topics) == 3
            and topics[0] == TRANSFER_TOPIC
            and topics[2] == expected_to_topic
            and not entry.get("removed", False)
            and from_block <= int(entry["blockNumber"], 16) <= to_block
        )

    async def poll_once(self) -> dict | None:
        """掃一段已確認的區塊。沒有新區塊可掃時回 None。"""
        # 1. 短讀取確認沒有未遷移舊單，並讀出目前掃描進度與待付款歷史目標（不開交易打 RPC）
        async with self.sm() as session:
            legacy_count = await count_legacy_pending_orders(session, self.chain)
            if legacy_count > 0:
                self._last_poll_ok = False
                raise RpcError(
                    f"鏈 {self.chain} 存在 {legacy_count} 筆未建立收款快照的待付款訂單，請先執行安全遷移"
                )
            cursor = await session.get(ChainCursor, self.chain)
            pending_targets = await pending_targets_for_chain(session, self.chain)
            baseline_head = cursor.last_head if cursor is not None else None

        # 2. 在交易外驗證 RPC 鏈 ID 與最新高度
        try:
            await self._verify_chain_id()
            head, block_ts, now = await self._fetch_head_info()
        except Exception:
            self._last_poll_ok = False
            raise

        reason = self._check_head_trust(head, block_ts, now, baseline_head=baseline_head)
        if reason is not None:
            # 鏈高倒退或節點過舊／停滯：不覆寫 last_head、不作廢訂單，將健康狀態標為未就緒
            self._last_poll_ok = False
            log.warning("鏈上高度不可信，跳過本輪掃描與過期作廢：%s", reason)
            return None

        self._record_head_observation(head, now)
        safe = head - self.settings.chain_confirmations  # 只處理已經過 N 個區塊確認的轉帳

        # 3. 初始化或往前推進 last_head（只做資料庫操作，無網路呼叫）
        async with self.sm.begin() as session:
            cursor = await session.get(ChainCursor, self.chain)
            if cursor is None:
                start = self.settings.chain_start_block
                last = max(safe, 0)
                if start is not None:
                    # 起點設在未來時不能照用：建單會立刻開放，起點之前的付款就永遠不會被掃到
                    last = min(start - 1, last)
                cursor = ChainCursor(chain=self.chain, last_block=last, last_head=head)
                session.add(cursor)
                last_block = last
            else:
                # last_head 是建單時的「開單高度」，只能往前推。用條件式 UPDATE 而不是讀出來再寫回去：
                # 兩個掃描同時跑時，慢的那個不會把較新的高度蓋回舊值
                await session.execute(
                    update(ChainCursor)
                    .where(ChainCursor.chain == self.chain, ChainCursor.last_head < head)
                    .values(last_head=head)
                    .execution_options(synchronize_session=False)
                )
                last_block = cursor.last_block

        from_block = last_block + 1
        if from_block > safe:
            # 已經追上最新的已確認區塊：到目前為止的付款都處理過了，現在作廢過期訂單才安全
            self._backlog_blocks = 0
            self._last_scan_at = utcnow()
            self._last_poll_ok = True
            await expire_stale_orders(self.sm, self.settings)
            return None

        to_block = min(safe, from_block + self.settings.chain_max_block_range - 1)
        self._backlog_blocks = max(0, safe - last_block)
        targets = self._collect_scan_targets(pending_targets)

        results = {"matched": 0, "unmatched": 0, "duplicate": 0, "ignored": 0}
        try:
            for target in targets:
                logs = await self._rpc("eth_getLogs", [{
                    "fromBlock": hex(from_block),
                    "toBlock": hex(to_block),
                    "address": target.token.contract,
                    "topics": [TRANSFER_TOPIC, None, target.to_topic],
                }])
                for entry in logs:
                    if not self._is_expected_log(entry, target.token.contract, target.to_topic, from_block, to_block):
                        log.warning("忽略不符條件的鏈上事件，區塊範圍 %s–%s", from_block, to_block)
                        results["ignored"] += 1
                        continue
                    outcome = await record_transfer(
                        self.sm, self.chain, target.token,
                        tx_hash=entry["transactionHash"].lower(),
                        log_index=int(entry["logIndex"], 16),
                        block_number=int(entry["blockNumber"], 16),
                        from_address="0x" + entry["topics"][1][-40:].lower(),
                        amount_raw=int(entry["data"], 16),
                        to_address=target.to_address,
                    )
                    results[outcome] += 1
        except Exception:
            self._last_poll_ok = False
            raise

        # 所有目標都掃描並處理完才推進進度；避免中途失敗讓游標跳過舊地址或未掃目標。
        # 只能往前推：同時有兩個掃描（例如背景程式 + CLI 的 poll-chain）時，慢的那個不會把進度倒退
        async with self.sm.begin() as session:
            await session.execute(
                update(ChainCursor)
                .where(ChainCursor.chain == self.chain, ChainCursor.last_block < to_block)
                .values(last_block=to_block)
            )
        self._backlog_blocks = max(0, safe - to_block)
        self._last_scan_at = utcnow()
        self._last_poll_ok = True
        if to_block >= safe:
            # 追上了才作廢過期訂單。還在補掃積壓區塊時作廢，準時付款的訂單會因為「還沒掃到」而被誤殺
            await expire_stale_orders(self.sm, self.settings)
        return {"from_block": from_block, "to_block": to_block, "safe_block": safe, **results}

    async def run_forever(self) -> None:
        while True:
            try:
                # 落後很多區塊時連續掃，直到追上已確認的最新區塊
                while (result := await self.poll_once()) and result["to_block"] < result["safe_block"]:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_poll_ok = False
                log.error("掃鏈失敗（%s），%s 秒後重試", type(exc).__name__, self.settings.chain_poll_seconds)
            await asyncio.sleep(self.settings.chain_poll_seconds)
