"""後台「模型與價格」：把 OpenCode Go 訂閱的模型清單整理成可以直接開關的項目。

清單、價格、每月額度都來自上游的 /models。這裡只算「建議值」，站長打開開關時才會寫進 config.ini。
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from app.config import Settings, UpstreamConfig

GO_URL = "https://opencode.ai/inference/go/"
# 訂閱月費（美元）。額度依方案不同，兩種都算、取比較貴的那個當保本
PLAN_USD = {"go": 10, "go-plus": 40}
MIN_MULTIPLIER = Decimal("0.4")  # 跟 DeepSeek V4.1 Flash 目前的賣法一樣：官方價 4 折
# 沒指定輸出上限的請求會按這個數字預扣；照上游的上限（有的到 400 萬）會貴到餘額不夠扣
MAX_OUTPUT_TOKENS = 65_536
KINDS = {"chat": "chat", "embedding": "embedding"}


def is_go(upstream: UpstreamConfig) -> bool:
    return upstream.base_url.startswith(GO_URL)


@dataclass(frozen=True)
class Price:
    base: Decimal  # 一般時段、一般長度
    worst: Decimal  # 最貴的情況：尖峰時段、超過長度門檻


def _number(value) -> Decimal | None:
    if type(value) not in (int, float):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _price(entry: dict, factor: Decimal, read) -> Price | None:
    base = _number(read(entry))
    if base is None:
        return None
    tiers = [_number(read(tier)) for tier in entry.get("overrides") or []]
    return Price(base, max([base, *(t for t in tiers if t is not None)]) * factor)


def _usd(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.000001'), rounding=ROUND_CEILING).normalize():f}"


def _long_context(entry: dict) -> int | None:
    """超過幾個 tokens 會漲價；沒有就是 None。"""
    limits = [((tier.get("when") or {}).get("context") or {}).get("gt") for tier in entry.get("overrides") or []]
    return min((n for n in limits if type(n) is int), default=None)


def break_even(item: dict) -> Decimal | None:
    """訂閱額度全部拿來賣這個模型時，至少要賣官方價的幾倍才不虧。上游沒給額度就是 None。

    monthly_usage 是「只用這個模型」時整個月能用多少官方價。所有模型共用同一份額度，額度少的扣得快：
    Go 方案每次扣「官方價 × 60 ÷ 這個模型的 monthly_usage」（2026-12-29 用 35 個模型的 opencode.allowance 核對過）。
    """
    usage = (item.get("go") or {}).get("monthly_usage") or {}
    limits = {plan: _number(usage.get(plan)) for plan in PLAN_USD}
    return max((PLAN_USD[plan] / limit for plan, limit in limits.items() if limit), default=None)


def catalog_item(item: dict, upstream_name: str, settings: Settings) -> dict:
    """一個模型 → 後台要顯示的資料。values 是開放時要寫進 config.ini 的值；不能開放就是 None 並附原因。"""
    result = {"id": item["id"][:200], "upstream": upstream_name, "kind": KINDS.get(item.get("type")),
              "values": None, "reason": None, "break_even": None, "long_context": None}
    if result["kind"] is None:
        return {**result, "reason": "本站不支援這種模型"}
    if (item.get("go") or {}).get("training"):
        return {**result, "reason": "上游會拿請求內容去訓練"}
    cost = item.get("cost") or {}
    text = cost.get("text") or {}
    entry_in, entry_out = text.get("input") or {}, text.get("output") or {}
    factors = [_number(m.get("factor")) for m in cost.get("multipliers") or []]
    factor = max([Decimal(1), *(f for f in factors if f is not None)])
    price_in = _price(entry_in, factor, lambda e: e.get("price"))
    price_cached = _price(entry_in, factor, lambda e: (e.get("cache") or {}).get("read"))
    price_out = _price(entry_out, factor, lambda e: e.get("price"))
    chat = result["kind"] == "chat"
    if price_in is None or (chat and price_out is None):
        return {**result, "reason": "上游沒有附價格"}
    if not price_in.worst:
        return {**result, "reason": "免費模型，上游只給 OpenCode 使用"}

    floor = break_even(item)
    multiplier = MIN_MULTIPLIER
    if floor is not None:
        # 受邀折扣和推薦回饋也要算進去，再進位到 0.05
        kept = (1 - Decimal(settings.referral_discount_bp) / 10_000) * (1 - Decimal(settings.referral_rate_bp) / 10_000)
        step = Decimal("0.05")
        if kept > 0:
            multiplier = max(multiplier, (floor / kept / step).to_integral_value(rounding=ROUND_CEILING) * step)
    prices = {"input_price": price_in}
    if chat:
        prices["output_price"] = price_out
        if price_cached is not None and price_cached.worst <= price_in.worst:
            prices["cached_input_price"] = price_cached
    values = {"upstream": upstream_name}
    if not chat:
        values["kind"] = result["kind"]
    values.update({name: _usd(p.worst * multiplier) for name, p in prices.items()})
    values.update({f"cost_{name}": _usd(p.worst) for name, p in prices.items()})
    if chat:
        limit = (item.get("limit") or {}).get("output")
        values["max_output_tokens"] = str(min(limit, MAX_OUTPUT_TOKENS) if type(limit) is int and limit > 0
                                          else MAX_OUTPUT_TOKENS)
        if not ((item.get("capabilities") or {}).get("tools") or {}).get("supported"):
            values["tools"] = "false"
    tokens = _long_context(entry_in)
    if tokens is not None:
        result["long_context"] = {"tokens": tokens, "input_price": _usd(price_in.base * factor),
                                  "output_price": _usd(price_out.base * factor) if price_out else None}
    return {**result, "values": values, "break_even": None if floor is None else f"{floor:.2f}"}
