"""Аналитика: динамика по месяцам, структура категорий, сравнение периодов."""
import pytest

from helpers import add_tx, categories, register


@pytest.fixture()
def seeded(client):
    """Аккаунт с операциями за январь и февраль 2026."""
    assert register(client).status_code == 201
    cats = categories(client)
    products = cats["Продукты:expense"]["id"]
    transport = cats["Транспорт:expense"]["id"]
    housing = cats["Жильё:expense"]["id"]
    salary = cats["Зарплата:income"]["id"]
    freelance = cats["Фриланс:income"]["id"]

    data = [
        (salary, 100000, "2026-01-10", "income"),
        (products, 20000, "2026-01-12", "expense"),
        (transport, 5000, "2026-01-15", "expense"),
        (salary, 120000, "2026-02-10", "income"),
        (products, 25000, "2026-02-12", "expense"),
        (transport, 3000, "2026-02-15", "expense"),
        (housing, 30000, "2026-02-20", "expense"),
        # Март не должен попадать в февральские отчёты
        (freelance, 9999, "2026-03-01", "income"),
    ]
    for cat_id, amount, tx_date, tx_type in data:
        res = add_tx(client, cat_id, amount, tx_date, tx_type=tx_type)
        assert res.status_code == 201, res.get_json()
    return client


def test_monthly_dynamics(seeded):
    client = seeded
    res = client.get("/api/analytics/monthly?months=2&to=2026-02")
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["to"] == "2026-02"
    assert [i["month"] for i in data["items"]] == ["2026-01", "2026-02"]

    jan, feb = data["items"]
    assert jan == {"month": "2026-01", "income": 100000.0, "expense": 25000.0,
                   "balance": 75000.0, "savings_rate": 75.0}
    assert feb == {"month": "2026-02", "income": 120000.0, "expense": 58000.0,
                   "balance": 62000.0, "savings_rate": 51.7}


def test_monthly_fills_empty_months_and_savings_rate_null(seeded):
    client = seeded
    data = client.get("/api/analytics/monthly?months=3&to=2026-04").get_json()["data"]
    assert [i["month"] for i in data["items"]] == ["2026-02", "2026-03", "2026-04"]
    feb, mar, apr = data["items"]
    assert feb["income"] == 120000.0
    assert mar["income"] == 9999.0 and mar["expense"] == 0.0
    assert apr == {"month": "2026-04", "income": 0.0, "expense": 0.0,
                   "balance": 0.0, "savings_rate": None}

    # По умолчанию 12 месяцев
    default = client.get("/api/analytics/monthly?to=2026-02").get_json()["data"]
    assert len(default["items"]) == 12
    assert default["items"][0]["month"] == "2025-03"
    assert default["items"][-1]["month"] == "2026-02"


def test_monthly_validation(seeded):
    client = seeded
    assert client.get("/api/analytics/monthly?months=0").status_code == 400
    assert client.get("/api/analytics/monthly?months=61").status_code == 400
    assert client.get("/api/analytics/monthly?months=abc").status_code == 400
    assert client.get("/api/analytics/monthly?to=2026-13").status_code == 400


def test_categories_structure(seeded):
    client = seeded
    res = client.get("/api/analytics/categories?from=2026-01-01&to=2026-02-28&type=expense")
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["total"] == 83000.0
    assert data["from"] == "2026-01-01" and data["to"] == "2026-02-28"

    items = data["items"]
    assert [i["name"] for i in items] == ["Продукты", "Жильё", "Транспорт"]
    assert items[0] == {
        "category_id": items[0]["category_id"], "name": "Продукты",
        "amount": 45000.0, "share": 54.2, "count": 2,
    }
    assert items[1]["amount"] == 30000.0 and items[1]["share"] == 36.1 and items[1]["count"] == 1
    assert items[2]["amount"] == 8000.0 and items[2]["share"] == 9.6 and items[2]["count"] == 2

    income = client.get(
        "/api/analytics/categories?from=2026-01-01&to=2026-02-28&type=income"
    ).get_json()["data"]
    assert income["total"] == 220000.0
    assert len(income["items"]) == 1
    assert income["items"][0]["share"] == 100.0


def test_categories_validation_and_empty_period(seeded):
    client = seeded
    assert client.get("/api/analytics/categories?type=other").status_code == 400
    assert client.get(
        "/api/analytics/categories?from=2026-02-01&to=2026-01-01"
    ).status_code == 400
    assert client.get("/api/analytics/categories?from=bad-date").status_code == 400

    empty = client.get(
        "/api/analytics/categories?from=2025-01-01&to=2025-01-31&type=expense"
    ).get_json()["data"]
    assert empty["total"] == 0.0
    assert empty["items"] == []


def test_compare_periods(seeded):
    client = seeded
    res = client.get(
        "/api/analytics/compare?from1=2026-01-01&to1=2026-01-31"
        "&from2=2026-02-01&to2=2026-02-28"
    )
    assert res.status_code == 200
    data = res.get_json()["data"]

    assert data["period1"] == {"from": "2026-01-01", "to": "2026-01-31",
                               "income": 100000.0, "expense": 25000.0, "balance": 75000.0}
    assert data["period2"] == {"from": "2026-02-01", "to": "2026-02-28",
                               "income": 120000.0, "expense": 58000.0, "balance": 62000.0}

    by_name = {c["name"]: c for c in data["categories"]}
    assert by_name["Продукты"]["diff"] == 5000.0
    assert by_name["Продукты"]["pct"] == 25.0
    assert by_name["Транспорт"]["diff"] == -2000.0
    assert by_name["Транспорт"]["pct"] == -40.0
    assert by_name["Жильё"]["amount1"] == 0.0
    assert by_name["Жильё"]["amount2"] == 30000.0
    assert by_name["Жильё"]["diff"] == 30000.0
    assert by_name["Жильё"]["pct"] is None  # новой категории не с чем сравнивать
    assert by_name["Зарплата"]["type"] == "income"
    assert by_name["Зарплата"]["diff"] == 20000.0
    assert by_name["Зарплата"]["pct"] == 20.0

    # Сортировка по модулю изменения
    diffs = [abs(c["diff"]) for c in data["categories"]]
    assert diffs == sorted(diffs, reverse=True)

    assert [c["name"] for c in data["growth"]] == ["Жильё", "Зарплата", "Продукты"]
    assert [c["name"] for c in data["decline"]] == ["Транспорт"]


def test_compare_validation(seeded):
    client = seeded
    assert client.get("/api/analytics/compare").status_code == 400
    assert client.get(
        "/api/analytics/compare?from1=2026-01-01&to1=2026-01-31&from2=2026-02-01"
    ).status_code == 400
    assert client.get(
        "/api/analytics/compare?from1=2026-02-01&to1=2026-01-31"
        "&from2=2026-01-01&to2=2026-01-31"
    ).status_code == 400
    assert client.get(
        "/api/analytics/compare?from1=bad&to1=2026-01-31"
        "&from2=2026-01-01&to2=2026-01-31"
    ).status_code == 400
