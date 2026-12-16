"""設定檔 config.ini：範本本身要能直接讀；打錯字、填錯值要在啟動時就報錯，並指出是哪個區段的哪個名稱。"""

from pathlib import Path

import pytest

from app.config import ConfigError, load_settings

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.ini"
UPSTREAM = "[upstream:up]\nbase_url = https://api.example.com/v1\napi_key = sk-test\n"
MODEL = "[model:m]\nupstream = up\ninput_price = 0.3\noutput_price = 1.2\n"
VALID = UPSTREAM + MODEL  # 最後一個區段是 [model:m]：後面直接接的設定會算在它底下


def write(tmp_path: Path, text: str, encoding: str = "utf-8") -> Path:
    path = tmp_path / "config.ini"
    path.write_text(text, encoding=encoding)
    return path


def test_example_config_loads():
    """範本一定要能直接讀。收款地址還沒填，所以儲值不會啟用。"""
    settings = load_settings(EXAMPLE)
    model = settings.models["deepseek-chat"]
    assert (model.upstream, model.input_price_micro, model.output_price_micro) == ("deepseek", 300_000, 1_200_000)
    assert model.cached_input_price_micro is None  # 範本留空 = 快取不打折
    assert settings.upstreams["deepseek"].base_url == "https://api.deepseek.com/v1"
    assert settings.chain_rpc_url.startswith("https://") and set(settings.tokens) == {"USDT", "USDC"}
    assert not settings.chain_enabled


def test_values_are_mapped_and_blank_means_default(tmp_path):
    settings = load_settings(write(tmp_path, "[site]\ninvite_code = friends-only-1\n" + VALID + (
        "[chain]\nrpc_url = https://rpc.example\nreceive_address = 0x" + "ab" * 20 + "\nstart_block =\n"
        "[token:usdt]\ncontract = 0x" + "01" * 20 + "\n"
        "[deposit]\nmax_pending = 5\n"
    )))
    assert settings.invite_code == "friends-only-1"
    assert settings.models["m"].upstream_model == "m"  # 沒填 → 跟區段名稱一樣
    assert settings.models["m"].max_output_tokens == 4096  # 沒填 → 預設值
    assert settings.chain_start_block is None  # 留空 → 預設值
    assert settings.max_pending_deposits == 5
    assert settings.tokens["USDT"].decimals == 18 and settings.tokens["USDT"].contract == "0x" + "01" * 20
    assert settings.chain_enabled


def test_cached_input_price_is_read(tmp_path):
    settings = load_settings(write(tmp_path, VALID + "cached_input_price = 0.03\n"))
    assert settings.models["m"].cached_input_price_micro == 30_000
    # 跟輸入價一樣也可以（= 不打折，只是寫明）
    settings = load_settings(write(tmp_path, VALID + "cached_input_price = 0.3\n"))
    assert settings.models["m"].cached_input_price_micro == 300_000


def test_utf8_bom_is_accepted(tmp_path):
    """Windows 記事本存 UTF-8 時，可能在檔案開頭加 BOM。"""
    assert load_settings(write(tmp_path, "[site]\ninvite_code = friends-only-1\n" + VALID,
                               "utf-8-sig")).invite_code == "friends-only-1"


@pytest.mark.parametrize("text, expected", [
    # 打錯字：不能默默忽略（不然收款地址打錯字，儲值就悄悄關掉了）
    ("[site]\ninvte_code = x\n" + VALID, "[site] 不認得的名稱：invte_code"),
    ("[chian]\nrpc_url = x\n" + VALID, "不認得的區段：[chian]"),
    ("[DEFAULT]\nx = 1\n" + VALID, "不支援 [DEFAULT]"),
    ("[site]\ninvite_code = a\ninvite_code = b\n" + VALID, "格式錯誤"),
    # 模型指到不存在的上游
    (UPSTREAM + MODEL.replace("upstream = up", "upstream = nope"), "上游 nope 不存在"),
    # 上游網址：在啟動時擋下，不要等到有人呼叫、預扣已經扣下去才失敗
    (UPSTREAM.replace("https://api.example.com/v1", "http://api.example.com:abc/v1") + MODEL,
     "[upstream:up] base_url：網址格式錯誤"),
    (UPSTREAM.replace("https://", "ftp://") + MODEL, "[upstream:up] base_url：必須以 http:// 或 https:// 開頭"),
    # 輸出上限是預扣的基礎：0 或負數會讓預扣失真（負數 = 先送額度）
    (VALID + "max_output_tokens = 0\n", "[model:m] max_output_tokens：必須大於 0"),
    (VALID + "max_output_tokens = -5\n", "[model:m] max_output_tokens：必須大於 0"),
    (VALID + "image_tokens = -1\n", "[model:m] image_tokens：不可小於 0"),
    (VALID + "max_tokens_field = max_token\n", "[model:m] max_tokens_field：只能是"),
    # 價格
    (UPSTREAM + MODEL.replace("input_price = 0.3", "input_price = -1"), "[model:m] input_price：不可小於 0"),
    (UPSTREAM + MODEL.replace("input_price = 0.3", "input_price = 0.0000001"), "[model:m] input_price：最多 6 位小數"),
    (UPSTREAM + MODEL.replace("input_price = 0.3", "input_price = Infinity"), "[model:m] input_price：不是數字"),
    (UPSTREAM + MODEL.replace("input_price = 0.3", "input_price = abc"), "[model:m] input_price：不是數字"),
    (UPSTREAM + MODEL.replace("output_price = 1.2\n", ""), "[model:m] output_price：必填"),
    # 快取價比輸入價高的話，預扣（按輸入價估）就不再是上限
    (VALID + "cached_input_price = 0.31\n", "[model:m] cached_input_price：不可高於 input_price"),
    (VALID + "cached_input_price = -0.1\n", "[model:m] cached_input_price：不可小於 0"),
    # 其他型別
    ("[site]\nmax_keys_per_user = many\n" + VALID, "[site] max_keys_per_user：必須是整數"),
    (VALID + "[token:USDT]\ncontract = 0x123\n", "[token:USDT] contract：合約地址格式錯誤"),
    # 邀請碼太短：失敗次數按 IP 計數，換 IP 就能繼續猜
    ("[site]\ninvite_code = short-code\n" + VALID, "[site] invite_code：至少 12"),
], ids=["typo-key", "typo-section", "default-section", "duplicate-key", "unknown-upstream", "bad-port",
        "bad-scheme", "zero-output", "negative-output", "negative-image", "bad-field-choice", "negative-price",
        "too-precise-price", "infinite-price", "text-price", "missing-price", "cached-above-input",
        "negative-cached", "text-int", "bad-contract", "short-invite"])
