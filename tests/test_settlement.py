"""結算安全、本地復原佇列、HTTP 200 錯誤處理、UsageReference 與每日預算上限測試。"""

import json
import logging
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app import relay
from app.billing import place_hold, settle, settle_abandoned_holds, upstream_spend_today
from app.db import taiwan_day_start, utcnow
from app.models import UsageLog
from app.settlement import (
    REVIEW_STATUSES,
    DailyBudgetReserve,
    UsageReference,
    database_key,
    get_usage_reference,
    get_usage_references,
    recovery_dir,
)
from tests.conftest import auth
from tests.fakes import UPSTREAM_SECRET

CREDIT = 1_000_000


async def post_json(h, path: str, key: str, body: dict):
    return await h.client.post(
        path,
        content=json.dumps(body).encode("utf-8"),
        headers={**auth(key), "Content-Type": "application/json"},
    )


async def last_usage(h) -> UsageLog:
    async with h.sm() as s:
        return (await s.execute(select(UsageLog).order_by(UsageLog.id.desc()).limit(1))).scalar_one()


async def setup_user(h, credit: int = CREDIT, **model_kwargs) -> str:
    await h.add_model(**model_kwargs)
    _, key = await h.user_with_key(credit_micro=credit)
    return key


# ---------------------------------------------------------------- 1. 結算上限 / 復原佇列 / 啟動重放


async def test_settle_caps_at_hold_never_overdraws_and_keeps_true_supplier_spend(h):
    await setup_user(h, credit=100)
    usage_id = await place_hold(
        h.sm, user_id=1, api_key_id=1, model="gpt-test", stream=False, hold=100, upstream="fake",
    )
    assert await h.balance() == 0

    ok = await settle(
        h.sm,
        usage_id,
        cost=250,
        status="ok",
        upstream_cost=280,
        upstream_cost_estimated=False,
    )
    assert ok is True
    assert await settle(h.sm, usage_id, cost=50, status="ok") is False

    usage = await last_usage(h)
    assert usage.status == "over_hold"
    assert usage.status in REVIEW_STATUSES
    assert usage.cost_micro == 100
    assert usage.upstream_cost_micro == 280
    assert await h.balance() == 0


async def test_failed_zero_refund_x3_persists_recovery_queue_and_replays_once_on_restart(h, monkeypatch):
    key = await setup_user(h)
    prompt_marker = "secret-prompt-text-never-store-in-queue"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={"error": {"message": f"upstream down for {UPSTREAM_SECRET}"}},
            headers={"x-request-id": f"req-{UPSTREAM_SECRET}-123"},
            request=request,
        )

    calls = []

    async def fail_settle(*args, **kwargs):
        calls.append(1)
        raise ConnectionError("模擬資料庫持續寫入失敗")

    monkeypatch.setattr(relay, "settle", fail_settle)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as custom_http:
        monkeypatch.setattr(h.app.state, "http", custom_http)
        r = await post_json(h, "/v1/chat/completions", key, {
            "model": "gpt-test",
            "messages": [{"role": "user", "content": prompt_marker}],
        })

    assert len(calls) == 3
    assert r.status_code == 502
    assert "這次不收費" not in r.text  # 結算未成功寫入前，絕不可承諾這次不收費

    usage = await last_usage(h)
    assert usage.status == "pending"
    assert await h.balance() == CREDIT - usage.hold_micro

    qdir = recovery_dir(h.sm)
    qfile = qdir / f"{usage.id}.json"
    assert qfile.exists()
    raw_queue = qfile.read_text(encoding="utf-8")
    payload = json.loads(raw_queue)
    assert payload["db_key"] == database_key(h.sm)
    assert payload["usage_id"] == usage.id
    assert payload["cost"] == 0
    assert payload["status"] == "upstream_error"
    assert UPSTREAM_SECRET not in raw_queue
    assert key not in raw_queue
    assert prompt_marker not in raw_queue

    # 重啟應用程式（在轉為 abandoned 之前先重放本地復原佇列）
    monkeypatch.undo()
    await h.restart()

    replayed = await last_usage(h)
    assert replayed.status == "upstream_error"
    assert replayed.cost_micro == 0
    assert replayed.upstream_status == 500
    assert await h.balance() == CREDIT
    assert not qfile.exists()

    async with h.sm() as s:
        ref = await get_usage_reference(s, usage.id)
        assert ref is not None
        assert UPSTREAM_SECRET not in ref
        assert "[已遮蔽]" in ref

    # 第二次呼叫 settle_abandoned_holds 不會重複重放
    assert await settle_abandoned_holds(h.sm) == 0
    assert await h.balance() == CREDIT


