"""ИИ-помощник: быстрый разбор без ИИ, запасной вариант, вызовы модели
(с заглушкой вместо ProxyAPI), подтверждение удалений, гостевые ограничения."""
import json
from datetime import timedelta

import pytest

import app as app_module
import ai_chat
from helpers import add_tx, categories, create_guest, login, register


def today_for(app):
    return ai_chat.local_today(app.config.get("TZ_OFFSET_HOURS", 3))


def chat(client, message, history=None):
    body = {"message": message}
    if history is not None:
        body["history"] = history
    return client.post("/api/ai/chat", json=body)


def tool_call(call_id, name, arguments):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
        }],
    }


def text_reply(content):
    return {"role": "assistant", "content": content}


def fake_llm(monkeypatch, responses):
    """Подменить вызов модели: вернуть заранее заданные ответы по очереди."""
    calls = []
    queue = list(responses)

    def fake(messages, tools, config):
        calls.append({"messages": [dict(m) for m in messages], "tools": tools, "config": dict(config)})
        if not queue:
            raise AssertionError("Лишний вызов модели")
        item = queue.pop(0)
        return item(messages) if callable(item) else item

    monkeypatch.setattr(app_module.ai_chat, "call_llm", fake)
    return calls


@pytest.fixture()
def ai_app(app):
    """Приложение с выключенным по умолчанию ИИ (ключ пустой, режим auto)."""
    app.config["LLM_API_KEY"] = ""
    app.config["AI_MODE"] = "auto"
    return app


@pytest.fixture()
def ai_client(ai_app):
    return ai_app.test_client()


# --- Быстрый разбор без ИИ ---

def test_local_add_expense_income_and_undo(ai_client, ai_app):
    assert register(ai_client).status_code == 201

    res = chat(ai_client, "−450 такси")
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["engine"] == "local"
    assert data["pending"] is None and data["refresh"] is True
    assert len(data["actions"]) == 1
    action = data["actions"][0]
    assert "Расход 450 ₽" in action["summary"] and "Транспорт" in action["summary"]
    assert action["undo"]["method"] == "DELETE"

    res = chat(ai_client, "+50000 зарплата")
    data = res.get_json()["data"]
    assert data["engine"] == "local"
    assert "Доход 50 000 ₽" in data["actions"][0]["summary"]

    rows = ai_client.get("/api/transactions").get_json()["data"]
    by_type = {r["type"]: r for r in rows}
    assert by_type["expense"]["amount"] == 450.0
    assert by_type["expense"]["category_name"] == "Транспорт"
    assert by_type["expense"]["date"] == today_for(ai_app).isoformat()
    # Текст пользователя без суммы попадает в описание, если он не равен категории
    assert by_type["expense"]["note"] == "такси"
    assert by_type["income"]["amount"] == 50000.0
    assert by_type["income"]["category_name"] == "Зарплата"
    assert by_type["income"]["note"] == ""

    # Кнопка «Отменить» удаляет только что добавленную операцию
    undo = action["undo"]
    assert ai_client.delete(undo["url"]).status_code == 200
    rows = ai_client.get("/api/transactions").get_json()["data"]
    assert [r["type"] for r in rows] == ["income"]


