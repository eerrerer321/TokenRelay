"""帳號 API：註冊、登入、API key 管理、用量與帳本查詢。

網頁登入用 sess- 開頭的 token；轉發 API 用 sk- 開頭的 key。兩者分開，
key 外洩頂多被拿去用額度，不能拿來登入帳號、建新 key 或看紀錄。
"""

import hmac
import logging
import math
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlparse

import anyio
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from app import referrals, totp
from app.billing import format_usd
from app.config import EMAIL_RE
from app.mailer import reset_message
from app.db import taiwan_month_start, utcnow
from app.models import (
    ApiKey,
    Ledger,
    PasswordReset,
    Referral,
    ReferralCommission,
    TotpRecoveryCode,
    UsageLog,
    User,
    UserTotp,
    WebSession,
)
from app.security import (
    DUMMY_PASSWORD_HASH,
    hash_password,
    new_api_key,
    new_session_token,
    sha256_hex,
    verify_password,
)

log = logging.getLogger("accounts")
router = APIRouter(prefix="/api", tags=["帳號"])
_bearer = HTTPBearer(auto_error=False, description="登入後拿到的 sess- token")


def iso_utc(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") + "Z" if value else None


def client_ip(request: Request) -> str:
    # 放在 Caddy／nginx 後面時，uvicorn 預設只相信本機代理送來的 X-Forwarded-For，這裡拿到的就是真實 IP
    return request.client.host if request.client else "unknown"


def check_not_locked(request: Request, *keys: str, reason: str = "失敗太多次") -> None:
    wait = request.app.state.login_guard.retry_after(*keys)
    if wait:
        raise HTTPException(429, f"{reason}，請 {math.ceil(wait / 60)} 分鐘後再試",
                            headers={"Retry-After": str(wait)})


async def current_user(request: Request, cred: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> User:
    token = cred.credentials if cred else ""
    if not token.startswith("sess-"):
        raise HTTPException(401, "請先登入（Authorization: Bearer sess-...）")
    request.state.session_hash = sha256_hex(token)
    async with request.app.state.sessionmaker() as session:
        user = (
            await session.execute(
                select(User)
                .join(WebSession, WebSession.user_id == User.id)
                .where(WebSession.token_hash == request.state.session_hash, WebSession.expires_at > utcnow())
            )
        ).scalar_one_or_none()
    if user is None:
        raise HTTPException(401, "登入已失效，請重新登入")
    return user


async def lock_active_session(session, request: Request, user: User) -> None:
    """和密碼重設、其他裝置變更 2FA 排隊。取得帳號鎖後再驗一次，避免等待期間登入已被撤銷。"""
    await session.execute(select(User.id).where(User.id == user.id).with_for_update())
    active = await session.scalar(select(WebSession.id).where(
        WebSession.user_id == user.id, WebSession.token_hash == request.state.session_hash,
        WebSession.expires_at > utcnow(),
    ).with_for_update())
    if active is None:
        raise HTTPException(401, "登入已失效，請重新登入")


async def invalidate_access(session, user_id: int, *, keep_session: str | None = None) -> None:
    """在帳號鎖內作廢舊重設連結與登入。本人開關 2FA 時保留操作中的登入。"""
    await session.execute(
        update(PasswordReset).where(PasswordReset.user_id == user_id, PasswordReset.used_at.is_(None))
        .values(used_at=utcnow())
    )
    revoke = delete(WebSession).where(WebSession.user_id == user_id)
    if keep_session is not None:
        revoke = revoke.where(WebSession.token_hash != keep_session)
    await session.execute(revoke)


class RegisterIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=10, max_length=128)
    invite_code: str = Field(default="", max_length=128)  # 選填；有填就必須正確


class InviterIn(BaseModel):
    invite_code: str = Field(min_length=1, max_length=128)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)


class KeyCreateIn(BaseModel):
    name: str = Field(default="default", min_length=1, max_length=64)


