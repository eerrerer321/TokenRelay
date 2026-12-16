"""帳號：註冊門檻、登入、API key 生命週期、越權存取。"""

import asyncio
import threading

import httpx
from sqlalchemy import select

from app import accounts
from app.models import PasswordReset, User, WebSession
from tests.conftest import INVITE, auth


async def test_register_requires_correct_invite_code(h):
    r = await h.client.post("/api/register", json={"email": "x@example.com", "password": "long-enough-pw",
                                                   "invite_code": "wrong"})
    assert r.status_code == 403

    h.app.state.settings.invite_code = ""  # 沒設定邀請碼 = 關閉註冊，連空字串都不能通過
    r = await h.client.post("/api/register", json={"email": "x@example.com", "password": "long-enough-pw",
                                                   "invite_code": ""})
    assert r.status_code == 403


async def test_register_validation_and_duplicate_email(h):
    r = await h.client.post("/api/register", json={"email": "x@example.com", "password": "short",
                                                   "invite_code": INVITE})
    assert r.status_code == 422
    await h.register_login("alice@example.com")
    r = await h.client.post("/api/register", json={"email": "ALICE@example.com", "password": "long-enough-pw",
                                                   "invite_code": INVITE})
    assert r.status_code == 409


async def test_login_wrong_password_and_unknown_user(h):
    await h.register_login("alice@example.com", "correct-horse-1")
    r = await h.client.post("/api/login", json={"email": "alice@example.com", "password": "wrong-password"})
    assert r.status_code == 401
    r = await h.client.post("/api/login", json={"email": "nobody@example.com", "password": "whatever-pw"})
    assert r.status_code == 401


async def test_api_key_and_session_token_are_not_interchangeable(h):
    await h.add_model()
    session_token, key = await h.user_with_key()
    assert (await h.client.get("/api/me", headers=auth(key))).status_code == 401
    assert (await h.client.get("/v1/models", headers=auth(session_token))).status_code == 401


async def test_key_list_never_shows_full_key(h):
    session_token, key = await h.user_with_key()
    r = await h.client.get("/api/keys", headers=auth(session_token))
    assert r.status_code == 200
    assert key not in r.text
    assert r.json()[0]["key_prefix"].startswith(key[:10])


async def test_revoked_key_is_rejected(h):
    await h.add_model()
    session_token, key = await h.user_with_key()
    assert (await h.client.get("/v1/models", headers=auth(key))).status_code == 200
    key_id = (await h.client.get("/api/keys", headers=auth(session_token))).json()[0]["id"]
    assert (await h.client.delete(f"/api/keys/{key_id}", headers=auth(session_token))).status_code == 204
    assert (await h.client.get("/v1/models", headers=auth(key))).status_code == 401


async def test_cannot_revoke_someone_elses_key(h):
    await h.add_model()
    alice_session, alice_key = await h.user_with_key("alice@example.com")
    bob_session = await h.register_login("bob@example.com")
    alice_key_id = (await h.client.get("/api/keys", headers=auth(alice_session))).json()[0]["id"]

    r = await h.client.delete(f"/api/keys/{alice_key_id}", headers=auth(bob_session))
    assert r.status_code == 404
    assert (await h.client.get("/v1/models", headers=auth(alice_key))).status_code == 200


async def test_logout_invalidates_session(h):
    session_token = await h.register_login()
    assert (await h.client.get("/api/me", headers=auth(session_token))).status_code == 200
    assert (await h.client.post("/api/logout", headers=auth(session_token))).status_code == 204
    assert (await h.client.get("/api/me", headers=auth(session_token))).status_code == 401


# ---------------------------------------------------------------- 一直猜密碼／邀請碼


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


async def login(client, email, password):
    return await client.post("/api/login", json={"email": email, "password": password})


async def test_password_guessing_is_locked_then_released(h):
    clock = FakeClock()
    h.app.state.login_guard.clock = clock
    await h.register_login("alice@example.com", "correct-horse-1")
    for _ in range(5):
        assert (await login(h.client, "alice@example.com", "guess-guess")).status_code == 401
    # 第 6 次就算猜對也擋：不然攻擊者看得出哪次猜對了
    r = await login(h.client, "alice@example.com", "correct-horse-1")
    assert r.status_code == 429
    assert "分鐘後再試" in r.json()["detail"] and int(r.headers["retry-after"]) == 15 * 60
    # 不存在的帳號一樣被擋，回應不能洩漏「這個 email 有沒有註冊」
    assert (await login(h.client, "nobody@example.com", "whatever-pw")).status_code == 429

    clock.now += 15 * 60 + 1
    assert (await login(h.client, "alice@example.com", "correct-horse-1")).status_code == 200


