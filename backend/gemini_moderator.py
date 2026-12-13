import os
import re
import json
import asyncio
import logging
import threading
import urllib.request
from typing import Dict, Any, List, Optional
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import datetime
from pathlib import Path

logger = logging.getLogger("gemini_moderator")

ROOT_DIR = Path(__file__).resolve().parent.parent
AI_LOG_PATH = ROOT_DIR / "ai_requests.log"
_ai_api_log_lock = threading.Lock()


def _clean_env_val(raw: Optional[str]) -> str:
    val = (raw or "").strip()
    return "" if val.lower() in ("<empty>", "empty", "none", "null") else val


def get_gemini_proxy() -> str:
    return _clean_env_val(os.getenv("GEMINI_PROXY"))


def open_url_with_optional_proxy(req: Any, timeout: int = 10):
    proxy = get_gemini_proxy()
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def log_ai_request(provider: str, model: str, url: str, payload: Any, response_text: str, error: Optional[str] = None):
    enabled = os.getenv("AI_API_LOGGING", "false").lower() in ("true", "1", "yes")
    if not enabled:
        return
    try:
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        payload_str = json.dumps(payload, ensure_ascii=False) if isinstance(payload, (dict, list)) else str(payload)
        line = f"[{timestamp}] PROVIDER: {provider} | MODEL: {model} | URL: {url}\nREQUEST: {payload_str}\nRESPONSE: {response_text or error}\n{'-'*60}\n"
        with _ai_api_log_lock:
            with open(AI_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        logger.warning(f"Failed to write AI API log: {e}")

# Common Russian profanity roots and patterns for ultra-fast local checking and fallback
RUSSIAN_PROFANITY_PATTERNS = [
    re.compile(r"х[уеёuy][йяеёиюжп]", re.IGNORECASE),
    re.compile(r"п[иеie]зд[аеыуо]", re.IGNORECASE),
    re.compile(r"еб[аеёиу]|ёб[аеёты]", re.IGNORECASE),
    re.compile(r"бл[яе]д[ьия]", re.IGNORECASE),
    re.compile(r"с[уu]к[аеио]", re.IGNORECASE),
    re.compile(r"п[ие]д[оае]р[аеыу]?", re.IGNORECASE),
    re.compile(r"г[ао]вн[ое]", re.IGNORECASE),
    re.compile(r"м[уu]д[аеио]к", re.IGNORECASE),
    re.compile(r"шл[юе]х[аеу]", re.IGNORECASE),
    re.compile(r"залуп", re.IGNORECASE),
    re.compile(r"\bчмо\b", re.IGNORECASE),
    re.compile(r"\bтварь\b", re.IGNORECASE),
    re.compile(r"\bурод\b", re.IGNORECASE),
    re.compile(r"\bмразь\b", re.IGNORECASE),
    re.compile(r"х\*й|п\*зд|б\*яд|с\*ка|е\*ать", re.IGNORECASE),
]

POSITIVE_WORDS = [
    "спасибо", "благодарю", "отлично", "молодец", "помог", "круто",
    "супер", "здравствуйте", "добрый день", "удачи", "респект",
    "красавчик", "пожалуйста", "отличная идея", "классно"
]
AGGRESSIVE_WORDS = [
    "заткнись", "пошел на", "идиот", "дебил", "тупой", "убейся",
    "ненавижу", "сдохни", "гори в аду", "задолбал", "даун"
]
NEGATIVE_WORDS = [
    "плохо", "ужасно", "ерунда", "фигня", "отстой", "бесит", "надоело", "бред"
]


def fallback_rule_analysis(text: str) -> Dict[str, Any]:
    lower = text.lower()
    found_profanity = []

    for pattern in RUSSIAN_PROFANITY_PATTERNS:
        match = pattern.search(text)
        if match:
            found_profanity.append(match.group(0))

    profanity_detected = len(found_profanity) > 0

    pos_count = sum(1 for w in POSITIVE_WORDS if w in lower)
    agg_count = sum(1 for w in AGGRESSIVE_WORDS if w in lower)
    neg_count = sum(1 for w in NEGATIVE_WORDS if w in lower)

    # Check CAPS LOCK rage
    upper_count = len(re.sub(r"[^А-ЯЁA-Z]", "", text))
    letters_count = len(re.sub(r"[^А-Яа-яЁёA-Za-z]", "", text))
    is_caps_rage = letters_count > 6 and (upper_count / letters_count) > 0.7

    categories = []
    if profanity_detected or agg_count > 0:
        toxicity_score = min(1.0, 0.6 + len(found_profanity) * 0.2 + agg_count * 0.2)
        score = -4 - min(1, len(found_profanity) - 1) if profanity_detected else -3
        sentiment = "aggressive"
        if profanity_detected:
            categories.append("Ненормативная лексика")
        if agg_count > 0:
            categories.append("Оскорбления / Агрессия")
    elif is_caps_rage or neg_count > 0:
        toxicity_score = 0.4
        score = -2 if is_caps_rage else -1
        sentiment = "negative"
        if is_caps_rage:
            categories.append("Капс / Крик")
        if neg_count > 0:
            categories.append("Негативная тональность")
    elif pos_count > 0:
        toxicity_score = 0.0
        score = min(5, 2 + pos_count)
        sentiment = "constructive" if pos_count > 1 else "positive"
        categories.append("Взаимопомощь / Конструктив" if pos_count > 1 else "Доброжелательность")
    else:
        toxicity_score = 0.0
        score = 0
        sentiment = "neutral"
        categories.append("Информационное сообщение")

    action = "allow"
    if score <= -4:
        action = "delete"
    elif score < 0:
        action = "warn"

    explanation = (
        f"Обнаружена ненормативная лексика ({', '.join(found_profanity)}). Резкое снижение рейтинга."
        if profanity_detected
        else "Выявлена прямая агрессия или оскорбление участников."
        if agg_count > 0
        else "Позитивное и вежливое общение в чате."
        if score > 0
        else "Нейтральное сообщение без нарушений правил сообщества."
    )

    return {
        "score": score,
        "sentiment": sentiment,
        "profanityDetected": profanity_detected,
        "profanityWords": found_profanity,
        "toxicityScore": toxicity_score,
        "categories": categories,
        "explanation": explanation,
        "action": action,
        "muteDurationMinutes": 60 if score <= -4 else None,
    }


def analyze_message_with_ai(text: str, user_history_summary: Optional[str] = None) -> Dict[str, Any]:
    fallback = fallback_rule_analysis(text)

    # Fast-path: If blatant profanity or extreme aggression is detected locally,
    # penalize immediately without spending API quota
    if fallback.get("profanityDetected") and fallback.get("score", 0) <= -4:
        return fallback

    try:
        from backend.store import store
        settings = store.get_settings()
    except Exception:
        settings = {}

    raw_provider = (settings.get("aiProvider") or "google").strip().lower()
    ai_provider = raw_provider if raw_provider in ("google", "yandex") else "google"
    ai_model = (settings.get("aiModelName") or "").strip()
    if ai_provider == "yandex":
        if not ai_model or ai_model.startswith("gemini"):
            ai_model = "yandexgpt-5.1"
    else:
        if not ai_model or ai_model.startswith(("yandex", "alice")):
            ai_model = "gemini-2.5-flash"

    safe_text = text.replace('"', '\\"')
    user_context = f"Контекст пользователя: {user_history_summary}\n" if user_history_summary else ""

    prompt = f"""Ты строгий и объективный робот-модератор сообществ Telegram.
Твоя задача — проанализировать сообщение пользователя, выявить ненормативную лексику (мат, завуалированный мат, эвфемизмы, транслит), оценить эмоциональную тональность, степень токсичности и выставить оценку от -5 до +5.

Правила шкалы оценки (score строго от -5 до +5):
- 5: Исключительная польза, решение проблем других участников, глубокий конструктив, высокая вежливость.
- 3 до 4: Дружелюбное, полезное, позитивное общение, поддержка, благодарность.
- 1 до 2: Приятная беседа, легкий позитив, приветствие.
- 0: Полностью нейтральный текст, вопрос по теме, ссылка без спама, технический ответ.
- -1 до -2: Легкая пассивная агрессия, сарказм, токсичный тон, переход на личности, капс-крик.
- -3 до -4: Явные оскорбления, унижение, нецензурная брань/мат (даже легкий или скрытый точками), спам.
- -5: Жесткий мат, прямые угрозы расправой, разжигание ненависти, деструктивный троллинг.
Ответь в строгом формате JSON:
{{
  "score": -5..5,
  "sentiment": "positive" | "neutral" | "negative" | "aggressive" | "constructive",
  "profanityDetected": true | false,
  "profanityWords": ["слово1"],
  "toxicityScore": 0.0..1.0,
  "categories": ["Ненормативная лексика"],
  "explanation": "краткое емкое объяснение на русском языке (до 15 слов)",
  "action": "allow" | "warn" | "delete" | "mute_temp" | "ban"
}}
Ответь ТОЛЬКО валидным JSON-объектом без лишнего текста."""

    try:
        raw_text = ""
        if ai_provider == "yandex":
            yandex_cloud_folder = (
                _clean_env_val(os.getenv("YANDEX_FOLDERID"))
                or _clean_env_val(os.getenv("YANDEX_FOLDER_ID"))
            )
            yandex_cloud_api_key = (
                _clean_env_val(os.getenv("YANDEX_APIKEY"))
                or _clean_env_val(os.getenv("YANDEX_API_KEY"))
                or _clean_env_val(os.getenv("YANDEX_TOKEN"))
            )
            if not yandex_cloud_api_key or not yandex_cloud_folder:
                return fallback
            yandex_cloud_model = ai_model
            user_message = f'Сообщение для анализа: "{safe_text}"'
            if user_context:
                user_message += f"\n{user_context.strip()}"

            try:                
                import openai
                client = openai.OpenAI(
                    api_key=yandex_cloud_api_key,
                    base_url="https://ai.api.cloud.yandex.net/v1",
                    project=yandex_cloud_folder
                )
                payload_dict = {
                    "model": f"gpt://{yandex_cloud_folder}/{yandex_cloud_model}",
                    "temperature": 0.2,
                    "instructions": prompt,
                    "input": safe_text,
                    "max_output_tokens": 1000,
                    "store": False,
                    "truncation": "disabled",
                }
                response = client.responses.create(**payload_dict, timeout=5)                
                raw_text = getattr(response, "output_text", None)
                if not raw_text and hasattr(response, "choices") and response.choices:
                    raw_text = getattr(response.choices[0].message, "content", "")
                if not raw_text:
                    raw_text = str(response)                
                log_ai_request("yandex_openai", yandex_cloud_model, "https://ai.api.cloud.yandex.net/v1", payload_dict, raw_text)
            except Exception as ye:
                try:                
                    url = "https://llm.api.cloud.yandex.net/foundationModels/v1/completion"
                    headers = {"Content-Type": "application/json"}
                    if yandex_cloud_api_key:
                        headers["Authorization"] = f"Api-Key {yandex_cloud_api_key}"
                    fallback_payload = {
                        "modelUri": f"gpt://{yandex_cloud_folder}/{yandex_cloud_model}/latest",
                        "completionOptions": {"stream": False, "temperature": 0.2, "maxTokens": 1000},
                        "messages": [{"role": "system", "text": prompt}, {"role": "user", "text": safe_text}]
                    }
                    req_data = json.dumps(fallback_payload).encode("utf-8")
                    import urllib.request
                    req = urllib.request.Request(url, data=req_data, headers=headers, method="POST")
                    debug_info = {"url": url, "modelUri": fallback_payload.get("modelUri")}
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        res_json = json.loads(resp.read().decode("utf-8"))
                        alternatives = res_json.get("result", {}).get("alternatives", [])
                        if alternatives:
                            raw_text = alternatives[0].get("message", {}).get("text", "").strip()                    
                    log_ai_request("yandex_urllib", yandex_cloud_model, url, fallback_payload, raw_text)
                except Exception as ue:                    
                    log_ai_request("yandex", yandex_cloud_model, url, {"error": str(ye), "urllib_error": str(ue)}, "", error=str(ue))
                    logger.warning(f"YandexGPT API request failed (openai & urllib-fallback failed): {ye} / {ue} ({debug_info})")
                    return fallback

        else:
            api_key = _clean_env_val(os.getenv("GEMINI_API_KEY"))
            if not api_key:
                return fallback

            try:               
                from google import genai
                from google.genai import types

                gemini_proxy = get_gemini_proxy()
                http_options = None
                if gemini_proxy:
                    http_options = types.HttpOptions(
                        client_args={"proxy": gemini_proxy, "trust_env": False},
                        async_client_args={"proxy": gemini_proxy, "trust_env": False},
                    )

                # Формируем пользовательскую часть запроса (сообщение + контекст)
                user_message = f'Сообщение для анализа: "{safe_text}"'
                if user_context:
                    user_message += f"\n{user_context.strip()}"

                client = genai.Client(api_key=api_key, http_options=http_options)
                response = client.models.generate_content(
                    model=ai_model,
                    contents=user_message,
                    config=types.GenerateContentConfig(
                        system_instruction=prompt,
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                raw_text = response.text.strip() if response and response.text else ""                
                log_ai_request(
                    "google",
                    ai_model,
                    f"google.genai.models.generate_content(model={ai_model})",
                    {"system_instruction": prompt, "contents": user_message},
                    raw_text,
                )

            except ImportError:
                import urllib.request
                user_message = f'Сообщение для анализа: "{safe_text}"'
                if user_context:
                    user_message += f"\n{user_context.strip()}"

                payload_dict = {
                    "system_instruction": {"parts": [{"text": prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_message}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "temperature": 0.2,
                    }
                }

                req_data = json.dumps(payload_dict).encode("utf-8")
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{ai_model}:generateContent?key={api_key}"
                req = urllib.request.Request(url, data=req_data, headers={"Content-Type": "application/json"}, method="POST")
                try:
                    with open_url_with_optional_proxy(req, timeout=10) as resp:
                        res_json = json.loads(resp.read().decode("utf-8"))
                        candidates = res_json.get("candidates", [])
                        if candidates:
                            parts = candidates[0].get("content", {}).get("parts", [])
                            if parts:
                                raw_text = parts[0].get("text", "").strip()                    
                    log_ai_request("google", ai_model, url, payload_dict, raw_text)
                except Exception as ge:                    
                    log_ai_request("google", ai_model, url, payload_dict, "", error=str(ge))
                    raise ge

        if not raw_text:
            return fallback

        # Clean markdown wrappers if any
        raw_text = raw_text.strip()       
        if raw_text.startswith("```json"):
            raw_text = raw_text[7:]
        elif raw_text.startswith("```"):
            raw_text = raw_text[3:]
        if raw_text.endswith("```"):
            raw_text = raw_text[:-3]

        parsed = json.loads(raw_text.strip())

        # Clamp score strictly -5..+5
        score = max(-5, min(5, int(parsed.get("score", fallback["score"]))))

        valid_sentiments = ["positive", "neutral", "negative", "aggressive", "constructive"]
        sentiment = parsed.get("sentiment")
        if sentiment not in valid_sentiments:
            sentiment = fallback["sentiment"]

        profanity_detected = bool(parsed.get("profanityDetected", fallback["profanityDetected"]))
        profanity_words = parsed.get("profanityWords")
        if not isinstance(profanity_words, list) or len(profanity_words) == 0:
            profanity_words = fallback["profanityWords"]

        valid_actions = ["allow", "warn", "delete", "mute_temp", "ban"]
        action = parsed.get("action")
        if action not in valid_actions:
            action = fallback["action"]

        # Safety override: if profanity is detected, enforce at least deletion
        if profanity_detected and action == "allow":
            action = "delete"

        toxicity_score = parsed.get("toxicityScore")
        if not isinstance(toxicity_score, (int, float)):
            toxicity_score = fallback["toxicityScore"]

        categories = parsed.get("categories")
        if not isinstance(categories, list):
            categories = fallback["categories"]

        explanation = parsed.get("explanation") or fallback["explanation"]

        return {
            "score": score,
            "sentiment": sentiment,
            "profanityDetected": profanity_detected,
            "profanityWords": profanity_words,
            "toxicityScore": float(toxicity_score),
            "categories": categories,
            "explanation": explanation,
            "action": action,
            "muteDurationMinutes": 60 if score <= -4 else None,
        }
    except Exception as e:
        logger.warning(f"AI API call failed, using rule-based fallback: {e}")
        return fallback


async def analyze_message_with_ai_async(
    text: str,
    user_history_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Non-blocking async wrapper around analyze_message_with_ai for FastAPI and aiogram 3.
    Runs the synchronous AI SDK / HTTP calls in a worker thread via asyncio.to_thread.
    """
    return await asyncio.to_thread(analyze_message_with_ai, text, user_history_summary)


if __name__ == "__main__":
    test_messages = [
        "Пошёл на хуй, мудила!",
        "Ты полный идиот!",        
        "По-моему тут все недоумки",
        "Привет, как дела?",
        "Молодец, спасибо за поддержку!"
    ]
    
    for msg in test_messages:
        result = analyze_message_with_ai(msg)
        print(f"Message: {msg}\nAnalysis: {json.dumps(result, ensure_ascii=False, indent=2)}\n{'-'*80}\n")