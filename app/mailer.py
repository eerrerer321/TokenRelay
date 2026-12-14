"""寄信（目前只有忘記密碼的重設連結）。用 Python 內建的 smtplib，設定在 config.ini 的 [smtp]。"""

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from app.config import Settings

SMTP_TIMEOUT_SECONDS = 20


def reset_message(settings: Settings, to: str, link: str, minutes: int) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = "重設密碼"
    msg["From"] = settings.smtp_from
    msg["To"] = to
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=settings.smtp_from.rsplit("@", 1)[-1])
    msg.set_content(
        "有人（希望是你）在網站上申請重設這個帳號的密碼。\n\n"
        f"請在 {minutes} 分鐘內打開下面的連結設定新密碼，連結只能用一次：\n{link}\n\n"
        "設定完成後，所有裝置上的登入都會失效。\n"
        "如果不是你申請的，不用理會這封信，密碼不會改變。\n"
    )
    return msg


def smtp_send(settings: Settings, msg: EmailMessage) -> None:
    """會卡住直到寄完（或逾時），呼叫端要丟到背景執行緒。失敗直接丟例外，由呼叫端記 log。"""
    context = ssl.create_default_context()  # 會驗證寄信伺服器的憑證，不接受假冒的伺服器
    if settings.smtp_security == "ssl":
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS,
                                  context=context)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
    with server:
        if settings.smtp_security == "starttls":
            server.starttls(context=context)
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(msg)
