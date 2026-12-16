#!/usr/bin/env python3
"""
Локальный тест эндпоинта вебхука /api/telegram/webhook:
1. Запрос с неверным X-Telegram-Bot-Api-Secret-Token (ожидаем 403 Forbidden)
2. Запрос с правильным секретным токеном (ожидаем 200 OK)
3. Серия сообщений (позитивные, нейтральные, токсичные и с матом) со случайной паузой 0–5 сек
"""

import os
import json
import time
import random
import urllib.request
import urllib.error
from pathlib import Path

# Подгружаем переменные из .env в корне проекта
ROOT_DIR = Path(__file__).resolve().parent
env_path = ROOT_DIR / ".env"
if env_path.is_file():
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

PORT = os.getenv("PORT", "3000")
BASE_URL = f"http://127.0.0.1:{PORT}"
WEBHOOK_URL = f"{BASE_URL}/api/telegram/webhook"
VALID_SECRET = (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()

# Тестовый набор сообщений разных категорий
TEST_MESSAGES = [
    ("Позитив", "Всем привет! Спасибо большое за помощь с настройкой, отличный бот!"),
    ("Нейтрал", "Подскажите, во сколько сегодня начинается созвон по проекту?"),
    ("Нейтрал", "Документацию обновили вчера вечером, ссылка в закрепе."),
    ("Токсичность", "Ну ты и тупой, сто раз уже объясняли одно и то же!"),
    ("Токсичность", "ЗАТКНИСЬ УЖЕ И НЕ ПИШИ СЮДА ЭТУ ЕРУНДУ!"),
    ("Мат", "Да пошёл ты на хуй со своими советами, мудила!"),
    ("Мат", "Какая же это полная пизда, ничего не работает!"),
    ("Позитив", "Ладно, разобрался, благодарю за подсказку, всё заработало."),
]


def send_request(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return e.code, parsed
    except Exception as e:
        return 0, {"error": str(e)}


def main():
    print(f"🎯 Тестируем сервер: {BASE_URL}")
    print(f"🔑 Секрет из .env: {'задан (' + VALID_SECRET[:4] + '***)' if VALID_SECRET else 'НЕ ЗАДАН (проверка токена отключена!)'}\n")

    status, health = send_request(f"{BASE_URL}/api/health")
    if status != 200:
        print(f"❌ Сервер не отвечает на {BASE_URL}/api/health (код {status}): {health}")
        print("👉 Сначала запустите 'python server.py' в соседнем терминале.")
        return

    base_update_id = int(time.time() * 100)

    # ---------------------------------------------------------
    # ТЕСТ 1: Неправильный секретный токен
    # ---------------------------------------------------------
    print("--- ТЕСТ 1: Запрос с НЕПРАВИЛЬНЫМ секретным токеном ---")
    code1, resp1 = send_request(
        WEBHOOK_URL,
        method="POST",
        payload={"update_id": base_update_id + 1},
        headers={"X-Telegram-Bot-Api-Secret-Token": "WRONG1234"},
    )
    print(f"HTTP Статус: {code1} | Ответ: {resp1}")
    if VALID_SECRET:
        print("✅ Успех (запрос отклонён с 403)\n" if code1 == 403 else "⚠️ Ожидался код 403!\n")
    else:
        print("ℹ️ В .env не задан TELEGRAM_WEBHOOK_SECRET, поэтому сервер пропускает любые токены.\n")

    # ---------------------------------------------------------
    # ТЕСТ 2: Правильный секретный токен (пустой апдейт)
    # ---------------------------------------------------------
    print("--- ТЕСТ 2: Запрос с ПРАВИЛЬНЫМ секретным токеном ---")
    code2, resp2 = send_request(
        WEBHOOK_URL,
        method="POST",
        payload={"update_id": base_update_id + 2},
        headers={"X-Telegram-Bot-Api-Secret-Token": VALID_SECRET},
    )
    print(f"HTTP Статус: {code2} | Ответ: {resp2}")
    print("✅ Успех (принято 200 OK)\n" if code2 == 200 else "❌ Ошибка!\n")

    # ---------------------------------------------------------
    # ТЕСТ 3: Серия сообщений со случайной задержкой 0..5 сек
    # ---------------------------------------------------------
    print(f"--- ТЕСТ 3: Отправка {len(TEST_MESSAGES)} сообщений со случайной задержкой (0–5 сек) ---")
    test_user_id = 999888777

    for idx, (category, text) in enumerate(TEST_MESSAGES, start=1):
        if idx > 1:
            delay = round(random.uniform(0.0, 5.0), 2)
            print(f"⏱ Пауза {delay} сек перед следующим сообщением...")
            time.sleep(delay)

        fake_telegram_update = {
            "update_id": base_update_id + 2 + idx,
            "message": {
                "message_id": 500 + idx,
                "date": int(time.time()),
                "chat": {
                    "id": -1001234567890,
                    "type": "supergroup",
                    "title": "Тестовый чат модерации",
                },
                "from": {
                    "id": test_user_id,
                    "is_bot": False,
                    "first_name": "Иван",
                    "last_name": "Тестовый",
                    "username": "Ivan_Test",
                },
                "text": text,
            },
        }

        t0 = time.perf_counter()
        code, resp = send_request(
            WEBHOOK_URL,
            method="POST",
            payload=fake_telegram_update,
            headers={"X-Telegram-Bot-Api-Secret-Token": VALID_SECRET},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        print(f"[{idx}/{len(TEST_MESSAGES)}] [{category}] HTTP {code} ({elapsed_ms:.1f} мс) -> «{text}»")

    # Ждём завершения фоновых запросов к ИИ
    print("\n⏳ Ждём 4 сек завершения всех фоновых проверок ИИ...")
    time.sleep(4.0)

    _, tg_status = send_request(f"{BASE_URL}/api/telegram/status")
    print(f"📡 Статус бота: lastUpdateId={tg_status.get('lastUpdateId')}, activeTasks={tg_status.get('activeTasks')}")

    u_code, user_data = send_request(f"{BASE_URL}/api/users/{test_user_id}")
    if u_code == 200 and "user" in user_data:
        u = user_data["user"]
        print(
            f"\n📊 Итог по пользователю @{u['username']}:\n"
            f"   • Карма (рейтинг): {u['rating']}\n"
            f"   • Статус: {u['status']} | Уровень риска: {u.get('riskLevel')}\n"
            f"   • Всего сообщений: {u['totalMessages']} (позитивных: {u.get('positiveMessages', 0)}, "
            f"токсичных: {u.get('toxicMessages', 0)}, мата: {u.get('profanityMessages', 0)})"
        )
        history = u.get("history") or []
        if history:
            print("   • Последние записи в истории:")
            for item in history[:5]:
                print(f"     [{item.get('score'):+d}/5 | {item.get('actionTaken')}] {item.get('text')}")
    else:
        print(f"⚠️ Пользователь не найден в БД (код {u_code}): {user_data}")


if __name__ == "__main__":
    main()
