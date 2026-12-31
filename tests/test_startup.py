"""跨服務生命週期的驗收：只使用隔離的 SQLite 和假上游。"""

import asyncio
import logging
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import OperationalError

from app import cli, relay
from app.billing import HoldRejected, place_hold, settle, upstream_spend_today
from app.chain import RpcError
from app.config import Settings
from app.db import Base, create_tables, make_engine, make_sessionmaker, utcnow
from app.main import create_app
from app.models import ApiKey, ChainCursor, DatabaseIdentity, Ledger, ReferralCode, UsageLog, User
from app.operations import check_operations
from app.reconciliation import list_review_queue, resolve_usage
from tests.conftest import auth
from tests.test_relay import ACTUAL_COST, CREDIT, chat_body, last_usage, post_chat, setup_user, wait_until


async def test_live_request_cannot_be_settled_by_another_startup(h):
    key = await setup_user(h)
    h.upstream.gate = asyncio.Event()
    request = asyncio.create_task(post_chat(h, key, chat_body()))
    try:
        await wait_until(lambda: bool(h.upstream.requests))
        assert (await last_usage(h)).status == "pending"
        second = create_app(h.app.state.settings, start_watcher=False)
        with pytest.raises(RuntimeError):
            async with second.router.lifespan_context(second):
                pytest.fail("另一個實例不應能開始服務")
        assert (await last_usage(h)).status == "pending"
    finally:
        h.upstream.gate.set()
        response = await request
    assert response.status_code == 200
    assert await h.balance() == CREDIT - ACTUAL_COST


async def test_connect_error_refund_survives_outage_and_two_restarts(h, monkeypatch):
    key = await setup_user(h)
    h.upstream.mode = "connect_error"
    calls = []

    async def unavailable(*args, **kwargs):
        calls.append(kwargs["cost"])
        raise RuntimeError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(relay, "settle", unavailable)
        response = await post_chat(h, key, chat_body())
    assert response.status_code == 502 and "這次不收費" not in response.text
    assert calls == [0, 0, 0] and (await last_usage(h)).status == "pending"
    for _ in range(2):
        await h.restart()
        row = await last_usage(h)
        assert (row.hold_micro, row.cost_micro, row.status) == (348, 0, "upstream_unreachable")
        assert await h.balance() == CREDIT


async def test_daily_budget_race_and_customer_refund_do_not_release_unknown_supplier_cost(h):
    await setup_user(h)
    async with h.sm() as s:
        key = (await s.execute(select(ApiKey))).scalar_one()

    async def reserve():
        try:
            return await place_hold(h.sm, user_id=key.user_id, api_key_id=key.id, model="gpt-test",
                                    stream=False, hold=100, daily_limit=1000, budget_reserve=700)
        except HoldRejected as exc:
            assert exc.reason == "daily_limit"

    results = await asyncio.gather(*(reserve() for _ in range(6)))
    [usage_id] = [i for i in results if i is not None]
    assert await settle(h.sm, usage_id, cost=100, status="no_usage")
    async with h.sm.begin() as s:
        await resolve_usage(s, usage_id, net_cost_micro=0, note="退給客戶，上游待查")
    assert await h.balance() == CREDIT
    async with h.sm() as s:
        assert await upstream_spend_today(s) == 700
    assert await reserve() is None


async def test_chain_switch_cannot_spend_existing_credit(h):
    key = await setup_user(h)
    h.app.state.settings.chain_name = "mock-main"
    response = await post_chat(h, key, chat_body())
    assert response.status_code == 503 and response.json()["error"]["code"] == "environment_mismatch"
    assert not h.upstream.requests and await h.balance() == CREDIT


async def test_over_hold_pauses_only_affected_model_until_review(h):
    key = await setup_user(h)
    h.upstream.prompt_tokens = 500
    assert (await post_chat(h, key, chat_body())).status_code == 200
    usage = await last_usage(h)
    assert await h.balance() == CREDIT - 348
    await h.restart()
    h.upstream.prompt_tokens = 10
    assert (await post_chat(h, key, chat_body())).status_code == 503
    await h.add_model("alternate")
    assert (await post_chat(h, key, chat_body(model="alternate"))).status_code == 200
    async with h.sm.begin() as s:
        item, = (await list_review_queue(s))["items"]
        assert item["id"] == usage.id and item["excess_usd"] == "0.000192"
        await resolve_usage(s, usage.id, net_cost_micro=348, note="已核對並修正預估")
    assert (await post_chat(h, key, chat_body())).status_code == 200