def test_mistakes_are_reported_with_location(tmp_path, text, expected):
    with pytest.raises(ConfigError) as exc:
        load_settings(write(tmp_path, text))
    assert expected in str(exc.value)


def upstream_with(extra: str) -> str:
    return UPSTREAM + extra + MODEL


def test_upstream_headers_auth_and_session_are_read(tmp_path):
    settings = load_settings(write(tmp_path, upstream_with(
        'anthropic_auth = bearer\nheaders = {"User-Agent": "my-relay/1.0", "X-Title": "a b; c=1"}\n'
        "session_header = x-opencode-session\n")))
    up = settings.upstreams["up"]
    assert up.anthropic_auth == "bearer"
    assert up.headers == {"User-Agent": "my-relay/1.0", "X-Title": "a b; c=1"}
    assert up.session_header == "x-opencode-session"
    # 不填 = 跟以前一樣
    up = load_settings(write(tmp_path, VALID)).upstreams["up"]
    assert (up.anthropic_auth, up.headers, up.session_header) == ("x-api-key", {}, "")


@pytest.mark.parametrize("extra, expected", [
    ("headers = User-Agent: x\n", "[upstream:up] headers：要寫成一行 JSON"),
    ('headers = ["User-Agent"]\n', "[upstream:up] headers：要寫成一行 JSON"),
    ('headers = {"X-Count": 1}\n', "[upstream:up] headers：要寫成一行 JSON"),
    ('headers = {"Bad Name": "x"}\n', "[upstream:up] headers：標頭名稱格式錯誤"),
    # 驗證標頭蓋掉的話，站方的上游 key 可能被送錯地方
    ('headers = {"authorization": "Bearer other"}\n', "[upstream:up] headers：authorization 由站方自己設定"),
    ('headers = {"X-API-Key": "x"}\n', "[upstream:up] headers：X-API-Key 由站方自己設定"),
    # 送出時才編碼失敗的話，預扣已經扣下去了，所以讀設定檔時就要擋
    ('headers = {"User-Agent": "中文"}\n', "[upstream:up] headers：標頭 User-Agent 的值只能是"),
    ('headers = {"User-Agent": "a\\r\\nX-Evil: 1"}\n', "[upstream:up] headers：標頭 User-Agent 的值只能是"),
    ("session_header = x session\n", "[upstream:up] session_header：標頭名稱格式錯誤"),
    ("session_header = Authorization\n", "[upstream:up] session_header：Authorization 由站方自己設定"),
    ('session_header = x-s\nheaders = {"X-S": "fixed"}\n', "[upstream:up] headers 裡不能再寫 x-s"),
    ("anthropic_auth = basic\n", "[upstream:up] anthropic_auth：只能是"),
], ids=["not-json", "json-list", "json-number", "bad-name", "auth-header", "api-key-header", "non-ascii",
        "crlf", "bad-session-name", "reserved-session", "session-in-headers", "bad-auth-style"])
def test_upstream_header_mistakes_are_reported(tmp_path, extra, expected):
    with pytest.raises(ConfigError) as exc:
        load_settings(write(tmp_path, upstream_with(extra)))
    assert expected in str(exc.value)


def test_missing_file_says_how_to_create_it(tmp_path):
    with pytest.raises(ConfigError, match="config.example.ini"):
        load_settings(tmp_path / "config.ini")