@router.post("/register", status_code=201)
async def register(body: RegisterIn, request: Request):
    settings = request.app.state.settings
    sm = request.app.state.sessionmaker
    ip_key = f"ip:{client_ip(request)}"
    check_not_locked(request, ip_key)  # 擋一直猜邀請碼
    raw_code = body.invite_code.strip()

    def reject_code():
        request.app.state.login_guard.record_failure(ip_key)
        raise HTTPException(403, "邀請碼錯誤，或註冊未開放")

    if not settings.invite_code:  # 留空 = 關閉註冊，有沒有填邀請碼都不行
        reject_code()
    site_code = hmac.compare_digest(raw_code.encode(), settings.invite_code.encode())
    inviter_id = None
    if raw_code and not site_code:
        # 先擋無效碼，避免白做昂貴的密碼雜湊；站長碼保留原本的大小寫規則。
        if referrals.normalize_code(raw_code) == referrals.normalize_code(settings.invite_code):
            reject_code()
        async with sm() as session:
            inviter_id = await referrals.code_owner(session, raw_code)
        if inviter_id is None:
            reject_code()
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "email 格式錯誤")
    if not raw_code:
        # 不用邀請碼就能註冊：改以 IP 限制次數，擋大量開帳號和試探哪些 email 註冊過
        signup_key = f"signup:{ip_key}"
        check_not_locked(request, signup_key, reason="註冊太多次")
        request.app.state.login_guard.record_failure(signup_key)
    password_hash = await anyio.to_thread.run_sync(hash_password, body.password)
    try:
        async with sm.begin() as session:
            if inviter_id is not None and await referrals.code_owner(session, raw_code) != inviter_id:
                reject_code()  # 密碼雜湊期間可能停用，與建立帳號同交易確認
            user = User(email=email, password_hash=password_hash)
            session.add(user)
            await session.flush()
            user_id = user.id
            if inviter_id is not None:
                await referrals.attach(session, user_id, inviter_id)
            elif raw_code:
                await referrals.attach_site(session, user_id)
            await referrals.ensure_code(session, user_id, reserved=settings.invite_code)
    except IntegrityError:
        raise HTTPException(409, "這個 email 已經註冊過") from None
    return {"id": user_id, "email": email}


@router.post("/login")
async def login(body: LoginIn, request: Request):
    sm = request.app.state.sessionmaker
    guard = request.app.state.login_guard
    email = body.email.strip().lower()
    keys = (f"ip:{client_ip(request)}", f"email:{email}")
    # 不管帳號存不存在都一樣計數，回應才不會洩漏「這個 email 有沒有註冊」
    check_not_locked(request, *keys)
    async with sm() as session:
        row = (await session.execute(select(User.id, User.password_hash).where(User.email == email))).first()
    stored = row.password_hash if row else DUMMY_PASSWORD_HASH
    ok = await anyio.to_thread.run_sync(verify_password, body.password, stored)
    if row is None or not ok:
        guard.record_failure(*keys)
        raise HTTPException(401, "email 或密碼錯誤")
    token = new_session_token()
    expires_at = utcnow() + timedelta(hours=request.app.state.settings.session_ttl_hours)
    async with sm.begin() as session:
        # 用 FOR SHARE 鎖住使用者列直到建好 session：若同時有重設密碼（FOR UPDATE）正在改密碼，
        # 兩邊會排隊；重設先提交時，這裡會讀到新雜湊並拒絕用舊密碼建立 session。
        current_hash = (await session.execute(
            select(User.password_hash).where(User.id == row.id).with_for_update(read=True)
        )).scalar_one_or_none()
        if current_hash is None or not hmac.compare_digest(current_hash, stored):
            guard.record_failure(*keys)
            raise HTTPException(401, "email 或密碼錯誤")
        enabled_at = await session.scalar(select(UserTotp.enabled_at).where(UserTotp.user_id == row.id))
        if enabled_at is None:
            session.add(WebSession(user_id=row.id, token_hash=sha256_hex(token), expires_at=expires_at))
    if enabled_at is not None:
        # 密碼對了，但這個帳號開了兩步驟驗證：先發一張短效的「待驗證」憑證，輸入驗證碼後才給登入 token。
        # 密碼失敗次數先不清，等驗證碼也通過才算本人登入成功。
        return start_mfa_challenge(request.app.state, row.id, stored, email, enabled_at)
    guard.reset(keys[1])  # 本人登入成功，之前打錯的次數不再累計；IP 的不清（攻擊者可以用自己的帳號登入來洗掉）
    return {"token": token, "expires_at": iso_utc(expires_at)}


# ---------------------------------------------------------------- 兩步驟驗證（TOTP）

MFA_TTL_SECONDS = 300  # 密碼對了之後，5 分鐘內要輸入驗證碼
MFA_MAX_ATTEMPTS = 5  # 同一張待驗證憑證最多猜 5 次，之後要重新輸入密碼
MFA_MAX_PENDING = 5  # 每個帳號只保留最近幾次登入，允許不同裝置同時操作


