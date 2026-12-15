"""Аккаунты: регистрация, вход, выход, смена и сброс пароля, профиль, CSRF."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from helpers import DEFAULT_PASSWORD, create_guest, login, register

import app as app_module
from db import get_db


def test_register_login_logout_flow(client):
    res = register(client, email="Anna@Example.com", name="Анна")
    assert res.status_code == 201
    data = res.get_json()["data"]
    user = data["user"]
    assert user["email"] == "anna@example.com"  # приводится к нижнему регистру
    assert user["display_name"] == "Анна"
    assert user["is_guest"] is False
    assert user["guest"] is None
    assert data["csrf_token"]

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.get_json()["data"]["user"]["id"] == user["id"]

    # Доступ к данным аккаунта работает
    assert client.get("/api/categories").status_code == 200

    out = client.post("/api/auth/logout", json={})
    assert out.status_code == 200
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/categories").status_code == 401

    assert login(client, "anna@example.com", "wrong-password").status_code == 401
    res = login(client, "ANNA@example.com", DEFAULT_PASSWORD)
    assert res.status_code == 200
    assert res.get_json()["data"]["user"]["email"] == "anna@example.com"
    assert client.get("/api/auth/me").status_code == 200


def test_login_same_error_for_unknown_email_and_wrong_password(client):
    register(client)
    client.post("/api/auth/logout", json={})

    wrong_password = login(client, "anna@example.com", "wrong-password")
    unknown_email = login(client, "nobody@example.com", "wrong-password")
    assert wrong_password.status_code == 401
    assert unknown_email.status_code == 401
    assert wrong_password.get_json()["error"]["message"] == unknown_email.get_json()["error"]["message"]
    assert wrong_password.get_json()["error"]["code"] == "INVALID_CREDENTIALS"


def test_register_validation(client):
    bad_email = register(client, email="not-an-email")
    assert bad_email.status_code == 400
    assert "email" in bad_email.get_json()["error"]["fields"]

    short_password = register(client, password="1234567")
    assert short_password.status_code == 400
    assert "password" in short_password.get_json()["error"]["fields"]

    no_consent = register(client, consent=False)
    assert no_consent.status_code == 400
    assert "consent" in no_consent.get_json()["error"]["fields"]

    long_name = register(client, name="А" * 61)
    assert long_name.status_code == 400
    assert "display_name" in long_name.get_json()["error"]["fields"]

    assert register(client).status_code == 201
    dup = register(client, email="ANNA@EXAMPLE.COM")
    assert dup.status_code == 409
    assert dup.get_json()["error"]["code"] == "EMAIL_TAKEN"
    assert "email" in dup.get_json()["error"]["fields"]


def test_new_account_gets_default_categories(client):
    register(client)
    cats = client.get("/api/categories").get_json()["data"]
    names = {c["name"] for c in cats}
    assert {"Продукты", "Транспорт", "Зарплата"} <= names
    assert len(cats) == 14


def test_change_password_invalidates_other_sessions(app):
    client_a = app.test_client()
    client_b = app.test_client()
    register(client_a)
    assert login(client_b).status_code == 200
    assert client_b.get("/api/auth/me").status_code == 200

    # Неверный текущий пароль
    bad = client_a.post("/api/profile/password", json={
        "current_password": "wrong-password", "new_password": "new-password-1",
    })
    assert bad.status_code == 400
    assert "current_password" in bad.get_json()["error"]["fields"]

    # Слишком короткий новый пароль
    short = client_a.post("/api/profile/password", json={
        "current_password": DEFAULT_PASSWORD, "new_password": "short",
    })
    assert short.status_code == 400
    assert "new_password" in short.get_json()["error"]["fields"]

    ok = client_a.post("/api/profile/password", json={
        "current_password": DEFAULT_PASSWORD, "new_password": "new-password-1",
    })
    assert ok.status_code == 200

    # Текущая сессия жива, вторая — сброшена
    assert client_a.get("/api/auth/me").status_code == 200
    assert client_b.get("/api/auth/me").status_code == 401

    assert login(client_a, password=DEFAULT_PASSWORD).status_code == 401
    assert login(client_a, password="new-password-1").status_code == 200
    assert login(client_b, password="new-password-1").status_code == 200


def _token_from_url(url):
    parsed = urlparse(url)
    fragment = parsed.fragment  # reset-password?token=...
    query = fragment.split("?", 1)[1] if "?" in fragment else ""
    return parse_qs(query)["token"][0]


def test_forgot_and_reset_password(app, client, mail_outbox):
    register(client)
    other = app.test_client()
    assert login(other).status_code == 200

    # Неизвестный email: тот же ответ, письмо не отправляется
    unknown = client.post("/api/auth/forgot-password", json={"email": "nobody@example.com"})
    assert unknown.status_code == 200
    assert mail_outbox == []

    known = client.post("/api/auth/forgot-password", json={"email": "ANNA@example.com"})
    assert known.status_code == 200
    assert known.get_json()["data"]["message"] == unknown.get_json()["data"]["message"]
    assert len(mail_outbox) == 1
    assert mail_outbox[0]["to"] == "anna@example.com"
    reset_url = mail_outbox[0]["url"]
    assert reset_url.startswith("http://testserver/#/reset-password?token=")
    token = _token_from_url(reset_url)

    # Неверный токен, короткий пароль
    assert client.post("/api/auth/reset-password", json={
        "token": "wrong-token", "password": "new-password-1",
    }).status_code == 400
    short = client.post("/api/auth/reset-password", json={
        "token": token, "password": "short",
    })
    assert short.status_code == 400
    assert "password" in short.get_json()["error"]["fields"]

    # Успешный сброс: вход под новым паролем, чужая сессия сброшена
    reset = client.post("/api/auth/reset-password", json={
        "token": token, "password": "new-password-1",
    })
    assert reset.status_code == 200
    assert reset.get_json()["data"]["user"]["email"] == "anna@example.com"
    assert client.get("/api/auth/me").status_code == 200
    assert other.get("/api/auth/me").status_code == 401
    assert login(client, password=DEFAULT_PASSWORD).status_code == 401
    assert login(client, password="new-password-1").status_code == 200

    # Токен одноразовый
    again = client.post("/api/auth/reset-password", json={
        "token": token, "password": "new-password-2",
    })
    assert again.status_code == 400
    assert again.get_json()["error"]["code"] == "INVALID_TOKEN"


def test_reset_token_expires_and_new_request_cancels_old(app, client, mail_outbox):
    register(client)
    client.post("/api/auth/forgot-password", json={"email": "anna@example.com"})
    first_token = _token_from_url(mail_outbox[0]["url"])

    client.post("/api/auth/forgot-password", json={"email": "anna@example.com"})
    second_token = _token_from_url(mail_outbox[1]["url"])
    assert first_token != second_token

    # Первая ссылка перестала действовать после запроса новой
    res = client.post("/api/auth/reset-password", json={
        "token": first_token, "password": "new-password-1",
    })
    assert res.status_code == 400

    # Просроченный токен не срабатывает
    with app.app_context():
        db = get_db()
        past = db.adapt_ts(datetime.now(timezone.utc) - timedelta(minutes=1))
        db.execute("UPDATE password_reset_tokens SET expires_at = ?", (past,))
        db.commit()
    res = client.post("/api/auth/reset-password", json={
        "token": second_token, "password": "new-password-1",
    })
    assert res.status_code == 400
    assert res.get_json()["error"]["code"] == "INVALID_TOKEN"


def test_profile_update_and_delete_account(app, client):
    res = register(client, name="Анна")
    user_id = res.get_json()["data"]["user"]["id"]

    upd = client.put("/api/profile", json={"display_name": "Анна С."})
    assert upd.status_code == 200
    assert upd.get_json()["data"]["user"]["display_name"] == "Анна С."

    too_long = client.put("/api/profile", json={"display_name": "А" * 61})
    assert too_long.status_code == 400
    assert "display_name" in too_long.get_json()["error"]["fields"]

    # Операция, которая должна удалиться вместе с аккаунтом
    cat_id = client.get("/api/categories?kind=expense").get_json()["data"][0]["id"]
    tx = client.post("/api/transactions", json={
        "type": "expense", "amount": "100", "date": "2026-01-10",
        "category_id": cat_id, "note": "тест",
    })
    assert tx.status_code == 201

    no_pass = client.delete("/api/profile", json={"password": "wrong-password"})
    assert no_pass.status_code == 400
    assert "password" in no_pass.get_json()["error"]["fields"]

    deleted = client.delete("/api/profile", json={"password": DEFAULT_PASSWORD})
    assert deleted.status_code == 200
    assert deleted.get_json()["data"]["deleted"] is True
    assert client.get("/api/auth/me").status_code == 401
    assert login(client).status_code == 401

    with app.app_context():
        db = get_db()
        assert db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None
        assert db.execute("SELECT COUNT(*) AS n FROM transactions WHERE user_id = ?",
                          (user_id,)).fetchone()["n"] == 0
        assert db.execute("SELECT COUNT(*) AS n FROM categories WHERE user_id = ?",
                          (user_id,)).fetchone()["n"] == 0

    # Тот же email можно зарегистрировать заново
    assert register(client).status_code == 201


def test_logged_in_user_can_open_auth_pages_and_guest_pages(app):
    # Гость может смотреть экран входа, сессия не ломается
    c = app.test_client()
    assert create_guest(c).status_code == 201
    assert c.get("/api/auth/me").status_code == 200


def test_csrf_protection(tmp_path):
    application = app_module.create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": True,
        "RATELIMIT_ENABLED": False,
        "SECRET_KEY": "csrf-test",
        "DATABASE_PATH": str(tmp_path / "csrf.db"),
    })
    c = application.test_client()
    html = c.get("/").get_data(as_text=True)
    match = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert match, "В шаблоне нет meta csrf-token"
    token = match.group(1)

    no_header = c.post("/api/auth/guest", json={})
    assert no_header.status_code == 400
    assert no_header.get_json()["error"]["code"] == "CSRF_ERROR"

    with_header = c.post("/api/auth/guest", json={}, headers={"X-CSRF-Token": token})
    assert with_header.status_code == 201
    assert with_header.get_json()["data"]["csrf_token"] == token

    # Тот же токен действителен и для следующих изменяющих запросов
    cat_id = c.get("/api/categories?kind=expense").get_json()["data"][0]["id"]
    ok = c.post("/api/transactions", headers={"X-CSRF-Token": token}, json={
        "type": "expense", "amount": "100", "date": "2026-01-10", "category_id": cat_id,
    })
    assert ok.status_code == 201


def test_session_cookie_flags(tmp_path):
    application = app_module.create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False,
        "SECRET_KEY": "cookie-test",
        "DATABASE_PATH": str(tmp_path / "cookie.db"),
        "SESSION_COOKIE_SECURE": True,
    })
    c = application.test_client()
    # Cookie сессии выставляется при первом обращении (в сессию кладётся CSRF-токен)
    page = c.get("/")
    cookie_header = page.headers.get("Set-Cookie", "")
    assert "session=" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "SameSite=Lax" in cookie_header
    assert "Secure" in cookie_header

    res = c.post("/api/auth/guest", json={})
    assert res.status_code == 201
    guest_cookie = res.headers.get("Set-Cookie", "")
    assert "HttpOnly" in guest_cookie
    assert "Secure" in guest_cookie


def test_login_rate_limit(app):
    limiter = app_module.limiter
    application = app_module.create_app({
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": True,
        "SECRET_KEY": "rl-test",
        "DATABASE_PATH": str(app.config["DATABASE_PATH"]),
    })
    limiter.reset()
    try:
        c = application.test_client()
        assert register(c).status_code == 201
        c.post("/api/auth/logout", json={})
        last = None
        for _ in range(10):
            last = login(c, "anna@example.com", "wrong-password")
            assert last.status_code == 401
        blocked = login(c, "anna@example.com", "wrong-password")
        assert blocked.status_code == 429
        assert blocked.get_json()["error"]["code"] == "RATE_LIMITED"
    finally:
        limiter.reset()


def test_security_headers(client):
    res = client.get("/")
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert res.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in res.headers["Content-Security-Policy"]
    assert "script-src 'self'" in res.headers["Content-Security-Policy"]


def test_unknown_api_route_returns_json(client):
    res = client.get("/api/does-not-exist")
    assert res.status_code == 404
    assert res.get_json()["error"]["code"] == "NOT_FOUND"
