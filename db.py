"""Хранилище данных трекера бюджета.

Два режима работы:
- PostgreSQL — если задан DATABASE_URL (postgres:// или postgresql://),
  используется драйвер psycopg; схему создают миграции Alembic;
- SQLite — файл DATABASE_PATH, локальная разработка и автотесты;
  схема создаётся автоматически при старте приложения.

Суммы хранятся в копейках (INTEGER), наружу отдаются в рублях с двумя знаками.
"""
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app, g

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "budget.db"

# Ограничение гостевого режима: не более 10 операций
GUEST_TRANSACTION_LIMIT = 10
# Брошенные гостевые аккаунты удаляются через 30 дней без активности
GUEST_TTL_DAYS = 30

DEFAULT_CATEGORIES = {
    "expense": [
        "Продукты",
        "Транспорт",
        "Жильё",
        "Связь и интернет",
        "Здоровье",
        "Одежда",
        "Развлечения",
        "Подписки",
        "Прочее",
    ],
    "income": [
        "Зарплата",
        "Фриланс",
        "Инвестиции",
        "Подработка",
        "Прочее",
    ],
}

# Схема для SQLite (локальная разработка, тесты).
SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              TEXT PRIMARY KEY,
    email           TEXT,
    password_hash   TEXT,
    display_name    TEXT CHECK (display_name IS NULL OR length(display_name) <= 60),
    phone           TEXT,
    is_guest        INTEGER NOT NULL DEFAULT 1,
    session_version INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email
    ON users(lower(email)) WHERE email IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone
    ON users(phone) WHERE phone IS NOT NULL;

