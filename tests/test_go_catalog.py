"""後台自動列出 OpenCode Go 訂閱的模型：建議售價怎麼算、哪些不能開、打開後寫進 config.ini 的內容。"""

import httpx
import pytest

from app.config import Settings, UpstreamConfig
from app.go_catalog import catalog_item
from tests.conftest import UPSTREAM_SECRET
from tests.test_admin import ADMIN, ah  # noqa: F401（fixture）

GO_BASE = "https://opencode.ai/inference/go/openai/v1"


def item(model_id="m", *, kind="chat", price=(1, 0.1, 2), tiers=(), factor=None, usage=(60, 240), **extra) -> dict:
    """照上游 /models 的格式組一個模型。price、tiers：（輸入, 快取, 輸出）。"""
    def side(i, cached):
        def one(p):
            return {"price": p[i], **({"cache": {"read": p[1]}} if cached else {})}
        return {**one(price), "overrides": [{"when": {"context": {"gt": 100_000}}, **one(t)} for t in tiers]}

    return {"id": model_id, "type": kind, "capabilities": {"tools": {"supported": True}},
            "limit": {"context": 1_000_000, "output": 131_072},
            "cost": {"text": {"input": side(0, True), "output": side(2, False)},
                     "multipliers": [{"factor": factor}] if factor else []},
            "go": {"monthly_usage": {"go": usage[0], "go-plus": usage[1]} if usage else None, "training": False}, **extra}


@pytest.fixture
def settings():
    return Settings(referral_discount_bp=200, referral_rate_bp=300)


def test_current_flash_price_is_reproduced(settings):
    """V4.1 Flash 的建議值要跟站長現在的賣價相同：以尖峰（×2）當進價，賣 4 折。"""
    result = catalog_item(item(price=(0.15, 0.003, 0.6), factor=2, usage=(100, 200)), "go", settings)
    assert result["values"] == {
        "upstream": "go", "input_price": "0.12", "output_price": "0.48", "cached_input_price": "0.0024",
        "cost_input_price": "0.3", "cost_output_price": "1.2", "cost_cached_input_price": "0.006",
        "max_output_tokens": "65536"}
    assert result["break_even"] == "0.20" and result["long_context"] is None


def test_low_allowance_models_are_never_suggested_below_break_even(settings):
    """10 美元的方案只給 15 美元額度：賣 4 折一定虧。保本 0.67，再加上 98 折與 3% 回饋 → 0.75。"""
    result = catalog_item(item(price=(1, 0.1, 2), usage=(15, 60)), "go", settings)
    assert result["break_even"] == "0.67"
    assert result["values"]["input_price"] == "0.75" and result["values"]["output_price"] == "1.5"
    received = 0.75 * 0.98 * 0.97 * 15  # 額度全賣完，扣掉折扣與回饋後實拿
    assert received >= 10


def test_long_context_surcharge_counts_as_cost(settings):
    result = catalog_item(item(price=(0.1, 0.01, 0.5), tiers=[(0.5, 0.05, 2.5)]), "go", settings)
    assert result["values"]["cost_input_price"] == "0.5" and result["values"]["cost_output_price"] == "2.5"
    assert result["values"]["cost_cached_input_price"] == "0.05"
    assert result["long_context"] == {"tokens": 100_000, "input_price": "0.1", "output_price": "0.5"}


def test_embedding_uses_only_input_price(settings):
    result = catalog_item(item(kind="embedding", price=(0.02, None, 0), usage=(10, 40)), "go", settings)
    assert result["values"] == {"upstream": "go", "kind": "embedding", "input_price": "0.022", "cost_input_price": "0.02"}


@pytest.mark.parametrize("model, reason", [
    (item(kind="decision"), "不支援"),
    (item(go={"monthly_usage": None, "training": True}), "訓練"),
    (item(price=(0, 0, 0), usage=None), "免費"),
    (item(price=(None, None, 2)), "價格"),
    (item(price=(1, 0.1, None)), "價格"),
    (item(price=(-1, 0.1, 2)), "價格"),
    ({"id": "bare"}, "不支援"),
], ids=["decision", "training", "free", "no-in", "no-out", "negative", "bare"])
def test_models_that_cannot_be_sold_have_no_values(settings, model, reason):
    result = catalog_item(model, "go", settings)
    assert result["values"] is None and reason in result["reason"]


async def use_go_upstream(ah, monkeypatch, response) -> list:  # noqa: F811
    ah.app.state.settings.upstreams["go"] = UpstreamConfig(name="go", base_url=GO_BASE, api_key=UPSTREAM_SECRET)
    asked = []

    async def get(url, **_kwargs):
        asked.append(url)
        return response if isinstance(response, httpx.Response) else httpx.Response(200, json={"data": response})

    monkeypatch.setattr(ah.app.state.http, "get", get)
    return asked


async def test_catalog_lists_sellable_models_first_and_survives_bad_entries(ah, monkeypatch):  # noqa: F811
    asked = await use_go_upstream(ah, monkeypatch, [
        item("judge", kind="decision"), item("vec", kind="embedding"), item("zeta"), item("alpha"),
        {"id": "broken", "type": "chat", "cost": "?"}, "junk"])
    body = (await ah.client.get("/admin/api/go-models")).json()
    assert [m["id"] for m in body["models"]] == ["alpha", "zeta", "vec", "judge"]
    assert len(body["errors"]) == 1 and "broken" in body["errors"][0]
    assert asked == [GO_BASE + "/models"]  # 不是 OpenCode Go 的上游（fake）不用問


async def test_catalog_failure_does_not_break_the_page_or_leak(ah, monkeypatch):  # noqa: F811
    await use_go_upstream(ah, monkeypatch, httpx.Response(500, text=f"panic {UPSTREAM_SECRET}"))
    r = await ah.client.get("/admin/api/go-models")
    assert r.status_code == 200 and r.json()["models"] == []
    assert "HTTP 500" in r.json()["errors"][0] and UPSTREAM_SECRET not in r.text


async def test_suggested_values_can_be_saved_as_is(ah, settings):  # noqa: F811
    """打開開關就是把建議值原封不動送去新增：設定檔的檢查規則必須全部接受，而且立即開放。"""
    models = [item("chat-1", usage=(15, 60)), item("chat-2", tiers=[(3, 0.3, 6)]), item("vec", kind="embedding")]
    for model in models:
        values = catalog_item(model, "fake", settings)["values"]
        r = await ah.client.post(f"/admin/api/models/{model['id']}", json={"values": values}, headers=ADMIN)
        assert r.status_code == 201, r.text
        assert r.json()["enabled"] is True and r.json()["upstream_model"] == model["id"]
    assert set(ah.app.state.settings.open_models()) == {"gpt-test", "chat-1", "chat-2", "vec"}
    assert "[model:chat-1]" in ah.text()