@dataclass
class TotpSetup:
    session_hash: str
    secret: str
    expires_at: float


@dataclass
class MfaChallenge:
    """密碼已通過、等待驗證碼的登入。存在記憶體（同 LoginGuard，單一程序；重啟後重新輸入密碼即可）。"""

    user_id: int
    password_hash: str  # 送出驗證碼時再比一次：中間改過密碼的話，這張憑證就失效
    email: str
    enabled_at: datetime  # 重新綁定後，舊憑證不能搭配新的驗證碼
    expires_at: float
    attempts: int = 0


def start_mfa_challenge(state, user_id: int, password_hash: str, email: str, enabled_at: datetime) -> dict:
    challenges: dict[str, MfaChallenge] = state.mfa_challenges
    now = time.monotonic()
    for key in [k for k, c in challenges.items() if c.expires_at <= now]:
        del challenges[key]
    previous = [k for k, c in challenges.items() if c.user_id == user_id]
    if len(previous) >= MFA_MAX_PENDING:
        del challenges[previous[0]]
    token = "mfa-" + secrets.token_urlsafe(32)
    challenges[sha256_hex(token)] = MfaChallenge(user_id, password_hash, email, enabled_at, now + MFA_TTL_SECONDS)
    return {"mfa_required": True, "mfa_token": token, "expires_in": MFA_TTL_SECONDS}


async def totp_enabled(session, user_id: int) -> bool:
    return (await session.execute(
        select(UserTotp.user_id).where(UserTotp.user_id == user_id, UserTotp.enabled_at.is_not(None))
    )).first() is not None


async def consume_second_factor(session, user_id: int, code: str) -> bool:
    """App 上的 6 位數驗證碼或一組備用碼，正確就「用掉」：同一組不能用第二次。要在呼叫端的交易裡執行。"""
    code = totp.normalize_code(code)
    if totp.is_totp_code(code):
        secret = (await session.execute(
            select(UserTotp.secret).where(UserTotp.user_id == user_id, UserTotp.enabled_at.is_not(None))
        )).scalar_one_or_none()
        step = totp.match_step(secret, code) if secret else None
        if step is None:
            return False
        # 條件式 UPDATE：只有比上次用過的區間新才算數，兩個請求同時拿同一組碼也只有一個會成功
        return (await session.execute(
            update(UserTotp)
            .where(UserTotp.user_id == user_id, UserTotp.last_step < step)
            .values(last_step=step)
            .execution_options(synchronize_session=False)
        )).rowcount == 1
    if not code:
        return False
    return (await session.execute(
        update(TotpRecoveryCode)
        .where(TotpRecoveryCode.user_id == user_id, TotpRecoveryCode.code_hash == sha256_hex(code),
               TotpRecoveryCode.used_at.is_(None))
        .values(used_at=utcnow())
        .execution_options(synchronize_session=False)
    )).rowcount == 1


class LoginCodeIn(BaseModel):
    mfa_token: str = Field(max_length=128)
    code: str = Field(max_length=32)


@router.post("/login/2fa")
async def login_second_factor(body: LoginCodeIn, request: Request):
    """登入第二步：輸入 App 上的驗證碼（或備用碼），換成真正的登入 token。"""
    state = request.app.state
    guard = state.login_guard
    ip_key = f"ip:{client_ip(request)}"
    check_not_locked(request, ip_key)
    challenge_key = sha256_hex(body.mfa_token)
    challenge = state.mfa_challenges.get(challenge_key)
    if challenge is None or challenge.expires_at <= time.monotonic():
        guard.record_failure(ip_key)
        raise HTTPException(401, "驗證已逾時，請重新輸入密碼登入")
    email_key = f"email:{challenge.email}"
    check_not_locked(request, ip_key, email_key)
    token = new_session_token()
    expires_at = utcnow() + timedelta(hours=state.settings.session_ttl_hours)
    async with state.sessionmaker.begin() as session:
        current_hash = (await session.execute(
            select(User.password_hash).where(User.id == challenge.user_id).with_for_update()
        )).scalar_one_or_none()
        # 同帳號的不同憑證也要排隊，避免並行請求都通過前面的次數檢查。
        check_not_locked(request, ip_key, email_key)
        if (state.mfa_challenges.get(challenge_key) is not challenge
                or challenge.expires_at <= time.monotonic()):
            raise HTTPException(401, "驗證已逾時，請重新輸入密碼登入")
        if current_hash is None or not hmac.compare_digest(current_hash, challenge.password_hash):
            state.mfa_challenges.pop(challenge_key, None)
            raise HTTPException(401, "密碼已經變更，請重新登入")
        enabled_at = await session.scalar(select(UserTotp.enabled_at).where(UserTotp.user_id == challenge.user_id))
        if enabled_at != challenge.enabled_at:
            state.mfa_challenges.pop(challenge_key, None)
            raise HTTPException(401, "兩步驟驗證設定已變更，請重新登入")
        if not await consume_second_factor(session, challenge.user_id, body.code):
            guard.record_failure(ip_key, email_key)
            challenge.attempts += 1
            if challenge.attempts >= MFA_MAX_ATTEMPTS:
                state.mfa_challenges.pop(challenge_key, None)
            raise HTTPException(400, "驗證碼錯誤或已經用過")
        state.mfa_challenges.pop(challenge_key, None)
        session.add(WebSession(user_id=challenge.user_id, token_hash=sha256_hex(token), expires_at=expires_at))
    guard.reset(email_key)
    return {"token": token, "expires_at": iso_utc(expires_at)}