async def test_guessing_one_account_from_many_ips_is_locked(h):
    await h.register_login("alice@example.com", "correct-horse-1")
    for i in range(5):
        transport = httpx.ASGITransport(app=h.app, client=(f"10.0.0.{i}", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as other:
            assert (await login(other, "alice@example.com", "guess-guess")).status_code == 401
    # 換了 5 個 IP，但都在猜同一個 email → email 也會被鎖
    assert (await login(h.client, "alice@example.com", "correct-horse-1")).status_code == 429
    # 這些 IP 沒猜過的帳號、測試主機的 IP 都不受影響
    await h.register_login("bob@example.com", "correct-horse-2")


async def test_successful_login_clears_own_typos(h):
    await h.register_login("alice@example.com", "correct-horse-1")
    for _ in range(4):
        await login(h.client, "alice@example.com", "typo-typo")
    assert (await login(h.client, "alice@example.com", "correct-horse-1")).status_code == 200
    # 成功登入後重新計數，再打錯一次不會馬上被鎖（email 的計數歸零）
    transport = httpx.ASGITransport(app=h.app, client=("10.9.9.9", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as other:
        assert (await login(other, "alice@example.com", "typo-typo")).status_code == 401
        assert (await login(other, "alice@example.com", "correct-horse-1")).status_code == 200


async def test_invite_code_guessing_is_locked(h):
    for _ in range(5):
        r = await h.client.post("/api/register", json={"email": "x@example.com", "password": "long-enough-pw",
                                                       "invite_code": "guess"})
        assert r.status_code == 403
    r = await h.client.post("/api/register", json={"email": "x@example.com", "password": "long-enough-pw",
                                                   "invite_code": INVITE})
    assert r.status_code == 429


# ---------------------------------------------------------------- 忘記密碼（寄信）


def enable_mail(h) -> list:
    """開寄信，把真的 SMTP 換成記在清單裡。"""
    settings = h.app.state.settings
    settings.smtp_host, settings.smtp_from, settings.public_url = "smtp.test", "relay@example.com", "https://r.test/"
    sent = []
    h.app.state.send_mail = sent.append
    return sent


async def forgot(client, email: str):
    return await client.post("/api/password-forgot", json={"email": email})


async def test_forgot_password_mails_a_one_time_link(h):
    sent = enable_mail(h)
    old_session = await h.register_login("alice@example.com", "correct-horse-1")
    assert (await forgot(h.client, " Alice@Example.com ")).status_code == 204
    assert len(sent) == 1 and sent[0]["To"] == "alice@example.com" and sent[0]["From"] == "relay@example.com"
    body = sent[0].get_content()
    link = next(line for line in body.splitlines() if line.startswith("https://r.test/#reset/"))
    token = link.rsplit("/", 1)[1]
    r = await h.client.post("/api/password-reset", json={"token": token, "password": "brand-new-pass"})
    assert r.status_code == 204
    assert (await login(h.client, "alice@example.com", "brand-new-pass")).status_code == 200
    assert (await h.client.get("/api/me", headers=auth(old_session))).status_code == 401  # 舊登入失效
    # 同一封信的連結只能用一次
    r = await h.client.post("/api/password-reset", json={"token": token, "password": "another-pass-1"})
    assert r.status_code == 400


async def test_forgot_password_does_not_reveal_who_registered(h):
    sent = enable_mail(h)
    await h.register_login("alice@example.com")
    r1, r2 = await forgot(h.client, "alice@example.com"), await forgot(h.client, "nobody@example.com")
    assert (r1.status_code, r1.content) == (r2.status_code, r2.content) == (204, b"")
    assert [m["To"] for m in sent] == ["alice@example.com"]


async def test_forgot_password_cannot_be_used_to_flood_a_mailbox(h):
    sent = enable_mail(h)
    await h.register_login("alice@example.com")
    for _ in range(3):
        assert (await forgot(h.client, "alice@example.com")).status_code == 204
    assert (await forgot(h.client, "alice@example.com")).status_code == 429
    # 換 IP 也一樣：上限是跟著 email 走
    transport = httpx.ASGITransport(app=h.app, client=("10.9.9.9", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as other:
        assert (await forgot(other, "alice@example.com")).status_code == 429
    assert len(sent) == 3
    # 同一個 IP 換很多 email 也有上限
    for i in range(7):
        assert (await forgot(h.client, f"x{i}@example.com")).status_code == 204
    assert (await forgot(h.client, "y@example.com")).status_code == 429


async def test_forgot_password_mail_failure_is_logged_not_shown(h, caplog):
    enable_mail(h)
    await h.register_login("alice@example.com")

    def broken(_message):
        raise OSError("smtp down")

    h.app.state.send_mail = broken
    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    assert "寄重設密碼信失敗" in caplog.text


async def test_forgot_password_is_off_without_smtp(h):
    await h.register_login("alice@example.com")
    r = await forgot(h.client, "alice@example.com")
    assert r.status_code == 404 and "聯絡站長" in r.json()["detail"]


async def test_model_list_says_which_tools_can_use_each_model(h):
    """工具設定頁靠這兩個欄位決定 Codex（responses）和 Claude Code（messages）能選哪些模型。"""
    await h.add_model("full")  # 假上游 fake：三種格式都開
    await h.add_model("chat-only", upstream="plain")
    await h.add_model("embed", kind="embedding", output_price=None)
    token = await h.register_login()
    rows = {m["name"]: m for m in (await h.client.get("/api/models", headers=auth(token))).json()}
    assert {name: (m["responses"], m["messages"]) for name, m in rows.items()} == {
        "full": (True, True), "chat-only": (False, False), "embed": (False, False)}


# ---------------------------------------------------------------- 重設密碼作廢與併發安全


def mail_reset_token(message) -> str:
    link = next(line for line in message.get_content().splitlines() if line.startswith("https://r.test/#reset/"))
    return link.rsplit("/", 1)[1]


async def staff_reset_token(app, user_id: int) -> str:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000") as admin:
        r = await admin.post(f"/admin/api/users/{user_id}/reset-link", headers={"X-Admin-Request": "1"})
    assert r.status_code == 200, r.text
    return r.json()["link"].rsplit("/", 1)[1]


async def user_id_of(h, email: str) -> int:
    async with h.sm() as s:
        return (await s.execute(select(User.id).where(User.email == email))).scalar_one()


async def test_password_reset_invalidates_all_previous_links_for_account(h):
    sent = enable_mail(h)
    alice_session = await h.register_login("alice@example.com", "old-password-1")
    bob_session = await h.register_login("bob@example.com", "bob-password-1")
    alice_id = await user_id_of(h, "alice@example.com")

    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    staff_token_1 = await staff_reset_token(h.app, alice_id)
    assert (await forgot(h.client, "bob@example.com")).status_code == 204

    mail_token_1 = mail_reset_token(sent[0])
    mail_token_2 = mail_reset_token(sent[1])
    bob_token = mail_reset_token(sent[2])

    # 用寄信連結 1 重設成功後：所有先前發出的寄信連結與站長連結都必須失效
    r = await h.client.post("/api/password-reset", json={"token": mail_token_1, "password": "new-password-1"})
    assert r.status_code == 204
    assert (await h.client.get("/api/me", headers=auth(alice_session))).status_code == 401

    for idx, stale_token in enumerate((mail_token_1, mail_token_2, staff_token_1)):
        transport = httpx.ASGITransport(app=h.app, client=(f"10.0.0.{idx + 1}", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as other:
            res = await other.post("/api/password-reset", json={"token": stale_token, "password": "x" * 12})
            assert res.status_code == 400

    async with h.sm() as s:
        unused = (await s.execute(
            select(PasswordReset.id).where(PasswordReset.user_id == alice_id, PasswordReset.used_at.is_(None))
        )).all()
        assert unused == []

    # 不能影響其他使用者的重設連結
    assert (await h.client.post("/api/password-reset", json={"token": bob_token, "password": "bob-new-pass-1"})).status_code == 204
    assert (await h.client.get("/api/me", headers=auth(bob_session))).status_code == 401

    # 反向驗證：用站長連結重設成功，也會作廢先前發出的寄信連結
    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    mail_token_3 = mail_reset_token(sent[3])
    staff_token_2 = await staff_reset_token(h.app, alice_id)
    assert (await h.client.post("/api/password-reset", json={"token": staff_token_2, "password": "new-password-2"})).status_code == 204
    assert (await h.client.post("/api/password-reset", json={"token": mail_token_3, "password": "x" * 12})).status_code == 400
    assert (await login(h.client, "alice@example.com", "new-password-2")).status_code == 200


async def test_concurrent_resets_with_different_tokens_allow_only_one(h):
    sent = enable_mail(h)
    old_session = await h.register_login("alice@example.com", "old-password-1")
    alice_id = await user_id_of(h, "alice@example.com")
    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    mail_token = mail_reset_token(sent[0])
    staff_token = await staff_reset_token(h.app, alice_id)

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app, client=("10.0.1.1", 1234)), base_url="http://test") as c1,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app, client=("10.0.1.2", 1234)), base_url="http://test") as c2,
    ):
        r1, r2 = await asyncio.gather(
            c1.post("/api/password-reset", json={"token": mail_token, "password": "winner-mail-pw"}),
            c2.post("/api/password-reset", json={"token": staff_token, "password": "winner-staff-pw"}),
        )

    assert sorted([r1.status_code, r2.status_code]) == [204, 400]
    assert (await h.client.get("/api/me", headers=auth(old_session))).status_code == 401
    winning_pw = "winner-mail-pw" if r1.status_code == 204 else "winner-staff-pw"
    losing_pw = "winner-staff-pw" if r1.status_code == 204 else "winner-mail-pw"
    assert (await login(h.client, "alice@example.com", winning_pw)).status_code == 200
    assert (await login(h.client, "alice@example.com", losing_pw)).status_code == 401
    async with h.sm() as s:
        unused = (await s.execute(
            select(PasswordReset.id).where(PasswordReset.user_id == alice_id, PasswordReset.used_at.is_(None))
        )).all()
        assert unused == []


async def test_concurrent_resets_with_same_token_allow_only_one(h):
    sent = enable_mail(h)
    old_session = await h.register_login("alice@example.com", "old-password-1")
    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    mail_token = mail_reset_token(sent[0])

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app, client=("10.0.2.1", 1234)), base_url="http://test") as c1,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app, client=("10.0.2.2", 1234)), base_url="http://test") as c2,
    ):
        r1, r2 = await asyncio.gather(
            c1.post("/api/password-reset", json={"token": mail_token, "password": "new-password-1"}),
            c2.post("/api/password-reset", json={"token": mail_token, "password": "new-password-2"}),
        )

    assert sorted([r1.status_code, r2.status_code]) == [204, 400]
    assert (await h.client.get("/api/me", headers=auth(old_session))).status_code == 401


