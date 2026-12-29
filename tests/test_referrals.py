"""邀請關係、受邀折扣、消費回饋與帳本。h 會在每個案例結束時檢查所有帳號的帳本及餘額。"""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update

from app import billing, referrals, relay
from app.billing import place_hold, settle
from app.config import load_settings
from app.db import utcnow
from app.models import ApiKey, Ledger, ReferralCode, ReferralCommission, UsageLog, User
from app.reconciliation import AlreadyResolvedError, resolve_usage
from app.settlement import SettlementIntent, persist_settlement_intent
from tests.conftest import INVITE, auth
from tests.test_admin import ADMIN, ah, chat, setup_friend
from tests.test_relay import chat_body, post_chat


@pytest.fixture(autouse=True)
def discount_on(request):
    if "h" in request.fixturenames:
        request.getfixturevalue("h").app.state.settings.referral_discount_bp = 200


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


async def test_only_direct_inviter_gets_share_and_no_private_details(h):
    await h.add_model()
    alice, key, _ = await invited(h)
    bob = (await h.client.post("/api/login", json={
        "email": "bob@example.com", "password": "friend-pass-123"})).json()["token"]
    _, other, _ = await invited(h, "charlie@example.com", bob)
    assert await h.balance() == 0  # 補款不是消費
    for extra in ({}, {"cost": 0.00006}, {"cost": 0.00005}, {"cost": 0.00003}):
        h.upstream.usage_extra = extra
        assert (await post_chat(h, key, chat_body())).status_code == 200
    assert await h.balance() == 5  # 定價 50 → 實收 49；4 筆共 196 × 3% = 5.88，不看上游成本
    h.upstream.usage_extra = {"cost": 0}
    assert (await post_chat(h, other, chat_body(stream=True))).status_code == 200
    assert await h.balance("bob@example.com") == 1_000_000 - 4 * 49 + 1
    data = await summary(h.client, alice)
    assert data["earned_usd"] == data["this_month_usd"] == "0.000005"
    assert data["invited"] == 1 and len(data["commissions"]) == 4
    assert set(data["commissions"][0]) == {"created_at", "amount_usd", "rate_percent"}
    assert "bob@" not in str(data)
    ledger = (await h.client.get("/api/ledger", headers=auth(alice))).json()
    assert len(ledger) == 4 and {(e["kind"], e["ref"]) for e in ledger} == {("referral", "")}
    async with h.sm() as s:
        usage_ids = await s.scalars(select(ReferralCommission.usage_id).where(ReferralCommission.inviter_id == 1))
        refs = await s.scalars(select(Ledger.ref).where(Ledger.user_id == 1))
        assert set(refs) == {f"usage:{i}" for i in usage_ids}


async def test_review_uses_final_charge_and_original_terms_once(h):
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
    assert await h.balance() == 70 + 0 + 100 + 100  # 上游成本不明也照發
    assert await h.balance("bob@example.com") == 1_000_000 - 2700
    assert [c["rate_percent"] for c in (await summary(h.client, owner))["commissions"]] == ["10"] * 3


async def test_replay_after_restart_keeps_hold_terms_and_never_double_pays(h, tmp_path, monkeypatch):
    monkeypatch.setenv("BILLING_SETTLEMENT_QUEUE_DIR", str(tmp_path / "queue"))
    _, _, args = await invited(h)
    uid = await place_hold(h.sm, **args)
    intent = SettlementIntent(usage_id=uid, status="ok", cost=600, upstream_cost=100)
    h.app.state.settings.referral_rate_bp = 5000
    for _ in range(2):
        persist_settlement_intent(h.sm, intent)
        await h.restart()
        assert await h.balance() == 60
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


