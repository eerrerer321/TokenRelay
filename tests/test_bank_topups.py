"""台幣轉帳回報：回報 → 核對 → 入帳只有一次；Telegram 只認站長本人。"""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError

from app import cli
from app.bank_topups import BankTopUp
from app.config import Settings
from app.exchange_rate import TAIWAN
from app.telegram_bot import TelegramApi, TelegramError, TopUpBot
from tests.conftest import auth

BOSS = 4242
ADMIN = {"X-Admin-Request": "1"}


class FakeTelegram:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    async def call(self, method: str, **params):
        self.calls.append((method, params))
        if self.fail:
            raise TelegramError(method)
        return []

    def buttons(self) -> list[str]:
        markup = [p for _, p in self.calls if "reply_markup" in p][-1]["reply_markup"]
        return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


def enable_bank(h) -> None:
    s = h.app.state.settings
    s.bank_name, s.bank_account_number, s.bank_account_name = "測試銀行（000）", "0" * 12, "王小明"
    set_rate(h, "32")


def set_rate(h, twd_per_usd: str | None, days_left: int = 5) -> None:
    """換掉海關匯率的快取，測試不連外；None = 抓不到。"""
    today = datetime.now(TAIWAN).date()
    h.app.state.exchange_rate.next_fetch = float("inf")
    h.app.state.exchange_rate.value = twd_per_usd and {
        "usd_twd": twd_per_usd, "buy": twd_per_usd, "sell": twd_per_usd,
        "start": (today - timedelta(days=5)).isoformat(), "end": (today + timedelta(days=days_left)).isoformat()}


def local_admin(h) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://localhost")


async def submit(h, token: str, amount: int = 320, last5: str = "12345") -> httpx.Response:
    return await h.client.post("/api/bank-topups", json={"amount_twd": amount, "last5": last5}, headers=auth(token))


def press(action: str, reference: str, from_id: int = BOSS) -> dict:
    return {"update_id": 1, "callback_query": {
        "id": "q", "from": {"id": from_id}, "data": f"bt:{action}:{reference}", "message": {"message_id": 7}}}


async def test_disabled_until_configured(h):
    token = await h.register_login()
    assert (await h.client.get("/api/bank-topups/options", headers=auth(token))).json() == {"enabled": False}
    assert (await submit(h, token)).status_code == 503
    assert (await h.client.get("/api/bank-topups/options")).status_code == 401


async def test_submit_does_not_credit_and_validates(h):
    enable_bank(h)
    token = await h.register_login()
    r = await submit(h, token)
    assert r.status_code == 201
    assert (r.json()["status"], r.json()["credit_usd"]) == ("pending", "10.000000")
    assert await h.balance() == 0
    assert (await submit(h, token)).status_code == 400  # 同一筆重送
    for bad in ("1234", "123456", "abcde", "１２３４５"):
        assert (await submit(h, token, last5=bad)).status_code == 422
    for amount in (99, 3001, -500):
        assert (await submit(h, token, amount=amount)).status_code == 400
    assert (await submit(h, token, amount=400)).status_code == 201
    assert (await submit(h, token, amount=500)).status_code == 201
    assert (await submit(h, token, amount=600)).status_code == 400  # 待確認上限 3 筆


async def test_credit_uses_the_displayed_customs_rate(h):
    enable_bank(h)
    set_rate(h, "33.045", days_left=0)  # 適用期間最後一天仍有效
    token = await h.register_login()
    opts = (await h.client.get("/api/bank-topups/options", headers=auth(token))).json()
    shown = (await h.client.get("/api/exchange-rate", headers=auth(token))).json()["rate"]
    assert opts["twd_per_usd"] == shown["usd_twd"] == "33.045"
    assert (await submit(h, token, 1000)).json()["credit_usd"] == "30.261764"  # 無條件捨去


@pytest.mark.parametrize("rate,days_left", [(None, 0), ("33.045", -1)], ids=["unavailable", "expired"])
async def test_bank_transfer_pauses_without_a_valid_rate(h, rate, days_left):
    enable_bank(h)
    token = await h.register_login()
    row = (await submit(h, token)).json()
    set_rate(h, rate, days_left)
    opts = (await h.client.get("/api/bank-topups/options", headers=auth(token))).json()
    assert opts["enabled"] is False and "先不要匯款" in opts["message"] and "account_number" not in opts
    r = await submit(h, token, 400)
    assert r.status_code == 503 and "先不要匯款" in r.json()["detail"]
    assert (await h.client.get("/api/bank-topups", headers=auth(token))).json() == [row]