async def test_error_json_before_stream_is_not_forwarded(h):
    key = await setup_user(h)
    h.upstream.mode = "error200"
    response = await post_chat(h, key, chat_body(stream=True))
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error_body"
    assert (await last_usage(h)).status == "upstream_error_body"


async def test_cli_adjustment_retry_and_operational_alerts(h, tmp_path, monkeypatch):
    token, _ = await h.user_with_key()
    monkeypatch.setattr(cli, "get_settings", lambda: h.app.state.settings)
    args = cli.build_parser().parse_args(["credit", "--email", "alice@example.com", "--usd", "2",
                                          "--operation-id", "replay-test"])
    for _ in range(2):
        await cli._run(args)
        assert await h.balance() == 2_000_000
    assert (await h.client.get("/api/me", headers=auth(token))).status_code == 200
    checks = dict(pending_minutes=10, backup_hours=26)
    assert (await check_operations(h.sm, tmp_path, **checks))["backup_overdue"]
    (tmp_path / "relay-20261214-040000.db").write_bytes(b"test")
    assert (await check_operations(h.sm, tmp_path, **checks))["ok"]
    async with h.sm.begin() as s:
        user = (await s.execute(select(User))).scalar_one()
        user.balance_micro += 1
        late = UsageLog(user_id=user.id, api_key_id=await s.scalar(select(ApiKey.id)), model="gpt-test",
                        stream=False, hold_micro=0, created_at=utcnow() - timedelta(minutes=11))
        s.add(late)
    result = await check_operations(h.sm, tmp_path, **checks)
    assert not result["ok"] and result["pending_overdue"] and result["inconsistent_balances"] == 1
    async with h.sm.begin() as s:
        (await s.get(User, user.id)).balance_micro -= 1
    assert await settle(h.sm, late.id, cost=0, status="upstream_unreachable")


def test_access_log_keeps_route_and_status_but_omits_query():
    logger = logging.getLogger("uvicorn.access")
    for suffix in ("", "?page=1&user_email=sample%40example.test"):
        record = logger.makeRecord(
            logger.name, logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:5000", "GET", "/admin/api/reconciliation" + suffix, "1.1", 400), None,
        )
        assert logger.filter(record)
        assert record.getMessage() == '127.0.0.1:5000 - "GET /admin/api/reconciliation HTTP/1.1" 400'


async def test_ready_distinguishes_uninitialized_chain_and_does_not_log_rpc_secrets(h, caplog):
    assert (await h.client.get("/health")).status_code == 200
    assert (await h.client.get("/ready")).status_code == 503
    h.app.state.settings.chain_rpc_url = "http://rpc.test/FAKEPATH-AUDIT?mode=FAKEQUERY-AUDIT"
    h.chain.head = 10
    with caplog.at_level(logging.INFO):
        await h.chain_ready()
    assert "FAKEPATH-AUDIT" not in caplog.text and "FAKEQUERY-AUDIT" not in caplog.text
    assert (await h.client.get("/ready")).status_code == 200


@pytest.mark.parametrize("mode", ["timeout", "http", "rpc"])
async def test_rpc_failures_hide_path_query_and_body(h, mode, caplog, monkeypatch):
    watcher = h.app.state.watcher
    await watcher.poll_once()
    secret = "FAKEPATH-AUDIT"
    h.app.state.settings.chain_rpc_url = f"http://rpc.test/{secret}?k=FAKEQUERY-AUDIT"

    def failure(request):
        if mode == "timeout":
            raise httpx.ReadTimeout(str(request.url), request=request)
        return httpx.Response(500 if mode == "http" else 200, json={"error": str(request.url)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(failure)) as http:
        monkeypatch.setattr(watcher, "http", http)
        with caplog.at_level(logging.INFO), pytest.raises(RpcError) as err:
            await watcher.poll_once()
        assert (await h.client.get("/ready")).status_code == 503
        assert secret not in str(err.value) + caplog.text
        assert "FAKEQUERY-AUDIT" not in str(err.value) + caplog.text


async def test_bound_database_rejects_other_network_before_serving(tmp_path):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{(tmp_path / 'relay.db').as_posix()}",
                        chain_name="test", chain_id=97)
    original = create_app(settings, start_watcher=False)
    async with original.router.lifespan_context(original):
        async with original.state.sessionmaker.begin() as s:
            s.add(User(email="test@example.com", password_hash="fake", balance_micro=100))
    for changes in ({"chain_name": "main"}, {"chain_id": 56}):
        other = create_app(settings.model_copy(update=changes), start_watcher=False)
        with pytest.raises(RuntimeError, match="獨立資料庫"):
            async with other.router.lifespan_context(other):
                pytest.fail("錯誤環境不可接收請求")
    async with original.router.lifespan_context(original):
        async with original.state.sessionmaker() as s:
            assert (await s.execute(select(User.balance_micro))).scalar_one() == 100