def totp_issuer(settings) -> str:
    """App 裡顯示的網站名稱：有填 public_url 就用網域。"""
    return urlparse(settings.public_url).hostname or "AI模型轉發站"


class PasswordConfirmIn(BaseModel):
    password: str = Field(max_length=128)


class TotpCodeIn(BaseModel):
    code: str = Field(max_length=32)


class TotpDisableIn(BaseModel):
    password: str = Field(max_length=128)
    code: str = Field(max_length=32)


async def confirm_password(request: Request, user: User, password: str) -> None:
    """開關兩步驟驗證前再輸入一次密碼：登入 token 被偷時，對方不能自己開或關。

    密碼錯回 403 而不是 401：網頁收到 401 會當作登入過期，直接把人登出。
    """
    keys = (f"ip:{client_ip(request)}", f"email:{user.email}")
    check_not_locked(request, *keys)
    if not await anyio.to_thread.run_sync(verify_password, password, user.password_hash):
        request.app.state.login_guard.record_failure(*keys)
        raise HTTPException(403, "密碼錯誤")


@router.get("/2fa")
async def totp_status(request: Request, user: User = Depends(current_user)):
    async with request.app.state.sessionmaker() as session:
        enabled = await totp_enabled(session, user.id)
        left = (await session.execute(
            select(func.count()).select_from(TotpRecoveryCode)
            .where(TotpRecoveryCode.user_id == user.id, TotpRecoveryCode.used_at.is_(None))
        )).scalar_one() if enabled else 0
    return {"enabled": enabled, "recovery_codes_left": left}


@router.post("/2fa/setup")
async def totp_setup(body: PasswordConfirmIn, request: Request, user: User = Depends(current_user)):
    """產生新的密鑰（給 App 掃的 QR code）。要再用 /2fa/enable 輸入一組驗證碼確認後才會生效。"""
    await confirm_password(request, user, body.password)
    secret = totp.new_secret()
    async with request.app.state.sessionmaker.begin() as session:
        await lock_active_session(session, request, user)
        if await totp_enabled(session, user.id):
            raise HTTPException(409, "已經開啟兩步驟驗證；要換手機請先關閉再重新設定")
        # 新設定只保留最後一次。未確認的密鑰不寫入帳本或備份。
        setups = request.app.state.totp_setups
        now = time.monotonic()
        for uid in [uid for uid, pending in setups.items() if pending.expires_at <= now]:
            del setups[uid]
        setups[user.id] = TotpSetup(request.state.session_hash, secret, now + MFA_TTL_SECONDS)
    return {"secret": secret,
            "otpauth_uri": totp.provisioning_uri(secret, user.email, totp_issuer(request.app.state.settings))}


