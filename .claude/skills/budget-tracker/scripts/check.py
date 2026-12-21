#!/usr/bin/env python3
"""Проверка проекта «Баланс — трекер бюджета» перед публикацией и после изменений.

Запуск из любой папки:
    python3 .claude/skills/budget-tracker/scripts/check.py
    python3 .claude/skills/budget-tracker/scripts/check.py --smoke
    python3 .claude/skills/budget-tracker/scripts/check.py --no-tests

Что проверяется:
1. Синтаксис Python-файлов проекта.
2. Синтаксис static/js/app.js (если найден Node.js).
3. Секреты в файлах, которые попадут в git (реальный ключ из .env, ключи sk-...,
   непустые LLM_API_KEY / SECRET_KEY / SMTP_PASSWORD в других файлах).
4. .env и budget.db не отслеживаются git; .env в .gitignore.
5. README.md на месте и содержит основные разделы.
6. Автотесты pytest.
7. С --smoke: временный сервер на отдельной базе (SQLite во временном файле),
   AI_MODE=off — без внешних вызовов: /healthz, главная, гостевая сессия,
   команды чата «−450 такси», «448,74 Пятерочка», «итоги» и запасной ответ.

Код возврата: 0 — ошибок нет (предупреждения допустимы), 1 — есть ошибка.
"""
import argparse
import http.cookiejar
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# <repo>/app/.claude/skills/budget-tracker/scripts/check.py → корень репозитория app/
ROOT = Path(__file__).resolve().parents[4]

SECRET_NAMES = ("LLM_API_KEY", "PROXYAPI_KEY", "SECRET_KEY", "SMTP_PASSWORD")
RESULTS = []


def add(status, name, detail=""):
    RESULTS.append(status)
    suffix = f" — {detail}" if detail else ""
    print(f"[{status}] {name}{suffix}")


def read_env_file(path: Path) -> dict:
    values = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def git(*args):
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return None


# ---------------------------------------------------------------------------
# 1. Синтаксис Python
# ---------------------------------------------------------------------------

def check_python_syntax():
    files = [ROOT / name for name in ("app.py", "db.py", "ai_chat.py", "mail.py")]
    files += sorted((ROOT / "migrations").rglob("*.py"))
    files += sorted((ROOT / "tests").glob("*.py"))
    files = [f for f in files if f.exists()]
    if not files:
        add("FAIL", "Синтаксис Python", f"не найдены файлы проекта в {ROOT}")
        return
    errors = []
    for path in files:
        try:
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        except SyntaxError as err:
            errors.append(f"{path.relative_to(ROOT)}: {err}")
    if errors:
        add("FAIL", "Синтаксис Python", "; ".join(errors))
    else:
        add("OK", f"Синтаксис Python ({len(files)} файлов)")


# ---------------------------------------------------------------------------
# 2. Синтаксис JavaScript
# ---------------------------------------------------------------------------

