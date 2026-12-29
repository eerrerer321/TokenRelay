"""免費上游優先：能用就用免費的，不行才走付費上游，而且使用者只被收一次費。"""

import httpx
import pytest
from sqlalchemy import select

from app import relay
from app.billing import upstream_spend_today
from app.config import ConfigError, UpstreamConfig, load_settings
from app.models import UsageLog
from app.reconciliation import resolve_usage
from tests.conftest import auth
from tests.test_config import UPSTREAM, write
from tests.test_upstream_keys import BODY, K1, K2, KeyedUpstream, pool_config

FREE = "sk-free-account"
CREDIT = 1_000_000
CHARGE = 50  # 10 輸入 × $1/M + 20 輸出 × $2/M


@pytest.fixture
async def routed(h):
    transport = KeyedUpstream(h.upstream.transport)
    original = h.app.state.http
    h.app.state.http = httpx.AsyncClient(transport=transport)
    settings = h.app.state.settings
    settings.upstreams["fake"] = pool_config(K1, K2)
    settings.upstreams["free"] = UpstreamConfig(name="free", base_url="http://upstream/v1", api_key=FREE)
    await h.add_model(max_output_tokens=100)
    settings.models["gpt-test"] = settings.models["gpt-test"].model_copy(update={
        "free_upstream": "free", "free_upstream_model": "up-free", "free_max_output_tokens": 40,
        "cost_input_price_micro": 500_000, "cost_output_price_micro": 1_000_000})
    yield transport
    await h.app.state.http.aclose()
    h.app.state.http = original


async def chat(h, key, **extra):
    return await h.client.post("/v1/chat/completions", json={**BODY, **extra}, headers=auth(key))


async def last_usage(h) -> UsageLog:
    async with h.sm() as s:
        return (await s.execute(select(UsageLog).order_by(UsageLog.id.desc()).limit(1))).scalar_one()


@pytest.mark.parametrize("stream", [False, True])
async def test_free_is_used_first_and_costs_the_station_nothing(h, routed, stream):
    _, key = await h.user_with_key(credit_micro=CREDIT)
    r = await chat(h, key, stream=stream, max_tokens=80)
    assert r.status_code == 200, r.text
    assert routed.seen == [FREE]
    sent = h.upstream.requests[-1]["body"]
    assert sent["model"] == "up-free" and sent["max_tokens"] == 40  # 壓到免費模型的上限
    row = await last_usage(h)
    assert (row.status, row.upstream, row.upstream_cost_micro, row.upstream_cost_estimated) == ("ok", "free", 0, False)
    assert await h.balance() == CREDIT - CHARGE


