"""儲值頁的美元參考匯率：平均價計算、快取、來源故障時不影響網站。"""

import json

import httpx
import pytest

from app.exchange_rate import SOURCE_URL, ExchangeRate, parse_usd_rate
from tests.conftest import auth


def payload(buy="32.995", sell="33.095", start="20270101", end="20270110", code="USD") -> bytes:
    return json.dumps({"start": start, "end": end, "items": [
        {"code": "AUD", "buyValue": "21.43", "sellValue": "21.63"},
        {"code": code, "buyValue": buy, "sellValue": sell}]}).encode()


def test_average_of_buy_and_sell():
    assert parse_usd_rate(payload()) == {"usd_twd": "33.045", "buy": "32.995", "sell": "33.095",
                                         "start": "2027-01-01", "end": "2027-01-10"}


@pytest.mark.parametrize("content", [
    b"<html>blocked</html>", b"[]", b"{}", payload(code="EUR"), payload(buy="abc"), payload(buy="NaN"),
    payload(buy="0"), payload(buy="34"), payload(start="bad"), payload(start="20270111"),
])
def test_bad_source_data_is_rejected(content):
    with pytest.raises(ValueError):
        parse_usd_rate(content)


async def test_cached_and_last_value_survives_source_failure():
    calls, broken = [], False

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503) if broken else httpx.Response(200, content=payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rate = ExchangeRate(http)
        first = await rate.get()
        assert first["usd_twd"] == "33.045"
        await rate.get()
        assert calls == [SOURCE_URL]  # 快取期間不重抓
        broken, rate.next_fetch = True, 0
        assert await rate.get() == first
        await rate.get()
        assert len(calls) == 2  # 失敗後也要隔一段時間才重試


async def test_endpoint_needs_login_and_tolerates_unreachable_source(h):
    assert (await h.client.get("/api/exchange-rate")).status_code == 401
    token = await h.register_login()
    h.upstream.mode = "connect_error"
    r = await h.client.get("/api/exchange-rate", headers=auth(token))
    assert r.status_code == 200 and r.json() == {"rate": None}


@pytest.mark.parametrize("content", [payload(buy="9e999999", sell="9e999999"), b"[" * 200_000],
                         ids=["huge", "deep"])
async def test_extreme_source_data_backs_off_instead_of_failing(content):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rate = ExchangeRate(http)
        assert await rate.get() is None and await rate.get() is None
    assert len(calls) == 1
