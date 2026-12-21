# Запуск, развёртывание и создание копии проекта

Ниже — три сценария: запустить локально, развернуть в облаке (Railway) или на своём
сервере (VPS), а также сделать собственную копию проекта «с нуля». Команды выполняются
из корня репозитория — папки `app/` (там лежат `app.py`, `requirements.txt`, `Procfile`).

## 0. Что нужно на машине

- Python 3.12 (подойдёт 3.11+), `pip`.
- Node.js — не обязателен для работы приложения, нужен только для проверки синтаксиса
  `static/js/app.js` (`node --check`).
- Git — для клонирования и публикации.
- Опционально: PostgreSQL 14+ для продакшена; ключ ProxyAPI — для ИИ-помощника.

## 1. Локальный запуск

```bash
git clone https://github.com/AnnaSkosyreva/tracker.git
cd tracker/app
python3 -m pip install -r requirements-dev.txt
cp .env.example .env        # Windows PowerShell: Copy-Item .env.example .env
python3 app.py
```

- Открыть <http://127.0.0.1:5000>. Порт меняется переменной: `PORT=5001 python3 app.py`.
- Без `DATABASE_URL` используется SQLite-файл `budget.db` (создаётся автоматически,
  путь задаётся `DATABASE_PATH`). Базу из репозитория не коммитят — она в `.gitignore`.
- Для работы без ИИ ключ ProxyAPI не нужен: чат понимает простые команды
  («−450 такси», «+50000 зарплата», «итоги», «структура», «лимиты», «категории»).
- Чтобы включить ИИ, вписать в `.env`:

  ```
  LLM_API_KEY=<ключ из личного кабинета ProxyAPI>
  LLM_BASE_URL=https://api.proxyapi.ru/v1
  LLM_MODEL=deepseek/deepseek-v4.1-flash
  LLM_REASONING_EFFORT=none
  ```

  и перезапустить сервер. Ключ хранить только в `.env` (файл игнорируется git);
  `.env.example` должен оставаться пустым шаблоном.
- Письма для сброса пароля: без `SMTP_HOST` не отправляются, ссылка печатается в лог
  сервера (`[mail:dev] ...`).
- Проверка: `curl http://127.0.0.1:5000/healthz` → `{"status":"ok"}`, тесты —
  `python3 -m pytest -q`.

## 2. Развёртывание на Railway

1. Загрузить код в свой репозиторий GitHub (см. раздел 5 «Своя копия проекта»).
2. В Railway: **New Project → Deploy from GitHub repo** → выбрать репозиторий.
   Railway прочитает `Procfile`:
   `web: sh -c "alembic upgrade head && gunicorn --bind 0.0.0.0:$PORT --workers 2 --threads 4 app:app"`.
3. Добавить в проект сервис **PostgreSQL**. Railway сам передаст приложению `DATABASE_URL`.
4. В разделе **Variables** сервиса приложения задать:

   | Переменная | Значение |
   |---|---|
   | `SECRET_KEY` | случайная строка: `python3 -c "import secrets; print(secrets.token_hex(32))"` (обязательна для PostgreSQL) |
   | `APP_BASE_URL` | внешний адрес вида `https://имя.up.railway.app` |
   | `COOKIE_SECURE` | `true` (cookie только по HTTPS) |
   | `LLM_API_KEY` | ключ ProxyAPI (необязательно; без него чат работает без ИИ) |
   | `LLM_BASE_URL` | `https://api.proxyapi.ru/v1` (необязательно, это значение по умолчанию) |
   | `LLM_MODEL` | `deepseek/deepseek-v4.1-flash` (необязательно, значение по умолчанию) |
   | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM` | необязательно, для писем сброса пароля (587 — STARTTLS, 465 — SSL) |
   | `RATELIMIT_STORAGE_URI` | необязательно: `redis://...`, если воркеров несколько и нужен общий счётчик |

5. Healthcheck: путь `/healthz` (проверяет соединение с БД).
6. Очистка брошенных гостей по расписанию (Cron в Railway):
   `python3 app.py cleanup-guests 30` или `flask --app app cleanup-guests --days 30`.
7. После пуша в GitHub Railway пересобирает и перезапускает сервис; миграции применяются
   командой из `Procfile` при старте.