def test_non_utf8_file_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="UTF-8"):
        load_settings(write(tmp_path, "[site]\ninvite_code = 中文\n", "big5"))


SMTP = "[smtp]\nhost = smtp.example.com\nusername = relay\npassword = app-password\nfrom_address = relay@example.com\n"


def test_daily_limit_and_smtp_are_read(tmp_path):
    settings = load_settings(write(tmp_path, VALID))
    assert settings.daily_upstream_limit_micro is None and not settings.mail_enabled  # 沒填 = 不限制、不寄信
    settings = load_settings(write(tmp_path, "[site]\ndaily_upstream_limit_usd = 2.5\n"
                                             "public_url = https://relay.example.com\n" + SMTP + VALID))
    assert settings.daily_upstream_limit_micro == 2_500_000
    assert settings.mail_enabled
    assert (settings.smtp_host, settings.smtp_port, settings.smtp_security, settings.smtp_from) == (
        "smtp.example.com", 465, "ssl", "relay@example.com")


@pytest.mark.parametrize("text, expected", [
    ("[site]\ndaily_upstream_limit_usd = 0\n", "[site] daily_upstream_limit_usd：必須大於 0"),
    ("[site]\ndaily_upstream_limit_usd = abc\n", "[site] daily_upstream_limit_usd：不是數字"),
    ("[site]\ndaily_upstream_limit_usd = 0.0000001\n", "[site] daily_upstream_limit_usd：最多 6 位小數"),
    # 信裡的重設連結要有網址
    (SMTP, "[site] public_url：開了寄信就要填網站網址"),
    ("[site]\npublic_url = https://r.example\n[smtp]\nhost = smtp.example.com\n", "[smtp] from_address："),
    ("[site]\npublic_url = https://r.example\n" + SMTP + "security = tls\n", "[smtp] security：只能是"),
], ids=["zero-limit", "text-limit", "too-precise", "no-public-url", "no-from", "bad-security"])
def test_daily_limit_and_smtp_mistakes_are_reported(tmp_path, text, expected):
    with pytest.raises(ConfigError) as exc:
        load_settings(write(tmp_path, text + VALID))
    assert expected in str(exc.value)


def test_chain_id_defaults_known_custom_and_disabled(tmp_path):
    # 預設為 None；已知鏈名稱會解析出對應 chain_id
    default_s = load_settings(write(tmp_path, VALID))
    assert default_s.chain_id is None
    assert default_s.resolved_chain_id() == 97
    assert not default_s.chain_enabled

    # 停用鏈時即使使用自訂名稱、不填 chain_id 也能正常載入（不破壞無鏈模式）
    disabled_custom = load_settings(write(tmp_path, "[chain]\nname = custom-chain\n" + VALID))
    assert not disabled_custom.chain_enabled
    assert disabled_custom.chain_id is None
    assert disabled_custom.resolved_chain_id() is None

    # 已知鏈 bsc -> 56
    bsc = load_settings(write(
        tmp_path,
        "[chain]\nname = bsc\nrpc_url = https://rpc.example\nreceive_address = 0x" + "ab" * 20 + "\n"
        "[token:USDT]\ncontract = 0x" + "01" * 20 + "\n" + VALID,
    ))
    assert bsc.chain_id is None and bsc.resolved_chain_id() == 56 and bsc.chain_enabled

    # 啟用自訂鏈時明確提供 chain_id 即可通過
    custom = load_settings(write(
        tmp_path,
        "[chain]\nname = polygon\nchain_id = 137\nrpc_url = https://rpc.example\n"
        "receive_address = 0x" + "ab" * 20 + "\n[token:USDT]\ncontract = 0x" + "01" * 20 + "\n" + VALID,
    ))
    assert custom.chain_id == 137 and custom.resolved_chain_id() == 137 and custom.chain_enabled


@pytest.mark.parametrize("chain_extra, expected", [
    ("name = polygon\n", "[chain] chain_id：使用自訂鏈時必須填寫 chain_id"),
    ("name = bsc\nchain_id = 97\n", "[chain] chain_id：已知鏈 bsc 的 chain_id 應為 56"),
    ("name = bsc-testnet\nchain_id = 56\n", "[chain] chain_id：已知鏈 bsc-testnet 的 chain_id 應為 97"),
    ("chain_id = 0\n", "[chain] chain_id：必須大於 0"),
    ("chain_id = abc\n", "[chain] chain_id：必須是整數"),
], ids=["custom-missing-id", "bsc-mismatch", "testnet-mismatch", "zero-chain-id", "text-chain-id"])
def test_chain_id_mistakes_are_reported(tmp_path, chain_extra, expected):
    text = (
        "[chain]\n" + chain_extra +
        "rpc_url = https://rpc.example\nreceive_address = 0x" + "ab" * 20 + "\n"
        "[token:USDT]\ncontract = 0x" + "01" * 20 + "\n" + VALID
    )
    with pytest.raises(ConfigError) as exc:
        load_settings(write(tmp_path, text))
    assert expected in str(exc.value)