async def test_settle_returning_false_does_not_promise_free_or_queue(h, monkeypatch):
    key = await setup_user(h)
    h.upstream.mode = "error500"
    real_settle = relay.settle

    async def already_settled(sm, usage_id, **kwargs):
        # 模擬已被其他行程轉成 abandoned，因此本次 0 元退款結算回傳 False
        await real_settle(sm, usage_id, cost=1, status="abandoned")
        return False

    monkeypatch.setattr(relay, "settle", already_settled)
    r = await post_json(h, "/v1/chat/completions", key, {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 502
    assert "這次不收費" not in r.text
    assert not any(recovery_dir(h.sm).glob("*.json")) if recovery_dir(h.sm).exists() else True


async def test_recovery_persist_failure_flags_manual_review_and_avoids_misleading_msg(h, monkeypatch, caplog):
    key = await setup_user(h)
    h.upstream.mode = "connect_error"

    async def fail_settle(*args, **kwargs):
        raise ConnectionError("db down")

    def fail_persist(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(relay, "settle", fail_settle)
    monkeypatch.setattr(relay, "persist_settlement_intent", fail_persist)

    with caplog.at_level(logging.CRITICAL, logger="relay"):
        r = await post_json(h, "/v1/chat/completions", key, {
            "model": "gpt-test",
            "messages": [{"role": "user", "content": "hi"}],
        })

    assert r.status_code == 502
    assert "這次不收費" not in r.text
    assert "尚待補結算" not in r.text
    assert "人工複核" in r.text
    assert any(rec.levelno >= logging.CRITICAL for rec in caplog.records)

    # 復原為系統重啟後的預設處置：未知 pending 轉為 abandoned 並維持預扣
    monkeypatch.undo()
    assert await settle_abandoned_holds(h.sm) == 1
    usage = await last_usage(h)
    assert usage.status == "abandoned"
    assert usage.cost_micro == usage.hold_micro


# ---------------------------------------------------------------- 2. HTTP 200 錯誤物件 / 串流錯誤 / x-request-id


async def test_http_200_error_body_on_chat_and_speech_returns_sanitized_502_and_keeps_hold(h):
    await h.add_model("tts", kind="speech", input_price=2_000_000, output_price=None)
    key = await setup_user(h)

    h.upstream.mode = "error200"
    r_chat = await post_json(h, "/v1/chat/completions", key, {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r_chat.status_code == 502
    assert r_chat.json()["error"]["code"] == "upstream_error_body"
    assert UPSTREAM_SECRET not in r_chat.text
    chat_usage = await last_usage(h)
    assert chat_usage.status == "upstream_error_body"
    assert chat_usage.cost_micro == chat_usage.hold_micro

    h.upstream.mode = "leak200"
    r_speech = await post_json(h, "/v1/audio/speech", key, {
        "model": "tts",
        "input": "hello",
        "voice": "alloy",
    })
    assert r_speech.status_code == 502
    assert r_speech.json()["error"]["code"] == "upstream_error_body"
    assert UPSTREAM_SECRET not in r_speech.text
    speech_usage = await last_usage(h)
    assert speech_usage.status == "upstream_error_body"
    assert speech_usage.cost_micro == speech_usage.hold_micro


async def test_stream_errors_including_response_failed_do_not_mark_success(h, monkeypatch):
    key = await setup_user(h)

    async def responses_failed_handler(request: httpx.Request) -> httpx.Response:
        events = (
            b'data: {"type":"response.created","response":{"id":"r1","status":"in_progress","usage":null}}\n\n'
            b'data: {"type":"response.failed","response":{"id":"r1","status":"failed","error":{"message":"failed"},'
            b'"usage":{"input_tokens":10,"output_tokens":5}}}\n\n'
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-request-id": "req-resp-failed-1"},
            content=events,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(responses_failed_handler)) as custom_http:
        monkeypatch.setattr(h.app.state, "http", custom_http)
        r = await post_json(h, "/v1/responses", key, {
            "model": "gpt-test",
            "input": "hi",
            "stream": True,
        })
    assert r.status_code == 200
    usage = await last_usage(h)
    assert usage.status == "upstream_error_body"
    assert usage.status != "ok"
    assert usage.cost_micro == usage.hold_micro

    async def anthropic_error_handler(request: httpx.Request) -> httpx.Response:
        events = (
            b'event: message_start\n'
            b'data: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
            b'event: error\n'
            b'data: {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}\n\n'
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=events, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(anthropic_error_handler)) as custom_http:
        monkeypatch.setattr(h.app.state, "http", custom_http)
        r2 = await post_json(h, "/v1/messages", key, {
            "model": "gpt-test",
            "max_tokens": 50,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        })
    assert r2.status_code == 200
    usage2 = await last_usage(h)
    assert usage2.status == "upstream_error_body"
    assert usage2.cost_micro == usage2.hold_micro


async def test_x_request_id_captured_and_sanitized_in_usage_references(h, monkeypatch):
    key = await setup_user(h)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"x-request-id": f"req-ok-{UPSTREAM_SECRET}-sk-otherkey123"},
            json={
                "id": "c1",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as custom_http:
        monkeypatch.setattr(h.app.state, "http", custom_http)
        r = await post_json(h, "/v1/chat/completions", key, {
            "model": "gpt-test",
            "messages": [{"role": "user", "content": "hi"}],
        })
    assert r.status_code == 200
    usage = await last_usage(h)
    async with h.sm() as s:
        row = (await s.execute(select(UsageReference).where(UsageReference.usage_id == usage.id))).scalar_one()
        assert UPSTREAM_SECRET not in row.request_id
        assert "sk-otherkey123" not in row.request_id
        assert "[已遮蔽]" in row.request_id
        assert "sk-***" in row.request_id
        assert await get_usage_references(s, [usage.id]) == {usage.id: row.request_id}


# ---------------------------------------------------------------- 3. 每日上游預算與最壞進價估算


async def test_daily_limit_requires_explicit_worst_supplier_cost_and_rejects_with_503(h):
    await h.add_model("emb", kind="embedding", output_price=None)
    await h.add_model("painter", kind="image", input_price=None, output_price=None, image_price=40_000)
    await h.add_model("tts", kind="speech", input_price=2_000_000, output_price=None)
    key = await setup_user(h)  # gpt-test 也尚未設定 cost_*

    h.app.state.settings.daily_upstream_limit_micro = 10_000_000

    cases = [
        ("/v1/chat/completions", {"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}]}),
        ("/v1/responses", {"model": "gpt-test", "input": "hi"}),
        ("/v1/messages", {"model": "gpt-test", "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]}),
        ("/v1/embeddings", {"model": "emb", "input": "hello"}),
        ("/v1/images/generations", {"model": "painter", "prompt": "a cat"}),
        ("/v1/audio/speech", {"model": "tts", "input": "hi", "voice": "alloy"}),
    ]
    for path, body in cases:
        r = await post_json(h, path, key, body)
        assert r.status_code == 503, (path, r.text)
        err_code = r.json()["error"].get("code") or r.json()["error"].get("type")
        assert err_code in ("upstream_cost_not_configured", "server_error"), (path, r.text)
    assert h.upstream.requests == []
    assert await h.balance() == CREDIT


async def test_daily_limit_reserves_max_of_hold_and_worst_supplier_cost_incl_cached_and_other_apis(h):
    key = await setup_user(h)
    model = h.app.state.settings.models["gpt-test"]
    # 故意設定快取進價高於一般輸入進價，且進價高於售價：每日預算必須用較大的進價估算
    model.cost_input_price_micro = 1_000_000
    model.cost_cached_input_price_micro = 5_000_000
    model.cost_output_price_micro = 10_000_000

    # 先取得實際預扣金額，確認每日上限若只夠 hold 但不夠 supplier_worst，仍會被擋下
    h.app.state.settings.daily_upstream_limit_micro = None
    assert (await post_json(h, "/v1/chat/completions", key, {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hi"}],
    })).status_code == 200
    first_hold = (await last_usage(h)).hold_micro

    # 設定限額僅略高於 hold，遠小於 supplier_worst（5x input / 5x output）
    h.app.state.settings.daily_upstream_limit_micro = first_hold + 500
    r = await post_json(h, "/v1/chat/completions", key, {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "daily_limit_reached"

    # 圖片模型有明確設定 cost_image_price_micro 時可放行，且以 max(售價, 進價) 保留
    await h.add_model("painter", kind="image", input_price=None, output_price=None, image_price=40_000)
    painter = h.app.state.settings.models["painter"]
    setattr(painter, "cost_image_price_micro", 100_000)
    h.app.state.settings.daily_upstream_limit_micro = 150_000
    # 前一筆花掉的 upstream_cost 算進去：250 左右 + 100_000 <= 150_000
    assert (await post_json(h, "/v1/images/generations", key, {"model": "painter", "prompt": "cat"})).status_code == 200
    # 再一張就會超過 150_000
    r2 = await post_json(h, "/v1/images/generations", key, {"model": "painter", "prompt": "dog"})
    assert r2.status_code == 503


async def test_daily_limit_includes_pending_reserves_across_midnight(h):
    await setup_user(h)
    yesterday = taiwan_day_start(utcnow()) - timedelta(minutes=5)
    async with h.sm.begin() as s:
        u = UsageLog(
            user_id=1,
            api_key_id=1,
            model="gpt-test",
            upstream="fake",
            stream=False,
            hold_micro=200,
            cost_micro=0,
            status="pending",
            created_at=yesterday,
        )
        s.add(u)
        await s.flush()
        s.add(DailyBudgetReserve(usage_id=u.id, reserve_micro=800))

    async with h.sm() as s:
        assert await upstream_spend_today(s) == 800

    with pytest.raises(Exception) as exc:
        await place_hold(
            h.sm, user_id=1, api_key_id=1, model="gpt-test", stream=False, hold=200,
            daily_limit=1000, budget_reserve=300,
        )
    assert getattr(exc.value, "reason", None) == "daily_limit"

    await settle(h.sm, u.id, cost=100, status="ok")


async def test_daily_limit_counts_true_cost_overrun_stops_subsequent_spend_and_alerts(h, caplog):
    key = await setup_user(h)
    model = h.app.state.settings.models["gpt-test"]
    model.cost_input_price_micro = 1_000_000
    model.cost_output_price_micro = 2_000_000
    h.app.state.settings.daily_upstream_limit_micro = 1000

    # 上游回報真實花費 0.0015 美元 = 1500 micro（大於保留額度且大於每日上限 1000）
    h.upstream.usage_extra = {"cost": 0.0015}
    with caplog.at_level(logging.ERROR, logger="relay"):
        r1 = await post_json(h, "/v1/chat/completions", key, {
            "model": "gpt-test",
            "messages": [{"role": "user", "content": "hi"}],
        })
    assert r1.status_code == 200
    assert any("每日上限" in rec.message for rec in caplog.records)

    async with h.sm() as s:
        assert await upstream_spend_today(s) == 1500

    r2 = await post_json(h, "/v1/chat/completions", key, {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r2.status_code == 503
    assert r2.json()["error"]["code"] == "daily_limit_reached"


async def test_image_over_hold_records_true_supplier_spend_separately(h):
    key = await setup_user(h, name="painter", kind="image", input_price=None, output_price=None, image_price=40_000)
    setattr(h.app.state.settings.models["painter"], "cost_image_price_micro", 60_000)
    h.upstream.image_count = 2

    r = await post_json(h, "/v1/images/generations", key, {"model": "painter", "prompt": "a cat"})
    assert r.status_code == 200
    usage = await last_usage(h)
    assert usage.status == "over_hold"
    assert usage.cost_micro == 40_000
    assert usage.upstream_cost_micro == 120_000
    assert usage.upstream_cost_estimated is True
    assert await h.balance() == CREDIT - 40_000