Важно: на Railway данные находятся за пределами РФ — для реальных персональных данных
нужен хостинг в РФ (см. ниже), на Railway допустимы тестовые данные.

## 3. Развёртывание на своём сервере (VPS, хостинг в РФ)

1. Установить Python 3.12, PostgreSQL, gunicorn (ставится из `requirements.txt`).
2. Создать БД и пользователя PostgreSQL, например:

   ```sql
   CREATE USER budget WITH PASSWORD '…';
   CREATE DATABASE budget OWNER budget;
   ```

3. Положить код на сервер (`git clone`), в `.env` или окружении сервиса задать:
   `DATABASE_URL=postgresql://budget:…@127.0.0.1:5432/budget`,
   `SECRET_KEY=…`, `APP_BASE_URL=https://ваш-домен`, `COOKIE_SECURE=true`,
   при необходимости `LLM_API_KEY`, `SMTP_*`.
4. Применить миграции: `python3 -m alembic upgrade head` (или просто запустить gunicorn
   после `alembic upgrade head`, как в `Procfile`).
5. Запуск: `gunicorn --bind 127.0.0.1:8000 --workers 2 --threads 4 app:app`
   (через systemd-сервис), перед ним — nginx с HTTPS-сертификатом (например, Let's Encrypt)
   и проксированием на `127.0.0.1:8000`.
6. Cron для очистки гостей: `python3 app.py cleanup-guests 30` раз в сутки.
7. Проверка: `curl https://ваш-домен/healthz`.

## 4. Миграции и резервные копии

- Новая миграция: `python3 -m alembic revision -m "название"` → заполнить `upgrade()` и
  `downgrade()` в `migrations/versions/` → `DATABASE_URL=… python3 -m alembic upgrade head`.
- Текущая ревизия: `DATABASE_URL=… python3 -m alembic current`.
- Резервная копия PostgreSQL: `pg_dump "$DATABASE_URL" > budget-$(date +%F).sql`;
  восстановление: `psql "$DATABASE_URL" < budget-ГГГГ-ММ-ДД.sql`.
- SQLite локально: достаточно скопировать файл `budget.db`.

## 5. Своя копия проекта (форк) и публикация

1. На GitHub нажать **Fork** (или **Use this template**, если включено) либо склонировать
   и создать новый пустой репозиторий.
2. В папке `app/`:

   ```bash
   git clone https://github.com/AnnaSkosyreva/tracker.git my-tracker
   cd my-tracker/app
   git remote set-url origin https://github.com/<ваш-логин>/my-tracker.git
   git push -u origin main
   ```

   Если репозиторий создан с нуля, достаточно скопировать содержимое папки `app/`
   (включая `.claude/`, `.gitignore`, `.env.example`, `Procfile`), инициализировать git
   и отправить в свой репозиторий.
3. Проверить, что не попадут секреты: `.env`, `budget.db`, `__pycache__/`, `.pytest_cache/`,
   `.venv/` перечислены в `.gitignore`; `.env.example` — без ключей.
4. Перед публикацией: `python3 .claude/skills/budget-tracker/scripts/check.py --smoke`
   (синтаксис, секреты, тесты, дымовой сценарий сервера), затем `git add`, `git commit`,
   `git push`.
5. После публикации при необходимости подключить Railway (раздел 2) или свой сервер
   (раздел 3) и задать переменные окружения.

## 6. Что проверить после развёртывания

- [ ] `GET /healthz` отвечает `{"status":"ok"}`.
- [ ] Главная страница открывается, создаётся гостевая сессия, баннер показывает «осталось 10 из 10».
- [ ] Регистрация и вход работают; выход сбрасывает сессию.
- [ ] «Операции»: добавление расхода/дохода, лимит 10 операций у гостя.
- [ ] «Обзор»: карточки, блок «Структура: расходы за месяц», последние операции.
- [ ] «Аналитика»: динамика, структура, сравнение периодов.
- [ ] «Планирование»: лимит по категории, статусы, копирование с прошлого месяца.
- [ ] Кнопка «Помощник»: «−450 такси» (без ИИ) и свободная фраза (с ключом ИИ);
      удаление просит подтверждение.
- [ ] Без `LLM_API_KEY` чат отвечает запасным вариантом, приложение работает.
- [ ] В продакшене `COOKIE_SECURE=true` и задан `SECRET_KEY`, `APP_BASE_URL` верный.