@router.post("/2fa/enable")
async def totp_enable(body: TotpCodeIn, request: Request, user: User = Depends(current_user)):
    """輸入 App 上的第一組驗證碼，確認手機設定正確後才正式開啟，並發 10 組備用碼（只顯示這一次）。"""
    keys = (f"ip:{client_ip(request)}", f"email:{user.email}")
    async with request.app.state.sessionmaker.begin() as session:
        await lock_active_session(session, request, user)
        check_not_locked(request, *keys)
        if await totp_enabled(session, user.id):
            raise HTTPException(409, "已經開啟兩步驟驗證")
        pending = request.app.state.totp_setups.get(user.id)
        if (pending is None or pending.expires_at <= time.monotonic()
                or pending.session_hash != request.state.session_hash):
            raise HTTPException(409, "設定已過期或不屬於這次登入，請重新產生 QR code")
        step = totp.match_step(pending.secret, totp.normalize_code(body.code))
        if step is None:
            request.app.state.login_guard.record_failure(*keys)
            raise HTTPException(400, "驗證碼不對：請確認手機時間正確，輸入 App 上目前顯示的 6 位數")
        # 相容舊版留在資料庫的未完成設定，絕不沿用其密鑰。
        await session.execute(delete(UserTotp).where(UserTotp.user_id == user.id, UserTotp.enabled_at.is_(None)))
        session.add(UserTotp(user_id=user.id, secret=pending.secret, enabled_at=utcnow(), last_step=step))
        codes = totp.new_recovery_codes()
        await session.execute(delete(TotpRecoveryCode).where(TotpRecoveryCode.user_id == user.id))
        session.add_all(TotpRecoveryCode(user_id=user.id, code_hash=sha256_hex(totp.normalize_code(c)))
                        for c in codes)
        await invalidate_access(session, user.id, keep_session=request.state.session_hash)
        request.app.state.totp_setups.pop(user.id, None)
    return {"recovery_codes": codes, "note": "備用碼只顯示這一次，每組只能用一次。手機遺失時用它登入"}


@router.post("/2fa/disable", status_code=204)
async def totp_disable(body: TotpDisableIn, request: Request, user: User = Depends(current_user)):
    """關閉兩步驟驗證：要密碼，加上一組驗證碼或備用碼。"""
    await confirm_password(request, user, body.password)
    async with request.app.state.sessionmaker.begin() as session:
        await lock_active_session(session, request, user)
        check_not_locked(request, f"ip:{client_ip(request)}", f"email:{user.email}")
        if not await totp_enabled(session, user.id):
            raise HTTPException(409, "沒有開啟兩步驟驗證")
        if not await consume_second_factor(session, user.id, body.code):
            request.app.state.login_guard.record_failure(f"ip:{client_ip(request)}", f"email:{user.email}")
            raise HTTPException(400, "驗證碼錯誤或已經用過")
        await remove_totp(session, user.id, keep_session=request.state.session_hash)


async def remove_totp(session, user_id: int, *, keep_session: str | None = None) -> None:
    """刪掉密鑰與備用碼（使用者自己關閉，或站長幫遺失手機的人解除）。"""
    await session.execute(delete(TotpRecoveryCode).where(TotpRecoveryCode.user_id == user_id))
    await session.execute(delete(UserTotp).where(UserTotp.user_id == user_id))
    await invalidate_access(session, user_id, keep_session=keep_session)


class PasswordResetIn(BaseModel):
    token: str = Field(max_length=128)
    password: str = Field(min_length=10, max_length=128)
    code: str = Field(default="", max_length=32)  # 有開兩步驟驗證才需要：驗證碼或備用碼


class PasswordForgotIn(BaseModel):
    email: str = Field(max_length=254)


RESET_TTL = timedelta(minutes=30)
# 忘記密碼一小時內的申請次數上限：防止有人拿網站的寄信功能轟炸別人的信箱
FORGOT_WINDOW_SECONDS = 3600
FORGOT_PER_EMAIL = 3
FORGOT_PER_IP = 10


def create_password_reset(session, user_id: int) -> str:
    """一次性的重設密碼 token，RESET_TTL 內有效。資料庫只存雜湊；要在呼叫端的交易裡執行。"""
    token = secrets.token_urlsafe(32)
    session.add(PasswordReset(user_id=user_id, token_hash=sha256_hex(token), expires_at=utcnow() + RESET_TTL))
    return token


def reset_link(settings, token: str) -> str:
    """token 放在網址的 # 後面：瀏覽器不會把它送到伺服器的紀錄裡。"""
    return f"{settings.public_url.rstrip('/')}/#reset/{token}"