@pytest.mark.parametrize("failure", [401, 403, 404, 429, 500, httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
@pytest.mark.parametrize("stream", [False, True])
async def test_falls_back_to_paid_then_skips_free_for_a_while(h, routed, failure, stream):
    _, key = await h.user_with_key(credit_micro=CREDIT)
    routed.reject[FREE] = failure
    r = await chat(h, key, stream=stream, max_tokens=80)
    assert r.status_code == 200, r.text
    assert routed.seen == [FREE, K1]
    sent = h.upstream.requests[-1]["body"]
    assert sent["model"] == "up-gpt-test" and sent["max_tokens"] == 80  # 付費上游收到原本的內容
    row = await last_usage(h)
    assert (row.upstream, row.upstream_cost_micro, row.upstream_cost_estimated) == ("fake", 25, True)
    assert await h.balance() == CREDIT - CHARGE  # 只收一次
    assert (await chat(h, key)).status_code == 200
    assert routed.seen == [FREE, K1, K1]  # 休息期間不再試免費的


async def test_free_is_tried_again_after_the_pause(h, routed, monkeypatch):
    _, key = await h.user_with_key(credit_micro=CREDIT)
    now = [1_000_000.0]
    monkeypatch.setattr(h.app.state.upstream_keys, "_now", lambda: now[0])
    routed.reject[FREE] = 429
    await chat(h, key)
    routed.reject.clear()
    now[0] += 599
    await chat(h, key)
    now[0] += 1
    await chat(h, key)
    assert routed.seen == [FREE, K1, K1, FREE]


@pytest.mark.parametrize("status", [400, 413, 422])
async def test_request_specific_rejection_does_not_pause_free(h, routed, status):
    """例如內容超過免費模型的 context：只有這個請求改走付費，其他人照樣用免費的。"""
    _, key = await h.user_with_key(credit_micro=CREDIT)
    routed.reject[FREE] = status
    assert (await chat(h, key)).status_code == 200
    routed.reject.clear()
    assert (await chat(h, key)).status_code == 200
    assert routed.seen == [FREE, K1, FREE]


async def test_error_inside_http_200_also_falls_back(h, routed):
    _, key = await h.user_with_key(credit_micro=CREDIT)

    class Error200(KeyedUpstream):
        async def handle_async_request(self, request):
            if request.headers["authorization"].endswith(FREE):
                self.seen.append(FREE)
                return httpx.Response(200, json={"error": {"message": "free limit"}}, request=request)
            return await super().handle_async_request(request)

    transport = Error200(h.upstream.transport)
    async with httpx.AsyncClient(transport=transport) as client:
        before, h.app.state.http = h.app.state.http, client
        r = await chat(h, key)
        h.app.state.http = before
    assert r.status_code == 200 and transport.seen == [FREE, K1]
    assert (await last_usage(h)).status == "ok"


async def test_formats_the_free_upstream_lacks_go_straight_to_paid(h, routed):
    _, key = await h.user_with_key(credit_micro=CREDIT)
    r = await h.client.post("/v1/messages", json={**BODY, "max_tokens": 50}, headers={"x-api-key": key})
    assert r.status_code == 200, r.text
    r = await h.client.post("/v1/responses", json={"model": "gpt-test", "input": "hi"}, headers=auth(key))
    assert r.status_code == 200, r.text
    assert routed.seen == [K1, K1]


async def test_free_and_paid_both_down_refunds_and_hides_keys(h, routed):
    _, key = await h.user_with_key(credit_micro=CREDIT)
    routed.reject.update({FREE: 429, K1: 429, K2: 429})
    r = await chat(h, key)
    assert r.status_code == 429 and "sk-" not in r.text
    assert routed.seen == [FREE, K1, K2]
    assert await h.balance() == CREDIT
    assert (await last_usage(h)).upstream == "fake"


async def test_paid_connection_failure_after_free_is_refunded(h, routed):
    _, key = await h.user_with_key(credit_micro=CREDIT)
    routed.reject.update({FREE: 429, K1: httpx.ConnectError("down")})
    assert (await chat(h, key)).status_code == 502
    assert await h.balance() == CREDIT


def model(extra: str) -> str:
    return UPSTREAM + "\n[model:m]\nupstream = up\ninput_price = 1\noutput_price = 2\n" + extra


def test_config_reads_free_route(tmp_path):
    m = load_settings(write(tmp_path, model(
        "free_upstream = up\nfree_upstream_model = m-free\nfree_max_output_tokens = 32000\n"))).models["m"]
    assert (m.free_upstream, m.free_upstream_model, m.free_max_output_tokens) == ("up", "m-free", 32000)


@pytest.mark.parametrize("extra, expected", [
    ("free_upstream = up\n", "要一起填"),
    ("free_upstream_model = x\n", "要一起填"),
    ("free_max_output_tokens = 10\n", "要先填 free_upstream"),
    ("free_upstream = nope\nfree_upstream_model = x\n", "指定的免費上游 nope 不存在"),
])
def test_config_mistakes(tmp_path, extra, expected):
    with pytest.raises(ConfigError) as exc:
        load_settings(write(tmp_path, model(extra)))
    assert expected in str(exc.value)


async def test_free_upstream_over_hold_is_skipped_until_reviewed(h, routed):
    """免費上游超額後，對帳結案前都改走付費上游；其他模型不受影響，結案後恢復。"""
    _, key = await h.user_with_key(credit_micro=CREDIT)
    h.upstream.prompt_tokens = 5000
    assert (await chat(h, key)).status_code == 200
    usage = await last_usage(h)
    assert (usage.status, usage.upstream) == ("over_hold", "free")

    h.upstream.prompt_tokens = 10
    settings = h.app.state.settings
    settings.models["other"] = settings.models["gpt-test"].model_copy(update={"name": "other"})
    routed.seen.clear()
    assert (await chat(h, key)).status_code == 200 and routed.seen == [K1]
    assert (await chat(h, key, model="other")).status_code == 200 and routed.seen == [K1, FREE]
    async with h.sm.begin() as s:
        await resolve_usage(s, usage.id, net_cost_micro=usage.hold_micro, note="已核對")
    assert (await chat(h, key)).status_code == 200 and routed.seen == [K1, FREE, FREE]


async def test_settlement_recovery_keeps_the_free_upstream(h, routed, monkeypatch):
    _, key = await h.user_with_key(credit_micro=CREDIT)

    async def broken(*args, **kwargs):
        raise ConnectionError("模擬資料庫持續寫入失敗")

    monkeypatch.setattr(relay, "settle", broken)
    assert (await chat(h, key)).status_code == 200 and routed.seen == [FREE]
    monkeypatch.undo()
    await h.restart()
    row = await last_usage(h)
    assert (row.status, row.upstream, row.cost_micro, row.upstream_cost_micro) == ("ok", "free", CHARGE, 0)


@pytest.mark.parametrize("paid_mode, status, spend", [("ok", "ok", 30 + 25), ("reject", "upstream_error", 30)])
async def test_cost_reported_by_a_failed_free_answer_is_kept(h, routed, paid_mode, status, spend):
    """免費上游回錯誤卻附了花費：改走付費上游後，兩邊的花費都要算進站方支出（使用者只收一次）。"""
    _, key = await h.user_with_key(credit_micro=CREDIT)

    class ChargedError(KeyedUpstream):
        async def handle_async_request(self, request):
            if request.headers["authorization"].endswith(FREE):
                return httpx.Response(200, request=request, json={
                    "error": {"message": "failed"}, "usage": {"cost": 0.00003, "opencode": {"allowance": 0.00001}}})
            if paid_mode == "reject":
                return httpx.Response(400, json={"error": {"message": "bad"}}, request=request)
            return await super().handle_async_request(request)

    async with httpx.AsyncClient(transport=ChargedError(h.upstream.transport)) as client:
        before, h.app.state.http = h.app.state.http, client
        r = await chat(h, key)
        h.app.state.http = before
    assert r.status_code == (200 if paid_mode == "ok" else 400)
    row = await last_usage(h)
    assert (row.status, row.upstream_cost_micro, row.upstream_allowance_micro) == (status, spend, 10)
    async with h.sm() as s:
        assert await upstream_spend_today(s) == spend
    assert await h.balance() == CREDIT - (CHARGE if paid_mode == "ok" else 0)


async def test_upstream_without_key_gets_no_auth_header(h, routed):
    """不需要 key 的上游：空的 Bearer 標頭會被真實的 HTTP 傳輸層拒絕，整個不要送。"""
    _, key = await h.user_with_key(credit_micro=CREDIT)
    h.app.state.settings.upstreams["free"] = UpstreamConfig(name="free", base_url="http://upstream/v1")
    sent = []

    async def handler(request):
        sent.append(request.headers)
        return httpx.Response(200, json={"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        before, h.app.state.http = h.app.state.http, client
        assert (await chat(h, key)).status_code == 200
        h.app.state.http = before
    assert len(sent) == 1 and "authorization" not in sent[0] and "x-api-key" not in sent[0]
