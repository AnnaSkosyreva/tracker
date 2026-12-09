"""Хранилище SQLite для трекера бюджета.

Суммы хранятся в копейках (INTEGER), наружу отдаются в рублях с двумя знаками.
"""
import os
import sqlite3
import uuid
from pathlib import Path

from flask import g

# Путь к базе задаётся переменной окружения DATABASE_PATH
# (на Railway это путь внутри подключённого Volume, например /data/budget.db).
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "budget.db"
DB_PATH = Path(os.environ.get("DATABASE_PATH") or DEFAULT_DB_PATH)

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

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         TEXT PRIMARY KEY,
    token      TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS categories (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id),
    name       TEXT NOT NULL CHECK (length(name) <= 40),
    kind       TEXT NOT NULL CHECK (kind IN ('income', 'expense')),
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_categories_user ON categories(user_id, kind);

CREATE TABLE IF NOT EXISTS transactions (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(id),
    type        TEXT NOT NULL CHECK (type IN ('income', 'expense')),
    amount      INTEGER NOT NULL CHECK (amount > 0),
    date        TEXT NOT NULL,
    category_id TEXT NOT NULL REFERENCES categories(id),
    note        TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_tx_user_date ON transactions(user_id, date DESC);
CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category_id);

CREATE TABLE IF NOT EXISTS budgets (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES users(id),
    month        TEXT NOT NULL CHECK (length(month) = 7),
    category_id  TEXT NOT NULL REFERENCES categories(id),
    limit_amount INTEGER NOT NULL CHECK (limit_amount >= 0),
    UNIQUE (user_id, month, category_id)
);

CREATE INDEX IF NOT EXISTS idx_budgets_user_month ON budgets(user_id, month);
"""


def get_db() -> sqlite3.Connection:
    """Соединение на запрос, кладётся в контекст Flask."""
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        # Поиск без учёта регистра, в том числе по кириллице
        # (встроенный LIKE регистронезависим только для ASCII).
        g.db.create_function(
            "icontains", 2,
            lambda text, needle: (
                isinstance(text, str) and isinstance(needle, str)
                and needle.casefold() in text.casefold()
            ),
        )
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def new_id() -> str:
    return uuid.uuid4().hex


def seed_user(db: sqlite3.Connection, user_id: str) -> None:
    """Создать пользователю стартовые категории."""
    for kind, names in DEFAULT_CATEGORIES.items():
        for name in names:
            db.execute(
                "INSERT INTO categories (id, user_id, name, kind, is_default)"
                " VALUES (?, ?, ?, ?, 1)",
                (new_id(), user_id, name, kind),
            )


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        db.commit()