async def _send_reset_mail(state, user_id: int, to: str, link: str) -> None:
    message = reset_message(state.settings, to, link, int(RESET_TTL.total_seconds() // 60))
    try:
        await anyio.to_thread.run_sync(state.send_mail, message)
    except Exception:  # 寄信失敗不影響網站其他功能；記下來讓站長查（例如 SMTP 密碼錯）
        log.error("寄重設密碼信失敗（user %s）", user_id)


@router.post("/password-forgot", status_code=204)
async def forgot_password(body: PasswordForgotIn, request: Request, background: BackgroundTasks):
    """寄重設密碼連結到這個 email。

    不管 email 有沒有註冊，回應都一樣（204），而且信是回應送出後才在背景寄：不能拿來查誰在這裡註冊過。
    """
    state = request.app.state
    if not state.settings.mail_enabled:
        raise HTTPException(404, "這個網站沒有開放寄信重設密碼，請聯絡站長")
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "email 格式錯誤")
    ip_key, email_key = f"ip:{client_ip(request)}", f"email:{email}"
    wait = max(state.forgot_ip_guard.retry_after(ip_key), state.forgot_email_guard.retry_after(email_key))
    if wait:
        raise HTTPException(429, f"申請太多次，請 {math.ceil(wait / 60)} 分鐘後再試",
                            headers={"Retry-After": str(wait)})
    state.forgot_ip_guard.record_failure(ip_key)
    state.forgot_email_guard.record_failure(email_key)
    async with state.sessionmaker.begin() as session:
        user_id = (await session.execute(
            select(User.id).where(User.email == email).with_for_update()
        )).scalar_one_or_none()
        if user_id is None:
            return
        token = create_password_reset(session, user_id)
    background.add_task(_send_reset_mail, state, user_id, email, reset_link(state.settings, token))


@router.post("/password-reset", status_code=204)
async def reset_password(body: PasswordResetIn, request: Request):
    """用重設連結（寄到信箱的，或站長給的）設定新密碼。成功後這個帳號所有登入狀態與先前發出的重設連結都會失效。"""
    guard = request.app.state.login_guard
    ip_key = f"ip:{client_ip(request)}"
    check_not_locked(request, ip_key)  # 擋一直猜連結
    password_hash = await anyio.to_thread.run_sync(hash_password, body.password)
    token_hash = sha256_hex(body.token)
    async with request.app.state.sessionmaker.begin() as session:
        row = (await session.execute(
            select(PasswordReset.id, PasswordReset.user_id)
            .where(PasswordReset.token_hash == token_hash, PasswordReset.used_at.is_(None),
                   PasswordReset.expires_at > utcnow())
        )).first()
        if row is None:
            guard.record_failure(ip_key)
            raise HTTPException(400, "連結無效、已經用過或已過期，請重新申請")
        # 先鎖住使用者這列，再檢查並消費 token、作廢同帳號其他所有重設連結：
        # 兩個不同 token 同時送出時會依序排隊，不會在 PostgreSQL 上因為鎖定順序相反造成死結。
        email = (await session.execute(
            select(User.email).where(User.id == row.user_id).with_for_update()
        )).scalar_one_or_none()
        # 排隊時連結可能過期或被作廢。取得帳號鎖後重新讀取時間，先核對連結再檢查第二步。
        now = utcnow()
        used = email is not None and (await session.execute(
            update(PasswordReset)
            .where(PasswordReset.id == row.id, PasswordReset.used_at.is_(None), PasswordReset.expires_at > now)
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )).rowcount == 1
        if not used:
            guard.record_failure(ip_key)
            raise HTTPException(400, "連結無效、已經用過或已過期，請重新申請")
        if await totp_enabled(session, row.user_id):
            # 第二步失敗時整筆交易回滾，連結仍可用。錯誤次數照帳號計算。
            check_not_locked(request, ip_key, f"email:{email}")
            if not await consume_second_factor(session, row.user_id, body.code):
                guard.record_failure(ip_key, f"email:{email}")
                raise HTTPException(400, "這個帳號開了兩步驟驗證：請輸入 App 上的 6 位數驗證碼或一組備用碼")
        await invalidate_access(session, row.user_id)
        request.app.state.totp_setups.pop(row.user_id, None)
        await session.execute(
            update(User)
            .where(User.id == row.user_id)
            .values(password_hash=password_hash)
            .execution_options(synchronize_session=False)
        )
    guard.reset(f"email:{email}")  # 被別人故意打錯而鎖住的帳號，重設後就能馬上登入


@router.post("/logout", status_code=204)
async def logout(request: Request, cred: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if cred:
        async with request.app.state.sessionmaker.begin() as session:
            await session.execute(delete(WebSession).where(WebSession.token_hash == sha256_hex(cred.credentials)))


@router.get("/me")
async def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "balance_usd": format_usd(user.balance_micro),
            "balance_micro": user.balance_micro}


def referral_settings(settings) -> dict:
    cap = settings.referral_monthly_cap_micro
    return {"rate_percent": referrals.format_rate(settings.referral_rate_bp),
            "discount_percent": referrals.format_rate(settings.referral_discount_bp),
            "monthly_cap_usd": None if cap is None else format_usd(cap),
            "registration_open": bool(settings.invite_code)}


@router.get("/referral/offer")
async def referral_offer(request: Request):
    """註冊頁顯示用，不需登入：目前的折扣、回饋比例與是否開放註冊。"""
    return referral_settings(request.app.state.settings)


@router.post("/referral/inviter", status_code=201)
async def set_inviter(body: InviterIn, request: Request, user: User = Depends(current_user)):
    """註冊時沒填邀請碼的人，7 天內補填一次。只影響之後的消費，不回溯。"""
    ip_key = f"ip:{client_ip(request)}"
    check_not_locked(request, ip_key)  # 擋一直猜邀請碼
    try:
        async with request.app.state.sessionmaker.begin() as session:
            await lock_active_session(session, request, user)
            if await referrals.discount_valid(session, user.id) is not None:
                raise HTTPException(409, "已經填過邀請碼，不能更換")
            if referrals.backfill_deadline(user.created_at) is None:
                raise HTTPException(403, "已超過註冊後 7 天的補填期限")
            raw_code, site_code = body.invite_code.strip(), request.app.state.settings.invite_code
            if site_code and hmac.compare_digest(raw_code.encode(), site_code.encode()):
                await referrals.attach_site(session, user.id)
                return {"ok": True}
            inviter_id = await referrals.code_owner(session, raw_code)
            if inviter_id is None:
                request.app.state.login_guard.record_failure(ip_key)
                raise HTTPException(400, "邀請碼錯誤或已停用")
            if inviter_id == user.id:
                raise HTTPException(400, "不能使用自己的邀請碼")
            if await session.scalar(select(Referral.id).where(
                    Referral.invitee_id == inviter_id, Referral.inviter_id == user.id)):
                raise HTTPException(400, "對方是你推薦的朋友，不能互相推薦")
            await referrals.attach(session, user.id, inviter_id)
    except IntegrityError:
        raise HTTPException(409, "已經填過邀請碼，不能更換") from None
    return {"ok": True}


@router.get("/referral")
async def referral_summary(request: Request, user: User = Depends(current_user)):
    """自己的邀請碼、邀請了幾個人、拿了多少回饋、最近的明細。"""
    settings = request.app.state.settings
    month_start = taiwan_month_start(utcnow())
    async with request.app.state.sessionmaker.begin() as session:
        code = await referrals.ensure_code(session, user.id, reserved=settings.invite_code)
        active = (code != referrals.normalize_code(settings.invite_code)
                  and await referrals.code_owner(session, code) == user.id)
        invited = await referrals.invited_count(session, user.id)
        discount = await referrals.discount_valid(session, user.id)
        earned = await referrals.earned_micro(session, user.id)
        this_month = await referrals.monthly_earned_micro(session, user.id, month_start)
        rows = (await session.execute(
            select(ReferralCommission.amount_micro, ReferralCommission.reversed_micro,
                   ReferralCommission.created_at, ReferralCommission.rate_bp)
            .where(ReferralCommission.inviter_id == user.id)
            .order_by(ReferralCommission.id.desc())
            .limit(100)
        )).all()
    return {
        "code": code,
        **referral_settings(settings),
        "code_active": active,
        "code_used": discount is not None,
        "discount_active": bool(discount) and settings.referral_discount_bp > 0,
        "backfill_until": iso_utc(referrals.backfill_deadline(user.created_at)) if discount is None else None,
        "invited": invited,
        "earned_usd": format_usd(earned),
        "this_month_usd": format_usd(this_month),
        "commissions": [{"amount_usd": format_usd(amount - reversed_micro), "created_at": iso_utc(created_at),
                         "rate_percent": referrals.format_rate(rate)}
                        for amount, reversed_micro, created_at, rate in rows],
    }


@router.get("/keys")
async def list_keys(request: Request, user: User = Depends(current_user)):
    async with request.app.state.sessionmaker() as session:
        rows = (await session.execute(
            select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.id)
        )).scalars().all()
    return [
        {"id": k.id, "name": k.name, "key_prefix": k.key_prefix + "…", "is_active": k.is_active,
         "created_at": iso_utc(k.created_at)}
        for k in rows
    ]