def test_local_dates_thousands_and_note(ai_client, ai_app):
    assert register(ai_client).status_code == 201
    today = today_for(ai_app)

    variants = [
        ("потратила 450 рублей на такси вчера", "Транспорт", "expense", 450.0, today - timedelta(days=1)),
        ("аптека 800 позавчера", "Здоровье", "expense", 800.0, today - timedelta(days=2)),
        ("1,5к кофе", "Развлечения", "expense", 1500.0, today),
        ("2 тыс руб продукты", "Продукты", "expense", 2000.0, today),
        ("доход 50000 фриланс", "Фриланс", "income", 50000.0, today),
        ("такси 300 поездка в аэропорт", "Транспорт", "expense", 300.0, today),
    ]
    for message, category, tx_type, amount, tx_date in variants:
        res = chat(ai_client, message)
        assert res.status_code == 200
        data = res.get_json()["data"]
        assert data["engine"] == "local", message
        assert data["actions"][0]["ok"], message

    rows = ai_client.get("/api/transactions").get_json()["data"]
    assert len(rows) == len(variants)
    by_amount = {r["amount"]: r for r in rows}
    assert by_amount[450.0]["date"] == (today - timedelta(days=1)).isoformat()
    assert by_amount[800.0]["date"] == (today - timedelta(days=2)).isoformat()
    assert by_amount[1500.0]["category_name"] == "Развлечения"
    assert by_amount[2000.0]["category_name"] == "Продукты"
    assert by_amount[50000.0]["type"] == "income"

    # Описание операции: текст пользователя без суммы, даты и слов-команд;
    # если текст совпадает с категорией («Продукты», «Фриланс») — пусто
    assert by_amount[450.0]["note"] == "такси"
    assert by_amount[800.0]["note"] == "аптека"
    assert by_amount[1500.0]["note"] == "кофе"
    assert by_amount[2000.0]["note"] == ""
    assert by_amount[50000.0]["note"] == ""
    assert by_amount[300.0]["note"] == "такси поездка в аэропорт"

    # Дата числом: вчера в формате ДД.ММ
    yesterday = today - timedelta(days=1)
    res = chat(ai_client, f"кино 600 {yesterday.strftime('%d.%m')}")
    assert res.get_json()["data"]["engine"] == "local"
    rows = ai_client.get("/api/transactions").get_json()["data"]
    by_amount = {r["amount"]: r for r in rows}
    assert by_amount[600.0]["category_name"] == "Развлечения"
    assert by_amount[600.0]["date"] == yesterday.isoformat()
    assert by_amount[600.0]["note"] == "кино"


def test_local_note_keeps_user_text(ai_client, ai_app):
    """Пример со скриншота: «448,74 Пятерочка» → категория «Продукты», описание «Пятерочка»."""
    assert register(ai_client).status_code == 201
    today = today_for(ai_app)

    res = chat(ai_client, "448,74 Пятерочка")
    data = res.get_json()["data"]
    assert data["engine"] == "local"
    assert data["actions"][0]["summary"] == f"Расход 448,74 ₽ · Продукты · {today.strftime('%d.%m.%Y')}"
    assert "(Пятерочка)" in data["reply"]

    res = chat(ai_client, "448,74 Пятёрочка")
    assert res.get_json()["data"]["engine"] == "local"

    res = chat(ai_client, "448,74 продукты")
    assert res.get_json()["data"]["engine"] == "local"

    res = chat(ai_client, "вчера 448 Пятерочка")
    assert res.get_json()["data"]["engine"] == "local"

    rows = ai_client.get("/api/transactions").get_json()["data"]
    by_note = {}
    for r in rows:
        by_note.setdefault(r["note"], []).append(r)

    # Регистр и «ё» сохраняются, как написал пользователь
    assert len(by_note["Пятерочка"]) == 2
    assert len(by_note["Пятёрочка"]) == 1
    assert len(by_note[""]) == 1
    assert sorted(r["amount"] for r in by_note["Пятерочка"]) == [448.0, 448.74]
    for r in by_note["Пятерочка"]:
        assert r["category_name"] == "Продукты"
    dates = {r["date"] for r in by_note["Пятерочка"]}
    assert dates == {today.isoformat(), (today - timedelta(days=1)).isoformat()}
    assert by_note[""][0]["note"] == ""  # «448,74 продукты» = название категории → без описания


