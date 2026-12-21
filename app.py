"""Трекер бюджета — Flask-приложение.

API соответствует ТЗ info/budget-tracker-spec.md (раздел 6) и плану доработки
docs/2026-12-15-budget-tracker-implementation-plan.md:
аккаунты по email и паролю, сессионные cookie, гостевой режим с лимитом
10 операций, восстановление пароля по почте, раздел «Аналитика».
"""
import calendar
import csv
import hashlib
import io
import os
import re
import secrets
import sys
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import Flask, Response, current_app, g, jsonify, render_template, request, session
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import ai_chat
import mail
from db import (
    GUEST_TRANSACTION_LIMIT,
    GUEST_TTL_DAYS,
    cleanup_guests,
    delete_user,
    get_db,
    init_app as init_db,
    new_id,
    seed_user,
)

# Локальный запуск: подхватить переменные из app/.env (ключ ИИ и т. п.).
# Уже заданные переменные окружения имеют приоритет.
try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:  # python-dotenv необязателен
    pass

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
MAX_AMOUNT_CENTS = 999_999_999_999  # decimal(12, 2)

PASSWORD_MIN = 8
PASSWORD_MAX = 128
DISPLAY_NAME_MAX = 60
RESET_TOKEN_TTL_MINUTES = 30
SESSION_LIFETIME_DAYS = 30

# Хеш-заглушка: проверяется, когда пользователь с таким email не найден,
# чтобы время ответа не выдавало существование аккаунта.
_DUMMY_HASH = generate_password_hash("dummy-password-for-timing")


# ---------------------------------------------------------------------------
# Ошибки и валидация
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, code, message, status=400, fields=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.fields = fields or {}


def get_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("VALIDATION_ERROR", "Ожидается JSON-тело запроса")
    return data


def parse_amount(value, field: str = "amount", allow_zero: bool = False) -> int:
    """Возвращает сумму в копейках."""
    if isinstance(value, str):
        value = value.replace(" ", "").replace(" ", "").strip().replace(",", ".")
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise ApiError("VALIDATION_ERROR", "Укажите корректную сумму",
                       fields={field: "Это не число"})
    cents = int(round(amount * 100))
    if cents < 0 or (cents == 0 and not allow_zero):
        message = "Сумма не может быть отрицательной" if allow_zero else "Сумма должна быть больше нуля"
        raise ApiError("VALIDATION_ERROR", message, fields={field: message})
    if cents > MAX_AMOUNT_CENTS:
        raise ApiError("VALIDATION_ERROR", "Слишком большая сумма",
                       fields={field: "Максимум 9 999 999 999,99"})
    return cents


def parse_date(value, field: str = "date") -> str:
    text = str(value or "")
    if not DATE_RE.match(text):
        raise ApiError("VALIDATION_ERROR", "Укажите дату в формате ГГГГ-ММ-ДД",
                       fields={field: "Формат: ГГГГ-ММ-ДД"})
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ApiError("VALIDATION_ERROR", "Такой даты не существует",
                       fields={field: "Некорректная дата"})


def parse_month(value) -> str:
    text = str(value or "")
    if not MONTH_RE.match(text):
        raise ApiError("VALIDATION_ERROR", "Месяц в формате ГГГГ-ММ")
    return text


def parse_note(value) -> str:
    text = "" if value is None else str(value).strip()
    if len(text) > 200:
        raise ApiError("VALIDATION_ERROR", "Описание слишком длинное",
                       fields={"note": "Максимум 200 символов"})
    return text


def parse_name(value, field: str = "name", max_len: int = 40, required: bool = True) -> str:
    text = str(value or "").strip()
    if not text:
        if not required:
            return ""
        raise ApiError("VALIDATION_ERROR", "Укажите название",
                       fields={field: "Обязательное поле"})
    if len(text) > max_len:
        raise ApiError("VALIDATION_ERROR", "Слишком длинное значение",
                       fields={field: f"Максимум {max_len} символов"})
    return text


def normalize_email(value) -> str:
    return str(value or "").strip().lower()


def parse_email(value, field: str = "email") -> str:
    text = normalize_email(value)
    if len(text) > 254 or not EMAIL_RE.match(text):
        raise ApiError("VALIDATION_ERROR", "Укажите корректный email",
                       fields={field: "Некорректный email"})
    return text


def parse_password(value, field: str = "password") -> str:
    if not isinstance(value, str) or len(value) < PASSWORD_MIN:
        raise ApiError("VALIDATION_ERROR", f"Пароль должен быть не короче {PASSWORD_MIN} символов",
                       fields={field: f"Минимум {PASSWORD_MIN} символов"})
    if len(value) > PASSWORD_MAX:
        raise ApiError("VALIDATION_ERROR", "Слишком длинный пароль",
                       fields={field: f"Максимум {PASSWORD_MAX} символов"})
    if not value.strip():
        raise ApiError("VALIDATION_ERROR", "Пароль не может состоять из пробелов",
                       fields={field: "Пробелы не подходят"})
    return value


def parse_display_name(value, required: bool = False) -> str | None:
    if value is None or str(value).strip() == "":
        if required:
            raise ApiError("VALIDATION_ERROR", "Укажите имя",
                           fields={"display_name": "Обязательное поле"})
        return None
    text = str(value).strip()
    if len(text) > DISPLAY_NAME_MAX:
        raise ApiError("VALIDATION_ERROR", "Имя слишком длинное",
                       fields={"display_name": f"Максимум {DISPLAY_NAME_MAX} символов"})
    return text


def to_money(cents: int) -> float:
    return round(cents / 100, 2)


def iso_ts(value):
    """Время из БД (строка SQLite или datetime PostgreSQL) → строка ISO."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def month_bounds(month: str) -> tuple[str, str]:
    year, mon = int(month[:4]), int(month[5:7])
    last = calendar.monthrange(year, mon)[1]
    return f"{month}-01", f"{month}-{last:02d}"


def prev_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    year, mon = (year - 1, 12) if mon == 1 else (year, mon - 1)
    return f"{year:04d}-{mon:02d}"


def month_range(end_month: str, months: int) -> list[str]:
    """Список из `months` месяцев подряд, заканчивая `end_month`."""
    result = []
    current = end_month
    for _ in range(months):
        result.append(current)
        current = prev_month(current)
    return list(reversed(result))


# ---------------------------------------------------------------------------
# Приложение, CSRF, ограничение частоты запросов
# ---------------------------------------------------------------------------

csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address)


def _login_email_key():
    """Ключ ограничения попыток входа: IP + email из тела запроса."""
    data = request.get_json(silent=True)
    email = normalize_email(data.get("email")) if isinstance(data, dict) else ""
    return f"{get_remote_address()}|{email}"


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, static_folder="static", template_folder="templates")

    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").strip().lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_LIFETIME_DAYS),
        MAX_CONTENT_LENGTH=1024 * 1024,
        WTF_CSRF_HEADERS=["X-CSRF-Token"],
        RATELIMIT_ENABLED=os.environ.get("RATELIMIT_ENABLED", "true").strip().lower() != "false",
        RATELIMIT_STORAGE_URI=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
        APP_BASE_URL=(os.environ.get("APP_BASE_URL") or "http://127.0.0.1:5000").rstrip("/"),
        # ИИ-помощник: ProxyAPI (единый адрес https://api.proxyapi.ru/v1, модель DeepSeek)
        LLM_API_KEY=(os.environ.get("LLM_API_KEY") or os.environ.get("PROXYAPI_KEY") or "").strip(),
        LLM_BASE_URL=(os.environ.get("LLM_BASE_URL") or ai_chat.DEFAULT_BASE_URL).strip(),
        LLM_MODEL=(os.environ.get("LLM_MODEL") or ai_chat.DEFAULT_MODEL).strip(),
        LLM_REASONING_EFFORT=os.environ.get("LLM_REASONING_EFFORT", ai_chat.DEFAULT_REASONING_EFFORT),
        LLM_TIMEOUT=os.environ.get("LLM_TIMEOUT") or str(ai_chat.DEFAULT_TIMEOUT),
        AI_MODE=(os.environ.get("AI_MODE") or "auto").strip().lower(),
        TZ_OFFSET_HOURS=os.environ.get("TZ_OFFSET_HOURS") or str(ai_chat.DEFAULT_TZ_OFFSET_HOURS),
    )
    if config:
        app.config.update(config)

    # База данных: определяет диалект по DATABASE_URL / DATABASE_PATH
    init_db(app)

    secret = app.config.get("SECRET_KEY") or os.environ.get("SECRET_KEY")
    if not secret:
        if app.config.get("DB_DIALECT") == "postgres":
            raise RuntimeError(
                "Не задан SECRET_KEY. Добавьте переменную окружения SECRET_KEY "
                "(например, вывод `python3 -c \"import secrets; print(secrets.token_hex(32))\"`)."
            )
        secret = "dev-only-secret-key-not-for-production"
    app.config["SECRET_KEY"] = secret
    app.config["APP_BASE_URL"] = str(app.config["APP_BASE_URL"]).rstrip("/")

    csrf.init_app(app)
    limiter.init_app(app)

    register_error_handlers(app)
    register_hooks(app)
    register_routes(app)
    register_cli(app)
    return app


def register_error_handlers(app: Flask) -> None:
    @app.errorhandler(ApiError)
    def handle_api_error(err: ApiError):
        return (
            jsonify({"error": {"code": err.code, "message": err.message, "fields": err.fields}}),
            err.status,
        )

    @app.errorhandler(CSRFError)
    def handle_csrf_error(_err):
        return (
            jsonify({"error": {
                "code": "CSRF_ERROR",
                "message": "Сессия устарела. Обновите страницу и повторите действие.",
                "fields": {},
            }}),
            400,
        )

    @app.errorhandler(429)
    def handle_rate_limit(_err):
        if request.path.startswith("/api/"):
            return (
                jsonify({"error": {
                    "code": "RATE_LIMITED",
                    "message": "Слишком много попыток. Подождите немного и повторите.",
                    "fields": {},
                }}),
                429,
            )
        return "Слишком много запросов", 429

    @app.errorhandler(404)
    def handle_not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"error": {"code": "NOT_FOUND", "message": "Не найдено", "fields": {}}}), 404
        return render_template("index.html"), 404

    @app.errorhandler(405)
    def handle_method_not_allowed(_err):
        if request.path.startswith("/api/"):
            return jsonify({"error": {"code": "METHOD_NOT_ALLOWED", "message": "Метод не поддерживается", "fields": {}}}), 405
        return "Метод не поддерживается", 405


def register_hooks(app: Flask) -> None:
    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        if current_app.config.get("SESSION_COOKIE_SECURE"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


# ---------------------------------------------------------------------------
# Сессии и аутентификация
# ---------------------------------------------------------------------------

def load_session_user():
    """Пользователь из сессионной cookie или None."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    row = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or row["session_version"] != session.get("sv"):
        return None
    return row


