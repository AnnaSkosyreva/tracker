"""ИИ-помощник трекера бюджета.

Состав модуля:
- вызов языковой модели через ProxyAPI (OpenAI-совместимый адрес
  .../chat/completions, стандартная библиотека urllib — без лишних зависимостей);
- системный промпт и описание инструментов («вызов функций»): модель не пишет
  в базу сама, а просит сервер выполнить действие, сервер проверяет параметры;
- быстрый разбор простых команд без ИИ («−450 такси», «итоги», «структура»);
- текстовые ответы для действий, выполненных без модели (быстрый разбор
  и запасной вариант, когда ИИ недоступен).

Модуль не работает с базой напрямую: действия выполняет app.py через
переданную функцию execute_tool(name, args).
"""
import json
import re
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

# --- Настройки по умолчанию (переопределяются переменными окружения) ---

# Единый OpenAI-совместимый адрес ProxyAPI (прежний /openai/v1 отключается 01.02.2027)
DEFAULT_BASE_URL = "https://api.proxyapi.ru/v1"
# Быстрая модель DeepSeek с поддержкой вызова инструментов
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
# Рассуждения модели по умолчанию выключены: ответы короче и быстрее.
# Значения: none (выключить), low/medium/high, default (не передавать параметр).
DEFAULT_REASONING_EFFORT = "none"
DEFAULT_TIMEOUT = 30.0
DEFAULT_TZ_OFFSET_HOURS = 3  # московское время

MAX_MESSAGE_LEN = 500
MAX_HISTORY_MESSAGES = 10
MAX_HISTORY_ITEM_LEN = 2000
MAX_TOOL_ROUNDS = 5
CONFIRM_TTL_SECONDS = 300
MODES = ("auto", "always", "off")

MONTHS_NOM = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]

WEEKDAYS = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]

STATUS_TEXT = {
    "ok": "в пределах лимита",
    "near": "приближается к лимиту",
    "over": "лимит превышен",
}


class LlmUnavailable(Exception):
    """Провайдер ИИ недоступен: нет ключа, сетевая ошибка, ошибка API или таймаут."""


# ---------------------------------------------------------------------------
# Настройки и даты
# ---------------------------------------------------------------------------

def ai_mode(config) -> str:
    """Режим работы: auto (сначала простые команды, потом ИИ), always (всё через ИИ), off (только без ИИ)."""
    mode = str(config.get("AI_MODE", "auto") or "auto").strip().lower()
    return mode if mode in MODES else "auto"


def ai_available(config) -> bool:
    return bool(str(config.get("LLM_API_KEY", "") or "").strip())


def local_today(offset_hours=DEFAULT_TZ_OFFSET_HOURS) -> date:
    """Сегодняшняя дата по часовому поясу приложения (по умолчанию Москва, UTC+3)."""
    try:
        hours = int(offset_hours)
    except (TypeError, ValueError):
        hours = DEFAULT_TZ_OFFSET_HOURS
    return datetime.now(timezone(timedelta(hours=hours))).date()


def _shift_month(month: str, delta: int) -> str:
    year, mon = int(month[:4]), int(month[5:7]) + delta
    while mon < 1:
        mon += 12
        year -= 1
    while mon > 12:
        mon -= 12
        year += 1
    return f"{year:04d}-{mon:02d}"


def fmt_money(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    sign = "−" if number < 0 else ""
    whole, frac = f"{abs(number):.2f}".split(".")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    body = " ".join(groups) + ("" if frac == "00" else f",{frac}")
    return f"{sign}{body} ₽"


def fmt_date(iso) -> str:
    try:
        return date.fromisoformat(str(iso)[:10]).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return str(iso or "")


def month_label(month) -> str:
    try:
        year, mon = int(str(month)[:4]), int(str(month)[5:7])
        return f"{MONTHS_NOM[mon - 1]} {year}"
    except (TypeError, ValueError, IndexError):
        return str(month)


def period_label(period: dict) -> str:
    return f"{fmt_date(period.get('from'))}–{fmt_date(period.get('to'))}"


# ---------------------------------------------------------------------------
# Категории: поиск по названию и синонимам
# ---------------------------------------------------------------------------

# Подсказки-синонимы для стандартных категорий: основа слова, с которой
# начинается слово пользователя («такси» → «Транспорт», «аптек» → «Здоровье»).
SYNONYMS = {
    "expense": {
        "Продукты": ["продукт", "еда", "еды", "еде", "еду", "едой", "магазин",
                     "супермаркет", "пятерочк", "перекресток", "лент", "ашан", "вкусвилл"],
        "Транспорт": ["такси", "метро", "автобус", "бензин", "заправк", "парковк",
                      "проезд", "маршрутк", "электричк", "билет", "каршер", "ситимобил"],
        "Жильё": ["квартир", "аренд", "жкх", "коммуналк", "ипотек", "ремонт"],
        "Связь и интернет": ["связь", "интернет", "мобильн", "тариф", "симк", "вайфай", "опсос"],
        "Здоровье": ["аптек", "врач", "лекарств", "больниц", "анализ", "стоматолог", "клиник", "лечен"],
        "Одежда": ["одежд", "обувь", "обуви", "куртк", "джинс", "футболк", "платье", "костюм"],
        "Развлечения": ["кино", "кафе", "ресторан", "бар", "концерт", "театр", "игр",
                        "развлечен", "музей", "кофе", "пицц", "суши"],
        "Подписки": ["подписк", "нетфликс", "кинопоиск", "яндекс плюс", "иви", "спотифай"],
        "Прочее": [],
    },
    "income": {
        "Зарплата": ["зарплат", "аванс", "оклад", "получк"],
        "Фриланс": ["фриланс", "заказ", "проект", "гонорар"],
        "Инвестиции": ["инвестиц", "дивиденд", "процент", "купон", "акци"],
        "Подработка": ["подработк", "шабашк", "халтур"],
        "Прочее": [],
    },
}


def norm_text(text) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("ё", "е").replace("Ё", "Е").strip().lower())


