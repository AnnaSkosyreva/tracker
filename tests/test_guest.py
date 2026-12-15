"""Гостевой режим: лимит 10 операций, запрет категорий, перенос данных при регистрации."""
from datetime import datetime, timedelta, timezone

from helpers import DEFAULT_PASSWORD, add_tx, categories, create_guest, first_category_id, register

from db import cleanup_guests, get_db


def test_guest_session_and_banner_info(client):
    res = create_guest(client)
    assert res.status_code == 201
    data = res.get_json()["data"]
    user = data["user"]
    assert user["is_guest"] is True
    assert user["email"] is None
    assert user["guest"] == {"limit": 10, "used": 0, "left": 10}

    me = client.get("/api/auth/me").get_json()["data"]["user"]
    assert me["id"] == user["id"]
    assert me["guest"]["left"] == 10

    # Стандартные категории на месте
    assert len(categories(client)) == 14

    # Повторный вызов возвращает того же гостя, а не создаёт нового
    again = create_guest(client)
    assert again.status_code == 200
    assert again.get_json()["data"]["user"]["id"] == user["id"]


def test_guest_transaction_limit(client):
    create_guest(client)
    cat_id = first_category_id(client)
    for i in range(10):
        res = add_tx(client, cat_id, 100 + i, f"2026-02-{i + 1:02d}")
        assert res.status_code == 201, res.get_json()
    assert client.get("/api/auth/me").get_json()["data"]["user"]["guest"]["left"] == 0

    over = add_tx(client, cat_id, 500, "2026-02-11")
    assert over.status_code == 403
    err = over.get_json()["error"]
    assert err["code"] == "GUEST_LIMIT"
    assert "10" in err["message"]

    # Удалили одну — снова можно добавить
    tx_id = client.get("/api/transactions").get_json()["data"][0]["id"]
    assert client.delete(f"/api/transactions/{tx_id}").status_code == 200
    assert add_tx(client, cat_id, 500, "2026-02-12").status_code == 201


def test_guest_cannot_modify_categories(client):
    create_guest(client)
    cat_id = first_category_id(client)

    created = client.post("/api/categories", json={"name": "Кафе", "kind": "expense"})
    assert created.status_code == 403
    assert created.get_json()["error"]["code"] == "GUEST_RESTRICTED"

    renamed = client.put(f"/api/categories/{cat_id}", json={"name": "Еда"})
    assert renamed.status_code == 403
    assert renamed.get_json()["error"]["code"] == "GUEST_RESTRICTED"

    deleted = client.delete(f"/api/categories/{cat_id}")
    assert deleted.status_code == 403
    assert deleted.get_json()["error"]["code"] == "GUEST_RESTRICTED"


def test_guest_can_use_limits_history_csv_and_analytics(client):
    create_guest(client)
    cat_id = first_category_id(client)
    assert add_tx(client, cat_id, 1500, "2026-02-05", note="гостевая трата").status_code == 201

    budget = client.put(f"/api/budget/2026-02/{cat_id}", json={"limit_amount": "3000"})
    assert budget.status_code == 200
    assert budget.get_json()["data"]["fact"] == 1500.0

    assert client.get("/api/summary/2026-02").status_code == 200
    assert client.get("/api/transactions?q=гостев").status_code == 200
    assert "гостевая трата" in client.get("/api/export.csv").get_data(as_text=True)
    assert client.get("/api/analytics/monthly?months=3&to=2026-02").status_code == 200
    assert client.get(
        "/api/analytics/categories?from=2026-02-01&to=2026-02-28&type=expense"
    ).status_code == 200
    assert client.get(
        "/api/analytics/compare?from1=2026-01-01&to1=2026-01-31"
        "&from2=2026-02-01&to2=2026-02-28"
    ).status_code == 200


def test_register_from_guest_keeps_data_and_lifts_limits(app, client):
    guest_id = create_guest(client).get_json()["data"]["user"]["id"]
    cat_id = first_category_id(client)
    for i in range(3):
        assert add_tx(client, cat_id, 200, f"2026-02-0{i + 1}").status_code == 201
    assert client.put(f"/api/budget/2026-02/{cat_id}", json={"limit_amount": "5000"}).status_code == 200

    res = register(client, email="guest@example.com", name="Бывший гость")
    assert res.status_code == 201
    user = res.get_json()["data"]["user"]
    assert user["id"] == guest_id
    assert user["is_guest"] is False
    assert user["guest"] is None

    # Данные на месте
    txs = client.get("/api/transactions").get_json()["data"]
    assert len(txs) == 3
    budget = client.get("/api/budget/2026-02").get_json()["data"]
    assert budget["totals"]["plan"] == 5000.0

    # Лимит гостя снят: можно добавить больше 10 операций и свои категории
    for i in range(9):
        assert add_tx(client, cat_id, 100, "2026-02-15").status_code == 201
    assert client.post("/api/categories", json={"name": "Кафе", "kind": "expense"}).status_code == 201

    # Выход и вход уже как обычный аккаунт
    client.post("/api/auth/logout", json={})
    assert client.post("/api/auth/login", json={
        "email": "guest@example.com", "password": DEFAULT_PASSWORD,
    }).status_code == 200


def test_cleanup_removes_only_stale_guests(app):
    old_client = app.test_client()
    active_client = app.test_client()
    fresh_client = app.test_client()
    account_client = app.test_client()

    old_id = create_guest(old_client).get_json()["data"]["user"]["id"]
    active_id = create_guest(active_client).get_json()["data"]["user"]["id"]
    fresh_id = create_guest(fresh_client).get_json()["data"]["user"]["id"]
    register(account_client, email="old@example.com")
    account_id = account_client.get("/api/auth/me").get_json()["data"]["user"]["id"]

    old_date = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
    with app.app_context():
        db = get_db()
        db.execute("UPDATE users SET created_at = ?, updated_at = ? WHERE id IN (?, ?)",
                   (old_date, old_date, old_id, active_id))
        db.execute("UPDATE users SET created_at = ?, updated_at = ? WHERE id = ?",
                   (old_date, old_date, account_id))
        db.execute("UPDATE categories SET created_at = ? WHERE user_id IN (?, ?)",
                   (old_date, old_id, active_id))
        db.execute("UPDATE categories SET created_at = ? WHERE user_id = ?", (old_date, account_id))
        db.commit()

    # У «активного» гостя недавняя операция — он должен остаться
    cat_it = categories(active_client)
    active_cat = cat_it["Продукты:expense"]["id"]
    assert add_tx(active_client, active_cat, 100, "2026-02-01").status_code == 201

    with app.app_context():
        db = get_db()
        removed = cleanup_guests(db, days=30)
        db.commit()
        remaining = {r["id"] for r in db.execute("SELECT id FROM users").fetchall()}

    assert removed == 1
    assert old_id not in remaining
    assert active_id in remaining
    assert fresh_id in remaining
    assert account_id in remaining  # обычные аккаунты не удаляются

    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) AS n FROM categories WHERE user_id = ?",
                          (old_id,)).fetchone()["n"] == 0