async def test_rate_change_during_hold_keeps_old_rate(h, monkeypatch):
    await h.add_model()
    _, key, _ = await invited(h)
    original = billing.change_balance

    async def pause_awards(session, user_id, delta, kind, ref, **kwargs):
        if kind == "hold":
            h.app.state.settings = h.app.state.settings.model_copy(update={"referral_rate_bp": 0})
        return await original(session, user_id, delta, kind, ref, **kwargs)

    monkeypatch.setattr(billing, "change_balance", pause_awards)
    for _ in range(2):
        assert (await post_chat(h, key, chat_body())).status_code == 200
    assert await h.balance() == 1  # 只有第一筆 49 × 3%；第二筆也發的話會是 2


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
    assert (await chat(ah, key)).status_code == 200  # 預設 3%：49 × 3% = 1.47 → 1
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
    assert data["rate_percent"] == "0" and data["earned_usd"] == "0.000007"
    assert [r["rate_percent"] for r in data["commissions"]] == ["12.5", "3"]
    assert (await c.get(url)).json()["paid_usd"] == data["earned_usd"]
    today, week, _ = (await c.get("/admin/api/revenue")).json()["periods"]
    assert today["total"]["referral"] == "0.000006" and today["total"]["net_profit"] == "0.000072"
    assert week["total"]["referral"] == "0.000007" and week["total"]["net_profit"] == "0.000110"
    original = ah.path.read_bytes()
    for values in ({"rate_percent": ""}, {"rate_percent": "100.01"}, {"rate_percent": "0.001"},
                   {"discount_percent": ""}, {"discount_percent": "50.01"}, {"discount_percent": "-1"},
                   {"rate_percent": "NaN"}, {"monthly_cap_usd": "0"}, {"monthly_cap_usd": "1e9999999"},
                   {"monthly_cap_usd": "0.0000001"}, {"invite_code": "not-a-setting"}):
        assert (await c.put(url, json={"values": values}, headers=ADMIN)).status_code == 400
    assert ah.path.read_bytes() == original
    assert (await c.get(url)).json()["rate_percent"] == "0"


async def test_admin_disables_inviter_stops_signups_and_awards(ah):
    c = ah.client
    alice, _, alice_id = await setup_friend(ah)
    code = (await summary(c, alice))["code"]
    bob, bob_id = await register(c, code)
    assert (await c.post(f"/admin/api/users/{bob_id}/credit", headers=ADMIN,
                         json={"usd": "1", "operation_id": "ref-disable-001"})).status_code == 200
    key = (await c.post("/api/keys", headers=auth(bob), json={"name": "test"})).json()["key"]
    ah.upstream.usage_extra = {"cost": 0.000010}
    assert (await chat(ah, key)).status_code == 200  # 49 × 3% = 1.47 → 1

    rows = (await c.get("/admin/api/referral/inviters")).json()
    assert len(rows) == 1 and rows[0]["user_id"] == alice_id and rows[0]["active"] is True
    assert rows[0]["paid_usd"] == "0.000001" and rows[0]["code"] == code
    assert [i["email"] for i in rows[0]["invitees"]] == ["bob@example.com"]

    url = f"/admin/api/referral/inviters/{alice_id}"
    assert (await c.put(url, json={"active": False})).status_code == 403
    assert (await c.put("/admin/api/referral/inviters/999", json={"active": False}, headers=ADMIN)).status_code == 404
    assert (await c.put(url, json={"active": False}, headers=ADMIN)).status_code == 200
    assert (await chat(ah, key)).status_code == 200  # 停用中：不發回饋也不打折
    await register(c, code, "carol@example.com", expected=403)
    data = await summary(c, alice)
    assert data["code_active"] is False and data["earned_usd"] == "0.000001"
    assert (await c.get("/admin/api/referral/inviters")).json()[0]["active"] is False

    assert (await c.put(url, json={"active": True}, headers=ADMIN)).status_code == 200
    assert (await chat(ah, key)).status_code == 200  # 恢復後照發，停用期間不補
    data = await summary(c, alice)
    assert data["code_active"] is True and data["earned_usd"] == "0.000002"
    async with ah.app.state.sessionmaker() as s:
        assert (await s.scalars(select(UsageLog.cost_micro).order_by(UsageLog.id))).all() == [49, 50, 49]


async def test_admin_user_list_shows_inviter_email(ah):
    """用個人碼註冊的顯示推薦人；用站長碼註冊的沒有推薦人。"""
    owner, _ = await register(ah.client, INVITE, "owner@example.com")
    code = (await summary(ah.client, owner))["code"]
    await register(ah.client, code, "friend@example.com")
    users = (await ah.client.get("/admin/api/users")).json()
    await register(ah.client, "", "alone@example.com")
    users = (await ah.client.get("/admin/api/users")).json()
    assert {u["email"]: (u["inviter_email"], u["site_invite"]) for u in users} == {
        "owner@example.com": (None, True), "friend@example.com": ("owner@example.com", False),
        "alone@example.com": (None, False)}