@pytest.mark.parametrize("version, count", [(None, 9), (1, 16), (2, 19), (3, 21), (4, 23)])
async def test_migration_requires_matching_chain_and_preserves_ledger(tmp_path, monkeypatch, version, count):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{(tmp_path / 'legacy.db').as_posix()}",
                        chain_name="test", chain_id=97)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    engine = make_engine(settings.database_url)
    legacy = {"users", "ledger", "usage_logs", "api_keys", "chain_cursors", "chain_transfers",
              "deposit_orders", "web_sessions", "password_resets"}
    if version:
        legacy = set(Base.metadata.tables) - {"bank_topups"}
        if version < 4:
            legacy -= {"user_totp", "totp_recovery_codes"}
        if version < 3:
            legacy -= {"referral_terms", "referral_months"}
        if version == 1:
            legacy -= {"referral_codes", "referrals", "referral_commissions"}
    assert len(legacy) == count
    sm = make_sessionmaker(engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Base.metadata.tables[t] for t in legacy])
        async with sm.begin() as s:
            if version:
                s.add(DatabaseIdentity(id=1, chain="test", chain_id=97, schema_version=version,
                                       recovery_key="original-key"))
            s.add(ChainCursor(chain=settings.chain_name, last_head=100, last_block=90))
            user = User(email="old@example.com", password_hash="fake", balance_micro=123)
            s.add(user)
            await s.flush()
            s.add(Ledger(user_id=user.id, amount_micro=123, kind="adjust", ref="old"))
            if version == 2:
                s.add(ReferralCode(user_id=user.id, code="OLDCODE"))
        with pytest.raises(RuntimeError, match="bind-environment"):
            await create_tables(engine, settings)
        with pytest.raises(RuntimeError, match="獨立資料庫" if version else "其他鏈"):
            await create_tables(engine, settings.model_copy(update={"chain_name": "other"}), adopt=True)
        if version:
            with pytest.raises(RuntimeError, match="獨立資料庫"):
                await create_tables(engine, settings.model_copy(update={"chain_id": 56}), adopt=True)
        async with engine.begin() as conn:
            assert set(await conn.run_sync(lambda c: inspect(c).get_table_names())) == legacy
        await cli._run(cli.build_parser().parse_args(["bind-environment", "--chain", "test"]))
        key = await create_tables(engine, settings)
        assert key and (not version or key == "original-key")
        async with engine.begin() as conn:
            names = set(await conn.run_sync(lambda c: inspect(c).get_table_names()))
            assert names == set(Base.metadata.tables) and len(names) == 24
        async with sm() as s:
            identity = await s.get(DatabaseIdentity, 1)
            assert (identity.schema_version, identity.chain, identity.chain_id, identity.recovery_key) == (
                5, "test", 97, key)
            assert (await s.execute(select(User.balance_micro))).scalar_one() == 123
            assert (await s.execute(select(Ledger.amount_micro))).scalar_one() == 123
            assert (await s.execute(select(ChainCursor.last_head))).scalar_one() == 100
            if version == 2:
                assert (await s.execute(select(ReferralCode.code))).scalar_one() == "OLDCODE"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("version, omitted, message", [
    (None, {"database_identity"}, "版本混搭"),
    (1, {"referral_codes", "referrals", "referral_commissions", "referral_terms", "referral_months",
         "ledger"}, "ledger"),
    (1, {"referral_terms", "referral_months"}, "版本混搭"),
    (2, {"referral_terms", "referral_months", "referral_commissions"}, "referral_commissions"),
    (2, {"referral_months"}, "版本混搭"),
    (3, {"referral_terms"}, "referral_terms"),
    (3, set(), "版本混搭"),
    (4, {"totp_recovery_codes"}, "totp_recovery_codes"),
    (5, {"bank_topups"}, "bank_topups"),
    (6, set(), "版本不相容"),
])
async def test_bad_schema_cannot_be_repaired_by_bind(tmp_path, version, omitted, message):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{(tmp_path / 'bad.db').as_posix()}")
    engine = make_engine(settings.database_url)
    sm = make_sessionmaker(engine)
    tables = set(Base.metadata.tables) - omitted
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Base.metadata.tables[t] for t in tables])
        if version is not None:
            async with sm.begin() as s:
                s.add(DatabaseIdentity(id=1, chain=settings.chain_name, chain_id=settings.resolved_chain_id(),
                                       schema_version=version, recovery_key="original-key"))
        with pytest.raises(RuntimeError, match=message):
            await create_tables(engine, settings, adopt=True)
        async with engine.begin() as conn:
            assert set(await conn.run_sync(lambda c: inspect(c).get_table_names())) == tables
        if version is not None:
            async with sm() as s:
                assert (await s.get(DatabaseIdentity, 1)).schema_version == version
    finally:
        await engine.dispose()