def test_local_analytics_commands(ai_client, ai_app):
    assert register(ai_client).status_code == 201
    cats = categories(ai_client)
    today = today_for(ai_app).isoformat()
    assert add_tx(ai_client, cats["Зарплата:income"]["id"], 100000, today, tx_type="income").status_code == 201
    assert add_tx(ai_client, cats["Продукты:expense"]["id"], 25000, today).status_code == 201

    data = chat(ai_client, "итоги").get_json()["data"]
    assert data["engine"] == "local"
    assert "Итоги за" in data["reply"]
    assert "100 000 ₽" in data["reply"] and "25 000 ₽" in data["reply"] and "75 000 ₽" in data["reply"]

    data = chat(ai_client, "структура").get_json()["data"]
    assert "Структура расходов" in data["reply"]
    assert "Продукты" in data["reply"] and "100.0%" in data["reply"]

    data = chat(ai_client, "категории").get_json()["data"]
    assert "Расходы:" in data["reply"] and "Доходы:" in data["reply"] and "Зарплата" in data["reply"]

    data = chat(ai_client, "лимиты").get_json()["data"]
    assert "лимиты не заданы" in data["reply"]

    month = today[:7]
    res = ai_client.put(f"/api/budget/{month}/{cats['Продукты:expense']['id']}",
                        json={"limit_amount": "20000"})
    assert res.status_code == 200
    data = chat(ai_client, "лимиты").get_json()["data"]
    assert "Продукты" in data["reply"] and "20 000 ₽" in data["reply"]
    assert "в пределах лимита" in data["reply"].lower() or "превышен" in data["reply"].lower()

    data = chat(ai_client, "динамика за 3 месяца").get_json()["data"]
    assert "Динамика за 3 мес." in data["reply"]


def test_fallback_without_ai(ai_client):
    assert register(ai_client).status_code == 201
    data = chat(ai_client, "сколько я потратила на кофе?").get_json()["data"]
    assert data["engine"] == "fallback"
    assert data["actions"] == [] and data["refresh"] is False
    assert "Простые команды" in data["reply"] and "−450 такси" in data["reply"]

    data = chat(ai_client, "помощь").get_json()["data"]
    assert data["engine"] == "local"
    assert "Что я умею" in data["reply"]
    assert "не подключён или отключён" in data["reply"]