@router.post("/keys", status_code=201)
async def create_key(body: KeyCreateIn, request: Request, user: User = Depends(current_user)):
    limit = request.app.state.settings.max_keys_per_user
    key = new_api_key()
    async with request.app.state.sessionmaker.begin() as session:
        # 先鎖住這個使用者：同一人同時建 key 的請求會排隊，「先數再新增」才不會一起超過上限
        await lock_active_session(session, request, user)
        active = (await session.execute(
            select(func.count()).select_from(ApiKey).where(ApiKey.user_id == user.id, ApiKey.is_active.is_(True))
        )).scalar_one()
        if active >= limit:
            raise HTTPException(400, f"啟用中的 key 最多 {limit} 把，請先停用不用的")
        row = ApiKey(user_id=user.id, name=body.name, key_prefix=key[:10], key_hash=sha256_hex(key))
        session.add(row)
        await session.flush()
        key_id = row.id
    return {"id": key_id, "name": body.name, "key": key, "note": "這是唯一一次顯示完整 key，請立刻保存"}


@router.delete("/keys/{key_id}", status_code=204)
async def revoke_key(key_id: int, request: Request, user: User = Depends(current_user)):
    async with request.app.state.sessionmaker.begin() as session:
        # 條件一定要包含 user_id：只靠 key_id 的話，任何人都能停用別人的 key（IDOR 漏洞）
        result = await session.execute(
            update(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id).values(is_active=False)
        )
    if result.rowcount != 1:
        raise HTTPException(404, "找不到這把 key")


