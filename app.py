"""Трекер бюджета — Flask-приложение.

API соответствует ТЗ info/budget-tracker-spec.md (раздел 6).
"""
import calendar
import csv
import io
import os
import re
import secrets
from datetime import date, datetime
from functools import wraps

from flask import Flask, Response, g, jsonify, render_template, request

from db import get_db, init_app, new_id, seed_user

app = Flask(__name__, static_folder="static", template_folder="templates")
init_app(app)

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_AMOUNT_CENTS = 999_999_999_999  # decimal(12, 2)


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


@app.errorhandler(ApiError)
def handle_api_error(err: ApiError):
    return (
        jsonify({"error": {"code": err.code, "message": err.message, "fields": err.fields}}),
        err.status,
    )


def get_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("VALIDATION_ERROR", "Ожидается JSON-тело запроса")
    return data


def parse_amount(value, field: str = "amount", allow_zero: bool = False) -> int:
    """Возвращает сумму в копейках."""
    if isinstance(value, str):
        value = value.replace("\u00a0", "").replace(" ", "").strip().replace(",", ".")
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


def parse_name(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise ApiError("VALIDATION_ERROR", "Укажите название",
                       fields={"name": "Обязательное поле"})
    if len(text) > 40:
        raise ApiError("VALIDATION_ERROR", "Название слишком длинное",
                       fields={"name": "Максимум 40 символов"})
    return text


def to_money(cents: int) -> float:
    return round(cents / 100, 2)


def month_bounds(month: str) -> tuple[str, str]:
    year, mon = int(month[:4]), int(month[5:7])
    last = calendar.monthrange(year, mon)[1]
    return f"{month}-01", f"{month}-{last:02d}"


def prev_month(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    year, mon = (year - 1, 12) if mon == 1 else (year, mon - 1)
    return f"{year:04d}-{mon:02d}"


# ---------------------------------------------------------------------------
# Аутентификация: анонимный токен браузера (ТЗ, п. 1.3)
# ---------------------------------------------------------------------------

def auth_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        if not token:
            raise ApiError("UNAUTHORIZED", "Токен доступа не передан", 401)
        row = get_db().execute("SELECT * FROM users WHERE token = ?", (token,)).fetchone()
        if row is None:
            raise ApiError("UNAUTHORIZED", "Неверный токен доступа", 401)
        g.user = row
        return view(*args, **kwargs)

    return wrapper


@app.post("/api/auth/session")
def create_session():
    db = get_db()
    user_id = new_id()
    token = secrets.token_urlsafe(24)
    db.execute("INSERT INTO users (id, token) VALUES (?, ?)", (user_id, token))
    seed_user(db, user_id)
    db.commit()
    return jsonify({"data": {"token": token}}), 201


# ---------------------------------------------------------------------------
# Категории
# ---------------------------------------------------------------------------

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
    sql += " ORDER BY is_default DESC, name COLLATE NOCASE"
    rows = get_db().execute(sql, params).fetchall()
    return jsonify({"data": [dict(r) for r in rows]})


@app.post("/api/categories")
@auth_required
def create_category():
    data = get_body()
    name = parse_name(data.get("name"))
    kind = data.get("kind")
    if kind not in ("income", "expense"):
        raise ApiError("VALIDATION_ERROR", "Укажите тип категории",
                       fields={"kind": "income или expense"})
    db = get_db()
    dup = db.execute(
        "SELECT 1 FROM categories WHERE user_id = ? AND kind = ? AND name = ?",
        (g.user["id"], kind, name),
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
    current = category_row(category_id)
    name = parse_name(get_body().get("name"))
    db = get_db()
    dup = db.execute(
        "SELECT 1 FROM categories WHERE user_id = ? AND kind = ? AND name = ? AND id != ?",
        (g.user["id"], current["kind"], name, current["id"]),
    ).fetchone()
    if dup:
        raise ApiError("VALIDATION_ERROR", "Категория с таким названием уже есть",
                       fields={"name": "Дубликат"})
    db.execute("UPDATE categories SET name = ? WHERE id = ?", (name, current["id"]))
    db.commit()
    row = db.execute("SELECT * FROM categories WHERE id = ?", (current["id"],)).fetchone()
    return jsonify({"data": dict(row)})


@app.delete("/api/categories/<category_id>")
@auth_required
def delete_category(category_id):
    current = category_row(category_id)
    db = get_db()
    used_tx = db.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE category_id = ?", (current["id"],)
    ).fetchone()["n"]
    used_budget = db.execute(
        "SELECT COUNT(*) AS n FROM budgets WHERE category_id = ?", (current["id"],)
    ).fetchone()["n"]
    if used_tx or used_budget:
        raise ApiError(
            "CONFLICT",
            "Сначала перенесите или удалите связанные записи",
            409,
            {"transactions": used_tx, "budgets": used_budget},
        )
    db.execute("DELETE FROM categories WHERE id = ?", (current["id"],))
    db.commit()
    return jsonify({"data": {"id": current["id"], "deleted": True}})


# ---------------------------------------------------------------------------
# Операции: доходы и расходы
# ---------------------------------------------------------------------------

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
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def tx_payload(db, tx_id: str):
    row = db.execute(
        TX_SELECT + " WHERE t.id = ? AND t.user_id = ?", (tx_id, g.user["id"])
    ).fetchone()
    if row is None:
        raise ApiError("NOT_FOUND", "Операция не найдена", 404)
    return row


def build_tx_filters(args) -> tuple[list[str], list]:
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
        clauses.append("icontains(t.note, ?)")
        params.append(query)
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
        f"SELECT COALESCE(SUM(CASE WHEN t.type = 'income' THEN t.amount END), 0) AS incomes,"
        f" COALESCE(SUM(CASE WHEN t.type = 'expense' THEN t.amount END), 0) AS expenses"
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
    data = get_body()
    tx_type = data.get("type")
    if tx_type not in ("income", "expense"):
        raise ApiError("VALIDATION_ERROR", "Укажите тип операции",
                       fields={"type": "income или expense"})
    amount = parse_amount(data.get("amount"))
    tx_date = parse_date(data.get("date"))
    note = parse_note(data.get("note"))
    category = category_row(data.get("category_id"), tx_type)

    db = get_db()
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
        " note = ?, updated_at = datetime('now') WHERE id = ? AND user_id = ?",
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


# ---------------------------------------------------------------------------
# Планирование: лимиты по категориям
# ---------------------------------------------------------------------------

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
        " WHERE b.user_id = ? AND b.month = ? ORDER BY c.name COLLATE NOCASE",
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


# ---------------------------------------------------------------------------
# Сводка для обзора
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Выгрузка CSV (ТЗ, п. М6: UTF-8 с BOM, разделитель ";")
# ---------------------------------------------------------------------------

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

    payload = "\ufeff" + buffer.getvalue()
    response = Response(payload, mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = "attachment; filename=operations.csv"
    return response


# ---------------------------------------------------------------------------
# Страница приложения
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    # Локальный запуск: python3 app.py (порт можно переопределить переменной PORT).
    app.run(
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
