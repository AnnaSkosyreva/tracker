"""Базовые сценарии трекера после перехода на аккаунты: категории, операции, лимиты, CSV."""
from helpers import add_tx, categories, first_category_id, register


def test_healthz(client):
    res = client.get("/healthz")
    assert res.status_code == 200
    assert res.get_json() == {"status": "ok"}


def test_categories_crud(client):
    register(client)

    created = client.post("/api/categories", json={"name": "Кафе", "kind": "expense"})
    assert created.status_code == 201
    cat = created.get_json()["data"]
    assert cat["name"] == "Кафе" and cat["is_default"] == 0

    # Дубликат без учёта регистра
    dup = client.post("/api/categories", json={"name": "кафе", "kind": "expense"})
    assert dup.status_code == 400
    assert "name" in dup.get_json()["error"]["fields"]

    renamed = client.put(f"/api/categories/{cat['id']}", json={"name": "Рестораны"})
    assert renamed.status_code == 200
    assert renamed.get_json()["data"]["name"] == "Рестораны"

    # Категория с операцией не удаляется
    add_tx(client, cat["id"], 700, "2026-02-01")
    conflict = client.delete(f"/api/categories/{cat['id']}")
    assert conflict.status_code == 409
    assert conflict.get_json()["error"]["code"] == "CONFLICT"

    # Свободная категория удаляется
    spare = client.post("/api/categories", json={"name": "Хобби", "kind": "expense"})
    spare_id = spare.get_json()["data"]["id"]
    assert client.delete(f"/api/categories/{spare_id}").status_code == 200
    assert client.delete(f"/api/categories/{spare_id}").status_code == 404


def test_transactions_crud_search_and_pagination(client):
    register(client)
    cats = categories(client)
    products = cats["Продукты:expense"]["id"]
    salary = cats["Зарплата:income"]["id"]

    # Валидация
    assert add_tx(client, products, -5, "2026-02-01").status_code == 400
    assert add_tx(client, products, 100, "01.02.2026").status_code == 400
    wrong_kind = add_tx(client, salary, 100, "2026-02-01", tx_type="expense")
    assert wrong_kind.status_code == 400
    assert "category_id" in wrong_kind.get_json()["error"]["fields"]

    inc = add_tx(client, salary, 50000, "2026-02-01", tx_type="income", note="Зарплата за январь")
    assert inc.status_code == 201
    tx = add_tx(client, products, "1234,50", "2026-02-03", note="ПРОДУКТЫ на неделю")
    assert tx.status_code == 201
    tx_id = tx.get_json()["data"]["id"]
    assert tx.get_json()["data"]["amount"] == 1234.5

    updated = client.put(f"/api/transactions/{tx_id}", json={
        "amount": "2000", "note": "Продукты на две недели",
    })
    assert updated.status_code == 200
    assert updated.get_json()["data"]["amount"] == 2000.0
    assert updated.get_json()["data"]["category_name"] == "Продукты"

    # Поиск по описанию без учёта регистра (кириллица)
    found = client.get("/api/transactions?q=продукты").get_json()
    assert found["meta"]["total"] == 1
    assert found["data"][0]["id"] == tx_id
    assert client.get("/api/transactions?q=%25").get_json()["meta"]["total"] == 0  # «%» — не шаблон

    # Итоги по выборке
    all_tx = client.get("/api/transactions?from=2026-02-01&to=2026-02-28").get_json()
    assert all_tx["meta"]["incomes"] == 50000.0
    assert all_tx["meta"]["expenses"] == 2000.0
    assert len(all_tx["data"]) == 2

    assert client.delete(f"/api/transactions/{tx_id}").status_code == 200
    assert client.delete(f"/api/transactions/{tx_id}").status_code == 404
    assert client.get("/api/transactions").get_json()["meta"]["total"] == 1


def test_budget_limits_statuses_and_copy(client):
    register(client)
    cats = categories(client, "expense")
    products = cats["Продукты:expense"]["id"]
    transport = cats["Транспорт:expense"]["id"]

    put = client.put(f"/api/budget/2026-02/{products}", json={"limit_amount": "1000"})
    assert put.status_code == 200
    assert put.get_json()["data"]["limit"] == 1000.0
    # Повторное сохранение обновляет лимит, а не создаёт дубль
    assert client.put(f"/api/budget/2026-02/{products}", json={"limit_amount": "1000"}).status_code == 200

    add_tx(client, products, 850, "2026-02-05")  # 85% — «близко к лимиту»
    add_tx(client, transport, 100, "2026-02-06")  # лимит не задан

    budget = client.get("/api/budget/2026-02").get_json()["data"]
    assert len(budget["items"]) == 1
    item = budget["items"][0]
    assert item["fact"] == 850.0 and item["left"] == 150.0
    assert item["pct"] == 85.0 and item["status"] == "near"

    add_tx(client, products, 300, "2026-02-07")
    budget = client.get("/api/budget/2026-02").get_json()["data"]
    assert budget["items"][0]["status"] == "over"
    assert budget["items"][0]["left"] == -150.0

    # Копирование с прошлого месяца
    copied = client.post("/api/budget/2026-03/copy-from-prev", json={})
    assert copied.status_code == 200
    assert copied.get_json()["data"]["copied"] == 1
    march = client.get("/api/budget/2026-03").get_json()["data"]
    assert march["totals"]["plan"] == 1000.0 and march["totals"]["fact"] == 0.0

    # Сводка
    summary = client.get("/api/summary/2026-02").get_json()["data"]
    assert summary["expenses"] == 1250.0
    assert summary["incomes"] == 0.0
    assert summary["plan"]["has_limits"] is True
    assert len(summary["last"]) == 3

    assert client.delete(f"/api/budget/2026-02/{products}").status_code == 200
    assert client.delete(f"/api/budget/2026-02/{products}").status_code == 404


def test_export_csv_format(client):
    register(client)
    cat_id = first_category_id(client)
    add_tx(client, cat_id, "1500,50", "2026-02-05", note="Тест; с разделителем")

    res = client.get("/api/export.csv?from=2026-02-01&to=2026-02-28")
    assert res.status_code == 200
    text = res.get_data(as_text=True)
    assert text.startswith("﻿Дата;Тип;Категория;Описание;Сумма\r\n")
    assert '"Тест; с разделителем"' in text
    assert ";Расход;Продукты;" in text
    assert ";1500.50" in text
    assert "attachment" in res.headers["Content-Disposition"]