def login_session(user_row) -> None:
    """Открыть сессию пользователя, сохранив CSRF-токен страницы."""
    csrf_token = session.get("csrf_token")
    session.clear()
    if csrf_token:
        session["csrf_token"] = csrf_token
    session["user_id"] = user_row["id"]
    session["sv"] = user_row["session_version"]
    session.permanent = True


def logout_session() -> None:
    csrf_token = session.get("csrf_token")
    session.clear()
    if csrf_token:
        session["csrf_token"] = csrf_token
    session.permanent = True


def auth_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = load_session_user()
        if user is None:
            session.pop("user_id", None)
            session.pop("sv", None)
            raise ApiError("UNAUTHORIZED", "Требуется вход", 401)
        g.user = user
        return view(*args, **kwargs)

    return wrapper


def guest_info(db, user_row) -> dict:
    used = db.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE user_id = ?", (user_row["id"],)
    ).fetchone()["n"]
    return {
        "limit": GUEST_TRANSACTION_LIMIT,
        "used": used,
        "left": max(0, GUEST_TRANSACTION_LIMIT - used),
    }


def user_dict(db, row) -> dict:
    is_guest = db.is_guest(row)
    return {
        "id": row["id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "phone": row["phone"],
        "is_guest": is_guest,
        "created_at": iso_ts(row["created_at"]),
        "guest": guest_info(db, row) if is_guest else None,
    }


def forbid_guest(db) -> None:
    if db.is_guest(g.user):
        raise ApiError(
            "GUEST_RESTRICTED",
            "В гостевом режиме нельзя менять категории. Зарегистрируйтесь, чтобы настроить их под себя.",
            403,
        )


def auth_payload(db, user_row) -> dict:
    return {"user": user_dict(db, user_row), "csrf_token": generate_csrf()}


def register_routes(app: Flask) -> None:
    # -----------------------------------------------------------------------
    # Аккаунты: регистрация, вход, выход, гостевой режим, сброс пароля
    # -----------------------------------------------------------------------

    @app.post("/api/auth/guest")
    @limiter.limit("30 per hour")
    def create_guest():
        db = get_db()
        current = load_session_user()
        if current is not None:
            login_session(current)
            return jsonify({"data": auth_payload(db, current)})
        user_id = new_id()
        db.execute("INSERT INTO users (id, is_guest) VALUES (?, ?)", (user_id, True))
        seed_user(db, user_id)
        db.commit()
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        login_session(user)
        return jsonify({"data": auth_payload(db, user)}), 201

    @app.post("/api/auth/register")
    @limiter.limit("5 per hour")
    def register():
        data = get_body()
        email = parse_email(data.get("email"))
        password = parse_password(data.get("password"))
        display_name = parse_display_name(data.get("display_name"))
        if data.get("consent") is not True:
            raise ApiError("VALIDATION_ERROR",
                           "Нужно согласие на обработку персональных данных",
                           fields={"consent": "Обязательное поле"})

        db = get_db()
        if db.execute("SELECT 1 FROM users WHERE lower(email) = ?", (email,)).fetchone():
            raise ApiError("EMAIL_TAKEN", "Этот email уже зарегистрирован", 409,
                           {"email": "Уже используется"})

        current = load_session_user()
        password_hash = generate_password_hash(password)
        try:
            if current is not None and db.is_guest(current):
                # Гость становится полноценным аккаунтом: id и все данные те же
                db.execute(
                    "UPDATE users SET email = ?, password_hash = ?, display_name = ?,"
                    " is_guest = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (email, password_hash, display_name, False, current["id"]),
                )
                user_id = current["id"]
            else:
                user_id = new_id()
                db.execute(
                    "INSERT INTO users (id, email, password_hash, display_name, is_guest)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (user_id, email, password_hash, display_name, False),
                )
                seed_user(db, user_id)
            db.commit()
        except Exception:
            db.rollback()
            if db.execute("SELECT 1 FROM users WHERE lower(email) = ?", (email,)).fetchone():
                raise ApiError("EMAIL_TAKEN", "Этот email уже зарегистрирован", 409,
                               {"email": "Уже используется"})
            raise
        user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        login_session(user)
        return jsonify({"data": auth_payload(db, user)}), 201

    @app.post("/api/auth/login")
    @limiter.limit("30 per minute")
    @limiter.limit("10 per minute", key_func=_login_email_key)
    def login():
        data = get_body()
        email = normalize_email(data.get("email"))
        password = data.get("password")
        if not email or not isinstance(password, str) or not password:
            raise ApiError("VALIDATION_ERROR", "Укажите email и пароль",
                           fields={
                               **({} if email else {"email": "Обязательное поле"}),
                               **({} if password else {"password": "Обязательное поле"}),
                           })
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
        if user is None or not user["password_hash"]:
            check_password_hash(_DUMMY_HASH, password)
            raise ApiError("INVALID_CREDENTIALS", "Неверный email или пароль", 401)
        if not check_password_hash(user["password_hash"], password):
            raise ApiError("INVALID_CREDENTIALS", "Неверный email или пароль", 401)
        login_session(user)
        return jsonify({"data": auth_payload(db, user)})

    @app.post("/api/auth/logout")
    def logout():
        logout_session()
        return jsonify({"data": {"ok": True, "csrf_token": generate_csrf()}})

    @app.post("/api/auth/forgot-password")
    @limiter.limit("3 per 15 minutes")
    def forgot_password():
        data = get_body()
        email = parse_email(data.get("email"))
        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE lower(email) = ? AND is_guest = FALSE", (email,)
        ).fetchone()
        message = "Если такой email зарегистрирован, на него отправлено письмо со ссылкой"
        if user is not None:
            token = secrets.token_urlsafe(32)
            expires = db.adapt_ts(
                datetime.now(timezone.utc) + timedelta(minutes=RESET_TOKEN_TTL_MINUTES)
            )
            # Старые неиспользованные ссылки становятся недействительными
            db.execute(
                "UPDATE password_reset_tokens SET used_at = CURRENT_TIMESTAMP"
                " WHERE user_id = ? AND used_at IS NULL",
                (user["id"],),
            )
            db.execute(
                "INSERT INTO password_reset_tokens (id, user_id, token_hash, expires_at)"
                " VALUES (?, ?, ?, ?)",
                (new_id(), user["id"], hash_token(token), expires),
            )
            db.commit()
            reset_url = f"{current_app.config['APP_BASE_URL']}/#/reset-password?token={token}"
            try:
                mail.send_password_reset(user["email"], reset_url)
            except Exception:  # noqa: BLE001 — не раскрываем сбой почты пользователю
                current_app.logger.exception("Не удалось отправить письмо для сброса пароля")
        return jsonify({"data": {"message": message}})

    @app.post("/api/auth/reset-password")
    @limiter.limit("10 per 15 minutes")
    def reset_password():
        data = get_body()
        token = str(data.get("token") or "").strip()
        if not token:
            raise ApiError("INVALID_TOKEN", "Ссылка недействительна или истекла", 400)
        password = parse_password(data.get("password"))
        db = get_db()
        row = db.execute(
            "SELECT * FROM password_reset_tokens"
            " WHERE token_hash = ? AND used_at IS NULL AND expires_at > CURRENT_TIMESTAMP",
            (hash_token(token),),
        ).fetchone()
        if row is None:
            raise ApiError("INVALID_TOKEN", "Ссылка недействительна или истекла", 400)
        user = db.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
        if user is None or db.is_guest(user):
            raise ApiError("INVALID_TOKEN", "Ссылка недействительна или истекла", 400)
        db.execute(
            "UPDATE users SET password_hash = ?, session_version = session_version + 1,"
            " updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (generate_password_hash(password), user["id"]),
        )
        db.execute(
            "UPDATE password_reset_tokens SET used_at = CURRENT_TIMESTAMP"
            " WHERE user_id = ? AND used_at IS NULL",
            (user["id"],),
        )
        db.commit()
        user = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        # Входим сразу; старая session_version делает прежние сессии недействительными
        login_session(user)
        return jsonify({"data": auth_payload(db, user)})

    @app.get("/api/auth/me")
    @auth_required
    def auth_me():
        return jsonify({"data": auth_payload(get_db(), g.user)})

    # -----------------------------------------------------------------------
    # Профиль
    # -----------------------------------------------------------------------

    @app.put("/api/profile")
    @auth_required
    def update_profile():
        data = get_body()
        display_name = parse_display_name(data.get("display_name"))
        db = get_db()
        db.execute(
            "UPDATE users SET display_name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (display_name, g.user["id"]),
        )
        db.commit()
        user = db.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
        return jsonify({"data": auth_payload(db, user)})

    @app.post("/api/profile/password")
    @auth_required
    def change_password():
        db = get_db()
        if db.is_guest(g.user):
            raise ApiError("GUEST_RESTRICTED", "В гостевом режиме нет пароля. Зарегистрируйтесь, чтобы его задать.", 403)
        data = get_body()
        current_password = data.get("current_password")
        new_password = parse_password(data.get("new_password"), "new_password")
        if not isinstance(current_password, str) or not check_password_hash(
            g.user["password_hash"], current_password
        ):
            raise ApiError("VALIDATION_ERROR", "Неверный текущий пароль",
                           fields={"current_password": "Неверный пароль"})
        db.execute(
            "UPDATE users SET password_hash = ?, session_version = session_version + 1,"
            " updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (generate_password_hash(new_password), g.user["id"]),
        )
        db.commit()
        user = db.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
        # Текущая сессия остаётся рабочей, остальные становятся недействительными
        login_session(user)
        return jsonify({"data": auth_payload(db, user)})

    @app.delete("/api/profile")
    @auth_required
    def delete_profile():
        db = get_db()
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        if not db.is_guest(g.user):
            password = data.get("password")
            if not isinstance(password, str) or not check_password_hash(
                g.user["password_hash"], password
            ):
                raise ApiError("VALIDATION_ERROR", "Введите пароль для подтверждения",
                               fields={"password": "Неверный пароль"})
        delete_user(db, g.user["id"])
        db.commit()
        logout_session()
        return jsonify({"data": {"deleted": True, "csrf_token": generate_csrf()}})

    # -----------------------------------------------------------------------
    # Категории
    # -----------------------------------------------------------------------

    def category_row(category_id, kind=None):
        row = get_db().execute(
            "SELECT * FROM categories WHERE id = ? AND user_id = ?",
            (str(category_id or ""), g.user["id"]),
        ).fetchone()
        if row is None:
            raise ApiError("NOT_FOUND", "Категория не найдена", 404)
        if kind is not None and row["kind"] != kind:
            raise ApiError("VALIDATION_ERROR", "Категория не подходит для этого типа операции",
                           fields={"category_id": "Неверный тип категории"})
        return row

    @app.get("/api/categories")
    @auth_required
    def list_categories():
        kind = request.args.get("kind")
        sql = "SELECT * FROM categories WHERE user_id = ?"
        params = [g.user["id"]]
        if kind in ("income", "expense"):
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY is_default DESC, name"
        rows = get_db().execute(sql, params).fetchall()
        return jsonify({"data": [dict(r) for r in rows]})

    @app.post("/api/categories")
    @auth_required
    def create_category():
        db = get_db()
        forbid_guest(db)
        data = get_body()
        name = parse_name(data.get("name"))
        kind = data.get("kind")
        if kind not in ("income", "expense"):
            raise ApiError("VALIDATION_ERROR", "Укажите тип категории",
                           fields={"kind": "income или expense"})
        name_eq, name_param = db.casefold_equals("name", name)
        dup = db.execute(
            f"SELECT 1 FROM categories WHERE user_id = ? AND kind = ? AND {name_eq}",
            (g.user["id"], kind, name_param),
        ).fetchone()
        if dup:
            raise ApiError("VALIDATION_ERROR", "Категория с таким названием уже есть",
                           fields={"name": "Дубликат"})
        category_id = new_id()
        db.execute(
            "INSERT INTO categories (id, user_id, name, kind) VALUES (?, ?, ?, ?)",
            (category_id, g.user["id"], name, kind),
        )
        db.commit()
        row = db.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
        return jsonify({"data": dict(row)}), 201

    @app.put("/api/categories/<category_id>")
    @auth_required
    def update_category(category_id):
        db = get_db()
        forbid_guest(db)
        current = category_row(category_id)
        name = parse_name(get_body().get("name"))
        name_eq, name_param = db.casefold_equals("name", name)
        dup = db.execute(
            f"SELECT 1 FROM categories WHERE user_id = ? AND kind = ?"
            f" AND {name_eq} AND id != ?",
            (g.user["id"], current["kind"], name_param, current["id"]),
        ).fetchone()
        if dup:
            raise ApiError("VALIDATION_ERROR", "Категория с таким названием уже есть",
                           fields={"name": "Дубликат"})
        db.execute("UPDATE categories SET name = ? WHERE id = ? AND user_id = ?",
                   (name, current["id"], g.user["id"]))
        db.commit()
        row = db.execute("SELECT * FROM categories WHERE id = ?", (current["id"],)).fetchone()
        return jsonify({"data": dict(row)})

    @app.delete("/api/categories/<category_id>")
    @auth_required
    def delete_category(category_id):
        db = get_db()
        forbid_guest(db)
        current = category_row(category_id)
        used_tx = db.execute(
            "SELECT COUNT(*) AS n FROM transactions WHERE category_id = ? AND user_id = ?",
            (current["id"], g.user["id"]),
        ).fetchone()["n"]
        used_budget = db.execute(
            "SELECT COUNT(*) AS n FROM budgets WHERE category_id = ? AND user_id = ?",
            (current["id"], g.user["id"]),
        ).fetchone()["n"]
        if used_tx or used_budget:
            raise ApiError(
                "CONFLICT",
                "Сначала перенесите или удалите связанные записи",
                409,
                {"transactions": used_tx, "budgets": used_budget},
            )
        db.execute("DELETE FROM categories WHERE id = ? AND user_id = ?",
                   (current["id"], g.user["id"]))
        db.commit()
        return jsonify({"data": {"id": current["id"], "deleted": True}})

    # -----------------------------------------------------------------------
    # Операции: доходы и расходы
    # -----------------------------------------------------------------------

    TX_SELECT = """
        SELECT t.*, c.name AS category_name
        FROM transactions t
        JOIN categories c ON c.id = t.category_id
    """

    def tx_dict(row) -> dict:
        return {
            "id": row["id"],
            "type": row["type"],
            "amount": to_money(row["amount"]),
            "date": row["date"],
            "category_id": row["category_id"],
            "category_name": row["category_name"],
            "note": row["note"],
            "created_at": iso_ts(row["created_at"]),
            "updated_at": iso_ts(row["updated_at"]),
        }

    def tx_payload(db, tx_id: str):
        row = db.execute(
            TX_SELECT + " WHERE t.id = ? AND t.user_id = ?", (tx_id, g.user["id"])
        ).fetchone()
        if row is None:
            raise ApiError("NOT_FOUND", "Операция не найдена", 404)
        return row

    def build_tx_filters(args) -> tuple[list[str], list]:
        db = get_db()
        clauses = ["t.user_id = ?"]
        params: list = [g.user["id"]]

        tx_type = args.get("type")
        if tx_type in ("income", "expense"):
            clauses.append("t.type = ?")
            params.append(tx_type)
        date_from = args.get("from")
        if date_from:
            clauses.append("t.date >= ?")
            params.append(parse_date(date_from, "from"))
        date_to = args.get("to")
        if date_to:
            clauses.append("t.date <= ?")
            params.append(parse_date(date_to, "to"))
        category = args.get("category")
        if category:
            clauses.append("t.category_id = ?")
            params.append(str(category))
        query = args.get("q", "").strip()
        if query:
            fragment, param = db.icontains("t.note", query)
            clauses.append(fragment)
            params.append(param)
        return clauses, params

    @app.get("/api/transactions")
    @auth_required
    def list_transactions():
        db = get_db()
        args = request.args
        clauses, params = build_tx_filters(args)
        where = " AND ".join(clauses)

        try:
            page = max(1, int(args.get("page", 1)))
        except ValueError:
            page = 1
        page_size = 50

        total = db.execute(
            f"SELECT COUNT(*) AS n FROM transactions t WHERE {where}", params
        ).fetchone()["n"]
        sums = db.execute(
            f"SELECT COALESCE(SUM(CASE WHEN t.type = 'income' THEN t.amount ELSE 0 END), 0) AS incomes,"
            f" COALESCE(SUM(CASE WHEN t.type = 'expense' THEN t.amount ELSE 0 END), 0) AS expenses"
            f" FROM transactions t WHERE {where}",
            params,
        ).fetchone()
        rows = db.execute(
            TX_SELECT + f" WHERE {where} ORDER BY t.date DESC, t.created_at DESC LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
        return jsonify({
            "data": [tx_dict(r) for r in rows],
            "meta": {"page": page, "page_size": page_size, "total": total,
                     "pages": max(1, (total + page_size - 1) // page_size),
                     "incomes": to_money(sums["incomes"]),
                     "expenses": to_money(sums["expenses"])},
        })

    @app.post("/api/transactions")
    @auth_required
    def create_transaction():
        db = get_db()
        if db.is_guest(g.user):
            used = guest_info(db, g.user)["used"]
            if used >= GUEST_TRANSACTION_LIMIT:
                raise ApiError(
                    "GUEST_LIMIT",
                    f"Гостевой режим: доступно не более {GUEST_TRANSACTION_LIMIT} операций. "
                    "Зарегистрируйтесь, чтобы продолжать без ограничений — данные сохранятся.",
                    403,
                )
        data = get_body()
        tx_type = data.get("type")
        if tx_type not in ("income", "expense"):
            raise ApiError("VALIDATION_ERROR", "Укажите тип операции",
                           fields={"type": "income или expense"})
        amount = parse_amount(data.get("amount"))
        tx_date = parse_date(data.get("date"))
        note = parse_note(data.get("note"))
        category = category_row(data.get("category_id"), tx_type)

        tx_id = new_id()
        db.execute(
            "INSERT INTO transactions (id, user_id, type, amount, date, category_id, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tx_id, g.user["id"], tx_type, amount, tx_date, category["id"], note),
        )
        db.commit()
        return jsonify({"data": tx_dict(tx_payload(db, tx_id))}), 201

    @app.put("/api/transactions/<tx_id>")
    @auth_required
    def update_transaction(tx_id):
        db = get_db()
        current = tx_payload(db, tx_id)
        data = get_body()

        tx_type = data.get("type", current["type"])
        if tx_type not in ("income", "expense"):
            raise ApiError("VALIDATION_ERROR", "Укажите тип операции",
                           fields={"type": "income или expense"})
        amount = parse_amount(data.get("amount", to_money(current["amount"])))
        tx_date = parse_date(data.get("date", current["date"]))
        note = parse_note(data.get("note", current["note"]))
        category = category_row(data.get("category_id", current["category_id"]), tx_type)

        db.execute(
            "UPDATE transactions SET type = ?, amount = ?, date = ?, category_id = ?,"
            " note = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?",
            (tx_type, amount, tx_date, category["id"], note, current["id"], g.user["id"]),
        )
        db.commit()
        return jsonify({"data": tx_dict(tx_payload(db, current["id"]))})

    @app.delete("/api/transactions/<tx_id>")
    @auth_required
    def delete_transaction(tx_id):
        db = get_db()
        current = tx_payload(db, tx_id)
        db.execute("DELETE FROM transactions WHERE id = ? AND user_id = ?",
                   (current["id"], g.user["id"]))
        db.commit()
        return jsonify({"data": {"id": current["id"], "deleted": True}})

    # -----------------------------------------------------------------------
    # Планирование: лимиты по категориям
    # -----------------------------------------------------------------------

    def facts_by_category(db, month: str) -> dict[str, int]:
        date_from, date_to = month_bounds(month)
        rows = db.execute(
            "SELECT category_id, SUM(amount) AS total FROM transactions"
            " WHERE user_id = ? AND type = 'expense' AND date >= ? AND date <= ?"
            " GROUP BY category_id",
            (g.user["id"], date_from, date_to),
        ).fetchall()
        return {r["category_id"]: r["total"] for r in rows}

    def limit_status(limit_cents: int, fact_cents: int) -> tuple:
        if limit_cents <= 0:
            return None, "ok" if fact_cents == 0 else "over"
        pct = round(fact_cents / limit_cents * 100, 1)
        if fact_cents > limit_cents:
            status = "over"
        elif pct > 80:
            status = "near"
        else:
            status = "ok"
        return pct, status

    def budget_items(db, month: str) -> list[dict]:
        rows = db.execute(
            "SELECT b.category_id, b.limit_amount, c.name"
            " FROM budgets b JOIN categories c ON c.id = b.category_id"
            " WHERE b.user_id = ? AND b.month = ? ORDER BY c.name",
            (g.user["id"], month),
        ).fetchall()
        facts = facts_by_category(db, month)
        items = []
        for row in rows:
            fact = facts.get(row["category_id"], 0)
            pct, status = limit_status(row["limit_amount"], fact)
            items.append({
                "category_id": row["category_id"],
                "name": row["name"],
                "limit": to_money(row["limit_amount"]),
                "fact": to_money(fact),
                "left": to_money(row["limit_amount"] - fact),
                "pct": pct,
                "status": status,
            })
        return items

    @app.get("/api/budget/<month>")
    @auth_required
    def get_budget(month):
        month = parse_month(month)
        items = budget_items(get_db(), month)
        plan_total = sum(int(round(i["limit"] * 100)) for i in items)
        fact_total = sum(int(round(i["fact"] * 100)) for i in items)
        return jsonify({
            "data": {
                "month": month,
                "items": items,
                "totals": {"plan": to_money(plan_total), "fact": to_money(fact_total),
                           "left": to_money(plan_total - fact_total)},
            }
        })

    @app.put("/api/budget/<month>/<category_id>")
    @auth_required
    def set_limit(month, category_id):
        month = parse_month(month)
        data = get_body()
        limit_cents = parse_amount(data.get("limit_amount"), "limit_amount", allow_zero=True)
        category = category_row(category_id, "expense")
        db = get_db()
        db.execute(
            "INSERT INTO budgets (id, user_id, month, category_id, limit_amount)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (user_id, month, category_id)"
            " DO UPDATE SET limit_amount = excluded.limit_amount",
            (new_id(), g.user["id"], month, category["id"], limit_cents),
        )
        db.commit()
        items = [i for i in budget_items(db, month) if i["category_id"] == category["id"]]
        return jsonify({"data": items[0] if items else None})

    @app.delete("/api/budget/<month>/<category_id>")
    @auth_required
    def delete_limit(month, category_id):
        month = parse_month(month)
        db = get_db()
        cur = db.execute(
            "DELETE FROM budgets WHERE user_id = ? AND month = ? AND category_id = ?",
            (g.user["id"], month, str(category_id)),
        )
        db.commit()
        if cur.rowcount == 0:
            raise ApiError("NOT_FOUND", "Лимит не найден", 404)
        return jsonify({"data": {"month": month, "category_id": str(category_id), "deleted": True}})

    @app.post("/api/budget/<month>/copy-from-prev")
    @auth_required
    def copy_limits_from_prev(month):
        month = parse_month(month)
        source = prev_month(month)
        db = get_db()
        rows = db.execute(
            "SELECT category_id, limit_amount FROM budgets WHERE user_id = ? AND month = ?",
            (g.user["id"], source),
        ).fetchall()
        if not rows:
            raise ApiError("NOT_FOUND", f"В месяце {source} нет лимитов для копирования", 404)
        db.execute("DELETE FROM budgets WHERE user_id = ? AND month = ?", (g.user["id"], month))
        for row in rows:
            db.execute(
                "INSERT INTO budgets (id, user_id, month, category_id, limit_amount)"
                " VALUES (?, ?, ?, ?, ?)",
                (new_id(), g.user["id"], month, row["category_id"], row["limit_amount"]),
            )
        db.commit()
        return jsonify({"data": {"month": month, "from": source, "copied": len(rows)}})

    # -----------------------------------------------------------------------
    # Сводка для обзора
    # -----------------------------------------------------------------------

    @app.get("/api/summary/<month>")
    @auth_required
    def get_summary(month):
        month = parse_month(month)
        db = get_db()
        date_from, date_to = month_bounds(month)

        sums = db.execute(
            "SELECT type, COALESCE(SUM(amount), 0) AS total FROM transactions"
            " WHERE user_id = ? AND date >= ? AND date <= ? GROUP BY type",
            (g.user["id"], date_from, date_to),
        ).fetchall()
        by_type = {r["type"]: r["total"] for r in sums}
        incomes = by_type.get("income", 0)
        expenses = by_type.get("expense", 0)

        items = budget_items(db, month)
        plan_total = sum(int(round(i["limit"] * 100)) for i in items)
        plan_fact = sum(int(round(i["fact"] * 100)) for i in items)

        last_rows = db.execute(
            TX_SELECT + " WHERE t.user_id = ? AND t.date >= ? AND t.date <= ?"
            " ORDER BY t.date DESC, t.created_at DESC LIMIT 5",
            (g.user["id"], date_from, date_to),
        ).fetchall()

        plan_pct = round(plan_fact / plan_total * 100, 1) if plan_total > 0 else None
        return jsonify({
            "data": {
                "month": month,
                "incomes": to_money(incomes),
                "expenses": to_money(expenses),
                "balance": to_money(incomes - expenses),
                "plan": {
                    "total": to_money(plan_total),
                    "fact": to_money(plan_fact),
                    "left": to_money(plan_total - plan_fact),
                    "pct": plan_pct,
                    "has_limits": bool(items),
                },
                "categories": items,
                "last": [tx_dict(r) for r in last_rows],
            }
        })

    # -----------------------------------------------------------------------
    # Аналитика: динамика, структура, сравнение периодов
    # -----------------------------------------------------------------------

    @app.get("/api/analytics/monthly")
    @auth_required
    def analytics_monthly():
        db = get_db()
        try:
            months = int(request.args.get("months", 12))
        except (TypeError, ValueError):
            raise ApiError("VALIDATION_ERROR", "Параметр months должен быть числом")
        if months < 1 or months > 60:
            raise ApiError("VALIDATION_ERROR", "Параметр months — от 1 до 60")
        to = parse_month(request.args.get("to") or date.today().strftime("%Y-%m"))
        month_list = month_range(to, months)
        start = month_bounds(month_list[0])[0]
        end = month_bounds(month_list[-1])[1]

        rows = db.execute(
            "SELECT substr(date, 1, 7) AS month, type, COALESCE(SUM(amount), 0) AS total"
            " FROM transactions WHERE user_id = ? AND date >= ? AND date <= ?"
            " GROUP BY substr(date, 1, 7), type",
            (g.user["id"], start, end),
        ).fetchall()
        agg = {}
        for r in rows:
            agg[(r["month"], r["type"])] = r["total"]

        items = []
        for m in month_list:
            inc = agg.get((m, "income"), 0)
            exp = agg.get((m, "expense"), 0)
            bal = inc - exp
            items.append({
                "month": m,
                "income": to_money(inc),
                "expense": to_money(exp),
                "balance": to_money(bal),
                "savings_rate": round(bal / inc * 100, 1) if inc > 0 else None,
            })
        return jsonify({"data": {"to": to, "months": months, "items": items}})

    @app.get("/api/analytics/categories")
    @auth_required
    def analytics_categories():
        db = get_db()
        tx_type = request.args.get("type", "expense")
        if tx_type not in ("income", "expense"):
            raise ApiError("VALIDATION_ERROR", "Тип должен быть income или expense",
                           fields={"type": "income или expense"})
        default_from, default_to = month_bounds(date.today().strftime("%Y-%m"))
        date_from = parse_date(request.args.get("from") or default_from, "from")
        date_to = parse_date(request.args.get("to") or default_to, "to")
        if date_from > date_to:
            raise ApiError("VALIDATION_ERROR", "Дата начала больше даты окончания",
                           fields={"from": "Позже даты окончания"})

        rows = db.execute(
            "SELECT c.id AS category_id, c.name, SUM(t.amount) AS total, COUNT(*) AS cnt"
            " FROM transactions t JOIN categories c ON c.id = t.category_id"
            " WHERE t.user_id = ? AND t.type = ? AND t.date >= ? AND t.date <= ?"
            " GROUP BY c.id, c.name ORDER BY SUM(t.amount) DESC, c.name",
            (g.user["id"], tx_type, date_from, date_to),
        ).fetchall()
        grand = sum(r["total"] for r in rows)
        items = [{
            "category_id": r["category_id"],
            "name": r["name"],
            "amount": to_money(r["total"]),
            "share": round(r["total"] / grand * 100, 1) if grand else 0.0,
            "count": r["cnt"],
        } for r in rows]
        return jsonify({"data": {
            "from": date_from, "to": date_to, "type": tx_type,
            "total": to_money(grand), "items": items,
        }})

    @app.get("/api/analytics/compare")
    @auth_required
    def analytics_compare():
        db = get_db()
        args = request.args
        vals = {}
        for name in ("from1", "to1", "from2", "to2"):
            if not args.get(name):
                raise ApiError("VALIDATION_ERROR", f"Параметр {name} обязателен",
                               fields={name: "Обязательное поле"})
            vals[name] = parse_date(args.get(name), name)
        for p in ("1", "2"):
            if vals[f"from{p}"] > vals[f"to{p}"]:
                raise ApiError("VALIDATION_ERROR", "Дата начала больше даты окончания",
                               fields={f"from{p}": "Позже даты окончания"})

        def totals(date_from, date_to):
            rows = db.execute(
                "SELECT type, COALESCE(SUM(amount), 0) AS total FROM transactions"
                " WHERE user_id = ? AND date >= ? AND date <= ? GROUP BY type",
                (g.user["id"], date_from, date_to),
            ).fetchall()
            by = {r["type"]: r["total"] for r in rows}
            inc = by.get("income", 0)
            exp = by.get("expense", 0)
            return {
                "from": date_from, "to": date_to,
                "income": to_money(inc), "expense": to_money(exp),
                "balance": to_money(inc - exp),
            }

        def by_category(date_from, date_to):
            rows = db.execute(
                "SELECT t.type, c.id AS category_id, c.name, SUM(t.amount) AS total"
                " FROM transactions t JOIN categories c ON c.id = t.category_id"
                " WHERE t.user_id = ? AND t.date >= ? AND t.date <= ?"
                " GROUP BY t.type, c.id, c.name",
                (g.user["id"], date_from, date_to),
            ).fetchall()
            return {(r["type"], r["category_id"]): r for r in rows}

        p1 = totals(vals["from1"], vals["to1"])
        p2 = totals(vals["from2"], vals["to2"])
        cats1 = by_category(vals["from1"], vals["to1"])
        cats2 = by_category(vals["from2"], vals["to2"])

        raw = []
        for key in set(cats1) | set(cats2):
            row = cats2.get(key) or cats1[key]
            a1 = cats1[key]["total"] if key in cats1 else 0
            a2 = cats2[key]["total"] if key in cats2 else 0
            raw.append((-abs(a2 - a1), key, row, a1, a2))
        raw.sort(key=lambda t: (t[0], t[3]))

        categories = []
        growth = []
        decline = []
        for _minus_abs, key, row, a1, a2 in raw:
            diff = a2 - a1
            item = {
                "type": key[0],
                "category_id": key[1],
                "name": row["name"],
                "amount1": to_money(a1),
                "amount2": to_money(a2),
                "diff": to_money(diff),
                "pct": round(diff / a1 * 100, 1) if a1 > 0 else None,
            }
            categories.append(item)
            if diff > 0:
                growth.append((diff, item))
            elif diff < 0:
                decline.append((diff, item))
        growth.sort(key=lambda t: (-t[0], t[1]["name"]))
        decline.sort(key=lambda t: (t[0], t[1]["name"]))

        return jsonify({"data": {
            "period1": p1, "period2": p2,
            "categories": categories,
            "growth": [i for _, i in growth[:3]],
            "decline": [i for _, i in decline[:3]],
        }})

    # -----------------------------------------------------------------------
    # ИИ-помощник: чат, операции, категории, аналитика, лимиты
    # -----------------------------------------------------------------------

    AI_MUTATING_TOOLS = {
        "add_transaction", "create_category", "rename_category", "delete_category",
        "delete_transaction", "set_limit", "delete_limit",
    }
    AI_CONFIRM_TOOLS = {"delete_category", "delete_transaction", "delete_limit"}

    def ai_today():
        return ai_chat.local_today(
            current_app.config.get("TZ_OFFSET_HOURS", ai_chat.DEFAULT_TZ_OFFSET_HOURS)
        )

    def ai_serializer():
        return URLSafeTimedSerializer(current_app.secret_key, salt="ai-confirm")

    def ai_norm_kind(value):
        text = str(value or "").strip().lower()
        if text in ("income", "доход", "доходы", "поступление"):
            return "income"
        if text in ("expense", "расход", "расходы", "трата", "траты"):
            return "expense"
        return None

    def ai_parse_date(value, field="date"):
        """Дата от модели: принимаем и ГГГГ-ММ-ДД, и ДД.ММ.ГГГГ / ДД.ММ."""
        text = str(value or "").strip()
        match = re.match(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?$", text)
        if match:
            day, mon = int(match.group(1)), int(match.group(2))
            year = int(match.group(3)) if match.group(3) else ai_today().year
            text = f"{year:04d}-{mon:02d}-{day:02d}"
        return parse_date(text, field)

    def ai_month_arg(args):
        raw = args.get("month")
        if raw in (None, ""):
            return ai_today().strftime("%Y-%m")
        return parse_month(raw)

    def ai_categories_rows(db, kind=None):
        sql = "SELECT * FROM categories WHERE user_id = ?"
        params = [g.user["id"]]
        if kind in ("income", "expense"):
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY is_default DESC, name"
        return [dict(r) for r in db.execute(sql, params).fetchall()]

    def ai_require_category(db, name, kind=None):
        """Найти категорию пользователя по названию/синониму или понятно объяснить, почему не вышло."""
        if not str(name or "").strip():
            raise ApiError("VALIDATION_ERROR", "Не указана категория")
        row = ai_chat.find_category(name, ai_categories_rows(db, kind), kind)
        if row is None:
            pool = ai_categories_rows(db, kind)
            names = ", ".join(c["name"] for c in pool) or "нет"
            what = "расходов" if kind == "expense" else "доходов" if kind == "income" else "операций"
            if kind is None and any(ai_chat.norm_text(c["name"]) == ai_chat.norm_text(name) for c in pool):
                raise ApiError("VALIDATION_ERROR",
                               f"Название «{name}» есть и среди доходов, и среди расходов — уточните тип категории")
            raise ApiError("NOT_FOUND", f"Категория «{name}» не найдена. Доступные категории {what}: {names}.")
        return row

    # --- инструменты (действия, доступные ИИ-помощнику) ---

    def ai_tool_add_transaction(args, confirmed=False):
        db = get_db()
        tx_type = ai_norm_kind(args.get("type"))
        if tx_type is None:
            raise ApiError("VALIDATION_ERROR", "Тип операции должен быть income (доход) или expense (расход)")
        amount = parse_amount(args.get("amount"))
        tx_date = ai_parse_date(args.get("date") or ai_today().isoformat())
        category = ai_require_category(db, args.get("category"), tx_type)
        note = parse_note(args.get("note"))
        if not note:
            # Страховка: модель не заполнила описание — берём текст пользователя
            # без суммы, даты и слов-команд, если он не совпадает с категорией
            note = parse_note(ai_chat.derive_note(
                getattr(g, "ai_user_text", ""), category["name"], ai_today()))
        if db.is_guest(g.user):
            used = guest_info(db, g.user)["used"]
            if used >= GUEST_TRANSACTION_LIMIT:
                raise ApiError(
                    "GUEST_LIMIT",
                    f"Гостевой режим: доступно не более {GUEST_TRANSACTION_LIMIT} операций. "
                    "Зарегистрируйтесь, чтобы продолжать без ограничений — данные сохранятся.",
                    403,
                )
        tx_id = new_id()
        db.execute(
            "INSERT INTO transactions (id, user_id, type, amount, date, category_id, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tx_id, g.user["id"], tx_type, amount, tx_date, category["id"], note),
        )
        db.commit()
        return {"ok": True, "transaction": tx_dict(tx_payload(db, tx_id))}

    def ai_tool_list_categories(args, confirmed=False):
        kind = ai_norm_kind(args.get("kind"))
        rows = ai_categories_rows(get_db(), kind)
        return {"ok": True, "categories": [{"name": r["name"], "kind": r["kind"]} for r in rows]}

    def ai_tool_create_category(args, confirmed=False):
        db = get_db()
        forbid_guest(db)
        name = parse_name(args.get("name"))
        kind = ai_norm_kind(args.get("kind"))
        if kind is None:
            raise ApiError("VALIDATION_ERROR", "Укажите тип категории: expense (расход) или income (доход)")
        name_eq, name_param = db.casefold_equals("name", name)
        dup = db.execute(
            f"SELECT 1 FROM categories WHERE user_id = ? AND kind = ? AND {name_eq}",
            (g.user["id"], kind, name_param),
        ).fetchone()
        if dup:
            raise ApiError("VALIDATION_ERROR", "Категория с таким названием уже есть")
        category_id = new_id()
        db.execute(
            "INSERT INTO categories (id, user_id, name, kind) VALUES (?, ?, ?, ?)",
            (category_id, g.user["id"], name, kind),
        )
        db.commit()
        return {"ok": True, "category": {"id": category_id, "name": name, "kind": kind}}

    def ai_tool_rename_category(args, confirmed=False):
        db = get_db()
        forbid_guest(db)
        kind = ai_norm_kind(args.get("kind"))
        current = ai_require_category(db, args.get("name"), kind)
        new_name = parse_name(args.get("new_name"))
        name_eq, name_param = db.casefold_equals("name", new_name)
        dup = db.execute(
            f"SELECT 1 FROM categories WHERE user_id = ? AND kind = ?"
            f" AND {name_eq} AND id != ?",
            (g.user["id"], current["kind"], name_param, current["id"]),
        ).fetchone()
        if dup:
            raise ApiError("VALIDATION_ERROR", "Категория с таким названием уже есть")
        db.execute("UPDATE categories SET name = ? WHERE id = ? AND user_id = ?",
                   (new_name, current["id"], g.user["id"]))
        db.commit()
        return {"ok": True, "old_name": current["name"],
                "category": {"id": current["id"], "name": new_name, "kind": current["kind"]}}

    def ai_tool_delete_category(args, confirmed=False):
        db = get_db()
        forbid_guest(db)
        current = ai_require_category(db, args.get("name"), ai_norm_kind(args.get("kind")))
        if not confirmed:
            return {"confirmation_required": True,
                    "description": f"удалить категорию «{current['name']}»?"}
        used_tx = db.execute(
            "SELECT COUNT(*) AS n FROM transactions WHERE category_id = ? AND user_id = ?",
            (current["id"], g.user["id"]),
        ).fetchone()["n"]
        used_budget = db.execute(
            "SELECT COUNT(*) AS n FROM budgets WHERE category_id = ? AND user_id = ?",
            (current["id"], g.user["id"]),
        ).fetchone()["n"]
        if used_tx or used_budget:
            raise ApiError(
                "CONFLICT",
                f"Категорию «{current['name']}» нельзя удалить: по ней есть операции ({used_tx}) "
                f"или лимиты ({used_budget}). Сначала удалите или перенесите связанные записи.",
                409,
            )
        db.execute("DELETE FROM categories WHERE id = ? AND user_id = ?",
                   (current["id"], g.user["id"]))
        db.commit()
        return {"ok": True, "name": current["name"]}

    def ai_tool_list_transactions(args, confirmed=False):
        db = get_db()
        clauses = ["t.user_id = ?"]
        params = [g.user["id"]]
        tx_type = ai_norm_kind(args.get("type"))
        if tx_type:
            clauses.append("t.type = ?")
            params.append(tx_type)
        if args.get("date_from"):
            clauses.append("t.date >= ?")
            params.append(ai_parse_date(args.get("date_from"), "date_from"))
        if args.get("date_to"):
            clauses.append("t.date <= ?")
            params.append(ai_parse_date(args.get("date_to"), "date_to"))
        if args.get("category"):
            category = ai_require_category(db, args.get("category"), tx_type)
            clauses.append("t.category_id = ?")
            params.append(category["id"])
        try:
            limit = int(args.get("limit", 10))
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, 50))
        rows = db.execute(
            TX_SELECT + " WHERE " + " AND ".join(clauses)
            + " ORDER BY t.date DESC, t.created_at DESC LIMIT ?",
            params + [limit],
        ).fetchall()
        items = [tx_dict(r) for r in rows]
        return {"ok": True, "count": len(items), "items": items}

    def ai_tool_delete_transaction(args, confirmed=False):
        db = get_db()
        tx_id = str(args.get("id") or "").strip()
        if not tx_id:
            raise ApiError("VALIDATION_ERROR", "Не указан идентификатор операции")
        current = tx_payload(db, tx_id)
        if not confirmed:
            kind = "доход" if current["type"] == "income" else "расход"
            description = (f"удалить {kind} {ai_chat.fmt_money(to_money(current['amount']))} — "
                           f"{current['category_name']} от {ai_chat.fmt_date(current['date'])}?")
            return {"confirmation_required": True, "description": description}
        db.execute("DELETE FROM transactions WHERE id = ? AND user_id = ?",
                   (current["id"], g.user["id"]))
        db.commit()
        return {"ok": True, "transaction": tx_dict(current)}

    def ai_tool_get_summary(args, confirmed=False):
        db = get_db()
        month = ai_month_arg(args)
        date_from, date_to = month_bounds(month)
        rows = db.execute(
            "SELECT type, COALESCE(SUM(amount), 0) AS total FROM transactions"
            " WHERE user_id = ? AND date >= ? AND date <= ? GROUP BY type",
            (g.user["id"], date_from, date_to),
        ).fetchall()
        by_type = {r["type"]: r["total"] for r in rows}
        incomes = by_type.get("income", 0)
        expenses = by_type.get("expense", 0)
        count = db.execute(
            "SELECT COUNT(*) AS n FROM transactions"
            " WHERE user_id = ? AND date >= ? AND date <= ?",
            (g.user["id"], date_from, date_to),
        ).fetchone()["n"]
        return {"ok": True, "month": month, "incomes": to_money(incomes),
                "expenses": to_money(expenses), "balance": to_money(incomes - expenses),
                "count": count}

    def ai_tool_get_category_structure(args, confirmed=False):
        db = get_db()
        month = ai_month_arg(args)
        tx_type = ai_norm_kind(args.get("type")) or "expense"
        date_from, date_to = month_bounds(month)
        rows = db.execute(
            "SELECT c.id AS category_id, c.name, SUM(t.amount) AS total, COUNT(*) AS cnt"
            " FROM transactions t JOIN categories c ON c.id = t.category_id"
            " WHERE t.user_id = ? AND t.type = ? AND t.date >= ? AND t.date <= ?"
            " GROUP BY c.id, c.name ORDER BY SUM(t.amount) DESC, c.name",
            (g.user["id"], tx_type, date_from, date_to),
        ).fetchall()
        grand = sum(r["total"] for r in rows)
        items = [{
            "name": r["name"],
            "amount": to_money(r["total"]),
            "share": round(r["total"] / grand * 100, 1) if grand else 0.0,
            "count": r["cnt"],
        } for r in rows]
        return {"ok": True, "month": month, "type": tx_type,
                "total": to_money(grand), "items": items}

    def ai_tool_get_monthly_dynamics(args, confirmed=False):
        db = get_db()
        to_month = ai_month_arg(args)
        try:
            months = int(args.get("months", 6))
        except (TypeError, ValueError):
            months = 6
        if months < 1 or months > 24:
            raise ApiError("VALIDATION_ERROR", "Параметр months — от 1 до 24")
        month_list = month_range(to_month, months)
        start = month_bounds(month_list[0])[0]
        end = month_bounds(month_list[-1])[1]
        rows = db.execute(
            "SELECT substr(date, 1, 7) AS month, type, COALESCE(SUM(amount), 0) AS total"
            " FROM transactions WHERE user_id = ? AND date >= ? AND date <= ?"
            " GROUP BY substr(date, 1, 7), type",
            (g.user["id"], start, end),
        ).fetchall()
        agg = {(r["month"], r["type"]): r["total"] for r in rows}
        items = []
        for m in month_list:
            inc = agg.get((m, "income"), 0)
            exp = agg.get((m, "expense"), 0)
            balance = inc - exp
            items.append({
                "month": m,
                "income": to_money(inc),
                "expense": to_money(exp),
                "balance": to_money(balance),
                "savings_rate": round(balance / inc * 100, 1) if inc > 0 else None,
            })
        return {"ok": True, "to": to_month, "months": months, "items": items}

    def ai_tool_compare_periods(args, confirmed=False):
        db = get_db()
        vals = {name: ai_parse_date(args.get(name), name)
                for name in ("from1", "to1", "from2", "to2")}
        for suffix in ("1", "2"):
            if vals[f"from{suffix}"] > vals[f"to{suffix}"]:
                raise ApiError("VALIDATION_ERROR", "Дата начала больше даты окончания")

        def totals(date_from, date_to):
            rows = db.execute(
                "SELECT type, COALESCE(SUM(amount), 0) AS total FROM transactions"
                " WHERE user_id = ? AND date >= ? AND date <= ? GROUP BY type",
                (g.user["id"], date_from, date_to),
            ).fetchall()
            by = {r["type"]: r["total"] for r in rows}
            inc = by.get("income", 0)
            exp = by.get("expense", 0)
            return {"from": date_from, "to": date_to, "income": to_money(inc),
                    "expense": to_money(exp), "balance": to_money(inc - exp)}

        def by_category(date_from, date_to):
            rows = db.execute(
                "SELECT t.type, c.id AS category_id, c.name, SUM(t.amount) AS total"
                " FROM transactions t JOIN categories c ON c.id = t.category_id"
                " WHERE t.user_id = ? AND t.date >= ? AND t.date <= ?"
                " GROUP BY t.type, c.id, c.name",
                (g.user["id"], date_from, date_to),
            ).fetchall()
            return {(r["type"], r["category_id"]): r for r in rows}

        p1 = totals(vals["from1"], vals["to1"])
        p2 = totals(vals["from2"], vals["to2"])
        cats1 = by_category(vals["from1"], vals["to1"])
        cats2 = by_category(vals["from2"], vals["to2"])
        categories, growth, decline = [], [], []
        for key in set(cats1) | set(cats2):
            row = cats2.get(key) or cats1[key]
            a1 = cats1[key]["total"] if key in cats1 else 0
            a2 = cats2[key]["total"] if key in cats2 else 0
            diff = a2 - a1
            item = {
                "type": key[0],
                "name": row["name"],
                "amount1": to_money(a1),
                "amount2": to_money(a2),
                "diff": to_money(diff),
                "pct": round(diff / a1 * 100, 1) if a1 > 0 else None,
            }
            categories.append(item)
            if diff > 0:
                growth.append(item)
            elif diff < 0:
                decline.append(item)
        growth.sort(key=lambda i: (-i["diff"], i["name"]))
        decline.sort(key=lambda i: (i["diff"], i["name"]))
        categories.sort(key=lambda i: (-abs(i["diff"]), i["name"]))
        return {"ok": True, "period1": p1, "period2": p2, "categories": categories,
                "growth": growth[:3], "decline": decline[:3]}

    def ai_tool_get_budget(args, confirmed=False):
        db = get_db()
        month = ai_month_arg(args)
        items = budget_items(db, month)
        plan_total = sum(int(round(i["limit"] * 100)) for i in items)
        fact_total = sum(int(round(i["fact"] * 100)) for i in items)
        return {"ok": True, "month": month, "items": items,
                "totals": {"plan": to_money(plan_total), "fact": to_money(fact_total),
                           "left": to_money(plan_total - fact_total)}}

    def ai_tool_set_limit(args, confirmed=False):
        db = get_db()
        month = ai_month_arg(args)
        limit_cents = parse_amount(args.get("amount"), "amount", allow_zero=True)
        category = ai_require_category(db, args.get("category"), "expense")
        db.execute(
            "INSERT INTO budgets (id, user_id, month, category_id, limit_amount)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (user_id, month, category_id)"
            " DO UPDATE SET limit_amount = excluded.limit_amount",
            (new_id(), g.user["id"], month, category["id"], limit_cents),
        )
        db.commit()
        items = [i for i in budget_items(db, month) if i["category_id"] == category["id"]]
        return {"ok": True, "month": month, "item": items[0]}

    def ai_tool_delete_limit(args, confirmed=False):
        db = get_db()
        month = ai_month_arg(args)
        category = ai_require_category(db, args.get("category"), "expense")
        exists = db.execute(
            "SELECT 1 FROM budgets WHERE user_id = ? AND month = ? AND category_id = ?",
            (g.user["id"], month, category["id"]),
        ).fetchone()
        if exists is None:
            raise ApiError("NOT_FOUND",
                           f"Лимит на категорию «{category['name']}» за {ai_chat.month_label(month)} не задан")
        if not confirmed:
            return {"confirmation_required": True,
                    "description": f"удалить лимит на категорию «{category['name']}» "
                                   f"за {ai_chat.month_label(month)}?"}
        db.execute("DELETE FROM budgets WHERE user_id = ? AND month = ? AND category_id = ?",
                   (g.user["id"], month, category["id"]))
        db.commit()
        return {"ok": True, "month": month, "name": category["name"]}

    AI_TOOL_HANDLERS = {
        "add_transaction": ai_tool_add_transaction,
        "list_categories": ai_tool_list_categories,
        "create_category": ai_tool_create_category,
        "rename_category": ai_tool_rename_category,
        "delete_category": ai_tool_delete_category,
        "list_transactions": ai_tool_list_transactions,
        "delete_transaction": ai_tool_delete_transaction,
        "get_summary": ai_tool_get_summary,
        "get_category_structure": ai_tool_get_category_structure,
        "get_monthly_dynamics": ai_tool_get_monthly_dynamics,
        "compare_periods": ai_tool_compare_periods,
        "get_budget": ai_tool_get_budget,
        "set_limit": ai_tool_set_limit,
        "delete_limit": ai_tool_delete_limit,
    }

    def ai_execute_tool(name, args, confirmed=False):
        handler = AI_TOOL_HANDLERS.get(name)
        if handler is None:
            return {"ok": False, "error": f"Неизвестное действие: {name}"}
        try:
            return handler(args if isinstance(args, dict) else {}, confirmed=confirmed)
        except ApiError as err:
            return {"ok": False, "error": err.message, "code": err.code}
        except Exception:  # noqa: BLE001 — ошибка инструмента не должна ронять чат
            current_app.logger.exception("Ошибка действия ИИ-помощника: %s", name)
            return {"ok": False, "error": "Не удалось выполнить действие из-за внутренней ошибки"}

    def ai_build_actions(tool_runs):
        """Карточки выполненных действий для чата и признак «перерисовать экран»."""
        actions = []
        refresh = False
        for run in tool_runs:
            result = run.get("result") or {}
            name = run.get("name")
            if not result.get("ok") or name not in AI_MUTATING_TOOLS:
                continue
            actions.append({
                "tool": name,
                "ok": True,
                "summary": ai_chat.describe_action(name, run.get("args") or {}, result),
            })
            refresh = True
            if name == "add_transaction":
                actions[-1]["undo"] = {
                    "method": "DELETE",
                    "url": f"/api/transactions/{(result.get('transaction') or {}).get('id', '')}",
                    "label": "Отменить",
                }
        return actions, refresh

    def ai_chat_payload(reply, engine, actions=None, pending=None, refresh=False):
        return jsonify({"data": {
            "reply": reply,
            "engine": engine,
            "actions": actions or [],
            "pending": pending,
            "refresh": refresh,
        }})

    @app.post("/api/ai/chat")
    @auth_required
    @limiter.limit("30 per minute")
    def ai_chat_endpoint():
        data = get_body()
        db = get_db()
        today = ai_today()
        mode = ai_chat.ai_mode(current_app.config)
        llm_on = ai_chat.ai_available(current_app.config) and mode != "off"

        # --- подтверждение удаления (подписанный токен из предыдущего ответа) ---
        confirm_token = data.get("confirm_token")
        if confirm_token is not None:
            if not isinstance(confirm_token, str) or not confirm_token:
                raise ApiError("VALIDATION_ERROR", "Некорректный токен подтверждения")
            try:
                payload = ai_serializer().loads(confirm_token, max_age=ai_chat.CONFIRM_TTL_SECONDS)
            except SignatureExpired:
                raise ApiError("CONFIRM_EXPIRED", "Время на подтверждение истекло. Повторите запрос.")
            except BadSignature:
                raise ApiError("CONFIRM_INVALID", "Подтверждение недействительно. Повторите запрос.")
            if not isinstance(payload, dict) or payload.get("uid") != g.user["id"]:
                raise ApiError("CONFIRM_INVALID", "Подтверждение недействительно. Повторите запрос.")
            tool = str(payload.get("tool") or "")
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            if tool not in AI_CONFIRM_TOOLS:
                raise ApiError("CONFIRM_INVALID", "Подтверждение недействительно. Повторите запрос.")
            result = ai_execute_tool(tool, args, confirmed=True)
            reply = ai_chat.format_reply(tool, args, result)
            actions, refresh = ai_build_actions([{"name": tool, "args": args, "result": result}])
            return ai_chat_payload(reply, "confirm", actions=actions, refresh=refresh)

        # --- обычное сообщение ---
        text = data.get("message")
        if not isinstance(text, str) or not text.strip():
            raise ApiError("VALIDATION_ERROR", "Введите сообщение", fields={"message": "Обязательное поле"})
        text = text.strip()
        if len(text) > ai_chat.MAX_MESSAGE_LEN:
            raise ApiError("VALIDATION_ERROR",
                           f"Сообщение слишком длинное — максимум {ai_chat.MAX_MESSAGE_LEN} символов",
                           fields={"message": "Слишком длинное сообщение"})
        history = ai_chat.sanitize_history(data.get("history"))

        if ai_chat.is_help_request(text):
            return ai_chat_payload(ai_chat.help_text(llm_on), "local")

        categories = ai_categories_rows(db)

        # 1) Быстрый разбор без ИИ (в режиме auto — до обращения к модели)
        local = None
        if mode != "always":
            local = ai_chat.parse_local_command(text, today, categories)
        if local:
            result = ai_execute_tool(local["tool"], local["args"])
            actions, refresh = ai_build_actions(
                [{"name": local["tool"], "args": local["args"], "result": result}])
            return ai_chat_payload(ai_chat.format_reply(local["tool"], local["args"], result),
                                   "local", actions=actions, refresh=refresh)

        # 2) Свободный текст — языковая модель
        if llm_on:
            g.ai_user_text = text  # исходный текст сообщения — для описания операции
            system_prompt = ai_chat.build_system_prompt(today, categories, db.is_guest(g.user))
            try:
                chat = ai_chat.run_llm_chat(text, history, system_prompt,
                                            ai_execute_tool, current_app.config)
            except ai_chat.LlmUnavailable as err:
                current_app.logger.warning("ИИ-помощник недоступен: %s", err)
                if mode == "always":
                    local = ai_chat.parse_local_command(text, today, categories)
                    if local:
                        result = ai_execute_tool(local["tool"], local["args"])
                        actions, refresh = ai_build_actions(
                            [{"name": local["tool"], "args": local["args"], "result": result}])
                        return ai_chat_payload(
                            ai_chat.format_reply(local["tool"], local["args"], result),
                            "local", actions=actions, refresh=refresh)
                return ai_chat_payload(ai_chat.FALLBACK_REPLY, "fallback")
            actions, refresh = ai_build_actions(chat["tool_runs"])
            pending = None
            if chat["pending"]:
                pending_info = chat["pending"]
                token = ai_serializer().dumps({
                    "uid": g.user["id"],
                    "tool": pending_info["tool"],
                    "args": pending_info["args"],
                })
                pending = {"token": token, "description": pending_info["description"]}
            return ai_chat_payload(chat["reply"], "ai", actions=actions,
                                   pending=pending, refresh=refresh)

        # 3) Запасной вариант: ИИ не настроен или отключён, а команда не распознана
        return ai_chat_payload(ai_chat.FALLBACK_REPLY, "fallback")

    # -----------------------------------------------------------------------
    # Выгрузка CSV (ТЗ, п. М6: UTF-8 с BOM, разделитель ";")
    # -----------------------------------------------------------------------

    @app.get("/api/export.csv")
    @auth_required
    def export_csv():
        db = get_db()
        clauses, params = build_tx_filters(request.args)
        where = " AND ".join(clauses)
        rows = db.execute(
            TX_SELECT + f" WHERE {where} ORDER BY t.date DESC, t.created_at DESC",
            params,
        ).fetchall()

        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
        writer.writerow(["Дата", "Тип", "Категория", "Описание", "Сумма"])
        for row in rows:
            writer.writerow([
                row["date"],
                "Доход" if row["type"] == "income" else "Расход",
                row["category_name"],
                row["note"],
                f"{row['amount'] / 100:.2f}",
            ])

        payload = "﻿" + buffer.getvalue()
        response = Response(payload, mimetype="text/csv; charset=utf-8")
        response.headers["Content-Disposition"] = "attachment; filename=operations.csv"
        return response

    # -----------------------------------------------------------------------
    # Служебные адреса и страница приложения
    # -----------------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        try:
            get_db().execute("SELECT 1").fetchone()
            return jsonify({"status": "ok"})
        except Exception:  # noqa: BLE001
            current_app.logger.exception("Проверка /healthz не удалась")
            return jsonify({"status": "error"}), 503

    @app.get("/")
    def index():
        return render_template("index.html")


def register_cli(app: Flask) -> None:
    import click

    @app.cli.command("cleanup-guests")
    @click.option("--days", default=GUEST_TTL_DAYS, type=int, show_default=True,
                  help="Возраст неактивности гостевых аккаунтов в днях")
    def cleanup_guests_command(days):
        """Удалить брошенные гостевые аккаунты старше указанного срока."""
        db = get_db()
        removed = cleanup_guests(db, days)
        db.commit()
        click.echo(f"Удалено гостевых аккаунтов: {removed}")


app = create_app()


if __name__ == "__main__":
    # Локальный запуск: python3 app.py (порт можно переопределить переменной PORT).
    # Служебная команда: python3 app.py cleanup-guests [дней]
    if len(sys.argv) > 1 and sys.argv[1] == "cleanup-guests":
        days = int(sys.argv[2]) if len(sys.argv) > 2 else GUEST_TTL_DAYS
        with app.app_context():
            database = get_db()
            removed = cleanup_guests(database, days)
            database.commit()
        print(f"Удалено гостевых аккаунтов: {removed}")
        sys.exit(0)
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