# Читаемые примеры трат для системного промпта (чтобы модель понимала бытовые слова)
CATEGORY_EXAMPLES = {
    "Продукты": "еда, продукты, магазин, супермаркет",
    "Транспорт": "такси, метро, автобус, бензин, заправка, парковка, проезд",
    "Жильё": "квартплата, аренда, ЖКХ, ипотека, ремонт",
    "Связь и интернет": "мобильная связь, интернет, тариф",
    "Здоровье": "аптека, врач, лекарства, анализы, стоматолог",
    "Одежда": "одежда, обувь, куртка, джинсы",
    "Развлечения": "кино, кафе, ресторан, концерт, кофе",
    "Подписки": "подписки, онлайн-кинотеатр, сервисы",
    "Зарплата": "зарплата, аванс, оклад",
    "Фриланс": "фриланс, заказы, проекты, гонорар",
    "Инвестиции": "дивиденды, проценты, купоны",
    "Подработка": "подработка, шабашка, халтура",
}


def find_category(query, categories: list[dict], kind: str | None = None):
    """Найти категорию пользователя по названию (в т.ч. неполному) или синониму.

    categories — список словарей с ключами name, kind.
    Возвращает словарь категории или None (не найдено либо неоднозначно).
    """
    q = norm_text(query)
    if not q:
        return None
    pool = [c for c in categories if kind is None or c["kind"] == kind]

    exact = [c for c in pool if norm_text(c["name"]) == q]
    if len(exact) == 1:
        return exact[0]

    contains = [c for c in pool
                if norm_text(c["name"]) in q or q in norm_text(c["name"])]
    if len(contains) == 1:
        return contains[0]

    tokens = re.findall(r"[a-zа-я0-9]+", q)
    syn_hits = []
    for c in pool:
        for stem in SYNONYMS.get(c["kind"], {}).get(c["name"], []):
            if any(t.startswith(stem) for t in tokens):
                syn_hits.append(c)
                break
    if len(syn_hits) == 1:
        return syn_hits[0]
    return None


# ---------------------------------------------------------------------------
# Вызов языковой модели (ProxyAPI, OpenAI-совместимый API)
# ---------------------------------------------------------------------------