def find_node():
    node = shutil.which("node")
    if node:
        return node
    candidates = [
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return None


def check_js_syntax():
    app_js = ROOT / "static" / "js" / "app.js"
    if not app_js.exists():
        add("FAIL", "Синтаксис JavaScript", "не найден static/js/app.js")
        return
    node = find_node()
    if not node:
        add("WARN", "Синтаксис JavaScript", "Node.js не найден — проверка пропущена")
        return
    proc = subprocess.run([node, "--check", str(app_js)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode == 0:
        add("OK", "Синтаксис static/js/app.js")
    else:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        add("FAIL", "Синтаксис static/js/app.js", detail[0] if detail else "ошибка node --check")


# ---------------------------------------------------------------------------
# 3. Секреты в файлах для публикации
# ---------------------------------------------------------------------------

PLACEHOLDER_PREFIXES = ("<", "$", "…", "...", "ваш", "укажите", "placeholder")


def _is_placeholder(value: str) -> bool:
    low = value.strip().lower()
    if not low:
        return True
    if any(low.startswith(p) for p in PLACEHOLDER_PREFIXES):
        return True
    return any(word in low for word in (
        "ключ", "ваш", "example", "placeholder", "xxxx",
        "test", "fake", "dummy", "secret-key",
    ))


def _files_for_publication():
    proc = git("ls-files", "--cached", "--others", "--exclude-standard")
    names = []
    if proc is not None and proc.returncode == 0:
        names = [line for line in proc.stdout.splitlines() if line.strip()]
    if not names:
        skip_dirs = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
        for path in ROOT.rglob("*"):
            if path.is_file() and not any(part in skip_dirs for part in path.parts):
                names.append(str(path.relative_to(ROOT)).replace("\\", "/"))
    result = []
    for name in names:
        path = ROOT / name
        if path.is_file() and name != ".env":
            result.append((name, path))
    return result


def check_secrets():
    env_values = read_env_file(ROOT / ".env")
    real_secrets = [
        env_values[k] for k in SECRET_NAMES
        if env_values.get(k) and len(env_values[k]) >= 8 and not _is_placeholder(env_values[k])
    ]

    problems = []
    names_re = "|".join(SECRET_NAMES)
    # В env/конфигах и документации: строка вида KEY=значение
    assignment_re = re.compile(r"(?m)^\s*(" + names_re + r")\s*=\s*(\S.*?)\s*$")
    # В коде: только строковый литерал-значение (KEY = "..." или "KEY": "...")
    code_assign_re = re.compile(
        r"(?m)^\s*[" + r"'\"]?(" + names_re + r")[" + r"'\"]?\s*[:=]\s*([\"'])([^\"']{6,})\2"
    )
    code_suffixes = {".py", ".js", ".html", ".css"}
    sk_re = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")

    for name, path in _files_for_publication():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for secret in real_secrets:
            if secret in text:
                problems.append(f"{name}: найден реальный секрет из .env")
                break
        if sk_re.search(text):
            problems.append(f"{name}: похоже на API-ключ (sk-...)")
        if name == ".env.example":
            values = read_env_file(path)
            for key in SECRET_NAMES:
                if values.get(key):
                    problems.append(f".env.example: переменная {key} заполнена")
        elif path.suffix.lower() in code_suffixes:
            for match in code_assign_re.finditer(text):
                if not _is_placeholder(match.group(3)):
                    problems.append(f"{name}: строковый секрет в {match.group(1)}")
        else:
            for match in assignment_re.finditer(text):
                key, value = match.group(1), match.group(2).strip().strip('"').strip("'")
                if not _is_placeholder(value):
                    problems.append(f"{name}: непустое значение {key}")

    if problems:
        add("FAIL", "Секреты в файлах для публикации", "; ".join(sorted(set(problems))))
    elif real_secrets:
        add("OK", "Секреты в файлах для публикации не найдены")
    else:
        add("OK", "Секреты в файлах для публикации не найдены (рабочий .env без ключей)")

    # .env.example на месте и без секретов
    example = ROOT / ".env.example"
    if not example.exists():
        add("WARN", ".env.example отсутствует", "добавьте шаблон переменных окружения")
    else:
        add("OK", ".env.example на месте")


# ---------------------------------------------------------------------------
# 4. Git: секретные файлы не должны отслеживаться
# ---------------------------------------------------------------------------

def check_git_hygiene():
    if git("rev-parse", "--is-inside-work-tree") is None or \
            git("rev-parse", "--is-inside-work-tree").returncode != 0:
        add("WARN", "Проверка git", "папка не является git-репозиторием")
        return

    tracked = git("ls-files").stdout.splitlines()
    bad = [f for f in tracked if f in (".env", "budget.db") or f.endswith("/budget.db")]
    if bad:
        add("FAIL", "Секретные файлы в индексе git", ", ".join(bad))
    else:
        add("OK", ".env и budget.db не отслеживаются git")

    ignore = git("check-ignore", "-q", ".env")
    if ignore.returncode == 0:
        add("OK", ".env игнорируется git (.gitignore)")
    elif (ROOT / ".env").exists():
        add("FAIL", ".env не игнорируется git", "добавьте .env в .gitignore")
    else:
        add("WARN", ".env не найден", "локальные настройки можно создать из .env.example")


# ---------------------------------------------------------------------------
# 5. README
# ---------------------------------------------------------------------------

def check_readme():
    readme = ROOT / "README.md"
    if not readme.exists():
        add("FAIL", "README.md", "файл не найден")
        return
    text = readme.read_text(encoding="utf-8", errors="replace")
    required = ["Локальный запуск", "Переменные окружения", "ИИ-помощник", "Автотесты",
                "Развёртывание на Railway"]
    missing = [section for section in required if section not in text]
    if missing:
        add("WARN", "README.md", "нет разделов: " + ", ".join(missing))
    else:
        add("OK", "README.md содержит основные разделы")


# ---------------------------------------------------------------------------
# 6. Тесты pytest
# ---------------------------------------------------------------------------

def run_tests():
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env, timeout=900,
        )
    except subprocess.TimeoutExpired:
        add("FAIL", "Тесты pytest", "превышен таймаут 15 минут")
        return
    lines = [line for line in (proc.stdout or "").strip().splitlines() if line.strip()]
    tail = lines[-1] if lines else (proc.stderr or "").strip()[:200]
    if proc.returncode == 0:
        add("OK", "Тесты pytest", tail)
    else:
        add("FAIL", "Тесты pytest", f"{tail}. Запустите `python3 -m pytest -q` для подробностей")


# ---------------------------------------------------------------------------
# 7. Дымовой сценарий (--smoke)
# ---------------------------------------------------------------------------

class TinyClient:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def get(self, path):
        with self.opener.open(self.base + path, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")

    def post_json(self, path, body, csrf=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if csrf:
            req.add_header("X-CSRF-Token", csrf)
        try:
            with self.opener.open(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, {"raw": raw[:200]}


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def run_smoke():
    tmp_dir = Path(tempfile.mkdtemp(prefix="bt-smoke-"))
    db_path = tmp_dir / "smoke.db"
    port = _free_port()
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.pop("TEST_DATABASE_URL", None)
    env.update({
        "DATABASE_PATH": str(db_path),
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "RATELIMIT_ENABLED": "false",
        "COOKIE_SECURE": "false",
        # ИИ выключен: дымовой сценарий не обращается к внешним сервисам
        "AI_MODE": "off",
        "LLM_API_KEY": "",
        "PROXYAPI_KEY": "",
        "PYTHONIOENCODING": "utf-8",
    })
    proc = subprocess.Popen(
        [sys.executable, "app.py"], cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace",
    )
    base = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=2) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:  # noqa: BLE001 — сервер ещё стартует
                time.sleep(0.5)
        if not ready:
            output = ""
            if proc.poll() is not None and proc.stdout:
                output = (proc.stdout.read() or "").strip().splitlines()[-3:]
            add("FAIL", "Дымовой запуск сервера", "сервер не ответил на /healthz: " + " | ".join(output))
            return
        add("OK", "Сервер запущен на временной базе", "/healthz отвечает 200")

        client = TinyClient(base)
        status, html = client.get("/")
        match = re.search(r'name="csrf-token" content="([^"]+)"', html)
        if status == 200 and "Баланс" in html and match:
            add("OK", "Главная страница отдаётся", "заголовок и CSRF-токен на месте")
        else:
            add("FAIL", "Главная страница", f"HTTP {status}, нет заголовка или CSRF-токена")
            return
        csrf = match.group(1)

        status, guest = client.post_json("/api/auth/guest", {}, csrf)
        if status == 201 and guest.get("data", {}).get("csrf_token"):
            csrf = guest["data"]["csrf_token"]
            add("OK", "Гостевая сессия создаётся")
        else:
            add("FAIL", "Гостевая сессия", f"HTTP {status}: {str(guest)[:200]}")
            return

        def chat(message):
            return client.post_json("/api/ai/chat", {"message": message}, csrf)

        # Простая команда без ИИ: расход + описание из текста
        status, res = chat("−450 такси")
        data = res.get("data") or {}
        actions = data.get("actions") or []
        if (status == 200 and data.get("engine") == "local" and actions
                and "Транспорт" in actions[0].get("summary", "")
                and "450" in actions[0].get("summary", "")
                and actions[0].get("undo")):
            add("OK", "Чат: «−450 такси» записан без ИИ, есть кнопка отмены")
        else:
            add("FAIL", "Чат: «−450 такси»", f"HTTP {status}: {str(res)[:250]}")

        # Пример из задачи: текст без суммы попадает в описание
        status, res = chat("448,74 Пятерочка")
        data = res.get("data") or {}
        if status == 200 and data.get("engine") == "local" and "(Пятерочка)" in data.get("reply", ""):
            add("OK", "Чат: «448,74 Пятерочка» → описание «Пятерочка»")
        else:
            add("FAIL", "Чат: «448,74 Пятерочка»", f"HTTP {status}: {str(res)[:250]}")

        status, raw = client.get("/api/transactions")
        items = json.loads(raw).get("data", [])
        notes = sorted(item.get("note", "") for item in items)
        if status == 200 and notes == ["Пятерочка", "такси"]:
            add("OK", "Операции сохранены в базе", "описания: такси, Пятерочка")
        else:
            add("FAIL", "Операции в базе", f"описания: {notes}")

        status, res = chat("итоги")
        data = res.get("data") or {}
        if status == 200 and data.get("engine") == "local" and "Итоги за" in data.get("reply", ""):
            add("OK", "Чат: команда «итоги» работает без ИИ")
        else:
            add("FAIL", "Чат: «итоги»", f"HTTP {status}: {str(res)[:250]}")

        status, res = chat("сколько я потратила на кофе?")
        data = res.get("data") or {}
        if status == 200 and data.get("engine") == "fallback" and "Простые команды" in data.get("reply", ""):
            add("OK", "Чат: без ИИ свободный текст получает запасной ответ со списком команд")
        else:
            add("FAIL", "Чат: запасной ответ без ИИ", f"HTTP {status}: {str(res)[:250]}")
    except Exception as err:  # noqa: BLE001 — дымовой сценарий не должен ронять скрипт
        add("FAIL", "Дымовой сценарий", f"{type(err).__name__}: {err}")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Проверка проекта «Баланс — трекер бюджета»")
    parser.add_argument("--smoke", action="store_true",
                        help="поднять временный сервер и пройти сценарий чата (без вызовов ИИ)")
    parser.add_argument("--no-tests", action="store_true", help="не запускать pytest")
    args = parser.parse_args()

    print(f"Проект: {ROOT}\n")
    check_python_syntax()
    check_js_syntax()
    check_secrets()
    check_git_hygiene()
    check_readme()
    if not args.no_tests:
        run_tests()
    if args.smoke:
        run_smoke()

    fails = RESULTS.count("FAIL")
    warns = RESULTS.count("WARN")
    print()
    if fails:
        print(f"ИТОГ: есть ошибки — {fails} (предупреждений: {warns}). Исправьте и повторите проверку.")
        sys.exit(1)
    print(f"ИТОГ: проверка пройдена (предупреждений: {warns}). Можно публиковать.")
    sys.exit(0)


if __name__ == "__main__":
    main()
