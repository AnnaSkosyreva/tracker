"""Отправка писем (восстановление пароля).

Настройки берутся из переменных окружения:
SMTP_HOST, SMTP_PORT (по умолчанию 587), SMTP_USER, SMTP_PASSWORD,
MAIL_FROM (по умолчанию SMTP_USER), APP_BASE_URL.

Если SMTP_HOST не задан (режим разработки), письмо не отправляется:
ссылка печатается в лог приложения, а функция возвращает False.
"""
import os
import smtplib
from email.message import EmailMessage

from flask import current_app, has_app_context


def mail_settings() -> dict:
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587") or "587")
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("MAIL_FROM", "").strip() or user or "no-reply@localhost"
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "sender": sender,
    }


def _log(message: str) -> None:
    if has_app_context():
        current_app.logger.info(message)
    else:
        print(message)


def send_email(to_email: str, subject: str, body: str) -> bool:
    """Отправить письмо. Возвращает True, если оно реально ушло через SMTP."""
    settings = mail_settings()
    if not settings["host"]:
        _log(f"[mail:dev] Кому: {to_email} | Тема: {subject}\n{body}")
        return False

    msg = EmailMessage()
    msg["From"] = settings["sender"]
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if settings["port"] == 465:
        smtp = smtplib.SMTP_SSL(settings["host"], settings["port"], timeout=15)
    else:
        smtp = smtplib.SMTP(settings["host"], settings["port"], timeout=15)
    try:
        if settings["port"] != 465:
            try:
                smtp.starttls()
            except smtplib.SMTPNotSupportedError:
                pass
        if settings["user"]:
            smtp.login(settings["user"], settings["password"])
        smtp.send_message(msg)
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001 — закрытие соединения не должно ронять запрос
            pass
    return True


def send_password_reset(to_email: str, reset_url: str) -> bool:
    """Письмо со ссылкой для сброса пароля (ссылка действует 30 минут)."""
    subject = "Баланс — восстановление пароля"
    body = (
        "Здравствуйте!\n\n"
        "Вы запросили восстановление пароля в трекере бюджета «Баланс».\n"
        f"Чтобы задать новый пароль, перейдите по ссылке (действует 30 минут):\n\n"
        f"{reset_url}\n\n"
        "Если вы не запрашивали восстановление, просто проигнорируйте это письмо.\n"
        "Пароль останется прежним.\n"
    )
    return send_email(to_email, subject, body)