async def test_login_verified_with_old_hash_cannot_create_session_after_concurrent_reset(h, monkeypatch):
    sent = enable_mail(h)
    old_session = await h.register_login("alice@example.com", "old-password-1")
    assert (await h.client.post("/api/logout", headers=auth(old_session))).status_code == 204
    alice_id = await user_id_of(h, "alice@example.com")
    assert (await forgot(h.client, "alice@example.com")).status_code == 204
    mail_token = mail_reset_token(sent[0])

    verify_started = threading.Event()
    reset_done = threading.Event()
    real_verify = accounts.verify_password

    def paused_verify(password: str, stored: str) -> bool:
        ok = real_verify(password, stored)
        if password == "old-password-1":
            verify_started.set()
            assert reset_done.wait(timeout=5)
        return ok

    monkeypatch.setattr(accounts, "verify_password", paused_verify)

    login_task = asyncio.create_task(login(h.client, "alice@example.com", "old-password-1"))
    try:
        for _ in range(500):
            if verify_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert verify_started.is_set()

        r_reset = await h.client.post("/api/password-reset", json={"token": mail_token, "password": "new-password-2"})
        assert r_reset.status_code == 204
    finally:
        reset_done.set()

    r_login = await login_task
    assert r_login.status_code == 401
    assert "token" not in r_login.json()

    async with h.sm() as s:
        sessions = (await s.execute(select(WebSession.id).where(WebSession.user_id == alice_id))).all()
        assert sessions == []

    r_new = await login(h.client, "alice@example.com", "new-password-2")
    assert r_new.status_code == 200
    assert (await h.client.get("/api/me", headers=auth(r_new.json()["token"]))).status_code == 200
