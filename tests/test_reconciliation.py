"""對帳與冪等手動調帳測試：adjust_balance 交易安全／並發、審核佇列分頁篩選、原子結案與收益／額度安全。"""

import asyncio
import os
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from app.billing import format_usd, place_hold, settle, upstream_spend_today
from app.config import ModelConfig, Settings, UpstreamConfig
from app.db import utcnow
from app.main import create_app
from app.models import Ledger, UsageLog, User
from app.reconciliation import (
    REVIEW_STATUSES,
    AlreadyResolvedError,
    InsufficientBalanceError,
    ManualAdjustment,
    OperationConflictError,
    UsageNotFoundError,
    UsageResolution,
    UserNotFoundError,
    adjust_balance,
    resolve_usage,
)
from tests.conftest import INVITE, _reset_postgres, auth
from tests.fakes import UPSTREAM_SECRET, FakeUpstream

ADMIN = {"X-Admin-Request": "1"}


@pytest.fixture
async def env(tmp_path):
    upstream = FakeUpstream()
    settings = Settings(
        database_url=os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{(tmp_path / 'recon.db').as_posix()}",
        chain_name="bsc-test",
        invite_code=INVITE,
        referral_discount_bp=0,
        max_concurrent_per_user=20,
        upstreams={
            "fake": UpstreamConfig(name="fake", base_url="http://upstream/v1", api_key=UPSTREAM_SECRET),
            "backup": UpstreamConfig(name="backup", base_url="http://upstream2/v1", api_key=UPSTREAM_SECRET),
        },
        models={
            "gpt-test": ModelConfig(
                name="gpt-test", upstream="fake", upstream_model="up-gpt-test",
                input_price_micro=1_000_000, output_price_micro=2_000_000, max_output_tokens=100,
            ),
            "alt-model": ModelConfig(
                name="alt-model", upstream="backup", upstream_model="up-alt",
                input_price_micro=1_000_000, output_price_micro=2_000_000, max_output_tokens=100,
            ),
        },
    )
    app = create_app(settings, upstream_transport=upstream.transport, start_watcher=False)
    async with app.router.lifespan_context(app):
        if os.environ.get("TEST_DATABASE_URL"):
            await _reset_postgres(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000") as client:
            yield app, client


async def create_user(app, client, email: str = "alice@example.com") -> tuple[int, int]:
    r = await client.post("/api/register", json={"email": email, "password": "correct-horse-1", "invite_code": INVITE})
    assert r.status_code == 201
    user_id = r.json()["id"]
    token = (await client.post("/api/login", json={"email": email, "password": "correct-horse-1"})).json()["token"]
    key_id = (await client.post("/api/keys", json={"name": "k"}, headers=auth(token))).json()["id"]
    return user_id, key_id


async def assert_ledger_matches_balances(sm) -> None:
    async with sm() as s:
        users = (await s.execute(select(User.id, User.balance_micro))).all()
        for uid, bal in users:
            total = (await s.execute(
                select(func.coalesce(func.sum(Ledger.amount_micro), 0)).where(Ledger.user_id == uid)
            )).scalar_one()
            assert total == bal


# ---------------------------------------------------------------- adjust_balance


async def test_adjust_balance_idempotency_mismatch_and_caller_transaction(env):
    app, client = env
    sm = app.state.sessionmaker
    uid, _ = await create_user(app, client)
    other_uid, _ = await create_user(app, client, "bob@example.com")

    # 呼叫端 rollback 時，adjust_balance 不得自行 commit
    async with sm() as s:
        await s.begin()
        res = await adjust_balance(s, uid, 500_000, "rolled-back", "op-rollback")
        assert res == 500_000
        await s.rollback()
    async with sm() as s:
        assert (await s.execute(select(User.balance_micro).where(User.id == uid))).scalar_one() == 0
        assert (await s.execute(select(ManualAdjustment))).first() is None

    # 正常加值 + 同交易與跨交易重試
    async with sm.begin() as s:
        b1 = await adjust_balance(s, uid, 1_000_000, "topup", "op-1")
        b1_same_tx = await adjust_balance(s, uid, 1_000_000, "topup", "op-1")
        assert b1 == b1_same_tx == 1_000_000

    # 之後使用者再花掉一點錢，重試 op-1 仍回傳當時的調整後餘額且不再加錢
    async with sm.begin() as s:
        b2 = await adjust_balance(s, uid, -200_000, "spend", "op-2")
        assert b2 == 800_000
    async with sm.begin() as s:
        replay = await adjust_balance(s, uid, 1_000_000, "topup", "op-1")
        assert replay == 1_000_000

    # 同一個 operation_id 不同內容（金額／備註／使用者）必須拋出 ValueError
    async with sm.begin() as s:
        with pytest.raises(OperationConflictError):
            await adjust_balance(s, uid, 999_999, "topup", "op-1")
        with pytest.raises(OperationConflictError):
            await adjust_balance(s, uid, 1_000_000, "other", "op-1")
        with pytest.raises(OperationConflictError):
            await adjust_balance(s, other_uid, 1_000_000, "topup", "op-1")

    # 不合法參數與負餘額保護
    async with sm.begin() as s:
        with pytest.raises(ValueError):
            await adjust_balance(s, uid, 0, "zero", "op-zero")
        with pytest.raises(ValueError):
            await adjust_balance(s, uid, 100, "x", "   ")
        with pytest.raises(ValueError):
            await adjust_balance(s, uid, 100, "x" * 65, "op-long-note")
        with pytest.raises(InsufficientBalanceError):
            await adjust_balance(s, uid, -900_000, "too-much", "op-over")
        with pytest.raises(UserNotFoundError):
            await adjust_balance(s, 99999, 100, "missing", "op-missing")

    async with sm() as s:
        assert (await s.execute(select(User.balance_micro).where(User.id == uid))).scalar_one() == 800_000
    await assert_ledger_matches_balances(sm)


async def test_adjust_balance_concurrent_retries_and_deductions(env):
    app, client = env
    sm = app.state.sessionmaker
    uid1, _ = await create_user(app, client, "u1@example.com")
    uid2, _ = await create_user(app, client, "u2@example.com")

    async def call(uid: int, delta: int, note: str, op_id: str):
        async with sm.begin() as s:
            return await adjust_balance(s, uid, delta, note, op_id)

    # 8 個並發重試同一個 operation_id：只能入帳一次
    results = await asyncio.gather(*[call(uid1, 1_000_000, "init", "op-concurrent-init") for _ in range(8)])
    assert results == [1_000_000] * 8

    # 5 個並發扣 300_000（總額 1_000_000）：只能成功 3 次、失敗 2 次，餘額絕不變負
    outcomes = await asyncio.gather(
        *[call(uid1, -300_000, f"deduct-{i}", f"op-ded-{i}") for i in range(5)],
        return_exceptions=True,
    )
    ok = [r for r in outcomes if isinstance(r, int)]
    errs = [r for r in outcomes if isinstance(r, ValueError)]
    assert len(ok) == 3 and len(errs) == 2

    # 跨使用者並發撞同一個 operation_id：只有一邊成功，另一邊回 OperationConflictError
    cross = await asyncio.gather(
        call(uid1, 100, "cross", "op-cross"),
        call(uid2, 100, "cross", "op-cross"),
        return_exceptions=True,
    )
    assert sum(isinstance(x, int) for x in cross) == 1
    assert sum(isinstance(x, OperationConflictError) for x in cross) == 1
    await assert_ledger_matches_balances(sm)


# ---------------------------------------------------------------- 審核佇列與結案


async def test_review_queue_filters_pagination_and_pending_protection(env):
    app, client = env
    sm = app.state.sessionmaker
    uid1, kid1 = await create_user(app, client, "alice@example.com")
    uid2, kid2 = await create_user(app, client, "bob@example.com")

    now = utcnow()
    async with sm.begin() as s:
        # 全部 9 種異常狀態都應出現在待對帳佇列
        for idx, st in enumerate(REVIEW_STATUSES):
            s.add(UsageLog(
                user_id=uid1 if idx % 2 == 0 else uid2,
                api_key_id=kid1 if idx % 2 == 0 else kid2,
                model="gpt-test" if idx < 5 else "alt-model",
                upstream="fake" if idx < 5 else "backup",
                stream=False,
                hold_micro=1000,
                cost_micro=1000,
                status=st,
                created_at=now - timedelta(minutes=idx + 1),
            ))
        # 1 筆久未結算 pending（15 分鐘前）→ 要顯示、不可結案
        long_pending = UsageLog(
            user_id=uid1, api_key_id=kid1, model="gpt-test", upstream="fake", stream=True,
            hold_micro=500, cost_micro=0, status="pending", created_at=now - timedelta(minutes=15),
        )
        # 1 筆剛發出的 pending（1 分鐘前）→ 不該出現在久未結算清單
        fresh_pending = UsageLog(
            user_id=uid1, api_key_id=kid1, model="gpt-test", upstream="fake", stream=True,
            hold_micro=500, cost_micro=0, status="pending", created_at=now - timedelta(minutes=1),
        )
        # 正常與已明確失敗退款的紀錄 → 不該出現在對帳佇列
        normal_ok = UsageLog(
            user_id=uid1, api_key_id=kid1, model="gpt-test", upstream="fake", stream=False,
            hold_micro=500, cost_micro=50, status="ok", created_at=now,
        )
        s.add_all([long_pending, fresh_pending, normal_ok])
        await s.flush()
        long_pending_id = long_pending.id
        normal_ok_id = normal_ok.id

    # 第一頁（page_size=4）：共 9 + 1 = 10 筆
    r1 = await client.get("/admin/api/reconciliation", params={"page": 1, "page_size": 4})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["total"] == 10 and d1["total_pages"] == 3 and len(d1["items"]) == 4
    pending_items = [x for x in d1["items"] if x["id"] == long_pending_id]
    assert len(pending_items) == 1
    assert pending_items[0]["is_long_pending"] is True
    assert pending_items[0]["resolvable"] is False
    assert pending_items[0]["supplier_ref"] is None

    # 篩選 upstream + model + user
    r_filt = await client.get("/admin/api/reconciliation",
                              params={"upstream": "backup", "model": "alt", "user_email": "alice"})
    assert r_filt.status_code == 200
    assert all(x["upstream"] == "backup" and x["user"]["email"] == "alice@example.com" for x in r_filt.json()["items"])

    # 只看 pending
    r_pend = await client.get("/admin/api/reconciliation", params={"status": "pending"})
    assert [x["id"] for x in r_pend.json()["items"]] == [long_pending_id]

    # pending 和 ok 絕不可結案
    for forbidden_id in (long_pending_id, normal_ok_id):
        res = await client.post(
            f"/admin/api/reconciliation/{forbidden_id}/resolve",
            json={"net_cost_micro": 0, "note": "should fail"},
            headers=ADMIN,
        )
        assert res.status_code == 409

    # 遠端連線仍被擋成 404
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("203.0.113.5", 5000)),
        base_url="http://localhost:8000",
    ) as remote:
        assert (await remote.get("/admin/api/reconciliation")).status_code == 404
        assert (await remote.post(f"/admin/api/reconciliation/{long_pending_id}/resolve",
                                  json={"net_cost_micro": 0, "note": "x"}, headers=ADMIN)).status_code == 404