@router.get("/models")
async def list_model_prices(request: Request, _user: User = Depends(current_user)):
    """給網頁看的模型與價格。/v1/models 是給工具用的 OpenAI 格式，沒有價格欄位。"""
    settings = request.app.state.settings
    models = settings.open_models()

    def usd(micro):  # 對話以外的模型只有部分價格（例如圖片只有每張價格），沒有的回 null
        return None if micro is None else format_usd(micro)

    return [
        {"name": name, "kind": m.kind, "input_price_usd": usd(m.input_price_micro),
         # 沒設定快取價 = 快取命中也照輸入價收；只有對話模型有快取
         "cached_input_price_usd": usd(None if m.kind != "chat" else m.input_price_micro
                                       if m.cached_input_price_micro is None else m.cached_input_price_micro),
         "output_price_usd": usd(m.output_price_micro if m.kind == "chat" else None),
         "image_price_usd": usd(m.image_price_micro if m.kind == "image" else None),
         "max_output_tokens": m.max_output_tokens, "accepts_images": m.kind == "chat" and m.image_tokens > 0,
         "tools": m.kind == "chat" and m.tools,
         # 工具設定頁用：Codex 要 /v1/responses、Claude Code 要 /v1/messages，看上游有沒有開；兩者都要能呼叫工具
         "responses": m.kind == "chat" and m.tools and settings.upstreams[m.upstream].responses,
         "messages": m.kind == "chat" and m.tools and bool(settings.upstreams[m.upstream].anthropic_base_url)}
        for name, m in sorted(models.items())
    ]


@router.get("/usage")
async def list_usage(request: Request, limit: int = 50, user: User = Depends(current_user)):
    from app.reconciliation import UsageResolution

    limit = max(1, min(limit, 200))
    async with request.app.state.sessionmaker() as session:
        rows = (await session.execute(
            select(UsageLog, UsageResolution.refund_micro)
            .outerjoin(UsageResolution, UsageResolution.usage_id == UsageLog.id)
            .where(UsageLog.user_id == user.id).order_by(UsageLog.id.desc()).limit(limit)
        )).all()
    return [
        {"id": u.id, "model": u.model, "stream": u.stream,
         "status": u.status if refund is None else ("refunded" if refund else "reviewed"),
         "prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens,
         "hold_usd": format_usd(u.hold_micro), "cost_usd": format_usd(u.cost_micro),
         "created_at": iso_utc(u.created_at)}
        for u, refund in rows
    ]


@router.get("/ledger")
async def list_ledger(request: Request, limit: int = 50, user: User = Depends(current_user)):
    limit = max(1, min(limit, 200))
    async with request.app.state.sessionmaker() as session:
        rows = (await session.execute(
            select(Ledger).where(Ledger.user_id == user.id).order_by(Ledger.id.desc()).limit(limit)
        )).scalars().all()
    return [
        {"id": e.id, "amount_usd": format_usd(e.amount_micro), "kind": e.kind,
         # 回饋的內部參考指向另一位使用者的請求，只有站方核帳時才需要。
         "ref": "" if e.kind in ("referral", "referral_reverse") else e.ref,
         "created_at": iso_utc(e.created_at)}
        for e in rows
    ]