def call_llm(messages: list[dict], tools: list[dict], config) -> dict:
    """Отправить запрос в .../chat/completions и вернуть message из ответа.

    Бросает LlmUnavailable при любой проблеме — вызывающий код переходит
    на запасной вариант без ИИ.
    """
    key = str(config.get("LLM_API_KEY", "") or "").strip()
    if not key:
        raise LlmUnavailable("Не задан ключ LLM_API_KEY")
    base = str(config.get("LLM_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    model = str(config.get("LLM_MODEL") or DEFAULT_MODEL).strip()
    try:
        timeout = float(config.get("LLM_TIMEOUT") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 1200,
    }
    # Глубина рассуждений модели (DeepSeek V4.1 Flash по умолчанию «думает»;
    # для коротких ответов помощника это лишние токены и задержка).
    effort = config.get("LLM_REASONING_EFFORT", DEFAULT_REASONING_EFFORT)
    effort = "" if effort is None else str(effort).strip().lower()
    if effort in ("off", "disable", "disabled", "выкл"):
        effort = "none"
    if effort and effort != "default":
        payload["reasoning_effort"] = effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    request_obj = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request_obj, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = err.read().decode("utf-8", errors="replace")[:300]
        except Exception:  # noqa: BLE001 — тело ошибки необязательно
            pass
        raise LlmUnavailable(f"HTTP {err.code}: {detail}") from err
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise LlmUnavailable(f"Сетевая ошибка: {err}") from err

    try:
        data = json.loads(raw)
        return data["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as err:
        raise LlmUnavailable("Некорректный ответ модели") from err


# ---------------------------------------------------------------------------
# Описание инструментов и системный промпт
# ---------------------------------------------------------------------------

def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


_MONTH_DESC = {"type": "string", "description": "Месяц в формате ГГГГ-ММ; если не указан — текущий месяц"}

TOOLS = [
    _fn(
        "add_transaction",
        "Добавить расход или доход. Категория передаётся названием из списка категорий пользователя.",
        {
            "type": {"type": "string", "enum": ["income", "expense"],
                     "description": "income — доход, expense — расход"},
            "amount": {"type": "number", "description": "Сумма в рублях, больше нуля"},
            "category": {"type": "string", "description": "Название категории пользователя"},
            "date": {"type": "string", "description": "Дата в формате ГГГГ-ММ-ДД; необязательно, по умолчанию сегодня"},
            "note": {"type": "string",
                     "description": "Описание операции — текст пользователя без суммы, даты и слов-команд "
                                    "(например, «448,74 Пятерочка» → «Пятерочка», «450 на такси» → «такси»). "
                                    "Не заполняй, если текст совпадает с названием категории или его нет."},
        },
        ["type", "amount", "category"],
    ),
    _fn(
        "list_categories",
        "Показать категории пользователя (расходов и/или доходов).",
        {"kind": {"type": "string", "enum": ["income", "expense"],
                  "description": "Необязательно: только доходы или только расходы"}},
        [],
    ),
    _fn(
        "create_category",
        "Создать новую категорию. В гостевом режиме недоступно.",
        {
            "name": {"type": "string", "description": "Название категории, до 40 символов"},
            "kind": {"type": "string", "enum": ["income", "expense"],
                     "description": "income — категория доходов, expense — категория расходов"},
        },
        ["name", "kind"],
    ),
    _fn(
        "rename_category",
        "Переименовать существующую категорию.",
        {
            "name": {"type": "string", "description": "Текущее название категории"},
            "new_name": {"type": "string", "description": "Новое название"},
            "kind": {"type": "string", "enum": ["income", "expense"],
                     "description": "Необязательно, если название встречается в обоих типах"},
        },
        ["name", "new_name"],
    ),
    _fn(
        "delete_category",
        "Удалить категорию. Сервер запросит у пользователя подтверждение кнопкой.",
        {
            "name": {"type": "string", "description": "Название категории"},
            "kind": {"type": "string", "enum": ["income", "expense"],
                     "description": "Необязательно, если название встречается в обоих типах"},
        },
        ["name"],
    ),
    _fn(
        "list_transactions",
        "Найти операции по фильтрам (новые сверху). Используй, чтобы показать операции "
        "или найти идентификатор операции для удаления.",
        {
            "type": {"type": "string", "enum": ["income", "expense"], "description": "Необязательно"},
            "category": {"type": "string", "description": "Название категории; необязательно"},
            "date_from": {"type": "string", "description": "Начало периода ГГГГ-ММ-ДД; необязательно"},
            "date_to": {"type": "string", "description": "Конец периода ГГГГ-ММ-ДД; необязательно"},
            "limit": {"type": "integer", "description": "Сколько операций вернуть, от 1 до 50; по умолчанию 10"},
        },
        [],
    ),
    _fn(
        "delete_transaction",
        "Удалить операцию по её идентификатору (id). Сервер запросит подтверждение кнопкой. "
        "Если идентификатор неизвестен, сначала вызови list_transactions.",
        {"id": {"type": "string", "description": "Идентификатор операции из list_transactions"}},
        ["id"],
    ),
    _fn(
        "get_summary",
        "Итоги за месяц: доходы, расходы, баланс.",
        {"month": _MONTH_DESC},
        [],
    ),
    _fn(
        "get_category_structure",
        "Структура расходов или доходов по категориям за месяц: суммы, доли, число операций.",
        {
            "month": _MONTH_DESC,
            "type": {"type": "string", "enum": ["income", "expense"],
                     "description": "expense — расходы (по умолчанию), income — доходы"},
        },
        [],
    ),
    _fn(
        "get_monthly_dynamics",
        "Динамика доходов, расходов, баланса и нормы сбережений по месяцам.",
        {
            "months": {"type": "integer", "description": "Сколько последних месяцев показать, от 1 до 24; по умолчанию 6"},
            "to": _MONTH_DESC,
        },
        [],
    ),
    _fn(
        "compare_periods",
        "Сравнить два периода: итоги, изменения по категориям, топ роста и падения.",
        {
            "from1": {"type": "string", "description": "Начало первого (раннего) периода, ГГГГ-ММ-ДД"},
            "to1": {"type": "string", "description": "Конец первого периода, ГГГГ-ММ-ДД"},
            "from2": {"type": "string", "description": "Начало второго (более позднего) периода, ГГГГ-ММ-ДД"},
            "to2": {"type": "string", "description": "Конец второго периода, ГГГГ-ММ-ДД"},
        },
        ["from1", "to1", "from2", "to2"],
    ),
    _fn(
        "get_budget",
        "Лимиты расходов на месяц: лимит, потрачено, остаток, процент и статус по категориям.",
        {"month": _MONTH_DESC},
        [],
    ),
    _fn(
        "set_limit",
        "Установить или изменить лимит расходов на категорию за месяц.",
        {
            "category": {"type": "string", "description": "Название категории расходов"},
            "amount": {"type": "number", "description": "Сумма лимита в рублях"},
            "month": _MONTH_DESC,
        },
        ["category", "amount"],
    ),
    _fn(
        "delete_limit",
        "Удалить лимит с категории за месяц. Сервер запросит подтверждение кнопкой.",
        {
            "category": {"type": "string", "description": "Название категории расходов"},
            "month": _MONTH_DESC,
        },
        ["category"],
    ),
]


def build_system_prompt(today: date, categories: list[dict], is_guest: bool) -> str:
    month = today.strftime("%Y-%m")
    expense = ", ".join(c["name"] for c in categories if c["kind"] == "expense") or "нет"
    income = ", ".join(c["name"] for c in categories if c["kind"] == "income") or "нет"
    weekday = WEEKDAYS[today.weekday()]
    hints = [f"{c['name']} — {CATEGORY_EXAMPLES[c['name']]}"
             for c in categories if c["name"] in CATEGORY_EXAMPLES]
    hints_text = "\n".join(f"— {h}" for h in hints) if hints else "—"
    guest_rule = (
        "\nПользователь в гостевом режиме: нельзя создавать, переименовывать и удалять категории, "
        f"а также доступно не более 10 операций всего."
        if is_guest else ""
    )
    return f"""Ты — помощник по личному бюджету во встроенном чате приложения «Баланс».
Сегодня {fmt_date(today.isoformat())}, {weekday}; текущий месяц {month_label(month)} ({month}).

Правила:
1. Отвечай по-русски, коротко и по делу, без markdown-разметки (без **, #, таблиц). Списки — с новой строки, каждый пункт с «—».
2. Любые данные (операции, категории, лимиты, аналитику) получай и меняй только через инструменты. Никогда не выдумывай суммы, категории и цифры.
3. Даты передавай в формате ГГГГ-ММ-ДД. Относительные даты («сегодня», «вчера», «позавчера», «5 декабря», «в прошлом месяце») переводи в конкретную дату от сегодняшнего числа.
4. Суммы — в рублях: «500 рублей» = 500, «1,5 тыс.» = 1500, «2 млн» = 2000000.
5. Тип операции: доход — зарплата, аванс, фриланс, подработка, инвестиции, возврат долга, поступление; расход — покупки, оплата, траты. Если тип неясен, уточни.
6. В add_transaction передавай category — название из списка категорий пользователя (можно в любом падеже, сервер сам найдёт подходящую). Пользователь часто называет траты бытовыми словами («такси», «аптека», «кофе», «продукты») — сопоставляй их с подходящей категорией по подсказкам ниже и не переспрашивай, если соответствие очевидно. Если подходящей категории нет: если пользователь прямо просит создать категорию — вызови create_category, иначе уточни, к какой из существующих категорий отнести операцию.
7. Удаление категории, операции или лимита выполняй через delete_category, delete_transaction или delete_limit: сервер сам попросит пользователя подтвердить действие кнопкой. В ответе скажи, что нужно подтвердить удаление.
8. Для удаления операции сначала найди её через list_transactions и передай её id в delete_transaction.
9. Если данных для запроса не хватает (не названа сумма, категория и т. п.), задай один короткий уточняющий вопрос.
10. После выполнения действий коротко отчитайся о результате одной-двумя фразами. Не упоминай названия инструментов, JSON и технические подробности.
11. Если сообщение не про бюджет и финансы, вежливо верни разговор к учёту доходов и расходов.
12. В add_transaction поле note заполняй текстом пользователя без суммы, даты и слов-команд («потратила», «расход», «купила» и т. п.): например, «448,74 Пятерочка» → note «Пятерочка», «потратила 450 рублей на такси вчера» → note «такси». Если этот текст совпадает с названием категории («продукты» для категории «Продукты») или пользователь написал только сумму — оставляй note пустым.
13. Если спрашивают, сколько потрачено или получено по одной категории за период (например, «сколько ушло на такси в декабре»), используй list_transactions с category (можно бытовым словом — сервер найдёт категорию) и датами периода; для обзора всех категорий за месяц — get_category_structure.

Категории пользователя:
Расходы: {expense}
Доходы: {income}

Типичные траты по категориям (подсказки для распознавания):
{hints_text}{guest_rule}"""


# ---------------------------------------------------------------------------
# Диалог с моделью: вызов инструментов и сбор результата
# ---------------------------------------------------------------------------

def run_llm_chat(text: str, history: list[dict], system_prompt: str,
                 execute_tool, config) -> dict:
    """Провести диалог с моделью, выполняя запрошенные ею инструменты.

    Возвращает словарь:
      reply      — текст ответа пользователю;
      tool_runs  — список {name, args, result} для отчёта и обновления экрана;
      pending    — {tool, args, description} для действия, ждущего подтверждения, или None.
    Бросает LlmUnavailable, если модель недоступна.
    """
    messages = [{"role": "system", "content": system_prompt}]
    for item in history or []:
        messages.append({"role": item["role"], "content": item["content"]})
    messages.append({"role": "user", "content": text})

    tool_runs = []
    pending = None
    reply = ""

    for _round in range(MAX_TOOL_ROUNDS):
        message = call_llm(messages, TOOLS, config)
        tool_calls = message.get("tool_calls") or []
        content = message.get("content")

        if tool_calls:
            messages.append({
                "role": "assistant",
                "content": content or "",
                "tool_calls": tool_calls,
            })
            for call in tool_calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                raw_args = function.get("arguments")
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    try:
                        args = json.loads(raw_args or "{}")
                    except (TypeError, ValueError):
                        args = None
                if not isinstance(args, dict):
                    args = {}
                    result = {"ok": False, "error": "Некорректные параметры действия"}
                else:
                    result = execute_tool(name, args)
                tool_runs.append({"name": name, "args": args, "result": result})
                if result.get("confirmation_required"):
                    pending = {
                        "tool": name,
                        "args": args,
                        "description": str(result.get("description") or "подтвердить действие?"),
                    }
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or "",
                    "content": json.dumps(result, ensure_ascii=False),
                })
            if pending:
                reply = (f"Подтвердите действие: {pending['description']} "
                         "Нажмите «Подтвердить» или «Отмена».")
                break
            continue

        reply = str(content or "").strip()
        break

    if not reply:
        reply = "\n".join(
            format_reply(run["name"], run["args"], run["result"]) for run in tool_runs
        ).strip() or "Готово."
    return {"reply": reply, "tool_runs": tool_runs, "pending": pending}


def sanitize_history(raw) -> list[dict]:
    """Оставить из истории только реплики user/assistant с текстом, не длиннее лимита."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        content = content.strip()[:MAX_HISTORY_ITEM_LEN]
        if content:
            out.append({"role": role, "content": content})
    return out[-MAX_HISTORY_MESSAGES:]


# ---------------------------------------------------------------------------
# Текстовые ответы для действий (быстрый разбор и запасной вариант без ИИ)
# ---------------------------------------------------------------------------

def describe_action(tool: str, args: dict, result: dict) -> str:
    """Короткая строка для карточки выполненного действия."""
    if not result.get("ok"):
        return str(result.get("error") or "Не удалось выполнить действие")
    if tool == "add_transaction":
        tx = result["transaction"]
        kind = "Доход" if tx["type"] == "income" else "Расход"
        return f"{kind} {fmt_money(tx['amount'])} · {tx['category_name']} · {fmt_date(tx['date'])}"
    if tool == "create_category":
        cat = result["category"]
        kind = "доход" if cat["kind"] == "income" else "расход"
        return f"Создана категория «{cat['name']}» ({kind})"
    if tool == "rename_category":
        return f"Категория переименована: «{result['old_name']}» → «{result['category']['name']}»"
    if tool == "delete_category":
        return f"Категория «{result['name']}» удалена"
    if tool == "delete_transaction":
        tx = result["transaction"]
        kind = "доход" if tx["type"] == "income" else "расход"
        return f"Удалена операция: {kind} {fmt_money(tx['amount'])} · {tx['category_name']} · {fmt_date(tx['date'])}"
    if tool == "set_limit":
        item = result["item"]
        return f"Лимит на «{item['name']}» за {month_label(result['month'])}: {fmt_money(item['limit'])}"
    if tool == "delete_limit":
        return f"Лимит на «{result['name']}» за {month_label(result['month'])} удалён"
    return "Готово"


def format_reply(tool: str, args: dict, result: dict) -> str:
    """Подробный текст ответа без участия модели."""
    if not result.get("ok"):
        return str(result.get("error") or "Не удалось выполнить действие.")

    if tool == "add_transaction":
        tx = result["transaction"]
        kind = "Доход" if tx["type"] == "income" else "Расход"
        note = f" ({tx['note']})" if tx.get("note") else ""
        return (f"Добавлено: {kind.lower()} {fmt_money(tx['amount'])} — "
                f"{tx['category_name']}, {fmt_date(tx['date'])}{note}.")

    if tool in ("create_category", "rename_category", "delete_category",
                "delete_transaction", "set_limit", "delete_limit"):
        return describe_action(tool, args, result) + "."

    if tool == "list_categories":
        cats = result.get("categories") or []
        if not cats:
            return "Категорий пока нет."
        expense = [c["name"] for c in cats if c["kind"] == "expense"]
        income = [c["name"] for c in cats if c["kind"] == "income"]
        parts = []
        if expense:
            parts.append("Расходы: " + ", ".join(expense))
        if income:
            parts.append("Доходы: " + ", ".join(income))
        return "\n".join(parts)

    if tool == "get_summary":
        label = month_label(result["month"])
        if not result.get("count"):
            return f"За {label} операций пока нет."
        return (f"Итоги за {label}:\n"
                f"Доходы: {fmt_money(result['incomes'])}\n"
                f"Расходы: {fmt_money(result['expenses'])}\n"
                f"Баланс: {fmt_money(result['balance'])}")

    if tool == "get_category_structure":
        word = "доходов" if result["type"] == "income" else "расходов"
        label = month_label(result["month"])
        items = result.get("items") or []
        if not items:
            return f"{'Доходов' if result['type'] == 'income' else 'Расходов'} за {label} нет."
        lines = [f"Структура {word} за {label} (всего {fmt_money(result['total'])}):"]
        for item in items[:12]:
            lines.append(f"— {item['name']}: {fmt_money(item['amount'])} "
                         f"({item['share']}%), операций: {item['count']}")
        if len(items) > 12:
            lines.append(f"…и ещё {len(items) - 12} категорий.")
        return "\n".join(lines)

    if tool == "get_monthly_dynamics":
        items = result.get("items") or []
        lines = [f"Динамика за {result['months']} мес. (по {month_label(result['to'])}):"]
        if len(items) > 12:
            lines.append("Показаны последние 12 месяцев.")
        for item in items[-12:]:
            lines.append(f"— {month_label(item['month'])}: доходы {fmt_money(item['income'])}, "
                         f"расходы {fmt_money(item['expense'])}, баланс {fmt_money(item['balance'])}")
        return "\n".join(lines)

    if tool == "compare_periods":
        p1, p2 = result["period1"], result["period2"]
        lines = [f"Сравнение: {period_label(p1)} → {period_label(p2)}"]
        for label, key in (("Доходы", "income"), ("Расходы", "expense"), ("Баланс", "balance")):
            diff = p2[key] - p1[key]
            if diff > 0:
                delta = f"+{fmt_money(diff)}"
            elif diff < 0:
                delta = f"−{fmt_money(abs(diff))}"
            else:
                delta = "без изменений"
            lines.append(f"{label}: было {fmt_money(p1[key])}, стало {fmt_money(p2[key])} ({delta})")
        if result.get("growth"):
            lines.append("Выросли: " + "; ".join(
                f"{i['name']} +{fmt_money(i['diff'])}" for i in result["growth"]))
        if result.get("decline"):
            lines.append("Снизились: " + "; ".join(
                f"{i['name']} −{fmt_money(abs(i['diff']))}" for i in result["decline"]))
        if not result.get("categories"):
            lines.append("В выбранных периодах операций нет.")
        return "\n".join(lines)

    if tool == "get_budget":
        label = month_label(result["month"])
        items = result.get("items") or []
        if not items:
            return f"На {label} лимиты не заданы."
        lines = [f"Лимиты за {label}:"]
        for item in items:
            pct = f" ({item['pct']}%)" if item.get("pct") is not None else ""
            lines.append(f"— {item['name']}: лимит {fmt_money(item['limit'])}, "
                         f"потрачено {fmt_money(item['fact'])}, остаток {fmt_money(item['left'])}"
                         f"{pct} — {STATUS_TEXT.get(item['status'], item['status'])}")
        totals = result["totals"]
        lines.append(f"Итого: лимит {fmt_money(totals['plan'])}, потрачено {fmt_money(totals['fact'])}, "
                     f"остаток {fmt_money(totals['left'])}")
        return "\n".join(lines)

    if tool == "list_transactions":
        items = result.get("items") or []
        if not items:
            return "Операции не найдены."
        lines = [f"Найдено операций: {len(items)}"]
        for tx in items:
            kind = "Доход" if tx["type"] == "income" else "Расход"
            note = f", {tx['note']}" if tx.get("note") else ""
            lines.append(f"— {fmt_date(tx['date'])}: {kind} {fmt_money(tx['amount'])} · "
                         f"{tx['category_name']}{note}")
        return "\n".join(lines)

    return "Готово."


# ---------------------------------------------------------------------------
# Запасной вариант без ИИ: справка и разбор простых команд
# ---------------------------------------------------------------------------

SIMPLE_COMMANDS = """Простые команды (работают без ИИ):
— «−450 такси» или «расход 450 продукты» — добавить расход
— «+50000 зарплата» или «доход 50000 фриланс» — добавить доход
— «итоги» или «итоги за ноябрь» — доходы, расходы и баланс за месяц
— «структура» или «структура за декабрь» — расходы по категориям
— «динамика» или «динамика за 12 месяцев» — доходы и расходы по месяцам
— «лимиты» — лимиты на месяц
— «категории» — список категорий
В датах понимаю «сегодня», «вчера», «позавчера», «21.12», «21.12.2026», «5 декабря»."""

AI_COMMANDS = """Свободным текстом (обрабатывает ИИ) можно попросить, например:
— «потратила 450 рублей на такси вчера»
— «создай категорию Здоровье» или «переименуй Одежду в Гардероб»
— «поставь лимит на продукты 20 000»
— «сколько я потратила на продукты в декабре?»
— «сравни ноябрь и декабрь»
— «покажи последние операции» или «удали последнюю операцию»
Удаление категорий, операций и лимитов выполняется только после подтверждения кнопкой."""

FALLBACK_REPLY = (
    "Не удалось разобрать сообщение: ИИ-помощник сейчас недоступен или отключён.\n\n"
    + SIMPLE_COMMANDS
)


def help_text(ai_on: bool) -> str:
    text = "Что я умею:\n" + SIMPLE_COMMANDS
    if ai_on:
        text += "\n\n" + AI_COMMANDS
    else:
        text += ("\n\nИИ-помощник сейчас не подключён или отключён, поэтому свободный текст "
                 "пока не разбираю — используйте команды выше.")
    return text


def is_help_request(text: str) -> bool:
    return bool(re.match(
        r"^(помощь|help|команды|справка|что (ты )?умеешь|как (тобой )?пользоваться)\b",
        norm_text(text),
    ))


# --- Разбор месяцев и дат в тексте ---

MONTH_WORD_RE = re.compile(
    r"\b(январ[ья]|феврал[ья]|март[ае]?|апрел[ья]|ма[йяею]|июн[ья]|июл[ья]|"
    r"август[ае]?|сентябр[ья]|октябр[ья]|ноябр[ья]|декабр[ья])\b"
)


def _month_num_from_word(word: str) -> int:
    if word.startswith("мар"):
        return 3
    if word.startswith("ма"):
        return 5
    prefixes = {
        "янв": 1, "фев": 2, "апр": 4, "июн": 6, "июл": 7,
        "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
    }
    return prefixes[word[:3]]


def parse_month_from_text(raw: str, today: date):
    """Найти месяц (ГГГГ-ММ) в тексте. Возвращает строку или None."""
    text = norm_text(raw)
    match = re.search(r"\b(\d{4})-(0[1-9]|1[0-2])\b", text)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    current = today.strftime("%Y-%m")
    if re.search(r"\bв позапрошлом месяце\b", text):
        return _shift_month(current, -2)
    if re.search(r"\bв прошлом месяце\b", text):
        return _shift_month(current, -1)
    if re.search(r"\b(в этом месяце|в текущем месяце|за этот месяц|за текущий месяц)\b", text):
        return current
    match = MONTH_WORD_RE.search(text)
    if match:
        mon = _month_num_from_word(match.group(1))
        year_match = re.search(r"\b(20\d{2})\b", text)
        if year_match:
            year = int(year_match.group(1))
        else:
            year = today.year
            if mon > today.month:
                year -= 1
        return f"{year:04d}-{mon:02d}"
    return None


NUM_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:[  ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)")
UNIT_MULT_RE = re.compile(r"^\s*(к|k|тыс\.?|тысяч[аи]?)(?![а-яa-z])", re.I)
UNIT_CURR_RE = re.compile(r"^\s*(руб(?:\.|лей|ля|ль)?|р\.?|₽)(?![а-яa-z])", re.I)
UNIT_UNSUPPORTED_RE = re.compile(r"^\s*(млн|миллион|миллиард|млрд)(?![а-яa-z])", re.I)

FILLERS_RE = re.compile(r"^(?:пожалуйста|добавь|запиши|внеси|новый|новая|новое|новые|еще)\s+")
INCOME_VERB_RE = re.compile(
    r"^(?:доход|получил[аи]?|получено|заработал[аи]?|пришло|поступил[оа]?|приход|пополнение|вернули)\b\s*"
)
EXPENSE_VERB_RE = re.compile(
    r"^(?:расход|потратил[аи]?|потрачено|заплатил[аи]?|купил[аи]?|покупка|списал[иа]?|ушло|уше?л)\b\s*"
)
QUESTION_START_RE = re.compile(
    r"^(сколько|как|какой|какая|какие|каков|что|где|когда|почему|зачем|можно|нужно|"
    r"подскажи|покажи|выведи|сравни|найди|посчитай)\b"
)

# Слова других сценариев (лимиты, категории, удаление, сравнение и т. п.):
# такие сообщения не должны случайно превращаться в расход или доход,
# их разбирает языковая модель.
NON_TRANSACTION_RE = re.compile(
    r"\b(лимит\w*|бюджет\w*|категори\w*|переимен\w*|созда\w*|удали\w*|удал\w*|установ\w*|"
    r"постав\w*|измени\w*|покаж\w*|сравн\w*|найд\w*|посчита\w*|сколько|выведи\w*|"
    r"аналитик\w*|структур\w*|динамик\w*)\b"
)


def _parse_query_command(raw: str, today: date):
    current = today.strftime("%Y-%m")
    if re.match(r"^(итоги|сводка|обзор|баланс|расходы и доходы)\b", raw):
        month = parse_month_from_text(raw, today) or current
        return {"tool": "get_summary", "args": {"month": month}}
    if re.match(r"^(структура|на что (ушл|потрат|уход|потрач)|куда (ушл|уход)|"
                r"топ (расход|трат)|расходы по категориям|доходы по категориям)\b", raw):
        tx_type = "income" if re.search(r"\bдоход", raw) else "expense"
        month = parse_month_from_text(raw, today) or current
        return {"tool": "get_category_structure", "args": {"month": month, "type": tx_type}}
    if re.match(r"^(динамика|по месяцам|график)\b", raw):
        to = parse_month_from_text(raw, today) or current
        match = re.search(r"(\d+)\s*(?:мес|месяц)", raw)
        months = max(1, min(int(match.group(1)) if match else 6, 24))
        return {"tool": "get_monthly_dynamics", "args": {"months": months, "to": to}}
    if re.match(r"^(лимиты|бюджет|план расходов)\b", raw):
        month = parse_month_from_text(raw, today) or current
        return {"tool": "get_budget", "args": {"month": month}}
    if re.match(r"^(категории|список категорий|мои категории)\b", raw):
        if re.search(r"\bдоход", raw):
            return {"tool": "list_categories", "args": {"kind": "income"}}
        if re.search(r"\bрасход", raw):
            return {"tool": "list_categories", "args": {"kind": "expense"}}
        return {"tool": "list_categories", "args": {}}
    return None


def _find_amount(text: str):
    """Найти сумму в тексте. Возвращает (число, (start, end)) или (None, None)."""
    match = NUM_RE.search(text)
    if not match:
        return None, None
    raw_num = match.group(1).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        value = float(raw_num)
    except ValueError:
        return None, None
    end = match.end()
    tail = text[end:]
    if UNIT_UNSUPPORTED_RE.match(tail):
        return None, None
    mult = 1
    mult_match = UNIT_MULT_RE.match(tail)
    if mult_match:
        mult = 1000
        end += mult_match.end()
        tail = tail[mult_match.end():]
    curr_match = UNIT_CURR_RE.match(tail)
    if curr_match:
        end += curr_match.end()
    value *= mult
    if value <= 0 or value > 9_999_999_999.99:
        return None, None
    return round(value, 2), (match.start(), end)


def _find_tx_date(text: str, today: date):
    """Найти дату операции в тексте: «сегодня», «вчера», «21.12», «5 декабря».

    Возвращает (iso-дата, (start, end)) или (None, None), если даты в тексте нет.
    """
    for word, delta in (("позавчера", 2), ("вчера", 1), ("сегодня", 0)):
        match = re.search(r"\b" + word + r"\b", text)
        if match:
            found = today - timedelta(days=delta)
            return found.isoformat(), (match.start(), match.end())

    match = re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?\b", text)
    if match:
        tail = text[match.end():]
        # «1.5 тыс» или «1.5 руб» — это сумма с копейками, а не дата
        is_money = bool(UNIT_MULT_RE.match(tail) or UNIT_CURR_RE.match(tail))
        if not is_money:
            day, mon = int(match.group(1)), int(match.group(2))
            year_raw = match.group(3)
            if year_raw is None:
                year = today.year
            elif len(year_raw) == 2:
                year = 2000 + int(year_raw)
            else:
                year = int(year_raw)
            try:
                found = date(year, mon, day)
            except ValueError:
                found = None
            if found is not None:
                if year_raw is None and found > today:
                    try:
                        found = date(year - 1, mon, day)
                    except ValueError:
                        pass
                return found.isoformat(), (match.start(), match.end())

    match = MONTH_WORD_RE.search(text)
    if match:
        before = text[:match.start()]
        day_match = re.search(r"\b(\d{1,2})\s*$", before)
        if day_match:
            day = int(day_match.group(1))
            mon = _month_num_from_word(match.group(1))
            tail = text[match.end():]
            year_match = re.match(r"\s*(20\d{2})\b", tail)
            year = int(year_match.group(1)) if year_match else today.year
            try:
                found = date(year, mon, day)
            except ValueError:
                found = None
            if found is not None:
                if year_match is None and found > today:
                    try:
                        found = date(year - 1, mon, day)
                    except ValueError:
                        pass
                end = match.end() + (year_match.end() if year_match else 0)
                return found.isoformat(), (day_match.start(), end)

    return None, None


def _find_category_in_text(text: str, categories: list[dict], kind: str | None = None):
    """Найти категорию в тексте (в нижнем регистре).

    Возвращает (категория, (start, end)) или None, если не найдено или неоднозначно.
    """
    pool = [c for c in categories if kind is None or c["kind"] == kind]

    for cat in sorted(pool, key=lambda c: len(c["name"]), reverse=True):
        cname = norm_text(cat["name"])
        if not cname:
            continue
        match = re.search(r"(?<![a-zа-я0-9])" + re.escape(cname) + r"(?![a-zа-я0-9])", text)
        if match:
            return cat, (match.start(), match.end())

    tokens = [(t.group(0), t.start(), t.end()) for t in re.finditer(r"[a-zа-я0-9]+", text)]
    hits = []
    for cat in pool:
        for stem in SYNONYMS.get(cat["kind"], {}).get(cat["name"], []):
            for token, start, end in tokens:
                if token.startswith(stem):
                    hits.append((cat, start, end))
                    break
    found = []
    for cat, _start, _end in hits:
        if all(cat["name"] != c["name"] or cat["kind"] != c["kind"] for c in found):
            found.append(cat)
    if len(found) != 1:
        return None
    cat = found[0]
    start, end = next((s, e) for c, s, e in hits
                      if c["name"] == cat["name"] and c["kind"] == cat["kind"])
    return cat, (start, end)


# Слова-команды: если они остались в тексте после суммы и известных глаголов,
# сообщение сложное — описание не угадываем (его заполнит языковая модель).
NOTE_COMMAND_WORDS = {
    "пожалуйста", "оформи", "оформить", "запиши", "записать", "добавь", "добавить",
    "внеси", "внести", "потратил", "потратила", "потрачено", "купил", "купила", "купили",
    "покупка", "покупку", "покупки", "заплатил", "заплатила", "получил", "получила",
    "доход", "расход", "трата", "траты", "списал", "списали", "заработал", "заработала",
    "пришло", "поступило", "удали", "удалить", "создай", "создать", "переименуй",
    "поставь", "установи", "лимит", "категорию",
}


def derive_note(original_text: str, category_name: str, today: date) -> str:
    """Описание операции из текста пользователя: всё, что он написал, кроме суммы,
    даты и слов-команд («потратила», «расход», знак +/−).

    Регистр и написание сохраняются: «448,74 Пятерочка» → «Пятерочка»,
    «−450 такси» → «такси». Пустая строка, если текста не осталось, если он
    совпадает с названием категории («расход 450 продукты» → «») или если
    сообщение слишком сложное для автоматического разбора.
    """
    if not isinstance(original_text, str) or not isinstance(today, date):
        return ""
    original = original_text.strip()
    if not original or len(original) > 200:
        return ""
    work = original.replace("ё", "е").replace("Ё", "Е").lower()
    if len(work) != len(original):
        return ""
    spans = []

    # 1. Дата операции (одна фраза); сумма ищется вне даты
    _iso, date_span = _find_tx_date(work, today)
    if date_span:
        spans.append(date_span)
        masked = work[:date_span[0]] + " " * (date_span[1] - date_span[0]) + work[date_span[1]:]
    else:
        masked = work

    numbers = list(NUM_RE.finditer(masked))
    if len(numbers) != 1:
        return ""
    _value, amount_span = _find_amount(masked)
    if amount_span is None:
        return ""
    spans.append(amount_span)

    # 2. Служебные слова в начале: «пожалуйста, добавь, запиши…», знак +/−,
    #    глагол «потратила / доход / расход…» и предлог после него
    masked_chars = list(masked)
    for start, end in spans:
        for i in range(start, end):
            masked_chars[i] = " "
    masked = "".join(masked_chars)

    def skip_spaces(pos):
        while pos < len(masked) and masked[pos].isspace():
            pos += 1
        return pos

    start_removal = skip_spaces(0)
    pos = start_removal
    while True:
        filler = FILLERS_RE.match(masked[pos:])
        if not filler:
            break
        pos = skip_spaces(pos + filler.end())
    sign_match = re.match(r"^([+\-−–—])\s*", masked[pos:])
    if sign_match:
        pos += sign_match.end()
    else:
        verb_match = (INCOME_VERB_RE.match(masked[pos:])
                      or EXPENSE_VERB_RE.match(masked[pos:]))
        if verb_match:
            pos += verb_match.end()
            prep_match = re.match(r"^(?:на|за|по)\s+", masked[pos:])
            if prep_match:
                pos += prep_match.end()
    if pos > start_removal:
        spans.append((start_removal, pos))

    # 3. Собираем описание из исходного текста, вырезая найденные фрагменты
    chars = list(original)
    for start, end in spans:
        for i in range(max(0, start), min(len(chars), end)):
            chars[i] = " "
    note = re.sub(r"\s+", " ", "".join(chars)).strip(" .,;:-–—")
    note = re.sub(r"^(?:на|за|по|в|во|из|с|со|о|об|про)\s+", "", note, flags=re.I)
    note = re.sub(r"\s+(?:на|за|по|в|во|из|с|со)$", "", note, flags=re.I)
    note = note.strip(" .,;:-–—")
    if not note:
        return ""
    if norm_text(note) == norm_text(category_name):
        return ""
    tokens = re.findall(r"[a-zа-я0-9]+", note.lower())
    if any(token in NOTE_COMMAND_WORDS for token in tokens):
        return ""
    return note[:200].rstrip()


def _parse_add_transaction(original: str, today: date, categories: list[dict]):
    work = original.replace("ё", "е").replace("Ё", "Е").lower()
    if work.endswith("?") or QUESTION_START_RE.match(work) or NON_TRANSACTION_RE.search(work):
        return None

    rest = work
    while True:
        stripped = FILLERS_RE.sub("", rest)
        if stripped == rest:
            break
        rest = stripped

    explicit_type = None
    sign_match = re.match(r"^([+\-−–—])\s*", rest)
    if sign_match:
        explicit_type = "income" if sign_match.group(1) == "+" else "expense"
        rest = rest[sign_match.end():]
    else:
        verb_match = INCOME_VERB_RE.match(rest)
        if verb_match:
            explicit_type = "income"
            rest = rest[verb_match.end():]
            rest = re.sub(r"^(?:на|за|по)\s+", "", rest)
        else:
            verb_match = EXPENSE_VERB_RE.match(rest)
            if verb_match:
                explicit_type = "expense"
                rest = rest[verb_match.end():]
                rest = re.sub(r"^(?:на|за|по)\s+", "", rest)

    # Сначала дата: «21.12» и «5 декабря» иначе были бы приняты за сумму
    found_date, date_span = _find_tx_date(rest, today)
    tx_date = found_date or today.isoformat()
    if date_span:
        rest = rest[:date_span[0]] + " " + rest[date_span[1]:]

    amount_value, amount_span = _find_amount(rest)
    if amount_span is None:
        return None
    rest = rest[:amount_span[0]] + " " + rest[amount_span[1]:]

    matched = _find_category_in_text(rest, categories, explicit_type)
    if matched is None:
        return None
    category, _category_span = matched
    tx_type = explicit_type or category["kind"]

    return {
        "tool": "add_transaction",
        "args": {
            "type": tx_type,
            "amount": f"{amount_value:.2f}",
            "category": category["name"],
            "date": tx_date,
            "note": derive_note(original, category["name"], today),
        },
    }


def parse_local_command(text: str, today: date, categories: list[dict]):
    """Разобрать простое сообщение без ИИ. Возвращает {tool, args} или None.

    Разбираются только однозначные команды: явный знак +/− или слово
    «доход/расход/потратила/получила…», сумма и категория из списка
    пользователя (по названию или синониму), а также команды аналитики
    («итоги», «структура», «динамика», «лимиты», «категории»).
    Всё остальное возвращает None и уходит в языковую модель.
    """
    if not isinstance(text, str):
        return None
    raw = norm_text(text)
    if not raw or len(raw) > 200:
        return None

    command = _parse_query_command(raw, today)
    if command:
        return command
    return _parse_add_transaction(text.strip(), today, categories)