async def test_resolution_confirm_partial_full_atomic_once_and_budget_safety(env):
    app, client = env
    sm = app.state.sessionmaker
    uid, kid = await create_user(app, client)

    async with sm.begin() as s:
        await adjust_balance(s, uid, 5_000, "seed", "op-seed")

    # 建 3 筆異常請求（pre-hold 1000 each，upstream_cost_micro 都是 None）
    u_confirm = await place_hold(sm, user_id=uid, api_key_id=kid, model="gpt-test", stream=False, hold=1000, upstream="fake")
    u_partial = await place_hold(sm, user_id=uid, api_key_id=kid, model="gpt-test", stream=False, hold=1000, upstream="fake")
    u_full = await place_hold(sm, user_id=uid, api_key_id=kid, model="gpt-test", stream=False, hold=1000, upstream="fake")
    assert await settle(sm, u_confirm, cost=1000, status="upstream_timeout", upstream_status=524)
    assert await settle(sm, u_partial, cost=1000, status="no_usage")
    assert await settle(sm, u_full, cost=1000, status="abandoned")

    # 結案前：三筆各佔 1000 micro 上游今日花費（upstream_cost_micro is None 時 fallback 到 cost_micro）
    async with sm() as s:
        assert await upstream_spend_today(s) == 3000

    # 1) 確認扣款（net = 1000，不退錢、不建 refund ledger）
    r1 = await client.post(f"/admin/api/reconciliation/{u_confirm}/resolve",
                           json={"net_cost_micro": 1000, "note": "上游帳單已扣款"}, headers=ADMIN)
    assert r1.status_code == 200, r1.text
    assert r1.json()["decision"] == "confirmed_charged"
    assert r1.json()["refund_micro"] == 0 and r1.json()["refund_ledger_id"] is None

    # 2) 部分退款（原收 1000，淨實收 250 → 退 750）
    r2 = await client.post(f"/admin/api/reconciliation/{u_partial}/resolve",
                           json={"net_cost_micro": 250, "note": "實際只用 250 micro"}, headers=ADMIN)
    assert r2.status_code == 200, r2.text
    assert r2.json()["decision"] == "partial_refund"
    assert r2.json()["refund_micro"] == 750 and r2.json()["refund_ledger_id"] is not None

    # 3) 全額退款（net_usd = "0" → 退 1000）
    r3 = await client.post(f"/admin/api/reconciliation/{u_full}/resolve",
                           json={"net_usd": "0", "note": "上游未收到請求"}, headers=ADMIN)
    assert r3.status_code == 200, r3.text
    assert r3.json()["decision"] == "full_refund"
    assert r3.json()["refund_micro"] == 1000 and r3.json()["refund_ledger_id"] is not None

    # 不可重複結案（第二次送同一筆 → 409，不能重複退款）
    dup = await client.post(f"/admin/api/reconciliation/{u_full}/resolve",
                            json={"net_cost_micro": 0, "note": "retry"}, headers=ADMIN)
    assert dup.status_code == 409

    # 淨實收不能大於原收金額、備註不能空白、找不到紀錄回 404
    assert (await client.post(f"/admin/api/reconciliation/{u_confirm}/resolve",
                              json={"net_cost_micro": 1001, "note": "x"}, headers=ADMIN)).status_code == 409
    u_extra = await place_hold(sm, user_id=uid, api_key_id=kid, model="gpt-test", stream=False, hold=400, upstream="fake")
    assert await settle(sm, u_extra, cost=400, status="error")
    for invalid_usd in ("1e9999999", "1e-9999999", "0.100000000000000000000000000001"):
        assert (await client.post(f"/admin/api/reconciliation/{u_extra}/resolve",
                                  json={"net_usd": invalid_usd, "note": "invalid"}, headers=ADMIN)).status_code == 400
    assert (await client.post(f"/admin/api/reconciliation/{u_extra}/resolve",
                              json={"net_cost_micro": 401, "note": "too high"}, headers=ADMIN)).status_code == 400
    assert (await client.post(f"/admin/api/reconciliation/{u_extra}/resolve",
                              json={"net_cost_micro": 0, "note": "   "}, headers=ADMIN)).status_code == 400
    assert (await client.post("/admin/api/reconciliation/999999/resolve",
                              json={"net_cost_micro": 0, "note": "missing"}, headers=ADMIN)).status_code == 404

    # 並發同時對同一筆 u_extra 結案：只會有一次成功，不會雙重退款
    async def resolve_concurrent():
        async with sm.begin() as s:
            return await resolve_usage(s, u_extra, net_cost_micro=100, note="concurrent")

    conc = await asyncio.gather(resolve_concurrent(), resolve_concurrent(), return_exceptions=True)
    assert sum(isinstance(x, UsageResolution) for x in conc) == 1
    assert sum(isinstance(x, AlreadyResolvedError) for x in conc) == 1

    # 檢查餘額、帳本、歷史稽核與收益／預算花費：
    # 種子 5000 - (1000 + 1000 + 1000 + 400) + 退款 (750 + 1000 + 300) = 3650
    # 總淨實收 = 1000 + 250 + 0 + 100 = 1350；5000 - 1350 = 3650
    async with sm() as s:
        bal = (await s.execute(select(User.balance_micro).where(User.id == uid))).scalar_one()
        assert bal == 3650
        # upstream_cost_micro 仍是 None，但 cost_micro 已更新成淨實收，所以每日花費統計安全反映 1350（不被退款灌水）
        assert await upstream_spend_today(s) == 1350
        # UsageLog 保留原本的異常 status，cost_micro 更新為淨值；UsageResolution 保留 original_cost_micro 稽核紀錄
        u_full_row = await s.get(UsageLog, u_full)
        assert u_full_row.status == "abandoned" and u_full_row.cost_micro == 0
        res_full_row = await s.get(UsageResolution, u_full)
        assert (res_full_row.original_cost_micro, res_full_row.net_cost_micro, res_full_row.refund_micro) == (1000, 0, 1000)

    # 後台 overview 與 revenue 只算淨實收 1350，沒有重複計入退款或未確認收入
    ov = (await client.get("/admin/api/overview")).json()
    assert ov["revenue_30d_usd"] == format_usd(1350)
    assert ov["unresolved_reviews"] == 0
    rev = (await client.get("/admin/api/revenue")).json()["periods"][0]["total"]
    assert rev["revenue"] == format_usd(1350)
    assert rev["unknown_revenue"] == format_usd(1350)

    # 已結案清單應包含 refund_ledger 關聯
    resolved_list = (await client.get("/admin/api/reconciliation", params={"resolution": "resolved"})).json()
    by_id = {x["id"]: x for x in resolved_list["items"]}
    assert by_id[u_partial]["refund_ledger"]["amount_micro"] == 750
    assert by_id[u_partial]["refund_ledger"]["kind"] == "refund"
    assert by_id[u_confirm]["refund_ledger"] is None
    await assert_ledger_matches_balances(sm)
