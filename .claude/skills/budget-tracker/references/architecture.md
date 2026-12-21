# Архитектура «Баланс — трекер бюджета»

## Поток данных

Браузер загружает `templates/index.html` (одна страница) → `static/js/app.js` по hash-адресу
(`#/overview`, `#/transactions`, `#/analytics`, `#/planning`, `#/settings`, экраны входа)
вызывает JSON-API `/api/*` (fetch с cookie и заголовком `X-CSRF-Token`) → Flask (`app.py`)
читает/пишет БД через `db.py` (SQLite или PostgreSQL) и отдаёт `{"data": ...}`.
Чат-помощник: `app.js` → `POST /api/ai/chat` → быстрый разбор без ИИ (`ai_chat.parse_local_command`)
или ProxyAPI (`ai_chat.call_llm` с описанием инструментов) → инструменты `ai_tool_*` в `app.py`.

## Бэкенд: `app.py`

- Модульные функции: `ApiError`, `get_body()`, `parse_amount()` (рубли → копейки, максимум
  9 999 999 999,99 ₽), `parse_date()` (ГГГГ-ММ-ДД), `parse_month()` (ГГГГ-ММ), `parse_note()`
  (до 200 символов), `parse_name()` (до 40), `parse_email()`, `parse_password()` (8–128),
  `parse_display_name()`, `to_money()`, `month_bounds()`, `prev_month()`, `month_range()`.
- `create_app(config)`: читает переменные окружения (см. таблицу в README), инициализирует
  БД, CSRF (`flask-wtf`, заголовок `X-CSRF-Token`), лимитер (`flask-limiter`), обработчики
  ошибок (`{"error": {"code", "message", "fields"}}`), заголовки безопасности (CSP и др.).
- `register_routes(app)` — все маршруты. Внутри вложенные помощники: `category_row()`,
  `tx_dict()`, `tx_payload()`, `build_tx_filters()`, `facts_by_category()`, `limit_status()`,
  `budget_items()`, `forbid_guest()`, `guest_info()`, `auth_payload()`, а также блок
  «ИИ-помощник» (`ai_tool_*`, `ai_execute_tool()`, `ai_build_actions()`, маршрут `/api/ai/chat`).
- Сессия: cookie `HttpOnly`, `SameSite=Lax`, `Secure` при `COOKIE_SECURE=true`;
  `session_version` сбрасывает сессии при смене пароля; срок 30 дней.
- Ответы: успех `{"data": ...}`; ошибка `{"error": {"code", "message", "fields"}}`.
- Изменяющие запросы требуют `X-CSRF-Token` (значение из `<meta name="csrf-token">`).

### Маршруты API