async def test_admin_approves_exactly_once(h):
    enable_bank(h)
    token = await h.register_login()
    first = (await submit(h, token)).json()["id"]
    second = (await submit(h, token, amount=400)).json()["id"]
    async with local_admin(h) as admin:
        rows = (await admin.get("/admin/api/bank-topups")).json()["pending"]
        keys = {r["id"]: {"review_token": r["review_token"]} for r in rows}
        assert keys[first] != keys[second]
        assert (await admin.post(f"/admin/api/bank-topups/{first}/approve", json=keys[first])).status_code == 403  # 缺 CSRF 標頭
        assert (await admin.post(f"/admin/api/bank-topups/{first}/approve", headers=ADMIN, json=keys[first])).status_code == 200
        for action in ("approve", "reject"):
            r = await admin.post(f"/admin/api/bank-topups/{first}/{action}", headers=ADMIN, json=keys[first])
            assert r.status_code == 409
        assert (await admin.post(f"/admin/api/bank-topups/{second}/reject", headers=ADMIN, json=keys[second])).status_code == 200
        assert (await admin.post("/admin/api/bank-topups/999/approve", headers=ADMIN, json=keys[first])).status_code == 404
        data = (await admin.get("/admin/api/bank-topups")).json()
    assert data["pending"] == [] and {r["status"] for r in data["recent"]} == {"approved", "rejected"}
    assert await h.balance() == 10_000_000
    proxied = await h.client.get("/admin/api/bank-topups", headers={"X-Forwarded-For": "1.2.3.4"})
    assert proxied.status_code == 404
    await h.assert_invariants()


async def test_telegram_two_step_approval(h):
    enable_bank(h)
    fake = FakeTelegram()
    bot = TopUpBot(fake, h.sm, BOSS, approve_max_twd=1000)
    h.app.state.topup_bot = bot
    token = await h.register_login()
    topup = (await submit(h, token)).json()
    assert "review_token" not in topup
    reference = fake.buttons()[0].split(":", 2)[2]
    assert reference.startswith(f"{topup['id']}:")
    method, params = fake.calls[-1]
    assert method == "sendMessage" and params["chat_id"] == BOSS
    assert "末五碼 12345" in params["text"] and "alice@" not in params["text"]
    assert fake.buttons() == [f"bt:ask:{reference}", f"bt:no:{reference}"]

    before = len(fake.calls)
    await bot.handle_update(press("yes", reference, from_id=999))  # 別人按的
    assert len(fake.calls) == before and await h.balance() == 0

    await bot.handle_update(press("ask", reference))
    assert await h.balance() == 0 and f"bt:yes:{reference}" in fake.buttons()
    await bot.handle_update(press("yes", reference))
    await bot.handle_update(press("yes", reference))  # 重送、連點
    await bot.handle_update(press("no", reference))
    assert await h.balance() == 10_000_000 and fake.buttons() == []
    await h.assert_invariants()


async def test_telegram_cannot_approve_large_amount(h):
    enable_bank(h)
    fake = FakeTelegram()
    bot = TopUpBot(fake, h.sm, BOSS, approve_max_twd=300)
    h.app.state.topup_bot = bot
    token = await h.register_login()
    topup = (await submit(h, token)).json()
    assert "review_token" not in topup
    reference = fake.buttons()[0].split(":", 2)[2]
    assert reference.startswith(f"{topup['id']}:")
    assert fake.buttons() == [f"bt:no:{reference}"]
    await bot.handle_update(press("yes", reference))  # 偽造或舊訊息
    assert await h.balance() == 0
    await bot.handle_update(press("no", reference))
    assert (await h.client.get("/api/bank-topups", headers=auth(token))).json()[0]["status"] == "rejected"


async def test_similar_transfer_is_flagged(h):
    enable_bank(h)
    fake = FakeTelegram()
    h.app.state.topup_bot = TopUpBot(fake, h.sm, BOSS, approve_max_twd=1000)
    await submit(h, await h.register_login("alice@example.com"))
    assert "⚠️" not in fake.calls[-1][1]["text"]
    await submit(h, await h.register_login("mallory@example.com"))
    assert "⚠️" in fake.calls[-1][1]["text"]


async def test_notification_failure_keeps_the_request(h):
    enable_bank(h)
    h.app.state.topup_bot = TopUpBot(FakeTelegram(fail=True), h.sm, BOSS, approve_max_twd=1000)
    token = await h.register_login()
    assert (await submit(h, token)).status_code == 201


@pytest.mark.parametrize("fields", [
    {"bank_account_number": "123"},
    {"bank_name": "a", "bank_account_number": "1"},
    {"bank_min_twd": 500, "bank_max_twd": 100},
])
def test_partial_bank_config_is_rejected(fields):
    with pytest.raises(ValidationError):
        Settings(**fields)


async def test_poll_loop_skips_a_broken_update(h):
    """一則處理失敗，後面的按鈕照樣要能處理。"""
    enable_bank(h)

    class Scripted(FakeTelegram):
        def __init__(self) -> None:
            super().__init__()
            self.offsets: list[int] = []

        async def call(self, method: str, **params):
            await super().call(method, **params)
            if method != "getUpdates":
                return []
            self.offsets.append(params["offset"])
            if len(self.offsets) > 1:
                raise asyncio.CancelledError
            broken = {"update_id": 1, "callback_query": {"from": {"id": BOSS}, "data": f"bt:no:{reference}"}}  # 缺 id
            return [broken, {**press("no", reference), "update_id": 2}]

    fake = Scripted()
    token = await h.register_login()
    await submit(h, token)
    async with local_admin(h) as admin:
        row = (await admin.get("/admin/api/bank-topups")).json()["pending"][0]
    reference = f"{row['id']}:{row['review_token']}"
    with pytest.raises(asyncio.CancelledError):
        await TopUpBot(fake, h.sm, BOSS, approve_max_twd=1000).run_forever()
    assert fake.offsets == [0, 3]
    assert (await h.client.get("/api/bank-topups", headers=auth(token))).json()[0]["status"] == "rejected"