async def test_discount_covers_every_billing_type_and_large_amounts(h):
    """對話按 token、圖片按張、語音按預扣收費：都打 98 折，預扣也是；沒有推薦人的照原價。"""
    await h.add_model(input_price=100_000_000, output_price=200_000_000)
    await h.add_model("painter", kind="image", input_price=None, output_price=None, image_price=40_000)
    await h.add_model("voice", kind="speech", input_price=100_000_000, output_price=None)
    owner, _ = await register(h.client, "", "alice@example.com")
    _, key, _ = await invited(h, owner=owner)
    await h.credit("alice@example.com", 1_000_000)
    own_key = await h.create_key(owner)
    for k in (own_key, key):
        assert (await post_chat(h, k, chat_body())).status_code == 200
        for path, body in (("/v1/images/generations", {"model": "painter", "prompt": "cat"}),
                           ("/v1/audio/speech", {"model": "voice", "input": "x" * 100, "voice": "a"})):
            assert (await h.client.post(path, headers=auth(k), json=body)).status_code == 200
    async with h.sm() as s:
        rows = (await s.execute(select(UsageLog.cost_micro, UsageLog.hold_micro, UsageLog.status)
                                .order_by(UsageLog.id))).all()
    full, friend = rows[:3], rows[3:]
    assert {r.status for r in rows} == {"ok"}
    assert [r.cost_micro for r in full] == [5000, 40_000, 10_000]
    assert [r.cost_micro for r in friend] == [4900, 39_200, 9800]
    assert [r.hold_micro for r in friend] == [billing.apply_discount(r.hold_micro, 200) for r in full]
    assert await h.balance() == 1_000_000 - 55_000 + 53_900 * 3 // 100


def test_discount_rounds_up_and_never_becomes_free():
    assert [billing.apply_discount(n, 200) for n in (0, 1, 50, 51, 100)] == [0, 1, 49, 50, 98]


async def test_register_without_code_then_backfill_once(h):
    alice, _ = await register(h.client, "", "alice@example.com")
    code = (await summary(h.client, alice))["code"]
    await h.add_model()
    bob, uid = await register(h.client, "")
    data = await summary(h.client, bob)
    assert not data["code_used"] and not data["discount_active"] and data["backfill_until"]
    key = await h.create_key(bob)
    await h.credit("bob@example.com", 1000)
    assert (await post_chat(h, key, chat_body())).status_code == 200

    async def fill(token, value):
        return await h.client.post("/api/referral/inviter", headers=auth(token), json={"invite_code": value})

    assert (await h.client.post("/api/referral/inviter", json={"invite_code": code})).status_code == 401
    assert (await fill(bob, data["code"])).status_code == 400  # 自己的碼
    assert (await fill(bob, "WRONGWRONGWR")).status_code == 400
    results = await asyncio.gather(*(fill(bob, f" {code.lower()} ") for _ in range(3)))
    assert sorted(r.status_code for r in results) == [201, 409, 409]
    data = await summary(h.client, bob)
    assert data["code_used"] and data["discount_active"] and data["backfill_until"] is None
    assert (await fill(alice, data["code"])).status_code == 400  # 不能互相推薦
    assert await h.balance() == 0  # 補填前的消費不回溯
    assert (await post_chat(h, key, chat_body())).status_code == 200
    assert await h.balance("bob@example.com") == 1000 - 50 - 49
    assert await h.balance() == 1


async def test_backfill_deadline_and_guessing_lock(h, monkeypatch):
    alice = await h.register_login()
    code = (await summary(h.client, alice))["code"]
    bob, uid = await register(h.client, "")
    async def fill(value):
        r = await h.client.post("/api/referral/inviter", headers=auth(bob), json={"invite_code": value})
        return r.status_code
    async with h.sm.begin() as s:
        user = await s.get(User, uid)
        created, user.created_at = user.created_at, user.created_at - timedelta(days=7)
    assert await fill(code) == 403
    assert (await summary(h.client, bob))["backfill_until"] is None
    async with h.sm.begin() as s:
        (await s.get(User, uid)).created_at = created - timedelta(days=6, hours=23)
    assert [await fill("WRONGWRONGWR") for _ in range(6)] == [400] * 5 + [429]
    assert await fill(code) == 429


