"""Общие настройки автотестов.

По умолчанию тесты идут на SQLite во временном файле. Чтобы прогнать их
на настоящем PostgreSQL, задайте TEST_DATABASE_URL (база должна быть
с миграциями: alembic upgrade head).
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Модульный app создаётся при импорте; уводим его на временную базу,
# чтобы не трогать рабочий budget.db.
_IMPORT_TMP = tempfile.mkdtemp(prefix="bt-import-")
os.environ["DATABASE_PATH"] = os.path.join(_IMPORT_TMP, "import.db")
os.environ["RATELIMIT_ENABLED"] = "false"
os.environ.pop("DATABASE_URL", None)

import app as app_module  # noqa: E402
from db import get_db  # noqa: E402

PG_URL = os.environ.get("TEST_DATABASE_URL", "").strip()


def _base_config():
    return {
        "TESTING": True,
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False,
        "SECRET_KEY": "test-secret-key",
        "APP_BASE_URL": "http://testserver",
        "SESSION_COOKIE_SECURE": False,
        "DATABASE_URL": "",
    }


def _clean_pg(application):
    if not PG_URL:
        return
    with application.app_context():
        db = get_db()
        db.execute(
            "TRUNCATE budgets, transactions, categories,"
            " password_reset_tokens, users CASCADE"
        )
        db.commit()


@pytest.fixture()
def app(tmp_path):
    config = _base_config()
    if PG_URL:
        config["DATABASE_URL"] = PG_URL
    else:
        config["DATABASE_PATH"] = str(tmp_path / "test.db")
    application = app_module.create_app(config)
    _clean_pg(application)
    yield application
    _clean_pg(application)


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def mail_outbox(monkeypatch):
    """Перехват писем: список словарей {to, url} вместо реальной отправки."""
    sent = []

    def fake_send(to_email, reset_url):
        sent.append({"to": to_email, "url": reset_url})
        return False

    monkeypatch.setattr(app_module.mail, "send_password_reset", fake_send)
    return sent
