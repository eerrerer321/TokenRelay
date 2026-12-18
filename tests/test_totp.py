"""兩步驟驗證（TOTP）：演算法、開啟／關閉、登入第二步、防重放、防暴力猜碼、重設密碼。"""

import asyncio
import base64
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select

from app import accounts, totp
from app.models import TotpRecoveryCode, User, UserTotp
from tests.conftest import auth

EMAIL, PASSWORD = "alice@example.com", "correct-horse-1"


def test_rfc6238_reference_vector():
    # RFC 6238 附錄 B：密鑰 "12345678901234567890"、時間 59 秒 → 94287082（取後 6 位）
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp.code_at(secret, 59 // 30) == "287082"
    assert totp.match_step(secret, "287082", now=59) == 1
    assert totp.match_step(secret, "287082", now=59 + 30) == 1  # 晚一個區間還算數
    assert totp.match_step(secret, "287082", now=59 + 90) is None  # 太晚就不行
    assert totp.match_step(secret, "28708", now=59) is None
    assert totp.match_step(secret, "abcdef", now=59) is None
    assert totp.match_step(secret, "２８７０８２", now=59) is None
    assert totp.match_step(secret, totp.code_at(secret, 0), now=0) == 0


def test_provisioning_uri_is_what_authenticator_apps_scan():
    uri = totp.provisioning_uri("ABCDEF", "a@example.com", "relay.example.com")
    parsed = urlparse(uri)
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("otpauth", "totp", "/relay.example.com:a@example.com")
    assert parse_qs(parsed.query) == {"secret": ["ABCDEF"], "issuer": ["relay.example.com"],
                                      "algorithm": ["SHA1"], "digits": ["6"], "period": ["30"]}


def code_for(secret: str, offset: int = 0) -> str:
    return totp.code_at(secret, totp.current_step() + offset)


def wrong_code_for(secret: str) -> str:
    # 000000 也可能是正確的動態碼。預留跨過一次 30 秒邊界的時間。
    nearby = {code_for(secret, i) for i in range(-totp.WINDOW, totp.WINDOW + 2)}
    return next(f"{n:06d}" for n in range(len(nearby) + 1) if f"{n:06d}" not in nearby)


async def enable_totp(h, token: str) -> tuple[str, list[str], str]:
    r = await h.client.post("/api/2fa/setup", json={"password": PASSWORD}, headers=auth(token))
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    used = code_for(secret)
    r = await h.client.post("/api/2fa/enable", json={"code": used}, headers=auth(token))
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"], used


async def login_first_step(h, password: str = PASSWORD) -> dict:
    r = await h.client.post("/api/login", json={"email": EMAIL, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


async def test_totp_is_off_until_the_user_confirms_a_code(h):
    token = await h.register_login()
    assert (await h.client.get("/api/2fa", headers=auth(token))).json() == {"enabled": False,
                                                                            "recovery_codes_left": 0}
    # 開啟前要再輸入一次密碼（登入 token 被偷也不能自己開）；錯了回 403，網頁不會把人登出
    r = await h.client.post("/api/2fa/setup", json={"password": "wrong-password"}, headers=auth(token))
    assert r.status_code == 403
    r = await h.client.post("/api/2fa/setup", json={"password": PASSWORD}, headers=auth(token))
    secret = r.json()["secret"]
    assert r.json()["otpauth_uri"].startswith("otpauth://totp/")
    # 只產生了 QR code、還沒確認：登入照舊，不會被半套設定鎖在門外
    assert "token" in await login_first_step(h)
    bad = await h.client.post("/api/2fa/enable", json={"code": wrong_code_for(secret)}, headers=auth(token))
    assert bad.status_code == 400
    r = await h.client.post("/api/2fa/enable", json={"code": code_for(secret)}, headers=auth(token))
    codes = r.json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    status = (await h.client.get("/api/2fa", headers=auth(token))).json()
    assert status == {"enabled": True, "recovery_codes_left": 10}  # 狀態 API 不回傳密鑰
    # 資料庫裡備用碼只有雜湊
    async with h.sm() as s:
        stored = set((await s.execute(select(TotpRecoveryCode.code_hash))).scalars())
    assert not stored & {totp.normalize_code(c) for c in codes}
    # 已開啟時不能直接重新產生（要先關閉，避免登入 token 被偷就能換成對方的手機）
    again = await h.client.post("/api/2fa/setup", json={"password": PASSWORD}, headers=auth(token))
    assert again.status_code == 409


async def test_login_needs_the_code_and_a_code_works_only_once(h):
    token = await h.register_login()
    secret, _, enable_code = await enable_totp(h, token)
    first = await login_first_step(h)
    assert first["mfa_required"] is True and "token" not in first
    wrong = await h.client.post("/api/login/2fa", json={"mfa_token": first["mfa_token"], "code": wrong_code_for(secret)})
    assert wrong.status_code == 400
    # 開啟時用過的那組碼（同一個 30 秒區間）不能再拿來登入：被旁人看到也不能重放
    reused = await h.client.post("/api/login/2fa", json={"mfa_token": first["mfa_token"], "code": enable_code})
    assert reused.status_code == 400
    ok = await h.client.post("/api/login/2fa", json={"mfa_token": first["mfa_token"],
                                                     "code": code_for(secret, 1)})
    assert ok.status_code == 200
    assert (await h.client.get("/api/me", headers=auth(ok.json()["token"]))).status_code == 200
    # 待驗證憑證用過就失效
    again = await h.client.post("/api/login/2fa", json={"mfa_token": first["mfa_token"],
                                                        "code": code_for(secret, 1)})
    assert again.status_code == 401
    # mfa- 憑證不能當成登入 token 用
    assert (await h.client.get("/api/me", headers=auth(first["mfa_token"]))).status_code == 401


async def test_recovery_code_logs_in_once(h):
    token = await h.register_login()
    _, codes, _ = await enable_totp(h, token)
    challenge = (await login_first_step(h))["mfa_token"]
    typed = " " + codes[0].upper().replace("-", "") + " "  # 抄寫時大小寫、空白、連字號不同也接受
    assert (await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": typed})).status_code == 200
    challenge = (await login_first_step(h))["mfa_token"]
    r = await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": codes[0]})
    assert r.status_code == 400
    assert (await h.client.get("/api/2fa", headers=auth(token))).json()["recovery_codes_left"] == 9


async def test_guessing_codes_is_locked_even_with_a_correct_code(h):
    token = await h.register_login()
    secret, _, _ = await enable_totp(h, token)
    challenge = (await login_first_step(h))["mfa_token"]
    wrong = {"mfa_token": challenge, "code": wrong_code_for(secret)}
    for _ in range(4):
        r = await h.client.post("/api/login/2fa", json=wrong)
        assert r.status_code == 400
    # 第 5 次猜錯：這張待驗證憑證作廢，要重新輸入密碼
    assert (await h.client.post("/api/login/2fa", json=wrong)).status_code == 400
    r = await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": code_for(secret, 1)})
    assert r.status_code in (401, 429)
    # 帳號已鎖：就算密碼、驗證碼都對，也要等時間過了才行（換 IP 也一樣，按 email 計數）
    r = await h.client.post("/api/login", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 429


async def test_challenge_expires_and_dies_when_password_changes(h, monkeypatch):
    token = await h.register_login()
    secret, _, _ = await enable_totp(h, token)
    challenge = (await login_first_step(h))["mfa_token"]
    real = accounts.time.monotonic
    monkeypatch.setattr(accounts.time, "monotonic", lambda: real() + accounts.MFA_TTL_SECONDS + 1)
    r = await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": code_for(secret, 1)})
    assert r.status_code == 401
    monkeypatch.setattr(accounts.time, "monotonic", real)

    challenge = (await login_first_step(h))["mfa_token"]
    async with h.sm.begin() as s:  # 密碼在輸入驗證碼之前被重設了
        user_totp = (await s.execute(select(UserTotp))).scalar_one()
        (await s.get(User, user_totp.user_id)).password_hash = "changed"
    r = await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": code_for(secret, 1)})
    assert r.status_code == 401


async def test_disable_needs_password_and_code(h):
    token = await h.register_login()
    secret, codes, _ = await enable_totp(h, token)
    body = {"password": PASSWORD, "code": wrong_code_for(secret)}
    assert (await h.client.post("/api/2fa/disable", json=body, headers=auth(token))).status_code == 400
    body = {"password": "wrong-password", "code": code_for(secret, 1)}
    assert (await h.client.post("/api/2fa/disable", json=body, headers=auth(token))).status_code == 403
    body = {"password": PASSWORD, "code": codes[3]}
    assert (await h.client.post("/api/2fa/disable", json=body, headers=auth(token))).status_code == 204
    assert "token" in await login_first_step(h)
    async with h.sm() as s:
        assert (await s.execute(select(UserTotp))).first() is None
        assert (await s.execute(select(TotpRecoveryCode))).first() is None


async def test_password_reset_also_needs_the_second_factor(h):
    token = await h.register_login()
    secret, _, _ = await enable_totp(h, token)
    async with h.sm.begin() as s:
        user_id = (await s.execute(select(UserTotp.user_id))).scalar_one()
        reset = accounts.create_password_reset(s, user_id)
    body = {"token": reset, "password": "brand-new-pass-1"}
    # 只有信箱裡的連結還不夠
    assert (await h.client.post("/api/password-reset", json=body)).status_code == 400
    assert (await h.client.post("/api/password-reset", json={**body, "code": wrong_code_for(secret)})).status_code == 400
    # 猜錯不會把連結用掉，輸入正確的驗證碼還是能重設
    ok = await h.client.post("/api/password-reset", json={**body, "code": code_for(secret, 1)})
    assert ok.status_code == 204
    first = await login_first_step(h, "brand-new-pass-1")
    assert first["mfa_required"] is True  # 重設密碼不會關掉兩步驟驗證


async def test_reset_expiring_while_queued_preserves_recovery_code(h, monkeypatch):
    token = await h.register_login()
    _, codes, _ = await enable_totp(h, token)
    async with h.sm.begin() as s:
        link = accounts.create_password_reset(s, await s.scalar(select(User.id)))
    # 初查時尚未過期，等帳號鎖後已超過期限。
    start = accounts.utcnow()
    times = iter([start])
    expired = start + accounts.RESET_TTL + timedelta(seconds=1)
    with monkeypatch.context() as patch:
        patch.setattr(accounts, "utcnow", lambda: next(times, expired))
        r = await h.client.post("/api/password-reset", json={
            "token": link, "password": "should-not-be-set", "code": codes[0],
        })
    assert r.status_code == 400
    assert (await h.client.get("/api/2fa", headers=auth(token))).json()["recovery_codes_left"] == 10
    ticket = (await login_first_step(h))["mfa_token"]
    r = await h.client.post("/api/login/2fa", json={"mfa_token": ticket, "code": codes[0]})
    assert r.status_code == 200


async def test_users_without_totp_reset_and_log_in_as_before(h):
    await h.register_login()
    async with h.sm.begin() as s:
        user_id = (await s.execute(select(User.id))).scalar_one()
        reset = accounts.create_password_reset(s, user_id)
    r = await h.client.post("/api/password-reset", json={"token": reset, "password": "brand-new-pass-1"})
    assert r.status_code == 204
    data = await login_first_step(h, "brand-new-pass-1")
    assert set(data) == {"token", "expires_at"}  # 沒開兩步驟驗證的人，登入回應跟以前一模一樣


async def test_setup_is_session_bound_and_expires(h):
    first = await h.register_login()
    second = (await login_first_step(h))["token"]
    setup = await h.client.post("/api/2fa/setup", json={"password": PASSWORD}, headers=auth(first))
    body = {"code": code_for(setup.json()["secret"])}
    assert (await h.client.post("/api/2fa/enable", json=body, headers=auth(second))).status_code == 409
    async with h.sm() as s:
        assert await s.scalar(select(UserTotp)) is None  # 未完成的密鑰不進備份
    pending = next(iter(h.app.state.totp_setups.values()))
    pending.expires_at = 0
    assert (await h.client.post("/api/2fa/enable", json=body, headers=auth(first))).status_code == 409
    assert "token" in await login_first_step(h)


async def test_setup_limits_errors_and_rejects_non_ascii_digits(h):
    token = await h.register_login()
    await h.client.post("/api/2fa/setup", json={"password": PASSWORD}, headers=auth(token))
    for _ in range(h.app.state.settings.login_max_failures):
        r = await h.client.post("/api/2fa/enable", json={"code": "１２３４５６"}, headers=auth(token))
        assert r.status_code == 400
    r = await h.client.post("/api/2fa/enable", json={"code": "123456"}, headers=auth(token))
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


async def test_factor_changes_revoke_other_sessions_and_old_reset_links_but_keep_api_keys(h):
    current, key = await h.user_with_key()
    old = (await login_first_step(h))["token"]
    secret, _, _ = await enable_totp(h, current)
    assert (await h.client.get("/api/me", headers=auth(old))).status_code == 401
    async with h.sm.begin() as s:
        reset = accounts.create_password_reset(s, await s.scalar(select(User.id)))
    challenge = (await login_first_step(h))["mfa_token"]
    assert (await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": "１２３４５６"})).status_code == 400
    body = {"password": PASSWORD, "code": code_for(secret, 1)}
    assert (await h.client.post("/api/2fa/disable", json=body, headers=auth(current))).status_code == 204
    assert (await h.client.get("/api/me", headers=auth(current))).status_code == 200
    assert (await h.client.get("/v1/models", headers=auth(key))).status_code == 200
    r = await h.client.post("/api/password-reset", json={"token": reset, "password": "brand-new-pass-1"})
    assert r.status_code == 400
    _, codes, _ = await enable_totp(h, current)
    r = await h.client.post("/api/login/2fa", json={"mfa_token": challenge, "code": codes[0]})
    assert r.status_code == 401
    assert (await h.client.get("/api/2fa", headers=auth(current))).json()["recovery_codes_left"] == 10


async def test_simultaneous_challenges_can_consume_a_recovery_code_only_once(h):
    token = await h.register_login()
    _, codes, _ = await enable_totp(h, token)
    tickets = [(await login_first_step(h))["mfa_token"] for _ in range(2)]
    results = await asyncio.gather(*(
        h.client.post("/api/login/2fa", json={"mfa_token": ticket, "code": codes[0]}) for ticket in tickets
    ))
    assert sorted(r.status_code for r in results) == [200, 400]
    assert (await h.client.get("/api/2fa", headers=auth(token))).json()["recovery_codes_left"] == 9


async def test_one_challenge_cannot_accept_two_distinct_codes(h):
    token = await h.register_login()
    _, codes, _ = await enable_totp(h, token)
    ticket = (await login_first_step(h))["mfa_token"]
    results = await asyncio.gather(*(
        h.client.post("/api/login/2fa", json={"mfa_token": ticket, "code": code}) for code in codes[:2]
    ))
    assert sorted(r.status_code for r in results) == [200, 401]
    assert (await h.client.get("/api/2fa", headers=auth(token))).json()["recovery_codes_left"] == 9


async def test_only_recent_challenges_survive_and_restart_invalidates_them(h):
    token = await h.register_login()
    _, codes, _ = await enable_totp(h, token)
    tickets = [(await login_first_step(h))["mfa_token"] for _ in range(accounts.MFA_MAX_PENDING + 1)]
    first = {"mfa_token": tickets[0], "code": codes[0]}
    assert (await h.client.post("/api/login/2fa", json=first)).status_code == 401
    newest = {"mfa_token": tickets[-1], "code": codes[0]}
    assert (await h.client.post("/api/login/2fa", json=newest)).status_code == 200
    await h.restart()
    old = {"mfa_token": tickets[-2], "code": codes[1]}
    assert (await h.client.post("/api/login/2fa", json=old)).status_code == 401
    assert (await h.client.get("/api/2fa", headers=auth(token))).json()["recovery_codes_left"] == 9