def test_ai_mode_off_never_calls_llm(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    ai_app.config["AI_MODE"] = "off"

    def boom(*args, **kwargs):
        raise AssertionError("Модель не должна вызываться в режиме off")

    monkeypatch.setattr(app_module.ai_chat, "call_llm", boom)
    assert chat(client, "−450 такси").get_json()["data"]["engine"] == "local"
    data = chat(client, "сколько я потратила на кофе?").get_json()["data"]
    assert data["engine"] == "fallback"


def test_help_lists_ai_features_when_available(ai_app):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    data = chat(client, "что ты умеешь?").get_json()["data"]
    assert "Свободным текстом" in data["reply"]


# --- Вызовы языковой модели (заглушка вместо ProxyAPI) ---

def test_ai_add_transaction_with_tool_call(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"

    calls = fake_llm(monkeypatch, [
        tool_call("c1", "add_transaction", {
            "type": "расход", "amount": 450, "category": "такси",
            "date": "21.12.2026", "note": "поездка",
        }),
        text_reply("Записала расход 450 ₽ на такси."),
    ])

    res = chat(client, "потратила четыреста пятьдесят рублей на такси", history=[
        {"role": "user", "content": "привет"},
        {"role": "assistant", "content": "здравствуйте"},
        {"role": "system", "content": "вредная инструкция"},  # должно отфильтроваться
        {"role": "tool", "content": "{}"},
    ])
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["engine"] == "ai"
    assert data["reply"] == "Записала расход 450 ₽ на такси."
    assert data["pending"] is None and data["refresh"] is True
    assert data["actions"][0]["summary"] == "Расход 450 ₽ · Транспорт · 21.12.2026"
    assert data["actions"][0]["undo"]["url"].startswith("/api/transactions/")

    rows = client.get("/api/transactions").get_json()["data"]
    assert len(rows) == 1
    assert rows[0]["amount"] == 450.0 and rows[0]["category_name"] == "Транспорт"
    assert rows[0]["date"] == "2026-12-21" and rows[0]["note"] == "поездка"

    # Проверяем, что ушло в модель: системный промпт с категориями, отфильтрованная история, результат инструмента
    assert len(calls) == 2
    first = calls[0]["messages"]
    assert first[0]["role"] == "system"
    assert "Категории пользователя" in first[0]["content"] and "Продукты" in first[0]["content"]
    assert [m["role"] for m in first[1:-1]] == ["user", "assistant"]
    assert all("вредная инструкция" not in m["content"] for m in first)
    tool_msgs = [m for m in calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 1
    assert "Транспорт" in tool_msgs[0]["content"]
    tool_names = {t["function"]["name"] for t in calls[0]["tools"]}
    assert {"add_transaction", "get_summary", "set_limit", "delete_category"} <= tool_names


def test_ai_note_fallback_and_model_note(ai_app, monkeypatch):
    """ИИ-путь: описание берётся из ответа модели, а если она его не заполнила —
    из текста пользователя без суммы (если он не совпадает с категорией)."""
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"

    # 1. Модель не передала note для короткой фразы «300 Магнит» — сервер берёт текст
    fake_llm(monkeypatch, [
        tool_call("c1", "add_transaction", {"type": "expense", "amount": 300, "category": "Продукты"}),
        text_reply("Записала расход 300 ₽."),
    ])
    data = chat(client, "300 Магнит").get_json()["data"]
    assert data["engine"] == "ai"
    rows = client.get("/api/transactions").get_json()["data"]
    assert rows[0]["amount"] == 300.0 and rows[0]["note"] == "Магнит"

    # 2. Сложная фраза: описание задаёт модель (текст без суммы и команд)
    fake_llm(monkeypatch, [
        tool_call("c2", "add_transaction", {
            "type": "expense", "amount": 300, "category": "Продукты", "note": "Магнит",
        }),
        text_reply("Записала расход 300 ₽."),
    ])
    data = chat(client, "оформи покупку в Магните на 300 рублей").get_json()["data"]
    assert data["engine"] == "ai"
    rows = client.get("/api/transactions").get_json()["data"]
    assert sorted(r["note"] for r in rows) == ["Магнит", "Магнит"]

    # 3. Текст совпадает с названием категории — описание пустое
    today = today_for(ai_app)
    assert ai_chat.derive_note("500 продукты", "Продукты", today) == ""
    assert ai_chat.derive_note("500 Продукты", "Продукты", today) == ""
    assert ai_chat.derive_note("448,74 Пятерочка", "Продукты", today) == "Пятерочка"
    assert ai_chat.derive_note("448,74 Пятёрочка", "Продукты", today) == "Пятёрочка"
    assert ai_chat.derive_note("−450 такси", "Транспорт", today) == "такси"
    assert ai_chat.derive_note("оформи покупку в Магните на 300 рублей", "Продукты", today) == ""

    # В системном промпте есть правило про описание операции
    prompt = ai_chat.build_system_prompt(
        today,
        [{"name": "Продукты", "kind": "expense"}, {"name": "Зарплата", "kind": "income"}],
        is_guest=False,
    )
    assert "448,74 Пятерочка" in prompt and "note" in prompt


def test_ai_unknown_category_is_reported_to_model(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    calls = fake_llm(monkeypatch, [
        tool_call("c1", "add_transaction", {"type": "expense", "amount": 100, "category": "Космос"}),
        text_reply("Не нашла такую категорию — к какой отнести расход?"),
    ])
    data = chat(client, "потратила 100 на космос").get_json()["data"]
    assert data["engine"] == "ai"
    assert data["actions"] == [] and data["refresh"] is False
    tool_msg = [m for m in calls[1]["messages"] if m["role"] == "tool"][0]
    assert "не найдена" in tool_msg["content"] and "Продукты" in tool_msg["content"]
    assert client.get("/api/transactions").get_json()["data"] == []


def test_ai_multi_round_limits_and_empty_reply_fallback(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"

    fake_llm(monkeypatch, [
        tool_call("c1", "set_limit", {"category": "продукты", "amount": 20000}),
        tool_call("c2", "get_budget", {}),
        text_reply(""),  # пустой ответ модели — сервер сам соберёт текст
    ])
    data = chat(client, "поставь лимит на продукты 20 000 и покажи лимиты").get_json()["data"]
    assert data["engine"] == "ai"
    assert len(data["actions"]) == 1
    assert "Лимит на «Продукты»" in data["actions"][0]["summary"]
    assert "Лимиты за" in data["reply"] and "20 000 ₽" in data["reply"]

    month = today_for(ai_app).strftime("%Y-%m")
    items = client.get(f"/api/budget/{month}").get_json()["data"]["items"]
    assert len(items) == 1 and items[0]["limit"] == 20000.0


def test_ai_compare_periods_built_reply_without_content(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    today = today_for(ai_app).isoformat()
    cats = categories(client)
    assert add_tx(client, cats["Продукты:expense"]["id"], 1000, f"{today[:7]}-01").status_code == 201

    fake_llm(monkeypatch, [
        tool_call("c1", "compare_periods", {
            "from1": "2026-11-01", "to1": "2026-11-30",
            "from2": "2026-12-01", "to2": "2026-12-31",
        }),
        text_reply(""),
    ])
    data = chat(client, "сравни ноябрь и декабрь").get_json()["data"]
    assert "Сравнение:" in data["reply"]
    assert "Расходы:" in data["reply"] and "Выросли: Продукты" in data["reply"]


# --- Подтверждение удалений ---

def test_delete_transaction_requires_confirmation(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    cats = categories(client)
    today = today_for(ai_app).isoformat()
    assert add_tx(client, cats["Продукты:expense"]["id"], 500, today, note="обед").status_code == 201
    tx_id = client.get("/api/transactions").get_json()["data"][0]["id"]

    fake_llm(monkeypatch, [
        tool_call("c1", "delete_transaction", {"id": tx_id}),
    ])
    data = chat(client, "удали последнюю операцию").get_json()["data"]
    assert data["engine"] == "ai"
    assert data["pending"] is not None
    assert "удалить расход 500 ₽ — Продукты" in data["pending"]["description"]
    assert "Подтвердите действие" in data["reply"]
    assert data["actions"] == [] and data["refresh"] is False
    # До подтверждения операция на месте
    assert len(client.get("/api/transactions").get_json()["data"]) == 1

    res = client.post("/api/ai/chat", json={"confirm_token": data["pending"]["token"]})
    assert res.status_code == 200
    confirmed = res.get_json()["data"]
    assert confirmed["engine"] == "confirm"
    assert "Удалена операция" in confirmed["reply"]
    assert confirmed["actions"][0]["summary"].startswith("Удалена операция")
    assert confirmed["refresh"] is True and confirmed["pending"] is None
    assert client.get("/api/transactions").get_json()["data"] == []


def test_delete_category_and_limit_confirmation(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    assert client.post("/api/categories", json={"name": "Хобби", "kind": "expense"}).status_code == 201
    cats = categories(client)
    month = today_for(ai_app).strftime("%Y-%m")
    assert client.put(f"/api/budget/{month}/{cats['Продукты:expense']['id']}",
                      json={"limit_amount": "15000"}).status_code == 200

    # Удаление категории
    fake_llm(monkeypatch, [tool_call("c1", "delete_category", {"name": "Хобби"})])
    data = chat(client, "удали категорию Хобби").get_json()["data"]
    assert "удалить категорию «Хобби»" in data["pending"]["description"]
    res = client.post("/api/ai/chat", json={"confirm_token": data["pending"]["token"]})
    assert "Категория «Хобби» удалена" in res.get_json()["data"]["reply"]
    assert "Хобби:expense" not in categories(client)

    # Удаление лимита
    fake_llm(monkeypatch, [tool_call("c2", "delete_limit", {"category": "Продукты"})])
    data = chat(client, "удали лимит на продукты").get_json()["data"]
    assert "удалить лимит на категорию «Продукты»" in data["pending"]["description"]
    res = client.post("/api/ai/chat", json={"confirm_token": data["pending"]["token"]})
    assert "удалён" in res.get_json()["data"]["reply"]
    assert client.get(f"/api/budget/{month}").get_json()["data"]["items"] == []

    # Удаление категории с операциями запрещено и объясняется модели
    today = today_for(ai_app).isoformat()
    assert add_tx(client, cats["Продукты:expense"]["id"], 100, today).status_code == 201
    calls = fake_llm(monkeypatch, [
        tool_call("c3", "delete_category", {"name": "Продукты"}),
    ])
    data = chat(client, "удали категорию продукты").get_json()["data"]
    token = data["pending"]["token"]
    res = client.post("/api/ai/chat", json={"confirm_token": token})
    assert "нельзя удалить" in res.get_json()["data"]["reply"]
    assert "Продукты:expense" in categories(client)
    assert calls  # модель вызывалась


def test_confirm_token_bound_to_user_and_ttl(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client, email="anna@example.com").status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    cats = categories(client)
    today = today_for(ai_app).isoformat()
    assert add_tx(client, cats["Продукты:expense"]["id"], 300, today).status_code == 201
    tx_id = client.get("/api/transactions").get_json()["data"][0]["id"]

    fake_llm(monkeypatch, [tool_call("c1", "delete_transaction", {"id": tx_id})])
    token = chat(client, "удали операцию").get_json()["data"]["pending"]["token"]

    # Другой пользователь не может воспользоваться чужим токеном
    assert register(client, email="boris@example.com").status_code == 201
    res = client.post("/api/ai/chat", json={"confirm_token": token})
    assert res.status_code == 400
    assert res.get_json()["error"]["code"] == "CONFIRM_INVALID"

    # Подделанный токен отклоняется
    res = client.post("/api/ai/chat", json={"confirm_token": token + "x"})
    assert res.status_code == 400

    # Владелец может подтвердить
    assert login(client, email="anna@example.com").status_code == 200
    res = client.post("/api/ai/chat", json={"confirm_token": token})
    assert res.status_code == 200
    assert client.get("/api/transactions").get_json()["data"] == []


# --- Гостевой режим, валидация, недоступность модели ---

def test_guest_cannot_manage_categories_via_chat(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert create_guest(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"

    calls = fake_llm(monkeypatch, [
        tool_call("c1", "create_category", {"name": "Хобби", "kind": "expense"}),
        text_reply("В гостевом режиме категории менять нельзя."),
    ])
    data = chat(client, "создай категорию Хобби").get_json()["data"]
    assert data["engine"] == "ai" and data["pending"] is None
    tool_msg = [m for m in calls[1]["messages"] if m["role"] == "tool"][0]
    assert "гостевом режиме" in tool_msg["content"]
    assert "Хобби:expense" not in categories(client)


def test_guest_transaction_limit_in_chat(ai_client):
    assert create_guest(ai_client).status_code == 201
    for _ in range(10):
        data = chat(ai_client, "−100 продукты").get_json()["data"]
        assert data["actions"] and data["actions"][0]["ok"]
    data = chat(ai_client, "−100 продукты").get_json()["data"]
    assert data["actions"] == [] and data["refresh"] is False
    assert "не более 10 операций" in data["reply"]
    assert len(ai_client.get("/api/transactions").get_json()["data"]) == 10


def test_validation_empty_and_long_message(ai_client):
    assert register(ai_client).status_code == 201
    assert chat(ai_client, "   ").status_code == 400
    assert chat(ai_client, "а" * (ai_chat.MAX_MESSAGE_LEN + 1)).status_code == 400
    assert chat(ai_client, "а" * ai_chat.MAX_MESSAGE_LEN).status_code == 200
    assert ai_client.post("/api/ai/chat", json={"confirm_token": "мусор"}).status_code == 400
    assert ai_client.post("/api/ai/chat", json={"confirm_token": ""}).status_code == 400


def test_llm_unavailable_falls_back(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"

    def broken(messages, tools, config):
        raise ai_chat.LlmUnavailable("HTTP 502: bad gateway")

    monkeypatch.setattr(app_module.ai_chat, "call_llm", broken)

    # Режим auto: команда не распознана локально, модель недоступна — запасной ответ
    data = chat(client, "сколько я потратила на кофе?").get_json()["data"]
    assert data["engine"] == "fallback"
    assert "Простые команды" in data["reply"]

    # Режим always: модель недоступна, но простая команда всё равно выполняется
    ai_app.config["AI_MODE"] = "always"
    data = chat(client, "−450 такси").get_json()["data"]
    assert data["engine"] == "local"
    assert "Транспорт" in data["actions"][0]["summary"]


def test_llm_request_format_and_defaults(monkeypatch):
    """Формат запроса к ProxyAPI: адрес /v1, модель DeepSeek, reasoning_effort, заголовок ключа."""
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {
                "role": "assistant", "content": "Готово",
            }}]}).encode("utf-8")

    def fake_urlopen(request_obj, timeout=None):
        captured["url"] = request_obj.full_url
        captured["headers"] = dict(request_obj.header_items())
        captured["body"] = json.loads(request_obj.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(ai_chat.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)

    assert ai_chat.DEFAULT_BASE_URL == "https://api.proxyapi.ru/v1"
    assert ai_chat.DEFAULT_MODEL == "deepseek/deepseek-v4.1-flash"

    # Минимальная конфигурация — подставляются значения по умолчанию
    message = ai_chat.call_llm([{"role": "user", "content": "Привет"}], ai_chat.TOOLS,
                               {"LLM_API_KEY": "secret-key"})
    assert message["content"] == "Готово"
    assert captured["url"] == "https://api.proxyapi.ru/v1/chat/completions"
    assert captured["headers"].get("Authorization") == "Bearer secret-key"
    body = captured["body"]
    assert body["model"] == "deepseek/deepseek-v4.1-flash"
    assert body["reasoning_effort"] == "none"
    assert body["tools"] and body["tool_choice"] == "auto"

    # Явные настройки: другая модель, рассуждения не передаются
    ai_chat.call_llm([{"role": "user", "content": "Привет"}], [],
                     {"LLM_API_KEY": "secret-key", "LLM_MODEL": "openai/gpt-5-mini",
                      "LLM_BASE_URL": "https://api.proxyapi.ru/v1/", "LLM_REASONING_EFFORT": "default"})
    assert captured["body"]["model"] == "openai/gpt-5-mini"
    assert "reasoning_effort" not in captured["body"]
    assert "tools" not in captured["body"]
    assert captured["url"] == "https://api.proxyapi.ru/v1/chat/completions"

    ai_chat.call_llm([{"role": "user", "content": "Привет"}], [],
                     {"LLM_API_KEY": "secret-key", "LLM_REASONING_EFFORT": "high"})
    assert captured["body"]["reasoning_effort"] == "high"


def test_llm_client_errors_raise_unavailable(monkeypatch):
    import urllib.error

    with pytest.raises(ai_chat.LlmUnavailable):
        ai_chat.call_llm([{"role": "user", "content": "Привет"}], [], {})

    def raise_http_error(request_obj, timeout=None):
        raise urllib.error.HTTPError(request_obj.full_url, 402, "Payment Required", {},
                                     __import__("io").BytesIO(b'{"error":"insufficient balance"}'))

    monkeypatch.setattr(ai_chat.urllib.request, "urlopen", raise_http_error)
    with pytest.raises(ai_chat.LlmUnavailable) as exc:
        ai_chat.call_llm([{"role": "user", "content": "Привет"}], [], {"LLM_API_KEY": "k"})
    assert "HTTP 402" in str(exc.value)


def test_history_is_sanitized_and_truncated(ai_app, monkeypatch):
    client = ai_app.test_client()
    assert register(client).status_code == 201
    ai_app.config["LLM_API_KEY"] = "test-key"
    calls = fake_llm(monkeypatch, [text_reply("Ок")])
    history = ([{"role": "user", "content": f"сообщение {i}"} for i in range(20)]
               + [{"role": "assistant", "content": "x" * 5000}, "мусор", {"role": "tool", "content": "{}"}])
    data = chat(client, "расскажи что-нибудь", history=history).get_json()["data"]
    assert data["engine"] == "ai"
    sent = calls[0]["messages"]
    history_sent = sent[1:-1]
    assert len(history_sent) <= ai_chat.MAX_HISTORY_MESSAGES
    assert all(m["role"] in ("user", "assistant") for m in history_sent)
    assert all(len(m["content"]) <= ai_chat.MAX_HISTORY_ITEM_LEN for m in history_sent)
    assert history_sent[-1]["role"] == "assistant"
