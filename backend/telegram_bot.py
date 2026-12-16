import os
import hmac
import time
import json
import asyncio
import logging
import threading
from collections import deque
from pathlib import Path
from typing import Dict, Any, List, Set, Optional, AsyncGenerator, cast
from urllib.parse import urlsplit

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from aiohttp import ClientError, ClientTimeout
from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType
from aiogram.types import ChatPermissions, Message, Update
from aiogram.utils.token import TokenValidationError

from backend.store import store
from backend.gemini_moderator import analyze_message_with_ai_async

logger = logging.getLogger("telegram_bot")

ROOT_DIR = Path(__file__).resolve().parent.parent
_telegram_api_log_lock = threading.Lock()

FULL_CHAT_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
    can_change_info=False,
    can_invite_users=True,
    can_pin_messages=False,
)

MUTED_CHAT_PERMISSIONS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
    can_change_info=False,
    can_invite_users=False,
    can_pin_messages=False,
)


def _telegram_api_logging_enabled() -> bool:
    return (os.getenv("TELEGRAM_API_LOGGING") or "").strip().lower() in ("1", "true", "yes", "on")


def _telegram_api_log(
    endpoint: str,
    payload: Optional[dict],
    response: Dict[str, Any],
    request_time: str,
    response_time: str,
):
    request_data = json.dumps(payload or {}, ensure_ascii=False, default=str)
    response_data = json.dumps(response, ensure_ascii=False, default=str)
    with _telegram_api_log_lock:
        with open(ROOT_DIR / "tg_requests.log", "a", encoding="utf-8") as log_file:
            log_file.write(f"{request_time} REQUEST {endpoint} payload={request_data}\n")
            log_file.write(f"{response_time} RESPONSE {response_data}\n")


def _timestamp() -> str:
    now = time.time()
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"


def _normalize_proxy_url(raw: Optional[str]) -> Optional[str]:
    val = (raw or "").strip()
    if not val or val.lower() in ("<empty>", "empty", "none", "null"):
        return None
    if "://" not in val:
        val = f"http://{val}"
    parsed = urlsplit(val)
    if not parsed.scheme or not parsed.netloc:
        return None
    return val