| Метод и путь | Доступ | Назначение |
|---|---|---|
| `POST /api/auth/guest` | все | создать гостя (лимит 30/час) и войти |
| `POST /api/auth/register` | все | регистрация: `email`, `password`, `display_name`, `consent: true`; гость превращается в аккаунт с сохранением данных (5/час) |
| `POST /api/auth/login` | все | вход (30/мин, 10/мин на IP+email) |
| `POST /api/auth/logout` | все | выход |
| `POST /api/auth/forgot-password` | все | ссылка сброса пароля (3 за 15 мин); без SMTP ссылка в логе |
| `POST /api/auth/reset-password` | все | новый пароль по токену (10 за 15 мин) |
| `GET /api/auth/me` | сессия | текущий пользователь, остаток гостевых операций, CSRF-токен |
| `PUT /api/profile` | сессия | имя (`display_name`) |
| `POST /api/profile/password` | сессия | смена пароля (`current_password`, `new_password`) |
| `DELETE /api/profile` | сессия | удалить аккаунт и данные (`password`), создать нового гостя |
| `GET /api/categories?kind=` | сессия | категории (`expense` / `income` / все) |
| `POST /api/categories` | не гость | создать категорию (`name`, `kind`) |
| `PUT /api/categories/<id>` | не гость | переименовать (`name`) |
| `DELETE /api/categories/<id>` | не гость | удалить; 409, если есть операции или лимиты |
| `GET /api/transactions` | сессия | список с фильтрами `type`, `from`, `to`, `category`, `q`, `page` (по 50); `meta` — всего, страницы, суммы |
| `POST /api/transactions` | сессия | добавить (`type`, `amount`, `date`, `category_id`, `note`); гостю — до 10 операций всего |
| `PUT /api/transactions/<id>` | сессия | изменить операцию |
| `DELETE /api/transactions/<id>` | сессия | удалить операцию |
| `GET /api/budget/<month>` | сессия | лимиты месяца: категория, лимит, факт, остаток, %, статус, итоги |
| `PUT /api/budget/<month>/<category_id>` | сессия | задать/изменить лимит (`limit_amount`, можно 0) |
| `DELETE /api/budget/<month>/<category_id>` | сессия | удалить лимит |
| `POST /api/budget/<month>/copy-from-prev` | сессия | скопировать лимиты прошлого месяца |
| `GET /api/summary/<month>` | сессия | доходы, расходы, баланс, план, категории, последние 5 операций |
| `GET /api/analytics/monthly?months=&to=` | сессия | динамика по месяцам (1–60, по умолчанию 12), норма сбережений |
| `GET /api/analytics/categories?from=&to=&type=` | сессия | структура категорий: сумма, доля, число операций |
| `GET /api/analytics/compare?from1=&to1=&from2=&to2=` | сессия | сравнение периодов: итоги, категории, топ роста/падения |
| `POST /api/ai/chat` | сессия | чат-помощник (см. ниже); 30 запросов/мин |
| `GET /api/export.csv` | сессия | выгрузка операций CSV (UTF-8 BOM, `;`, фильтры как у списка) |
| `GET /healthz` | все | проверка БД (`{"status": "ok"}`) |
| `GET /` | все | страница приложения |

## База данных: `db.py` и `migrations/`

Суммы — целые копейки. Таблицы (SQLite-схема в `SQLITE_SCHEMA`; для PostgreSQL — миграции Alembic):

- `users`: `id`, `email`, `password_hash`, `display_name`, `phone`, `is_guest`,
  `session_version`, `created_at`, `updated_at`.
- `categories`: `id`, `user_id`, `name`, `kind` (`income`/`expense`), `is_default`, `created_at`.
- `transactions`: `id`, `user_id`, `type`, `amount` (> 0), `date`, `category_id`, `note`
  (до 200), `created_at`, `updated_at`.
- `budgets`: `id`, `user_id`, `month` (ГГГГ-ММ), `category_id`, `limit_amount` (>= 0),
  уникальность `(user_id, month, category_id)`.
- `password_reset_tokens`: `id`, `user_id`, `token_hash`, `expires_at`, `used_at`, `created_at`.

Стартовые категории (`DEFAULT_CATEGORIES` в `db.py`): расходы — Продукты, Транспорт, Жильё,
Связь и интернет, Здоровье, Одежда, Развлечения, Подписки, Прочее; доходы — Зарплата,
Фриланс, Инвестиции, Подработка, Прочее. Гость живёт 30 дней без активности
(`cleanup_guests`, команда `cleanup-guests [дней]`).

Особенности `Database`: SQL пишется с `?` (для PostgreSQL заменяются на `%s`);
`icontains(column, needle)` и `casefold_equals(column, value)` скрывают различия SQLite
и PostgreSQL (регистр кириллицы). В SQLite при каждом подключении регистрируются функции
`icontains` и `icasefold_eq`. Схема SQLite создаётся и мягко мигрирует при старте
(`_migrate_sqlite`); для PostgreSQL схему создают миграции `alembic upgrade head`.

## ИИ-помощник: `ai_chat.py` + `/api/ai/chat`

