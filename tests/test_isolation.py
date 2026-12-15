"""Изоляция данных: пользователь B не видит и не меняет данные пользователя A."""
from helpers import add_tx, categories, first_category_id, register


def _two_users(app):
    a = app.test_client()
    b = app.test_client()
    assert register(a, email="a@example.com", name="A").status_code == 201
    assert register(b, email="b@example.com", name="B").status_code == 201
    return a, b


def test_transactions_isolation(app):
    a, b = _two_users(app)
    a_cat = first_category_id(a)
    tx = add_tx(a, a_cat, 1500, "2026-02-10", note="секрет A")
    assert tx.status_code == 201
    tx_id = tx.get_json()["data"]["id"]

    # Список B пуст
    assert b.get("/api/transactions").get_json()["data"] == []
    # Чужая операция недоступна: чтение через фильтр, изменение, удаление
    assert b.get(f"/api/transactions?category={a_cat}").get_json()["data"] == []
    assert b.put(f"/api/transactions/{tx_id}", json={"amount": "1"}).status_code == 404
    assert b.delete(f"/api/transactions/{tx_id}").status_code == 404

    # Данные A не изменились
    rows = a.get("/api/transactions").get_json()["data"]
    assert len(rows) == 1
    assert rows[0]["amount"] == 1500.0
    assert rows[0]["note"] == "секрет A"


def test_categories_isolation(app):
    a, b = _two_users(app)
    a_cat = first_category_id(a)

    # Переименовать или удалить чужую категорию нельзя
    assert b.put(f"/api/categories/{a_cat}", json={"name": "Взлом"}).status_code == 404
    assert b.delete(f"/api/categories/{a_cat}").status_code == 404

    # Своя категория с тем же названием, что у A, — можно (дубликаты в рамках пользователя)
    a_new = a.post("/api/categories", json={"name": "Кафе", "kind": "expense"})
    assert a_new.status_code == 201
    created = b.post("/api/categories", json={"name": "Кафе", "kind": "expense"})
    assert created.status_code == 201
    assert created.get_json()["data"]["id"] != a_new.get_json()["data"]["id"]

    b_cats = categories(b)
    assert "Кафе:expense" in b_cats
    # У A по-прежнему 14 стандартных категорий и одна своя
    assert len(categories(a)) == 15


def test_budget_and_summary_isolation(app):
    a, b = _two_users(app)
    a_cat = first_category_id(a)
    assert a.put(f"/api/budget/2026-02/{a_cat}", json={"limit_amount": "5000"}).status_code == 200
    assert add_tx(a, a_cat, 1200, "2026-02-05").status_code == 201

    # Чужой лимит нельзя задать или удалить
    assert b.put(f"/api/budget/2026-02/{a_cat}", json={"limit_amount": "1"}).status_code == 404
    assert b.delete(f"/api/budget/2026-02/{a_cat}").status_code == 404

    b_budget = b.get("/api/budget/2026-02").get_json()["data"]
    assert b_budget["items"] == []
    assert b_budget["totals"] == {"plan": 0.0, "fact": 0.0, "left": 0.0}

    summary = b.get("/api/summary/2026-02").get_json()["data"]
    assert summary["incomes"] == 0.0
    assert summary["expenses"] == 0.0
    assert summary["last"] == []

    # Копирование лимитов B не подхватывает лимиты A
    assert b.post("/api/budget/2026-03/copy-from-prev", json={}).status_code == 404


def test_export_and_analytics_isolation(app):
    a, b = _two_users(app)
    a_cat = first_category_id(a)
    add_tx(a, a_cat, 999, "2026-02-05", note="только у A")

    csv_b = b.get("/api/export.csv").get_data(as_text=True)
    assert "только у A" not in csv_b
    assert csv_b.lstrip("﻿").strip() == "Дата;Тип;Категория;Описание;Сумма"

    monthly = b.get("/api/analytics/monthly?months=2&to=2026-02").get_json()["data"]
    assert all(i["income"] == 0 and i["expense"] == 0 for i in monthly["items"])

    cats = b.get("/api/analytics/categories?from=2026-02-01&to=2026-02-28&type=expense").get_json()["data"]
    assert cats["total"] == 0.0
    assert cats["items"] == []

    cmp = b.get(
        "/api/analytics/compare?from1=2026-01-01&to1=2026-01-31"
        "&from2=2026-02-01&to2=2026-02-28"
    ).get_json()["data"]
    assert cmp["period1"]["expense"] == 0.0
    assert cmp["period2"]["expense"] == 0.0
    assert cmp["categories"] == []