CREATE TABLE IF NOT EXISTS categories (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name       TEXT NOT NULL CHECK (length(name) <= 40),
    kind       TEXT NOT NULL CHECK (kind IN ('income', 'expense')),
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_categories_user ON categories(user_id, kind);

CREATE TABLE IF NOT EXISTS transactions (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type        TEXT NOT NULL CHECK (type IN ('income', 'expense')),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    date        TEXT NOT NULL,
    category_id TEXT NOT NULL REFERENCES categories(id),
    note        TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_tx_user_date ON transactions(user_id, date DESC);
CREATE INDEX IF NOT EXISTS idx_tx_user_type_date ON transactions(user_id, type, date);
CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category_id);

CREATE TABLE IF NOT EXISTS budgets (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    month        TEXT NOT NULL CHECK (length(month) = 7),
    category_id  TEXT NOT NULL REFERENCES categories(id),
    limit_amount INTEGER NOT NULL CHECK (limit_amount >= 0),
    UNIQUE (user_id, month, category_id)
);

CREATE INDEX IF NOT EXISTS idx_budgets_user_month ON budgets(user_id, month);

CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at    TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_reset_tokens_user ON password_reset_tokens(user_id);
"""

# Новые колонки users, которые могли отсутствовать в старых SQLite-базах
USER_EXTRA_COLUMNS = {
    "email": "TEXT",
    "password_hash": "TEXT",
    "display_name": "TEXT",
    "is_guest": "INTEGER NOT NULL DEFAULT 1",
    "session_version": "INTEGER NOT NULL DEFAULT 1",
    "updated_at": "TEXT",
}


def _icontains_py(text, needle):
    return (
        isinstance(text, str) and isinstance(needle, str)
        and needle.casefold() in text.casefold()
    )


def _icasefold_eq_py(text, value):
    return (
        isinstance(text, str) and isinstance(value, str)
        and text.casefold() == value.casefold()
    )


class Database:
    """Тонкая обёртка над sqlite3/psycopg с общим набором методов.

    Позволяет писать запросы в одном стиле с плейсхолдерами «?»:
    для PostgreSQL они заменяются на «%s».
    """

    def __init__(self, conn, dialect: str):
        self.conn = conn
        self.dialect = dialect

    # --- выполнение запросов ---

    def execute(self, sql: str, params=()):
        if self.dialect == "postgres":
            sql = _to_postgres_sql(sql)
        return self.conn.execute(sql, tuple(params))

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()

    # --- особенности диалектов ---

    def icontains(self, column: str, needle: str):
        """Фрагмент WHERE для регистронезависимого поиска подстроки.

        Возвращает пару (sql, параметр).
        """
        if self.dialect == "sqlite":
            return f"icontains({column}, ?)", needle
        escaped = (
            needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        return f"{column} ILIKE %s ESCAPE '\\'", f"%{escaped}%"

    def casefold_equals(self, column: str, value: str):
        """Фрагмент WHERE: значение колонки равно строке без учёта регистра.

        В SQLite функция lower() не знает кириллицу, поэтому используется
        зарегистрированная функция icasefold_eq.
        """
        if self.dialect == "sqlite":
            return f"icasefold_eq({column}, ?)", value
        return f"lower({column}) = ?", value.lower()

    def adapt_ts(self, value: datetime | None):
        """Привести момент времени к формату, понятному драйверу."""
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        if self.dialect == "sqlite":
            return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return value.astimezone(timezone.utc)

    def is_guest(self, user) -> bool:
        return bool(user["is_guest"])


def _to_postgres_sql(sql: str) -> str:
    """Перевод SQL из стиля SQLite в стиль PostgreSQL."""
    sql = sql.replace("datetime('now')", "CURRENT_TIMESTAMP")
    sql = sql.replace("COLLATE NOCASE", "")
    # Плейсхолдеры «?» вне строковых литералов → «%s»
    result = []
    in_quote = False
    for ch in sql:
        if ch == "'":
            in_quote = not in_quote
            result.append(ch)
        elif ch == "?" and not in_quote:
            result.append("%s")
        else:
            result.append(ch)
    return "".join(result)


def _is_postgres_url(url: str) -> bool:
    return url.startswith(("postgres://", "postgresql://"))


def _normalize_pg_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://"):]
    return url


def _resolve_settings(app) -> None:
    """Прочитать настройки БД из конфигурации приложения и окружения."""
    url = app.config.get("DATABASE_URL")
    if url is None:
        url = os.environ.get("DATABASE_URL", "")
    path = app.config.get("DATABASE_PATH")
    if not path:
        path = os.environ.get("DATABASE_PATH") or str(DEFAULT_DB_PATH)
    app.config["DATABASE_URL"] = url or ""
    app.config["DATABASE_PATH"] = str(path)
    app.config["DB_DIALECT"] = "postgres" if _is_postgres_url(url or "") else "sqlite"


def get_db() -> Database:
    """Соединение на запрос, кладётся в контекст Flask."""
    if "db" not in g:
        cfg = current_app.config
        if cfg["DB_DIALECT"] == "postgres":
            import psycopg
            from psycopg.rows import dict_row

            conn = psycopg.connect(
                _normalize_pg_url(cfg["DATABASE_URL"]),
                row_factory=dict_row,
            )
            g.db = Database(conn, "postgres")
        else:
            conn = sqlite3.connect(cfg["DATABASE_PATH"])
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            # Поиск без учёта регистра по кириллице: встроенный LIKE
            # регистронезависим только для латиницы.
            conn.create_function("icontains", 2, _icontains_py)
            conn.create_function("icasefold_eq", 2, _icasefold_eq_py)
            g.db = Database(conn, "sqlite")
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def new_id() -> str:
    return uuid.uuid4().hex


def seed_user(db: Database, user_id: str) -> None:
    """Создать пользователю стартовые категории."""
    for kind, names in DEFAULT_CATEGORIES.items():
        for name in names:
            db.execute(
                "INSERT INTO categories (id, user_id, name, kind, is_default)"
                " VALUES (?, ?, ?, ?, 1)",
                (new_id(), user_id, name, kind),
            )


def delete_user(db: Database, user_id: str) -> None:
    """Удалить пользователя и все его данные (152-ФЗ).

    Удаляем явно, по порядку, чтобы не зависеть от ON DELETE CASCADE
    в старых SQLite-базах.
    """
    for table in ("budgets", "transactions", "categories", "password_reset_tokens"):
        db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    db.execute("DELETE FROM users WHERE id = ?", (user_id,))


def _parse_ts(value):
    """Привести значение времени из БД к наивному UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    text = str(value)
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


def cleanup_guests(db: Database, days: int = GUEST_TTL_DAYS) -> int:
    """Удалить брошенные гостевые аккаунты без активности дольше `days` дней.

    Возвращает число удалённых аккаунтов.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    flag = "TRUE" if db.dialect == "postgres" else "1"
    guests = db.execute(
        f"SELECT id, created_at FROM users WHERE is_guest = {flag}"
    ).fetchall()
    removed = 0
    for guest in guests:
        activity = [_parse_ts(guest["created_at"])]
        last_tx = db.execute(
            "SELECT MAX(updated_at) AS last FROM transactions WHERE user_id = ?",
            (guest["id"],),
        ).fetchone()["last"]
        activity.append(_parse_ts(last_tx))
        last_cat = db.execute(
            "SELECT MAX(created_at) AS last FROM categories WHERE user_id = ?",
            (guest["id"],),
        ).fetchone()["last"]
        activity.append(_parse_ts(last_cat))
        activity = [a for a in activity if a is not None]
        if not activity:
            continue
        last_seen = max(a.replace(tzinfo=timezone.utc) if a.tzinfo is None else a
                        for a in activity)
        if last_seen < cutoff:
            delete_user(db, guest["id"])
            removed += 1
    return removed


# ---------------------------------------------------------------------------
# SQLite: первичное создание схемы и мягкая миграция старых файлов
# ---------------------------------------------------------------------------

def _sqlite_columns(db: Database, table: str) -> set[str]:
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def _sqlite_table_exists(db: Database, table: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _migrate_sqlite(db: Database) -> None:
    """Подготовить схему SQLite: создать недостающее, обновить старые таблицы."""
    conn = db.conn
    if not _sqlite_table_exists(db, "users"):
        conn.executescript(SQLITE_SCHEMA)
        return

    columns = _sqlite_columns(db, "users")
    # Старая схема хранила открытый анонимный токен (NOT NULL UNIQUE).
    # Пересобираем таблицу users под новую модель аккаунтов; старые
    # анонимные пользователи становятся гостями, их данные сохраняются.
    if "token" in columns:
        db.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            """
            CREATE TABLE users_new (
                id              TEXT PRIMARY KEY,
                email           TEXT,
                password_hash   TEXT,
                display_name    TEXT CHECK (display_name IS NULL OR length(display_name) <= 60),
                phone           TEXT,
                is_guest        INTEGER NOT NULL DEFAULT 1,
                session_version INTEGER NOT NULL DEFAULT 1,
                created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO users_new (id, email, password_hash, display_name, phone,
                                   is_guest, session_version, created_at, updated_at)
                SELECT id, NULL, NULL, NULL, phone, 1, 1,
                       COALESCE(created_at, CURRENT_TIMESTAMP),
                       COALESCE(created_at, CURRENT_TIMESTAMP)
                FROM users;
            DROP TABLE users;
            ALTER TABLE users_new RENAME TO users;
            """
        )
        db.commit()
        conn.execute("PRAGMA foreign_keys = ON")
    else:
        for name, ddl in USER_EXTRA_COLUMNS.items():
            if name not in columns:
                db.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
        db.execute("UPDATE users SET updated_at = created_at WHERE updated_at IS NULL")
        db.commit()

    # Доcоздаём новые таблицы и индексы (существующие не трогаются).
    conn.executescript(SQLITE_SCHEMA)
    # Таблица могла остаться от промежуточной версии миграции
    conn.execute("DROP TABLE IF EXISTS users_new")
    db.commit()


def init_app(app) -> None:
    _resolve_settings(app)
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        if db.dialect == "sqlite":
            _migrate_sqlite(db)
        # Для PostgreSQL схему создают миграции Alembic (alembic upgrade head)