Настройки (переменные окружения / `app.config`): `LLM_API_KEY` (синоним `PROXYAPI_KEY`),
`LLM_BASE_URL` (по умолчанию `https://api.proxyapi.ru/v1`), `LLM_MODEL`
(`deepseek/deepseek-v4.1-flash`), `LLM_REASONING_EFFORT` (`none`), `LLM_TIMEOUT` (30 с),
`AI_MODE` (`auto` | `always` | `off`), `TZ_OFFSET_HOURS` (3).

### Как обрабатывается сообщение

1. `помощь` / `что ты умеешь` → справка без ИИ.
2. В режиме `auto`: `parse_local_command()` — простые однозначные команды без модели:
   - добавить операцию: знак `+`/`−` или глагол («расход», «потратила», «купила», «доход»,
     «получила»…), сумма («450», «1,5к», «2 тыс руб», «3 500»), категория по названию или
     синониму (`SYNONYMS`), дата («сегодня», «вчера», «позавчера», `21.12`, `5 декабря»);
   - «итоги» / «сводка» / «баланс», «структура», «динамика», «лимиты», «категории» (с месяцем:
     «итоги за ноябрь», «в прошлом месяце», «2026-11»).
   → ответ `engine: "local"`, модель не вызывается.
3. Иначе, если ключ задан и режим не `off`: `run_llm_chat()` — запрос в
   `{LLM_BASE_URL}/chat/completions` с `tools` (вызов функций), до 5 раундов вызовов
   инструментов. Системный промпт (`build_system_prompt`) содержит дату, список категорий,
   подсказки бытовых слов (`CATEGORY_EXAMPLES`) и правила. → `engine: "ai"`.
4. Если ключа нет, `AI_MODE=off` или ProxyAPI недоступен → `FALLBACK_REPLY` со списком
   простых команд (`engine: "fallback"`). В режиме `always` при сбое модели простая команда
   всё равно выполняется.

### Инструменты (схема `TOOLS`, обработчики `AI_TOOL_HANDLERS` в `app.py`)

| Инструмент | Аргументы | Действие |
|---|---|---|
| `add_transaction` | `type`, `amount`, `category`, `date?`, `note?` | добавить операцию; категория ищется по названию/синониму; тип принимает и `расход`/`доход` |
| `list_categories` | `kind?` | список категорий |
| `create_category` | `name`, `kind` | создать категорию (гостю нельзя) |
| `rename_category` | `name`, `new_name`, `kind?` | переименовать (гостю нельзя) |
| `delete_category` | `name`, `kind?` | удалить категорию — **с подтверждением** |
| `list_transactions` | `type?`, `category?`, `date_from?`, `date_to?`, `limit?` | найти операции (id для удаления, суммы по категории) |
| `delete_transaction` | `id` | удалить операцию — **с подтверждением** |
| `get_summary` | `month?` | итоги месяца |
| `get_category_structure` | `month?`, `type?` | структура по категориям |
| `get_monthly_dynamics` | `months?`, `to?` | динамика по месяцам (1–24) |
| `compare_periods` | `from1`, `to1`, `from2`, `to2` | сравнение периодов |
| `get_budget` | `month?` | лимиты месяца |
| `set_limit` | `category`, `amount`, `month?` | установить лимит |
| `delete_limit` | `category`, `month?` | удалить лимит — **с подтверждением** |

Подтверждение: обработчик удаления без `confirmed=True` возвращает
`{"confirmation_required": True, "description": "..."}`; сервер подписывает
`{"uid", "tool", "args"}` через `itsdangerous` (соль `ai-confirm`, срок 5 минут) и отдаёт
`pending: {"token", "description"}`. Фронтенд показывает кнопки «Подтвердить» / «Отмена»;
подтверждение — `POST /api/ai/chat` с `{"confirm_token": token}`. Токен привязан к
пользователю (`uid`) и проверяется на принадлежность к `AI_CONFIRM_TOOLS`.

### Описание операции (`note`)

Если пользователь написал в чат текст, отличный от названия категории, он попадает в
«Описание» операции без суммы, даты и слов-команд (`derive_note()` в `ai_chat.py`):
«448,74 Пятерочка» → категория «Продукты», описание «Пятерочка»; «−450 такси» → «такси»;
«448,74 продукты» → описание пустое. В ИИ-пути описание задаёт модель (правило в промпте),
а если оставила пустым — сервер подставляет результат `derive_note()` по исходному тексту
сообщения (`g.ai_user_text`).

### Формат ответа `/api/ai/chat`

Вход: `{"message": "...", "history": [{role, content}, ...]}` (до 500 символов; история —
только `user`/`assistant`, последние 10 реплик до 2000 символов) или `{"confirm_token": "..."}`.
Ответ `{"data": {"reply": "...", "engine": "local|ai|fallback|confirm",
"actions": [{"tool", "ok", "summary", "undo"?}], "pending": {"token", "description"} | null,
"refresh": bool}}`. `undo` у добавленной операции — `DELETE /api/transactions/<id>`.

## Фронтенд: `static/js/app.js`

- `state`: месяц, вкладка операций, история, пользователь, настройки аналитики, `chat`
  (открыта ли панель, сообщения, признак отправки).
- `api(path, {method, body})`: JSON-запрос с CSRF-заголовком; при 401 один раз создаёт
  гостевую сессию (`ensureGuest`) и повторяет запрос.
- `render(options)`: определяет маршрут по `location.hash`, рисует экран в `#view`,
  обновляет меню пользователя, гостевой баннер и видимость чата; `{keepScroll: true}` —
  не сбрасывать прокрутку (используется после действий чата).
- Экраны: `renderOverview` (карточки, «Структура: расходы за месяц», последние операции),
  `renderTransactions` (вкладки «Расходы», «Доходы», «История»; форма операции с подсказкой
  «Израсходовано …»), `renderAnalytics` (график SVG, таблица, структура категорий,
  сравнение периодов), `renderPlanning` (лимиты), `renderSettings` (категории, профиль,
  пароль, экспорт, удаление аккаунта), экраны входа/регистрации/восстановления.
- Чат: разметка в `templates/index.html` (`#chat-fab`, `#chat-panel`, `#chat-messages`,
  `#chat-form`), логика в разделе «ИИ-помощник (чат)»: `initChat`, `renderChat`,
  `sendChatMessage`, `confirmChatAction`, `cancelChatAction`, `undoChatAction`, `resetChat`.
  История чата хранится только в памяти страницы; пометка под ответом: «Без ИИ · быстрый
  разбор», «ИИ-помощник», «Без ИИ».
- Стили: CSS-переменные в начале `static/css/style.css` (`--paper`, `--card`, `--ink`,
  `--green`, `--rust`, `--amber`, шрифты `--font-display`, `--font-body`), секция чата в конце
  файла; на ширине <= 860 px работает нижняя навигация `.bottom-nav`, кнопка чата поднята выше неё.

## Тесты: `tests/`

`conftest.py` направляет приложение на временную SQLite-базу, отключает лимитер,
`WTF_CSRF_ENABLED=False`; фикстуры `app`, `client`, `mail_outbox`. Для PostgreSQL —
переменная `TEST_DATABASE_URL`. `helpers.py`: `register`, `login`, `create_guest`,
`categories`, `first_category_id`, `add_tx`.

- `test_basic.py` — базовый API и страницы.
- `test_auth.py` — регистрация, вход, сброс пароля, CSRF, cookie.
- `test_guest.py` — гостевой режим, лимит 10 операций, запрет категорий, очистка гостей.
- `test_isolation.py` — доступ к чужим данным запрещён.
- `test_analytics.py` — динамика, структура, сравнение периодов.
- `test_ai_chat.py` — локальный разбор, запасной вариант, ИИ-путь с подменой `call_llm`,
  подтверждения удалений, описание операций, гость, валидация, формат запроса к ProxyAPI.
