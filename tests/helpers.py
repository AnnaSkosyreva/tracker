"""Вспомогательные функции для тестов."""

DEFAULT_PASSWORD = "password123"


def register(client, email="anna@example.com", password=DEFAULT_PASSWORD,
             name="Анна", consent=True):
    return client.post("/api/auth/register", json={
        "email": email, "password": password, "display_name": name, "consent": consent,
    })


def login(client, email="anna@example.com", password=DEFAULT_PASSWORD):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def create_guest(client):
    return client.post("/api/auth/guest", json={})


def categories(client, kind=None):
    url = "/api/categories" + (f"?kind={kind}" if kind else "")
    rows = client.get(url).get_json()["data"]
    return {f"{c['name']}:{c['kind']}": c for c in rows}


def first_category_id(client, name="Продукты", kind="expense"):
    return categories(client, kind)[f"{name}:{kind}"]["id"]


def add_tx(client, category_id, amount, tx_date, tx_type="expense", note=""):
    return client.post("/api/transactions", json={
        "type": tx_type, "amount": str(amount), "date": tx_date,
        "category_id": category_id, "note": note,
    })
