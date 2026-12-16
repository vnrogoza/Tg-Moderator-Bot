#!/usr/bin/env python3
"""
Telegram Chat Moderator - Python Backend Server (FastAPI + Uvicorn + aiogram 3)
"""

import os
import sys
import json
import time
import asyncio
import argparse
import mimetypes
import subprocess
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict

# Add root directory and bundled .pylibs (if present) to sys.path before third-party imports
ROOT_DIR = Path(__file__).resolve().parent
PYLIBS_DIR = ROOT_DIR / ".pylibs"
if PYLIBS_DIR.is_dir() and str(PYLIBS_DIR) not in sys.path:
    sys.path.insert(0, str(PYLIBS_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

_frontend_build_done = threading.Event()
_frontend_build_done.set()

# Try loading .env if python-dotenv is available, otherwise manual parse
env_path = ROOT_DIR / ".env"
if env_path.is_file():
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

from backend.store import store
from backend.gemini_moderator import analyze_message_with_ai_async
from backend.telegram_bot import telegram_service


def _build_frontend_bg():
    try:
        vite_bin = ROOT_DIR / "node_modules" / ".bin" / "vite"
        cmd = [str(vite_bin), "build"] if vite_bin.is_file() else ["npx", "vite", "build"]
        subprocess.run(cmd, cwd=str(ROOT_DIR), check=True)
    except Exception as e:
        print(f"Warning building frontend: {e}", flush=True)
    finally:
        _frontend_build_done.set()


async def _init_telegram_startup():
    try:
        token = telegram_service.get_token()
        if token:
            res = await telegram_service.init_bot()
            if res.get("success"):
                print(f"✅ Telegram bot connected: @{res.get('botName')}", flush=True)
                #if os.getenv("TELEGRAM_POLLING_ENABLED") != "false":
                webhook_enabled = os.getenv("TELEGRAM_WEBHOOK_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
                webhook_base = (os.getenv("WEBHOOK_BASE_URL") or "").strip().rstrip("/")
                if webhook_enabled:
                    if webhook_base:
                        full_url = f"{webhook_base}/api/telegram/webhook"
                        wh_res = await telegram_service.set_webhook(full_url)
                        if wh_res.get("success"):
                            print(f"🌐 Telegram Webhook установлен: {full_url}", flush=True)
                        else:
                            print(f"❌ Ошибка установки Webhook: {wh_res.get('description')}", flush=True)
                    else:
                        print("⚠️ TELEGRAM_WEBHOOK_ENABLED=true, но WEBHOOK_BASE_URL не задан!", flush=True)
                elif os.getenv("TELEGRAM_POLLING_ENABLED", "true").strip().lower() != "false":    
                    await telegram_service.start_polling()
    except Exception as e:
        print(f"Warning initializing Telegram bot: {e}", flush=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    dist_dir = ROOT_DIR / "dist"
    if not (dist_dir / "index.html").is_file():
        print("dist/ not found, building frontend assets in background...", flush=True)
        _frontend_build_done.clear()
        threading.Thread(target=_build_frontend_bg, daemon=True).start()

    asyncio.create_task(_init_telegram_startup())
    try:
        yield
    finally:
        await telegram_service.close()


app = FastAPI(title="Telegram Chat Moderator API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)


async def _read_json_body(request: Request) -> Dict[str, Any]:
    try:
        raw = await request.body()
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


@app.get("/api/health")
async def get_health():
    return {"status": "ok", "backend": "python", "timestamp": int(time.time() * 1000)}


@app.get("/api/chat/messages")
async def get_chat_messages():
    return {"messages": store.get_messages()}


@app.get("/api/users")
async def get_users():
    return {"users": store.get_all_users()}


@app.get("/api/users/{uid}")
async def get_user_by_id(uid: str):
    user = store.get_user(uid.strip())
    if user:
        return {"user": user}
    return JSONResponse({"error": "Пользователь не найден"}, status_code=404)


@app.get("/api/stats")
async def get_stats():
    return {"stats": store.get_stats()}


@app.get("/api/settings")
async def get_settings():
    return {"settings": store.get_settings()}


@app.get("/api/telegram/status")
async def get_telegram_status():
    webhook_base = (os.getenv("WEBHOOK_BASE_URL") or "").strip().rstrip("/")
    configured_webhook_url = f"{webhook_base}/api/telegram/webhook" if webhook_base else None
    token = telegram_service.get_token()
    if not token:
        return {
            "connected": False,
            "mode": "idle",
            "isPolling": False,
            "isWebhook": False,
            "webhookUrl": None,
            "configuredWebhookUrl": configured_webhook_url,
            "message": "Токен бота не настроен. Добавьте его в настройках или в TELEGRAM_BOT_TOKEN.",
        }
    #result = await telegram_service.init_bot()
    status = telegram_service.get_status()
    webhook_info = await telegram_service.get_webhook_info()
    webhook_result = webhook_info.get("result") if webhook_info.get("ok") else None
    active_webhook_url = webhook_result.get("url") if isinstance(webhook_result, dict) else None
    if not status.get("connected"):
        result = await telegram_service.init_bot()
        status = telegram_service.get_status()
        if not result.get("success"):
            return {
                "connected": False,
                "error": result.get("error"),
                **status,
            }
    return {
        #"connected": result.get("success", False),
        #"botName": result.get("botName"),
        "connected": True,
        "botName": status.get("botName"),
        "mode": "polling" if status.get("isPolling") else ("webhook" if active_webhook_url else "idle"),
        "isPolling": status.get("isPolling", False),
        "isWebhook": bool(active_webhook_url),
        "webhookUrl": active_webhook_url,
        "configuredWebhookUrl": configured_webhook_url,
        "webhookSecretConfigured": status.get("webhookSecretConfigured", False),
        "lastWebhookAt": status.get("lastWebhookAt"),
        "activeTasks": status.get("activeTasks", 0),
        "lastUpdateId": status.get("lastUpdateId", 0),
        "conflict": status.get("conflict", False),
        "consecutiveConflicts": status.get("consecutiveConflicts", 0),
        "lastError": status.get("lastError"),
        #"error": result.get("error"),
        "error": None,
    }


@app.get("/api/telegram/webhook-info")
async def get_telegram_webhook_info():
    return await telegram_service.get_webhook_info()


@app.post("/api/moderation/analyze")
async def post_moderation_analyze(request: Request):
    body = await _read_json_body(request)
    text = body.get("text", "")
    if not text:
        return JSONResponse({"error": "Параметр 'text' обязателен."}, status_code=400)
    result = await analyze_message_with_ai_async(text, body.get("userSummary"))
    return result


@app.post("/api/chat/send")
async def post_chat_send(request: Request):
    body = await _read_json_body(request)
    text = body.get("text", "")
    if not text:
        return JSONResponse({"error": "Параметр 'text' обязателен."}, status_code=400)

    uid = body.get("userId") or f"user_{str(int(time.time() * 1000))[-4:]}"
    uname = body.get("username") or f"user_{uid}"
    fname = body.get("fullName") or uname

    existing = store.get_user(uid)
    user_summary = (
        f"Рейтинг: {existing.get('rating')}, нарушений: {existing.get('toxicMessages')}, статус: {existing.get('status')}"
        if existing
        else None
    )

    mod = await analyze_message_with_ai_async(text, user_summary)
    outcome = await asyncio.to_thread(
        store.process_incoming_message,
        user_id=uid,
        username=uname,
        full_name=fname,
        text=text,
        moderation=mod,
        avatar_url=body.get("avatarUrl"),
    )
    return outcome


@app.post("/api/chat/clear")
async def post_chat_clear():
    store.clear_messages()
    return {"success": True}


@app.post("/api/users/{uid}/action")
async def post_user_action(uid: str, request: Request):
    body = await _read_json_body(request)
    action = body.get("action")
    duration = body.get("durationMinutes")
    new_rating = body.get("newRating")

    user = store.get_user(uid)
    chat_id = user.get("chatId") if user else None

    if action == "mute":
        is_permanent = (duration == 0)
        if is_permanent:
            updated = store.update_user_status(uid, "muted", duration_minutes=0)
            until_unix = 0
        else:
            dur = duration if (duration is not None and duration > 0) else 60
            updated = store.update_user_status(uid, "muted", duration_minutes=dur)
            until_unix = int(time.time()) + dur * 60

        target_chats = [chat_id] if chat_id else telegram_service.get_known_chat_ids()
        for c_id in target_chats:
            await telegram_service.restrict_member(c_id, uid, until_unix)
        return {"user": updated, "success": True}

    if action in ("unmute", "unban"):
        target_score = new_rating if new_rating is not None else 0
        updated = store.unblock_user(uid, target_score)
        tg_res = await telegram_service.unban_and_unmute_member(uid, chat_id)
        return {"user": updated, "telegram": tg_res, "success": True}

    if action == "ban":
        updated = store.update_user_status(uid, "banned")
        tg_res = await telegram_service.ban_member(uid, chat_id)
        return {"user": updated, "telegram": tg_res, "success": True}

    if action == "reset_rating":
        target_score = new_rating if new_rating is not None else 0
        updated = store.reset_user_rating(uid, target_score)
        tg_res = await telegram_service.unban_and_unmute_member(uid, chat_id)
        return {"user": updated, "telegram": tg_res, "success": True}

    return JSONResponse({"error": "Неизвестное действие"}, status_code=400)


@app.post("/api/settings")
async def post_settings(request: Request):
    body = await _read_json_body(request)
    updated = store.update_settings(body)
    return {"settings": updated}


@app.post("/api/telegram/start-polling")
async def post_telegram_start_polling():
    await telegram_service.start_polling()
    return {"success": True, "message": "Long Polling запущен"}


@app.post("/api/telegram/stop-polling")
async def post_telegram_stop_polling():
    await telegram_service.stop_polling()
    return {"success": True, "message": "Long Polling остановлен"}


@app.post("/api/telegram/register-webhook")
async def post_telegram_register_webhook():
    webhook_base = (os.getenv("WEBHOOK_BASE_URL") or "").strip().rstrip("/")
    if not webhook_base:
        return JSONResponse(
            {"success": False, "description": "Сначала задайте WEBHOOK_BASE_URL в env-настройках."},
            status_code=400,
        )

    webhook_url = f"{webhook_base}/api/telegram/webhook"
    result = await telegram_service.set_webhook(
        webhook_url,
        secret_token=os.getenv("TELEGRAM_WEBHOOK_SECRET"),
    )
    if not result.get("success"):
        return JSONResponse(result, status_code=400)
    return result


@app.post("/api/telegram/set-token")
async def post_telegram_set_token(request: Request):
    body = await _read_json_body(request)
    return await telegram_service.set_token(body.get("token", ""))


@app.post("/api/telegram/set-webhook")
async def post_telegram_set_webhook(request: Request):
    body = await _read_json_body(request)
    #return await telegram_service.set_webhook(body.get("webhookUrl", ""))
    return await telegram_service.set_webhook(
        body.get("webhookUrl", ""),
        secret_token=body.get("secretToken"),
    )


@app.post("/api/telegram/webhook")
async def post_telegram_webhook(request: Request):
    secret_header = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    body = await _read_json_body(request)
    #await telegram_service.handle_webhook_update(body)
    if not telegram_service.verify_webhook_secret(secret_header):
        telegram_service.log_incoming_webhook(body, status="rejected_invalid_secret")
        return JSONResponse({"ok": False, "error": "Invalid secret token"}, status_code=403)

    accepted = telegram_service.enqueue_webhook_update(body)
    telegram_service.log_incoming_webhook(
        body,
        status="queued" if accepted else "skipped_duplicate_or_empty",
    )
    return {"ok": True}


@app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def api_not_found(rest: str):
    return JSONResponse({"error": "Endpoint not found"}, status_code=404)


def _send_file(file_path: Path) -> Response:
    mime_type, _ = mimetypes.guess_type(str(file_path))
    if not mime_type:
        mime_type = "application/octet-stream"
    return Response(content=file_path.read_bytes(), media_type=mime_type)


@app.get("/{full_path:path}")
async def serve_static_or_spa(full_path: str):
    dist_dir = (ROOT_DIR / "dist").resolve()
    if not (dist_dir / "index.html").is_file() and not _frontend_build_done.is_set():
        await asyncio.to_thread(_frontend_build_done.wait, 25)

    clean_path = full_path.lstrip("/")
    if clean_path:
        target_file = (dist_dir / clean_path).resolve()
        if str(target_file).startswith(str(dist_dir)) and target_file.is_file():
            return _send_file(target_file)

    index_file = dist_dir / "index.html"
    if index_file.is_file():
        return _send_file(index_file)

    return Response(
        content="Frontend not built. Run 'npm run build' first.",
        status_code=404,
        media_type="text/plain",
    )


def run_python_server(host: str = "127.0.0.1", port: int = 3000):
    print(f"🚀 Telegram Chat Moderator Server (FastAPI + aiogram 3) running on http://{host}:{port}", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Telegram Chat Moderator Server (FastAPI + aiogram 3)")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", 3000)), help="Port to listen on")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host address")
    args, _ = parser.parse_known_args()

    run_python_server(host=args.host, port=args.port)
