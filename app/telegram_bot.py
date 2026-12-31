"""轉帳回報的 Telegram 通知與按鈕審核。

用 long polling（程式主動去問 Telegram），不需要對外開 webhook。
只接受 [telegram] admin_id 本人按的按鈕。bot token 在網址裡，錯誤訊息一律只記例外類型。
"""

import asyncio
import logging
from typing import Any, Protocol

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bank_topups import BankTopUp, decide, similar_count
from app.billing import format_usd
from app.models import User

log = logging.getLogger("telegram")

POLL_SECONDS = 50
RETRY_SECONDS = 10
Keyboard = list[list[dict[str, str]]]


class TelegramError(Exception):
    pass


class BotApi(Protocol):
    async def call(self, method: str, **params: Any) -> Any: ...


class TelegramApi:
    def __init__(self, token: str, http: httpx.AsyncClient):
        self._base = f"https://api.telegram.org/bot{token}/"
        self.http = http

    async def call(self, method: str, **params: Any) -> Any:
        try:
            resp = await self.http.post(self._base + method, json=params, timeout=POLL_SECONDS + 10)
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(f"{method}：{type(exc).__name__}") from None
        if not data.get("ok"):
            raise TelegramError(f"{method}：{data.get('error_code')} {data.get('description')}")
        return data["result"]


def mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:3]}***@{domain}"


def button(text: str, action: str, topup: BankTopUp) -> dict[str, str]:
    return {"text": text, "callback_data": f"bt:{action}:{topup.id}:{topup.review_token}"}


class TopUpBot:
    def __init__(self, api: BotApi, sm: async_sessionmaker, admin_id: int, approve_max_twd: int):
        self.api = api
        self.sm = sm
        self.admin_id = admin_id
        self.approve_max_twd = approve_max_twd

    # ---- 畫面 ----

    async def _load(self, topup_id: int) -> tuple[BankTopUp, str, int] | None:
        async with self.sm() as session:
            topup = await session.get(BankTopUp, topup_id)
            if topup is None:
                return None
            user = await session.get(User, topup.user_id)
            return topup, user.email, await similar_count(session, topup)

    async def _text(self, topup_id: int) -> str | None:
        loaded = await self._load(topup_id)
        if loaded is None:
            return None
        t, email, similar = loaded
        lines = [
            f"轉帳回報 #{t.id}",
            f"NT${t.amount_twd:,}　末五碼 {t.last5}",
            f"帳號：{mask_email(email)}（#{t.user_id}）",
            f"入帳：{format_usd(t.credit_micro)} 美元（匯率 {t.twd_per_usd}）",
        ]
        if similar:
            lines.append(f"⚠️ 7 天內另有 {similar} 筆相同金額＋末五碼，確認網銀有幾筆匯款")
        return "\n".join(lines)

    def _keyboard(self, topup: BankTopUp) -> Keyboard:
        reject = button("❌ 退回", "no", topup)
        if topup.amount_twd > self.approve_max_twd:
            return [[reject]]
        return [[button("✅ 已到帳", "ask", topup), reject]]

    # ---- 通知 ----

    async def notify(self, topup_id: int) -> None:
        try:
            loaded = await self._load(topup_id)
            if loaded is None:
                return
            topup = loaded[0]
            hint = ("超過 Telegram 可確認的金額，請到本機後台處理。" if topup.amount_twd > self.approve_max_twd
                    else "先到網銀確認錢真的進來，再按「已到帳」。")
            await self.api.call(
                "sendMessage", chat_id=self.admin_id, text=f"{await self._text(topup_id)}\n\n{hint}",
                reply_markup={"inline_keyboard": self._keyboard(topup)},
            )
        except Exception as exc:  # 通知是輔助功能，任何錯誤都不能影響網站
            log.warning("Telegram 通知失敗（轉帳回報 #%s）：%s", topup_id, type(exc).__name__)

    # ---- 按鈕 ----

    async def handle_update(self, update: dict[str, Any]) -> None:
        query = update.get("callback_query")
        if not query:
            return
        if query.get("from", {}).get("id") != self.admin_id:
            log.warning("忽略非站長的 Telegram 操作，from_id=%s", query.get("from", {}).get("id"))
            return
        prefix, _, rest = str(query.get("data", "")).partition(":")
        action, _, rest = rest.partition(":")
        raw_id, _, review_token = rest.partition(":")
        if prefix != "bt" or action not in ("ask", "yes", "no", "back") or not raw_id.isdigit():
            return
        await self._answer(query["id"])
        topup_id = int(raw_id)
        loaded = await self._load(topup_id)
        if loaded is None:
            return
        topup = loaded[0]
        if topup.review_token != review_token:
            return
        message = query.get("message", {})
        if topup.status != "pending":
            await self._show_result(message, topup_id)
            return

        if action in ("ask", "yes") and topup.amount_twd > self.approve_max_twd:
            return  # 按鈕本來就不會出現；設定調低後的舊訊息在這裡擋下
        if action == "ask":  # 二次確認，避免在口袋裡誤觸
            await self._edit(message, f"{await self._text(topup_id)}\n\n確定入帳？", [[
                button(f"確定入帳 NT${topup.amount_twd:,}", "yes", topup), button("返回", "back", topup),
            ]])
        elif action == "back":
            await self._edit(message, str(await self._text(topup_id)), self._keyboard(topup))
        else:
            await decide(self.sm, topup_id, review_token=review_token, approve=action == "yes", via="telegram")
            await self._show_result(message, topup_id)

    async def _show_result(self, message: dict[str, Any], topup_id: int) -> None:
        loaded = await self._load(topup_id)
        if loaded is None:
            return
        result = {"approved": "✅ 已入帳", "rejected": "❌ 已退回"}.get(loaded[0].status, loaded[0].status)
        await self._edit(message, f"{await self._text(topup_id)}\n\n{result}", [])

    async def _edit(self, message: dict[str, Any], text: str, keyboard: Keyboard) -> None:
        try:
            await self.api.call("editMessageText", chat_id=self.admin_id, message_id=message.get("message_id"),
                                text=text, reply_markup={"inline_keyboard": keyboard})
        except TelegramError as exc:
            log.warning("更新 Telegram 訊息失敗：%s", exc)

    async def _answer(self, query_id: str) -> None:
        try:
            await self.api.call("answerCallbackQuery", callback_query_id=query_id)
        except TelegramError:
            pass  # 按鈕太久以前按的會回錯，不影響處理

    # ---- 主迴圈 ----

    async def _handle_safely(self, update: dict[str, Any]) -> None:
        try:
            await self.handle_update(update)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 按鈕還留在訊息上，再按一次即可
            log.warning("Telegram 操作處理失敗：%s", type(exc).__name__)

    async def run_forever(self) -> None:
        offset = 0
        while True:
            try:
                updates = await self.api.call(
                    "getUpdates", offset=offset, timeout=POLL_SECONDS, allowed_updates=["callback_query"])
                for update in updates:
                    offset = update["update_id"] + 1  # 先確認收到：某一則處理失敗不能卡住後面的
                    await self._handle_safely(update)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Telegram 輪詢失敗：%s", exc if isinstance(exc, TelegramError) else type(exc).__name__)
                await asyncio.sleep(RETRY_SECONDS)