async def test_open_signup_is_limited_per_ip_but_codes_still_work(h):
    offer = (await h.client.get("/api/referral/offer")).json()
    assert (offer["rate_percent"], offer["discount_percent"], offer["registration_open"]) == ("3", "2", True)
    for i in range(5):
        await register(h.client, "", f"u{i}@example.com")
    await register(h.client, "", "u6@example.com", expected=429)
    await register(h.client, INVITE, "u7@example.com")
    await register(h.client, "wrong-code-123", "u8@example.com", expected=403)


async def test_site_code_gets_discount_but_nobody_gets_paid(h):
    """站長碼：註冊時填或事後補填都打 98 折，沒有人領回饋，也不算成邀請了自己。"""
    await h.add_model()
    early, _ = await register(h.client, INVITE, "early@example.com")
    late, late_id = await register(h.client, "", "late@example.com")
    url = "/api/referral/inviter"
    assert (await h.client.post(url, headers=auth(late), json={"invite_code": f" {INVITE} "})).status_code == 201
    assert (await h.client.post(url, headers=auth(early), json={"invite_code": INVITE})).status_code == 409
    for token, email in ((early, "early@example.com"), (late, "late@example.com")):
        key = await h.create_key(token)
        await h.credit(email, 1000)
        assert (await post_chat(h, key, chat_body())).status_code == 200
        assert await h.balance(email) == 1000 - 49
        data = await summary(h.client, token)
        assert data["discount_active"] and data["backfill_until"] is None
        assert data["invited"] == 0 and data["commissions"] == [] and data["earned_usd"] == "0.000000"
    async with h.sm.begin() as s:
        assert (await s.scalars(select(ReferralCommission))).all() == []
        assert await referrals.inviters(s, utcnow()) == []
        # 停用他自己的個人碼，只影響他推薦的人，不影響他的站長碼折扣
        await referrals.set_active(s, late_id, False)
    assert (await summary(h.client, late))["discount_active"]


async def test_usage_held_while_code_is_disabled_never_pays_even_after_restore(h):
    """停用期間的消費不補發：停用時預扣的，恢復後才結案也不能發回饋。"""
    _, _, args = await invited(h)
    for disabled_during_hold, reward in ((True, 0), (False, 100)):
        async with h.sm.begin() as s:
            await s.execute(update(ReferralCode).values(is_active=not disabled_during_hold))
        uid = await place_hold(h.sm, **args)
        await settle(h.sm, uid, status="interrupted", cost=1000, upstream_cost=0)
        async with h.sm.begin() as s:
            await s.execute(update(ReferralCode).values(is_active=True))
        async with h.sm.begin() as s:
            await resolve_usage(s, uid, net_cost_micro=1000, note="verified")
        assert await h.balance() == reward


async def test_discount_and_reward_use_the_same_moment(h, monkeypatch):
    """驗證 key 之後、預扣之前才補填邀請碼：這一筆照原價收，推薦人也不拿回饋；下一筆才開始算。"""
    await h.add_model()
    h.app.state.settings.referral_rate_bp = 1000
    await h.register_login()
    bob, bob_id = await register(h.client, "", "bob@example.com")
    key = await h.create_key(bob)
    await h.credit("bob@example.com", 1_000_000)
    real = relay.place_hold

    async def attach_first(sm, **kwargs):
        async with sm.begin() as s:
            await referrals.attach(s, bob_id, 1)
        return await real(sm, **kwargs)

    monkeypatch.setattr(relay, "place_hold", attach_first)
    assert (await post_chat(h, key, chat_body())).status_code == 200
    paid = 1_000_000 - await h.balance("bob@example.com")
    assert (paid, await h.balance()) == (50, 0)

    monkeypatch.setattr(relay, "place_hold", real)
    assert (await post_chat(h, key, chat_body())).status_code == 200
    assert 1_000_000 - await h.balance("bob@example.com") - paid == 49
    assert await h.balance() == 4