async def test_migration_rolls_back_when_a_new_table_name_is_taken(tmp_path):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{(tmp_path / 'blocked.db').as_posix()}")
    engine = make_engine(settings.database_url)
    sm = make_sessionmaker(engine)
    tables = set(Base.metadata.tables) - {"referral_terms", "referral_months"} - {"user_totp", "totp_recovery_codes", "bank_topups"}
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Base.metadata.tables[t] for t in tables])
            await conn.exec_driver_sql("CREATE VIEW referral_terms AS SELECT id FROM users")
        async with sm.begin() as s:
            s.add(DatabaseIdentity(id=1, chain=settings.chain_name, chain_id=settings.resolved_chain_id(),
                                   schema_version=2, recovery_key="original-key"))
        with pytest.raises(OperationalError, match="referral_terms"):
            await create_tables(engine, settings, adopt=True)
        async with engine.begin() as conn:
            assert set(await conn.run_sync(lambda c: inspect(c).get_table_names())) == tables
        async with sm() as s:
            identity = await s.get(DatabaseIdentity, 1)
            assert (identity.schema_version, identity.recovery_key) == (2, "original-key")
    finally:
        await engine.dispose()


async def test_auto_upgrade_backs_up_then_upgrades_only_bound_old_ledgers(tmp_path, monkeypatch, capsys):
    db = tmp_path / "old.db"
    settings = Settings(database_url=f"sqlite+aiosqlite:///{db.as_posix()}", chain_name="test", chain_id=97)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    backups = tmp_path / "backups"

    async def auto_upgrade():
        await cli._run(cli.build_parser().parse_args(["auto-upgrade", "--dir", str(backups)]))

    await auto_upgrade()  # 還沒有帳本：什麼都不做，交給服務建立
    assert not db.exists() and "尚無帳本" in capsys.readouterr().out

    v1 = set(Base.metadata.tables) - {"referral_codes", "referrals", "referral_commissions",
                                      "referral_terms", "referral_months"} - {"user_totp", "totp_recovery_codes", "bank_topups"}
    engine = make_engine(settings.database_url)
    sm = make_sessionmaker(engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Base.metadata.tables[t] for t in v1])
        async with sm.begin() as s:  # 空站（沒有使用者）也要能升級
            s.add(DatabaseIdentity(id=1, chain="test", chain_id=97, schema_version=1, recovery_key="k"))

        monkeypatch.setattr(cli, "get_settings", lambda: settings.model_copy(update={"chain_id": 56}))
        with pytest.raises(SystemExit, match="升級失敗"):
            await auto_upgrade()  # 鏈不符：已備份但不升級
        monkeypatch.setattr(cli, "get_settings", lambda: settings)
        async with sm() as s:
            assert (await s.get(DatabaseIdentity, 1)).schema_version == 1

        await auto_upgrade()
        assert "已升級到版本 5" in capsys.readouterr().out
        async with sm() as s:
            assert (await s.get(DatabaseIdentity, 1)).schema_version == 5
        async with engine.begin() as conn:
            assert len(await conn.run_sync(lambda c: inspect(c).get_table_names())) == 24
        assert len(list(backups.glob("relay-*.db"))) == 2  # 每次升級前各備份一次

        await auto_upgrade()  # 已是最新：不再備份
        assert "已是最新" in capsys.readouterr().out
        assert len(list(backups.glob("relay-*.db"))) == 2
    finally:
        await engine.dispose()

    legacy = tmp_path / "legacy.db"
    unbound = settings.model_copy(update={"database_url": f"sqlite+aiosqlite:///{legacy.as_posix()}"})
    monkeypatch.setattr(cli, "get_settings", lambda: unbound)
    engine = make_engine(unbound.database_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[Base.metadata.tables["users"]])
        with pytest.raises(SystemExit, match="尚未綁定環境"):
            await auto_upgrade()
        async with engine.begin() as conn:
            assert await conn.run_sync(lambda c: inspect(c).get_table_names()) == ["users"]
    finally:
        await engine.dispose()
