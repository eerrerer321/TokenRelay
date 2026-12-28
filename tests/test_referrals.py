"""邀請關係、毛利回饋與帳本。h 會在每個案例結束時檢查所有帳號的帳本及餘額。"""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import billing, referrals
from app.billing import place_hold, settle
from app.config import load_settings
from app.db import utcnow
from app.models import ApiKey, Ledger, ReferralCode, ReferralCommission, UsageLog, User
from app.reconciliation import AlreadyResolvedError, resolve_usage
from app.settlement import SettlementIntent, persist_settlement_intent
from tests.conftest import INVITE, auth
from tests.test_admin import ADMIN, ah, chat, setup_friend
from tests.test_relay import chat_body, post_chat


async def summary(client, token):
    r = await client.get("/api/referral", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


async def register(client, code, email="bob@example.com", expected=201):
    body = {"email": email, "password": "friend-pass-123"}
    r = await client.post("/api/register", json={**body, "invite_code": code})
    assert r.status_code == expected, r.text
    if expected == 201:
        token = (await client.post("/api/login", json=body)).json()["token"]
        return token, r.json()["id"]


async def invited(h, email="bob@example.com", owner=None):
    owner = owner or await h.register_login()
    code = (await summary(h.client, owner))["code"]
    token, uid = await register(h.client, f" {code.lower()} ", email)
    key = await h.create_key(token)
    await h.credit(email, 1_000_000)
    async with h.sm() as s:
        kid = await s.scalar(select(ApiKey.id).where(ApiKey.user_id == uid))
    return owner, key, {"user_id": uid, "api_key_id": kid, "model": "gpt-test", "stream": False,
                        "hold": 1000, "referral_rate_bp": 1000, "referral_monthly_cap_micro": 20_000_000}


async def test_registration_gate_code_collision_and_binding(h, monkeypatch):
    assert (await h.client.get("/api/referral")).status_code == 401
    alice = await h.register_login()
    code = (await summary(h.client, alice))["code"]
    assert len(code) == 12
    h.app.state.settings.invite_code = ""
    await register(h.client, code, expected=403)
    assert not (await summary(h.client, alice))["registration_open"]
    h.app.state.settings.invite_code = INVITE
    codes = iter([code, "BCDEFGHJKLMN"])
    monkeypatch.setattr(referrals, "generate_code", lambda: next(codes))
    bob, _ = await register(h.client, code)
    assert (await summary(h.client, bob))["code"] == "BCDEFGHJKLMN"
    await register(h.client, INVITE, expected=409)
    assert (await summary(h.client, alice))["invited"] == 1
    assert (await summary(h.client, bob))["invited"] == 0
    async with h.sm.begin() as s:
        row = await s.scalar(select(ReferralCode).where(ReferralCode.code == code))
        row.is_active = False
    await register(h.client, code, email="no@example.com", expected=403)
    assert not (await summary(h.client, alice))["code_active"]


async def test_existing_user_gets_one_stable_code_under_concurrency(h):
    async with h.sm.begin() as s:
        user = User(email="old@example.com", password_hash="unused")
        s.add(user)
    async def get_code():
        async with h.sm.begin() as s:
            return await referrals.ensure_code(s, user.id)
    codes = await asyncio.gather(*(get_code() for _ in range(4)))
    await h.restart()
    assert set(codes) == {await get_code()}


async def test_only_direct_inviter_gets_margin_and_no_private_details(h):
    await h.add_model()
    alice, key, _ = await invited(h)
    bob = (await h.client.post("/api/login", json={
        "email": "bob@example.com", "password": "friend-pass-123"})).json()["token"]
    _, other, _ = await invited(h, "charlie@example.com", bob)
    assert await h.balance() == 0  # 補款不是消費
    for extra in ({}, {"cost": 0.00006}, {"cost": 0.00005}, {"cost": 0.00003}):
        h.upstream.usage_extra = extra
        assert (await post_chat(h, key, chat_body())).status_code == 200
    assert await h.balance() == 2  # 實收 50，僅最後一筆有正毛利 20
    h.upstream.usage_extra = {"cost": 0}
    assert (await post_chat(h, other, chat_body(stream=True))).status_code == 200
    assert await h.balance("bob@example.com") == 1_000_000 - 4 * 50 + 5
    data = await summary(h.client, alice)
    assert data["earned_usd"] == data["this_month_usd"] == "0.000002"
    assert data["invited"] == len(data["commissions"]) == 1
    assert set(data["commissions"][0]) == {"created_at", "amount_usd", "rate_percent"}
    assert "bob@" not in str(data)
    ledger = (await h.client.get("/api/ledger", headers=auth(alice))).json()
    assert len(ledger) == 1 and ledger[0]["kind"] == "referral" and ledger[0]["ref"] == ""
    async with h.sm() as s:
        usage_id = await s.scalar(select(ReferralCommission.usage_id).where(ReferralCommission.inviter_id == 1))
        assert await s.scalar(select(Ledger.ref).where(Ledger.user_id == 1)) == f"usage:{usage_id}"


async def test_review_uses_final_margin_and_original_terms_once(h):
    owner, _, args = await invited(h)
    ids = [await place_hold(h.sm, **args) for _ in range(4)]
    h.app.state.settings.referral_rate_bp = 0
    for uid, cost in zip(ids, [300, 300, 300, None]):
        assert await settle(h.sm, uid, status="interrupted", cost=1000, upstream_cost=cost)
    assert await h.balance() == 0
    for uid, net in zip(ids, [700, 0, 1000, 1000]):
        async with h.sm.begin() as s:
            await resolve_usage(s, uid, net_cost_micro=net, note="verified")
        with pytest.raises(AlreadyResolvedError):
            async with h.sm.begin() as s:
                await resolve_usage(s, uid, net_cost_micro=net, note="retry")
    assert await h.balance() == 40 + 70
    assert await h.balance("bob@example.com") == 1_000_000 - 2700
    assert [c["rate_percent"] for c in (await summary(h.client, owner))["commissions"]] == ["10", "10"]


async def test_replay_after_restart_keeps_hold_terms_and_never_double_pays(h, tmp_path, monkeypatch):
    monkeypatch.setenv("BILLING_SETTLEMENT_QUEUE_DIR", str(tmp_path / "queue"))
    _, _, args = await invited(h)
    uid = await place_hold(h.sm, **args)
    intent = SettlementIntent(usage_id=uid, status="ok", cost=600, upstream_cost=100)
    h.app.state.settings.referral_rate_bp = 5000
    for _ in range(2):
        persist_settlement_intent(h.sm, intent)
        await h.restart()
        assert await h.balance() == 50
    assert await h.balance("bob@example.com") == 999400


async def test_failed_award_rolls_back_both_balances_and_monthly_limit(h, monkeypatch):
    _, _, args = await invited(h)
    uid = await place_hold(h.sm, **{**args, "referral_monthly_cap_micro": 25})
    change = billing.change_balance

    async def fail_after_credit(session, user_id, delta, kind, ref):
        ok = await change(session, user_id, delta, kind, ref)
        if kind == "referral":
            await session.flush()
            raise RuntimeError("simulated outage")
        return ok

    monkeypatch.setattr(billing, "change_balance", fail_after_credit)
    with pytest.raises(RuntimeError, match="simulated outage"):
        await settle(h.sm, uid, cost=500, upstream_cost=100, status="ok")
    assert await h.balance() == 0
    assert await h.balance("bob@example.com") == 999000
    monkeypatch.setattr(billing, "change_balance", change)
    assert await settle(h.sm, uid, cost=500, upstream_cost=100, status="ok")
    assert not await settle(h.sm, uid, cost=500, upstream_cost=100, status="ok")
    assert await h.balance() == 25 and await h.balance("bob@example.com") == 999500
    async with h.sm() as s:
        assert (await s.scalars(select(ReferralCommission.amount_micro))).all() == [25]


async def test_rate_change_during_hold_and_estimated_margin(h, monkeypatch):
    await h.add_model()
    _, key, _ = await invited(h)
    model = h.app.state.settings.models["gpt-test"]
    model.cost_input_price_micro = 1_000_000
    model.cost_output_price_micro = 1_000_000
    original = billing.change_balance

    async def pause_awards(session, user_id, delta, kind, ref, **kwargs):
        if kind == "hold":
            h.app.state.settings = h.app.state.settings.model_copy(update={"referral_rate_bp": 0})
        return await original(session, user_id, delta, kind, ref, **kwargs)

    monkeypatch.setattr(billing, "change_balance", pause_awards)
    for _ in range(2):
        assert (await post_chat(h, key, chat_body())).status_code == 200
    assert await h.balance() == 2  # 只有第一筆：(實收 50 - 估計成本 30) × 原比例 10%


async def test_monthly_limit_serializes_friends_and_resets_at_taiwan_midnight(h, monkeypatch):
    owner, _, a = await invited(h)
    _, _, b = await invited(h, "charlie@example.com", owner)
    now = datetime(2026, 11, 30, 15, 59, 59)
    monkeypatch.setattr(billing, "utcnow", lambda: now)

    async def charge(args, profit):
        uid = await place_hold(h.sm, **{**args, "referral_monthly_cap_micro": 7})
        return await settle(h.sm, uid, cost=profit, upstream_cost=0, status="ok")

    assert all(await asyncio.gather(*(charge(args, 50) for args in [a, b, a, b])))
    assert await h.balance() == 7
    now += timedelta(seconds=1)
    for _ in range(9):
        assert await charge(a, 1)
    assert await h.balance() == 7
    assert await charge(b, 1)
    assert await h.balance() == 8
    async with h.sm() as s:
        amounts = (await s.scalars(select(Ledger.amount_micro).where(Ledger.kind == "referral"))).all()
        assert sorted(amounts) == [1, 2, 5]


async def test_admin_rate_persists_applies_to_new_usage_and_matches_profit(ah):
    c = ah.client
    url = "/admin/api/referral"
    alice, _, _ = await setup_friend(ah)
    bob, uid = await register(c, (await summary(c, alice))["code"])
    assert (await c.post(f"/admin/api/users/{uid}/credit", headers=ADMIN,
                         json={"usd": "1", "operation_id": "ref-test-001"})).status_code == 200
    key = (await c.post("/api/keys", headers=auth(bob), json={"name": "test"})).json()["key"]
    ah.upstream.usage_extra = {"cost": 0.000010}
    assert (await chat(ah, key)).status_code == 200  # 預設 10%，毛利 40 → 4
    async with ah.app.state.sessionmaker.begin() as s:
        usage = await s.scalar(select(UsageLog))
        usage.created_at = utcnow() - timedelta(days=2)
    body = {"values": {"rate_percent": "12.50", "monthly_cap_usd": ""}}
    assert (await c.put(url, json=body)).status_code == 403
    r = await c.put(url, json=body, headers=ADMIN)
    assert r.status_code == 200 and r.json()["monthly_cap_usd"] == "20.000000"
    assert load_settings(ah.path).referral_rate_bp == 1250
    assert (await chat(ah, key)).status_code == 200
    assert (await c.put(url, json={"values": {"rate_percent": "0"}}, headers=ADMIN)).status_code == 200
    assert (await chat(ah, key)).status_code == 200
    assert load_settings(ah.path).referral_rate_bp == 0
    assert ah.text().count("[referral]") == 1 and "# 開頭的註解" in ah.text()
    data = await summary(c, alice)
    assert data["rate_percent"] == "0" and data["earned_usd"] == "0.000009"
    assert [r["rate_percent"] for r in data["commissions"]] == ["12.5", "10"]
    assert (await c.get(url)).json()["paid_usd"] == data["earned_usd"]
    today, week, _ = (await c.get("/admin/api/revenue")).json()["periods"]
    assert today["total"]["referral"] == "0.000005" and today["total"]["net_profit"] == "0.000075"
    assert week["total"]["referral"] == "0.000009" and week["total"]["net_profit"] == "0.000111"
    original = ah.path.read_bytes()
    for values in ({"rate_percent": ""}, {"rate_percent": "100.01"}, {"rate_percent": "0.001"},
                   {"rate_percent": "NaN"}, {"monthly_cap_usd": "0"}, {"monthly_cap_usd": "1e9999999"},
                   {"monthly_cap_usd": "0.0000001"}, {"invite_code": "not-a-setting"}):
        assert (await c.put(url, json={"values": values}, headers=ADMIN)).status_code == 400
    assert ah.path.read_bytes() == original
    assert (await c.get(url)).json()["rate_percent"] == "0"


async def test_go_plan_allowance_counts_as_upstream_cost(h):
    await h.add_model()
    _, key, args = await invited(h)
    # 實收 50：方案額度 30 → 毛利 20 → 回饋 2；額度 ≥ 實收 → 沒有毛利，不發
    for extra in ({"cost": 0, "opencode": {"allowance": 0.00003}},
                  {"cost": 0, "opencode": {"allowance": 0.00005}},
                  {"cost": 0.00001, "opencode": {"allowance": 0.00004}}):
        h.upstream.usage_extra = extra
        assert (await post_chat(h, key, chat_body())).status_code == 200
    assert await h.balance() == 2
    # 待核結案也要扣額度：淨實收 700 - 成本 300 - 額度 200 = 200 → 20
    usage_id = await place_hold(h.sm, **args)
    assert await settle(h.sm, usage_id, status="interrupted", cost=1000, upstream_cost=300, upstream_allowance=200)
    async with h.sm.begin() as s:
        await resolve_usage(s, usage_id, net_cost_micro=700, note="verified")
    assert await h.balance() == 2 + 20


async def test_admin_disables_inviter_stops_signups_and_awards(ah):
    c = ah.client
    alice, _, alice_id = await setup_friend(ah)
    code = (await summary(c, alice))["code"]
    bob, bob_id = await register(c, code)
    assert (await c.post(f"/admin/api/users/{bob_id}/credit", headers=ADMIN,
                         json={"usd": "1", "operation_id": "ref-disable-001"})).status_code == 200
    key = (await c.post("/api/keys", headers=auth(bob), json={"name": "test"})).json()["key"]
    ah.upstream.usage_extra = {"cost": 0.000010}
    assert (await chat(ah, key)).status_code == 200  # 毛利 40 → 4

    rows = (await c.get("/admin/api/referral/inviters")).json()
    assert len(rows) == 1 and rows[0]["user_id"] == alice_id and rows[0]["active"] is True
    assert rows[0]["paid_usd"] == "0.000004" and rows[0]["code"] == code
    assert [i["email"] for i in rows[0]["invitees"]] == ["bob@example.com"]

    url = f"/admin/api/referral/inviters/{alice_id}"
    assert (await c.put(url, json={"active": False})).status_code == 403
    assert (await c.put("/admin/api/referral/inviters/999", json={"active": False}, headers=ADMIN)).status_code == 404
    assert (await c.put(url, json={"active": False}, headers=ADMIN)).status_code == 200
    assert (await chat(ah, key)).status_code == 200  # 停用中：不發
    await register(c, code, "carol@example.com", expected=403)
    data = await summary(c, alice)
    assert data["code_active"] is False and data["earned_usd"] == "0.000004"
    assert (await c.get("/admin/api/referral/inviters")).json()[0]["active"] is False

    assert (await c.put(url, json={"active": True}, headers=ADMIN)).status_code == 200
    assert (await chat(ah, key)).status_code == 200  # 恢復後照發，停用期間不補
    data = await summary(c, alice)
    assert data["code_active"] is True and data["earned_usd"] == "0.000008"


async def test_admin_user_list_shows_inviter_email(ah):
    """用個人碼註冊的顯示推薦人；用站長碼註冊的沒有推薦人。"""
    owner, _ = await register(ah.client, INVITE, "owner@example.com")
    code = (await summary(ah.client, owner))["code"]
    await register(ah.client, code, "friend@example.com")
    users = (await ah.client.get("/admin/api/users")).json()
    assert {u["email"]: u["inviter_email"] for u in users} == {
        "owner@example.com": None, "friend@example.com": "owner@example.com"}