class LoggingAiohttpSession(AiohttpSession):
    """
    AiohttpSession with native HTTP(S) proxy support (no aiohttp-socks required)
    and optional request/response logging to tg_requests.log.
    """

    def __init__(self, http_proxy: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(proxy=None, **kwargs)
        self._http_proxy: Optional[str] = _normalize_proxy_url(http_proxy)

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[TelegramType],
        timeout: Optional[int] = None,
    ) -> TelegramType:
        session = await self.create_session()
        url = self.api.api_url(token=bot.token, method=method.__api_method__)
        form = self.build_form_data(bot=bot, method=method)

        logging_enabled = _telegram_api_logging_enabled()
        request_time = _timestamp()
        endpoint = method.__api_method__
        payload = method.model_dump(exclude_none=True, warnings=False) if logging_enabled else None

        effective_timeout = self.timeout if timeout is None else timeout
        post_kwargs: Dict[str, Any] = {
            "data": form,
            "timeout": ClientTimeout(total=float(effective_timeout)) if isinstance(effective_timeout, (int, float)) else effective_timeout,
        }
        if self._http_proxy:
            post_kwargs["proxy"] = self._http_proxy

        try:
            async with session.post(url, **post_kwargs) as resp:
                raw_result = await resp.text()
        except asyncio.TimeoutError:
            if logging_enabled:
                _telegram_api_log(
                    endpoint,
                    payload,
                    {"ok": False, "description": "Request timeout error"},
                    request_time,
                    _timestamp(),
                )
            raise TelegramNetworkError(method=method, message="Request timeout error")
        except ClientError as e:
            err_msg = f"{type(e).__name__}: {e}"
            if logging_enabled:
                _telegram_api_log(
                    endpoint,
                    payload,
                    {"ok": False, "description": err_msg},
                    request_time,
                    _timestamp(),
                )
            raise TelegramNetworkError(method=method, message=err_msg)

        if logging_enabled:
            try:
                parsed_resp = json.loads(raw_result) if raw_result else {}
                if isinstance(parsed_resp, dict):
                    response_details: Dict[str, Any] = parsed_resp
                else:
                    response_details = {"httpStatus": resp.status, "result": parsed_resp}
            except Exception:
                response_details = {"httpStatus": resp.status, "body": raw_result}
            _telegram_api_log(endpoint, payload, response_details, request_time, _timestamp())

        response = self.check_response(
            bot=bot,
            method=method,
            status_code=resp.status,
            content=raw_result,
        )
        return cast(TelegramType, response.result)

    async def stream_content(
        self,
        url: str,
        headers: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        if headers is None:
            headers = {}
        session = await self.create_session()
        get_kwargs: Dict[str, Any] = {
            "timeout": timeout,
            "headers": headers,
            "raise_for_status": raise_for_status,
        }
        if self._http_proxy:
            get_kwargs["proxy"] = self._http_proxy
        async with session.get(url, **get_kwargs) as resp:
            async for chunk in resp.content.iter_chunked(chunk_size):
                yield chunk


class TelegramService:
    def __init__(self):
        raw_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.token: str = "" if raw_token.lower() in ("<empty>", "empty", "none", "null") else raw_token
        raw_secret = (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()
        self.webhook_secret: Optional[str] = None if raw_secret.lower() in ("", "<empty>", "empty", "none", "null") else raw_secret
        self.webhook_url: Optional[str] = None
        self.bot: Optional[Bot] = None
        self.dp: Dispatcher = Dispatcher()
        self.router: Router = self._build_router()
        self.dp.include_router(self.router)

        self.bot_info: Optional[Dict[str, Any]] = None
        self.is_polling: bool = False
        self.polling_task: Optional[asyncio.Task] = None
        self.last_update_id: int = 0
        self.last_webhook_at: Optional[int] = None
        self._webhook_info_cache: Optional[Dict[str, Any]] = None
        self._webhook_info_cache_ts: float = 0.0
        self.consecutive_conflicts: int = 0
        self.conflict_detected: bool = False
        self.last_error: Optional[str] = None
        self.known_chat_ids: Set[Any] = set()
        self._background_tasks: Set[asyncio.Task] = set()
        self._processed_update_ids: deque[int] = deque(maxlen=1000)
        self._processed_update_set: Set[int] = set()

    def _build_router(self) -> Router:
        router = Router()

        @router.message(Command("start", "help"))
        async def cmd_help(message: Message):
            self.known_chat_ids.add(message.chat.id)
            help_text = f"""<b>🤖 Робот-модератор чата (Python + Gemini AI)</b>
Я анализирую каждое сообщение в чате с помощью ИИ:
• Оценка качества сообщений от -5 до +5
• Фильтрация мата и оскорблений
• Определение эмоциональной тональности
• Подсчет персональной кармы участников
• Автоматический временный мут при накоплении отрицательного рейтинга (порог: {store.get_settings()['muteThreshold']})

Команды:
/rating - проверить свой рейтинг
/stats - статистика модерации чата
/unban @username - разблокировать пользователя (для админов)
/unmute @username - снять мут с пользователя
/rules - правила чата"""
            await self.send_message(message.chat.id, help_text, message.message_id)

        @router.message(Command("rating", "karma"))
        async def cmd_rating(message: Message):
            self.known_chat_ids.add(message.chat.id)
            if not message.from_user:
                return
            user_id = str(message.from_user.id)
            username = message.from_user.username or message.from_user.first_name or f"user_{user_id}"
            u = store.get_user(user_id)
            rating = u.get("rating", 0) if u else 0
            status = u.get("status", "active") if u else "active"
            sign = "+" if rating > 0 else ""
            status_icon = "🔇 Заблокирован" if status == "muted" else "🚫 Бан" if status == "banned" else "✅ Активен"
            rating_text = f"""👤 <b>Рейтинг @{username}</b>: {sign}{rating}
📊 Всего сообщений: {u.get('totalMessages', 0) if u else 0}
Статус: {status_icon}"""
            await self.send_message(message.chat.id, rating_text, message.message_id)

        @router.message(Command("stats"))
        async def cmd_stats(message: Message):
            self.known_chat_ids.add(message.chat.id)
            st = store.get_stats()
            stats_msg = f"""📊 <b>Статистика модерации чата</b>
• Проанализировано сообщений: {st['totalMessages']}
• Нарушений пресечено: {st['totalViolations']}
• Ненормативной лексики: {st['profanityCount']}
• Пользователей в муте: {st['mutedUsersCount']}
• Средний рейтинг участников: {st['averageRating']}"""
            await self.send_message(message.chat.id, stats_msg, message.message_id)

        @router.message(Command("unban", "unmute"))
        async def cmd_unban(message: Message):
            self.known_chat_ids.add(message.chat.id)
            chat_id = message.chat.id
            target_user_id: Optional[str] = None
            target_username: Optional[str] = None

            reply_from = message.reply_to_message.from_user if message.reply_to_message else None
            if reply_from:
                target_user_id = str(reply_from.id)
                target_username = reply_from.username or reply_from.first_name or target_user_id
            else:
                parts = (message.text or "").split()
                if len(parts) > 1:
                    query = parts[1].strip()
                    u_found = store.get_user_by_username(query) or store.get_user(query)
                    if u_found:
                        target_user_id = u_found["id"]
                        target_username = u_found["username"]
                    elif query.isdigit():
                        target_user_id = query
                        target_username = f"user_{query}"

            if not target_user_id:
                await self.send_message(
                    chat_id,
                    "ℹ️ Чтобы разблокировать пользователя, ответьте на его сообщение командой <code>/unban</code> или укажите логин: <code>/unban @username</code>",
                    message.message_id,
                )
                return

            store.update_user_status(target_user_id, "active", None, True)
            await self.unban_and_unmute_member(target_user_id, chat_id)
            display_name = f"@{target_username.lstrip('@')}" if target_username else target_user_id
            await self.send_message(
                chat_id,
                f"✅ <b>Пользователю {display_name} возвращена возможность отправлять сообщения!</b>\nВсе ограничения сняты, карма сброшена до 0.",
                message.message_id,
            )

        @router.message()
        async def on_message(message: Message):
            await self._handle_moderation_message(message)

        @router.edited_message()
        async def on_edited_message(message: Message):
            await self._handle_moderation_message(message)

        @router.channel_post()
        async def on_channel_post(message: Message):
            await self._handle_moderation_message(message)

        return router

    def _create_bot(self, token: str) -> Bot:
        proxy = _normalize_proxy_url(os.getenv("TELEGRAM_PROXY"))
        session = LoggingAiohttpSession(http_proxy=proxy)
        return Bot(
            token=token,
            session=session,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )

    def _ensure_bot(self) -> Optional[Bot]:
        if not self.token:
            return None
        if self.bot is None or self.bot.token != self.token:
            self.bot = self._create_bot(self.token)
        return self.bot

    async def set_token(self, new_token: str) -> Dict[str, Any]:
        await self.stop_polling()
        if self.bot is not None:
            try:
                await self.bot.session.close()
            except Exception:
                pass
            self.bot = None

        self.token = new_token.strip()
        if self.token:
            res = await self.init_bot()
            if res.get("success"):
                logger.info(f"Bot initialized: @{res.get('botName')}")
            return res

        self.bot_info = None
        store.update_settings({"realTelegramConnected": False, "telegramBotUsername": None})
        return {"success": False, "error": "Токен Telegram бота не задан."}

    def get_token(self) -> str:
        return self.token

    def get_status(self) -> Dict[str, Any]:
        return {
            "connected": bool(self.bot_info),
            "botName": self.bot_info.get("username") if self.bot_info else None,
            "mode": "polling" if self.is_polling else ("webhook" if self.webhook_url else "idle"),
            "isPolling": self.is_polling,
            "webhookUrl": self.webhook_url,
            "webhookSecretConfigured": bool(self.webhook_secret),
            "lastWebhookAt": self.last_webhook_at,
            "activeTasks": len(self._background_tasks),
            "lastUpdateId": self.last_update_id,
            "conflict": self.conflict_detected,
            "consecutiveConflicts": self.consecutive_conflicts,
            "lastError": self.last_error,
        }

    def get_known_chat_ids(self) -> List[Any]:
        return list(self.known_chat_ids)

    async def init_bot(self) -> Dict[str, Any]:
        if not self.token:
            return {"success": False, "error": "Токен Telegram бота не задан."}

        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"success": False, "error": "Токен Telegram бота не задан."}
            me = await bot.get_me()
            self.bot_info = me.model_dump(by_alias=True)
            store.update_settings({
                "realTelegramConnected": True,
                "telegramBotUsername": me.username,
            })
            return {"success": True, "botName": me.username}
        except (TokenValidationError, ValueError) as e:
            self.bot_info = None
            return {"success": False, "error": f"Неверный формат токена бота: {e}"}
        except TelegramAPIError as e:
            self.bot_info = None
            return {"success": False, "error": getattr(e, "message", str(e))}
        except Exception as e:
            self.bot_info = None
            return {"success": False, "error": str(e)}

    async def delete_webhook(self, drop_pending_updates: bool = False) -> Dict[str, Any]:
        self._webhook_info_cache = None
        if not self.token:
            return {"success": False, "description": "Токен не настроен"}
        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"success": False, "description": "Токен не настроен"}
            ok = await bot.delete_webhook(drop_pending_updates=drop_pending_updates)
            if ok:
                self.webhook_url = None
            return {"success": bool(ok), "description": None}
        except Exception as e:
            return {"success": False, "description": str(e)}

    #async def get_webhook_info(self) -> Dict[str, Any]:
    async def get_webhook_info(self, force_refresh: bool = False) -> Dict[str, Any]:        
        if not self.token:
            return {"ok": False, "error": "Токен не настроен"}
        now = time.time()
        if not force_refresh and self._webhook_info_cache and (now - self._webhook_info_cache_ts) < 30.0:
            return self._webhook_info_cache
        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"ok": False, "error": "Токен не настроен"}
            info = await bot.get_webhook_info()
            #return {"ok": True, "result": info.model_dump(exclude_none=True)}
            res = {"ok": True, "result": info.model_dump(exclude_none=True)}
            self._webhook_info_cache = res
            self._webhook_info_cache_ts = now
            return res
        except Exception as e:
            return {"ok": False, "description": str(e)}

    #async def set_webhook(self, webhook_url: str) -> Dict[str, Any]:
    async def set_webhook(self, webhook_url: str, secret_token: Optional[str] = None) -> Dict[str, Any]:
        self._webhook_info_cache = None
        if not self.token:
            return {"success": False, "description": "Токен не настроен"}
        clean_url = (webhook_url or "").strip()
        if not clean_url.startswith("https://"):
            return {"success": False, "description": "URL вебхука должен начинаться с https://"}
        await self.stop_polling()
        if secret_token is not None:
            self.webhook_secret = secret_token.strip() or None
        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"success": False, "description": "Токен не настроен"}
            #ok = await bot.set_webhook(url=webhook_url)
            #return {"success": bool(ok), "description": None}
            ok = await bot.set_webhook(
                url=clean_url,
                secret_token=self.webhook_secret,
                allowed_updates=["message", "edited_message", "channel_post", "my_chat_member"],
                drop_pending_updates=False,
            )
            if ok:
                self.webhook_url = clean_url
                self.last_error = None
            return {"success": bool(ok), "webhookUrl": clean_url, "description": None}
        except Exception as e:
            self.last_error = str(e)
            return {"success": False, "description": str(e)}

    def verify_webhook_secret(self, header_secret: Optional[str]) -> bool:
        if not self.webhook_secret:
            return True
        if not header_secret:
            return False
        return hmac.compare_digest(header_secret.strip(), self.webhook_secret)

    def log_incoming_webhook(self, update: Dict[str, Any], status: str = "accepted"):
        if not _telegram_api_logging_enabled():
            return
        now_ts = _timestamp()
        update_id = update.get("update_id") if isinstance(update, dict) else None
        event_keys = [k for k in update.keys() if k != "update_id"] if isinstance(update, dict) else []
        _telegram_api_log(
            "INCOMING_WEBHOOK /api/telegram/webhook",
            {"update_id": update_id, "events": event_keys, "raw": update},
            {"ok": status != "rejected_invalid_secret", "status": status},
            now_ts,
            now_ts,
        )

    def _is_duplicate_update(self, update_id: int) -> bool:
        if update_id in self._processed_update_set:
            return True
        if len(self._processed_update_ids) == self._processed_update_ids.maxlen:
            oldest = self._processed_update_ids.popleft()
            self._processed_update_set.discard(oldest)
        self._processed_update_ids.append(update_id)
        self._processed_update_set.add(update_id)
        return False

    def enqueue_webhook_update(self, update: Dict[str, Any]) -> bool:
        if not update or not isinstance(update, dict):
            return False
        update_id = update.get("update_id")
        if isinstance(update_id, int):
            if self._is_duplicate_update(update_id):
                return False
            if update_id > self.last_update_id:
                self.last_update_id = update_id

        self.last_webhook_at = int(time.time() * 1000)
        task = asyncio.create_task(self._process_webhook_update_safe(update))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return True

    async def _process_webhook_update_safe(self, update: Dict[str, Any]):
        try:
            await self.handle_webhook_update(update)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.last_error = f"Webhook task error: {e}"
            logger.exception(f"Unhandled error in background webhook task: {e}")

    async def start_polling(self):
        if self.is_polling or not self.token:
            return
        try:
            self._ensure_bot()
        except (TokenValidationError, ValueError) as e:
            self.last_error = f"Неверный формат токена: {e}"
            return

        await self.delete_webhook(drop_pending_updates=False)
        self.is_polling = True
        self.consecutive_conflicts = 0
        self.conflict_detected = False
        self.last_error = None
        self.polling_task = asyncio.create_task(self._polling_loop())

    async def stop_polling(self):
        self.is_polling = False
        task = self.polling_task
        self.polling_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def close(self):
        await self.stop_polling()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        if self.bot is not None:
            try:
                await self.bot.session.close()
            except Exception:
                pass
            self.bot = None

    async def _polling_loop(self):
        poll_timeout = 25
        consecutive_network_errors = 0
        while self.is_polling and self.token:
            next_delay = 0.2
            try:
                bot = self._ensure_bot()
                if bot is None:
                    break

                updates = await bot.get_updates(
                    offset=self.last_update_id + 1,
                    limit=20,
                    timeout=poll_timeout,
                    request_timeout=poll_timeout + 35,
                )

                self.consecutive_conflicts = 0
                self.conflict_detected = False
                self.last_error = None
                consecutive_network_errors = 0

                for update in updates:
                    if update.update_id > self.last_update_id:
                        self.last_update_id = update.update_id
                    try:
                        await self.dp.feed_update(bot, update)
                    except Exception as feed_err:
                        logger.warning(f"Error handling update {update.update_id}: {feed_err}")

                next_delay = 0.1 if updates else 0.2
            except asyncio.CancelledError:
                break
            except TelegramRetryAfter as e:
                wait_seconds = float(e.retry_after)
                self.last_error = f"HTTP 429: Too Many Requests (retry after {wait_seconds}s)"
                logger.warning(f"Telegram rate limit (429): sleeping for {wait_seconds}s")
                next_delay = max(1.0, wait_seconds)
            except TelegramConflictError as e:
                self.consecutive_conflicts += 1
                self.conflict_detected = True
                self.last_error = getattr(e, "message", str(e))
                if self.consecutive_conflicts >= 4:
                    self.is_polling = False
                    break
                next_delay = min(5.0 * self.consecutive_conflicts, 20.0)
            except TelegramNetworkError as e:
                consecutive_network_errors += 1
                err_msg = getattr(e, "message", str(e))
                self.last_error = err_msg
                if consecutive_network_errors >= 3:
                    logger.warning(f"Telegram polling network error ({consecutive_network_errors}x): {err_msg}")
                    next_delay = 4.0
                else:
                    logger.info(f"Transient Telegram polling network notice: {err_msg}")
                    next_delay = 1.0
            except TelegramAPIError as e:
                self.last_error = getattr(e, "message", str(e))
                logger.warning(f"Telegram polling error: {self.last_error}")
                next_delay = 4.0
            except Exception as err:
                self.last_error = str(err)
                logger.warning(f"Polling loop exception: {err}")
                next_delay = 4.0

            if self.is_polling:
                try:
                    await asyncio.sleep(next_delay)
                except asyncio.CancelledError:
                    break

    async def send_message(self, chat_id: Any, text: str, reply_to_message_id: Optional[int] = None):
        if not self.token:
            return
        try:
            bot = self._ensure_bot()
            if bot is None:
                return
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_to_message_id=reply_to_message_id,
                request_timeout=8,
            )
        except TelegramBadRequest as e:
            err_msg = getattr(e, "message", str(e)).lower()
            if reply_to_message_id is not None and "not found" in err_msg and "repl" in err_msg:
                try:
                    bot = self._ensure_bot()
                    if bot is not None:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=text,
                            parse_mode=ParseMode.HTML,
                            request_timeout=8,
                        )
                    return
                except Exception as retry_err:
                    logger.warning(f"Failed to send message to chat {chat_id}: {retry_err}")
                    return
            logger.warning(f"Failed to send message to chat {chat_id}: {e}")
        except Exception as e:
            logger.warning(f"Failed to send message to chat {chat_id}: {e}")

    async def delete_message(self, chat_id: Any, message_id: int):
        if not self.token:
            return
        try:
            bot = self._ensure_bot()
            if bot is None:
                return
            await bot.delete_message(chat_id=chat_id, message_id=message_id, request_timeout=8)
        except Exception as e:
            logger.warning(f"Failed to delete message {message_id} in chat {chat_id}: {e}")

    async def restrict_member(self, chat_id: Any, user_id: Any, until_date_unix: int):
        if not self.token or not str(user_id).isdigit():
            return
        try:
            bot = self._ensure_bot()
            if bot is None:
                return
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=int(user_id),
                permissions=MUTED_CHAT_PERMISSIONS,
                until_date=until_date_unix,
                request_timeout=8,
            )
        except Exception as e:
            logger.warning(f"Failed to restrict member {user_id} in chat {chat_id}: {e}")

    async def ban_member(self, user_id: Any, specific_chat_id: Optional[Any] = None) -> Dict[str, Any]:
        """
        Настоящий бан: исключает (удаляет) пользователя из чата Telegram и блокирует возможность повторного входа.
        """
        if not self.token or not str(user_id).isdigit():
            return {"success": True, "chats": []}
        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"success": False, "chats": []}
        except Exception:
            return {"success": False, "chats": []}

        chat_ids = [specific_chat_id] if specific_chat_id else list(self.known_chat_ids)
        affected = []
        for c_id in chat_ids:
            try:
                ok = await bot.ban_chat_member(chat_id=c_id, user_id=int(user_id), request_timeout=8)
                if ok:
                    affected.append(c_id)
            except Exception as e:
                logger.warning(f"Failed to ban member {user_id} in chat {c_id}: {e}")
        return {"success": len(affected) > 0, "chats": affected}

    async def unban_member(self, user_id: Any, specific_chat_id: Optional[Any] = None) -> Dict[str, Any]:
        """
        Снимает ограничения с пользователя, возвращая возможность отправлять сообщения,
        и восстанавливает статус в Telegram, если ранее был заблокирован/кикнут.
        """
        if not self.token or not str(user_id).isdigit():
            return {"success": True, "chats": []}
        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"success": False, "chats": []}
        except Exception:
            return {"success": False, "chats": []}

        chat_ids = [specific_chat_id] if specific_chat_id else list(self.known_chat_ids)
        affected = []
        for c_id in chat_ids:
            try:
                await bot.unban_chat_member(
                    chat_id=c_id,
                    user_id=int(user_id),
                    only_if_banned=True,
                    request_timeout=8,
                )
            except Exception as e:
                logger.warning(f"unban_chat_member notice for {user_id} in chat {c_id}: {e}")
            try:
                ok = await bot.restrict_chat_member(
                    chat_id=c_id,
                    user_id=int(user_id),
                    permissions=FULL_CHAT_PERMISSIONS,
                    request_timeout=8,
                )
                if ok:
                    affected.append(c_id)
            except Exception as e:
                logger.warning(f"Failed to restore permissions for {user_id} in chat {c_id}: {e}")
        return {"success": len(affected) > 0, "chats": affected}

    async def unmute_member(self, user_id: Any, specific_chat_id: Optional[Any] = None) -> Dict[str, Any]:
        if not self.token or not str(user_id).isdigit():
            return {"success": True, "chats": []}
        try:
            bot = self._ensure_bot()
            if bot is None:
                return {"success": False, "chats": []}
        except Exception:
            return {"success": False, "chats": []}

        chat_ids = [specific_chat_id] if specific_chat_id else list(self.known_chat_ids)
        affected = []
        for c_id in chat_ids:
            try:
                ok = await bot.restrict_chat_member(
                    chat_id=c_id,
                    user_id=int(user_id),
                    permissions=FULL_CHAT_PERMISSIONS,
                    request_timeout=8,
                )
                if ok:
                    affected.append(c_id)
            except Exception as e:
                logger.warning(f"Failed to unmute member {user_id} in chat {c_id}: {e}")
        return {"success": len(affected) > 0, "chats": affected}

    async def unban_and_unmute_member(self, user_id: Any, specific_chat_id: Optional[Any] = None) -> Dict[str, Any]:
        unban_res = await self.unban_member(user_id, specific_chat_id)
        unmute_res = await self.unmute_member(user_id, specific_chat_id)
        all_chats = list(set(unban_res["chats"] + unmute_res["chats"]))
        return {
            "success": unban_res["success"] or unmute_res["success"],
            "unbannedChats": all_chats,
        }

    async def _handle_moderation_message(self, message: Message):
        text = (message.text or message.caption or "").strip()
        if not text:
            return

        chat_id = message.chat.id
        if chat_id:
            self.known_chat_ids.add(chat_id)

        from_user = message.from_user
        if not from_user:
            return

        message_id = message.message_id
        user_id = str(from_user.id)
        username = from_user.username or from_user.first_name or f"user_{user_id}"
        full_name = " ".join(filter(None, [from_user.first_name, from_user.last_name])) or username
        avatar_url = f"https://api.dicebear.com/7.x/bottts/svg?seed={user_id}"

        u_exist = store.get_user(user_id)
        user_summary = (
            f"Текущий рейтинг: {u_exist.get('rating')}, нарушений: {u_exist.get('toxicMessages')}"
            if u_exist
            else None
        )

        mod_result = await analyze_message_with_ai_async(text, user_summary)
        result = await asyncio.to_thread(
            store.process_incoming_message,
            user_id=user_id,
            username=username,
            full_name=full_name,
            text=text,
            moderation=mod_result,
            avatar_url=avatar_url,
            chat_id=chat_id,
        )

        score = mod_result.get("score", 0)
        score_sign = "+" if score > 0 else ""
        score_emoji = (
            "🌟" if score >= 3
            else "👍" if score > 0
            else "💬" if score == 0
            else "⚠️" if score >= -2
            else "🚨"
        )
        score_badge = f"{score_emoji} <b>[{score_sign}{score}/5]</b> {mod_result.get('explanation')} | Карма: {result['user'].get('rating')}"

        settings = store.get_settings()
        is_neutral = (not mod_result.get("profanityDetected")) and (
            mod_result.get("sentiment") == "neutral" or score == 0
        )

        # Auto-delete profanity
        message_deleted = False
        if settings.get("autoDeleteProfanity") and mod_result.get("profanityDetected"):
            await self.delete_message(chat_id, message_id)
            message_deleted = True

        reply_to_id = None if message_deleted else message_id

        # Auto-banned: kick and ban from chat
        if result.get("autoAction") == "banned":
            await self.ban_member(user_id, chat_id)
            await self.send_message(
                chat_id,
                f"🚫 <b>Пользователь @{username} исключён и заблокирован в чате (Бан).</b>\nПричина: Кумулятивный рейтинг упал до критической отметки ({result['user'].get('rating')}).",
            )
        elif result.get("autoAction") == "muted":
            until_unix = int(time.time()) + settings.get("muteDurationMinutes", 120) * 60
            await self.restrict_member(chat_id, user_id, until_unix)
            await self.send_message(
                chat_id,
                f"🔇 <b>Пользователь @{username} временно заблокирован на {settings.get('muteDurationMinutes')} мин!</b>\nПричина: Высокий отрицательный рейтинг ({result['user'].get('rating')}).\nОценка: [{score_sign}{score}/5] {mod_result.get('explanation')}",
            )
        elif result.get("message", {}).get("botReply"):
            await self.send_message(chat_id, result["message"]["botReply"], reply_to_id)
        elif not is_neutral and score <= -2:
            if settings.get("commentToxicMessages", True):
                await self.send_message(chat_id, score_badge, reply_to_id)

    async def handle_webhook_update(self, update: Dict[str, Any]):
        if not update:
            return
        try:
            bot = self._ensure_bot()
        except (TokenValidationError, ValueError) as e:
            logger.warning(f"Cannot process webhook update, invalid bot token: {e}")
            return
        if bot is None:
            logger.warning("Received webhook update while Telegram bot token is not configured")
            return

        tg_update = Update.model_validate(update)
        if tg_update.update_id > self.last_update_id:
            self.last_update_id = tg_update.update_id
        await self.dp.feed_update(bot, tg_update)


telegram_service = TelegramService()