async def test_cli_telegram_id(monkeypatch, capsys):
    async def call(self, method: str, **params):
        return [{"update_id": 1, "message": {"from": {"id": BOSS, "first_name": "站長"}}}]

    monkeypatch.setattr(TelegramApi, "call", call)
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(telegram_bot_token="123:fake"))
    await cli._run(cli.build_parser().parse_args(["telegram-id"]))
    assert f"admin_id = {BOSS}" in capsys.readouterr().out


async def test_stale_reviews_cannot_decide_reused_id(h):
    enable_bank(h)
    token = await h.register_login()
    tid = (await submit(h, token)).json()["id"]
    bot = TopUpBot(FakeTelegram(), h.sm, BOSS, approve_max_twd=1000)
    async with local_admin(h) as admin:
        row = (await admin.get("/admin/api/bank-topups")).json()["pending"][0]
        stale = "0" * 32
        assert row["review_token"] != stale
        for action in ("yes", "no"):
            await bot.handle_update(press(action, str(tid)))
            await bot.handle_update(press(action, f"{tid}:{stale}"))
        for action in ("approve", "reject"):
            resp = await admin.post(f"/admin/api/bank-topups/{tid}/{action}", headers=ADMIN,
                                    json={"review_token": stale})
            assert resp.status_code == 404
        assert (await admin.get("/admin/api/bank-topups")).json()["pending"] == [row]
    assert await h.balance() == 0


async def test_admin_and_telegram_race_uses_original_rate_once(h):
    enable_bank(h)
    fake = FakeTelegram()
    bot = TopUpBot(fake, h.sm, BOSS, approve_max_twd=1000)
    h.app.state.topup_bot = bot
    token = await h.register_login()
    set_rate(h, "31")
    topup = (await submit(h, token, 100)).json()
    assert topup["credit_usd"] == "3.225806"
    set_rate(h, "32")
    async with local_admin(h) as admin:
        row = (await admin.get("/admin/api/bank-topups")).json()["pending"][0]
        reference = f"{row['id']}:{row['review_token']}"
        await bot.handle_update(press("ask", reference))
        assert f"bt:yes:{reference}" in fake.buttons()
        result, _ = await asyncio.gather(
            admin.post(f"/admin/api/bank-topups/{row['id']}/approve", headers=ADMIN,
                       json={"review_token": row["review_token"]}),
            bot.handle_update(press("yes", reference)),
        )
        assert result.status_code in (200, 409)
        assert (await admin.get("/admin/api/bank-topups")).json()["recent"][0]["status"] == "approved"
    assert await h.balance() == 3_225_806
    await h.assert_invariants()


async def test_similar_window_excludes_later_unrelated_payment(h):
    enable_bank(h)
    first = (await submit(h, await h.register_login())).json()["id"]
    async with h.sm.begin() as session:
        row = await session.get(BankTopUp, first)
        row.created_at -= timedelta(days=8)
    await submit(h, await h.register_login("bob@example.com"))
    async with local_admin(h) as admin:
        rows = (await admin.get("/admin/api/bank-topups")).json()["pending"]
    assert [r["similar"] for r in rows] == [0, 0]


async def test_bank_options_and_history_are_scoped_to_signed_in_user(h):
    enable_bank(h)
    alice = await h.register_login()
    opts = (await h.client.get("/api/bank-topups/options", headers=auth(alice))).json()
    today = datetime.now(TAIWAN).date()
    assert opts == {
        "enabled": True, "bank_name": "測試銀行（000）", "account_number": "0" * 12,
        "account_name": "王小明", "twd_per_usd": "32", "min_twd": 100, "max_twd": 3000, "max_pending": 3,
        "rate_start": (today - timedelta(days=5)).isoformat(), "rate_end": (today + timedelta(days=5)).isoformat(),
    }
    assert (await h.client.get("/api/bank-topups/options")).status_code == 401
    row = (await submit(h, alice, last5="00001")).json()
    bob = await h.register_login("bob@example.com")
    assert (await h.client.get("/api/bank-topups", headers=auth(bob))).json() == []
    h.app.state.settings.bank_account_number = ""
    assert (await h.client.get("/api/bank-topups/options", headers=auth(alice))).json() == {"enabled": False}
    assert (await h.client.get("/api/bank-topups", headers=auth(alice))).json() == [row]
    assert "review_token" not in row and row["last5"] == "00001"
