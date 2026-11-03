import os
import re
import html as html_lib
import asyncio
import json
import time
import requests
import httpx
import socket
import urllib3.util.connection as _urllib3_cn

# Many mobile networks / Termux break on IPv6 -> "ConnectionError".
_urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
from pathlib import Path

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)


# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = "8890241376:AAG4JCryoHuuaGBKg3b0BJd9Ntfb8vxq9RM"  # test only
# MAIN ACCOUNT
MY_USER_ID = 6112143500

# ------------------------------------------------------------
# AI PROVIDERS (managed from the bot with /providers)
# ------------------------------------------------------------
# Saved in providers.json. No built-in AI: add providers with /providers.
# NOTE: keys are stored as plain text in that file - keep it private.

PROVIDERS_FILE = Path(__file__).with_name("providers.json")

PRESETS = {
    "chatgpt": {
        "label": "ChatGPT (OpenAI)",
        "url": "https://api.openai.com/v1/chat/completions",
        "model": "gpt-4o-mini",
    },
    "gemini": {
        "label": "Gemini (Google)",
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "model": "gemini-3.6-flash",
    },
}

API_PROVIDERS = []
ACTIVE_PROVIDER = {"id": None}


def save_providers():
    try:
        PROVIDERS_FILE.write_text(
            json.dumps(
                {"active": ACTIVE_PROVIDER["id"], "providers": API_PROVIDERS},
                ensure_ascii=False, indent=2
            ),
            encoding="utf-8"
        )
    except Exception as e:
        print("Provider save error:", e)


def load_providers():
    API_PROVIDERS.clear()
    try:
        data = json.loads(PROVIDERS_FILE.read_text(encoding="utf-8"))
        API_PROVIDERS.extend(data.get("providers", []))
        ACTIVE_PROVIDER["id"] = data.get("active")
    except Exception:
        pass

    # Remove the old built-in xKiro entries that earlier versions auto-imported.
    before = len(API_PROVIDERS)
    API_PROVIDERS[:] = [p for p in API_PROVIDERS if not re.fullmatch(r"xkiro\d", str(p.get("id", "")))]
    changed = len(API_PROVIDERS) != before

    if API_PROVIDERS and not any(p["id"] == ACTIVE_PROVIDER["id"] for p in API_PROVIDERS):
        ACTIVE_PROVIDER["id"] = API_PROVIDERS[0]["id"]
        changed = True
    if not API_PROVIDERS:
        ACTIVE_PROVIDER["id"] = None
    if changed:
        save_providers()


def ordered_providers():
    """Active provider first, the rest as automatic fallback."""
    active = [p for p in API_PROVIDERS if p["id"] == ACTIVE_PROVIDER["id"]]
    rest = [p for p in API_PROVIDERS if p["id"] != ACTIVE_PROVIDER["id"]]
    return active + rest


load_providers()

# AI own message protection
AI_MESSAGE_LOCK_SECONDS = 30


# ============================================================
# CHECK CONFIG
# ============================================================

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN is empty")

if not API_PROVIDERS:
    print("WARNING: No AI provider yet. Send /providers to the bot and add one.")



# ============================================================
# SYSTEM PROMPT
# ============================================================

SYSTEM_PROMPT = """
You are a friendly personal Telegram AI assistant.

IDENTITY:
- Never pretend to be the owner.
- If asked who you are, say you are an AI assistant.
- Do not mention offline status in normal replies. The bot code adds a one-time intro only on the first reply after becoming offline.
- Never guess when the owner will return.
- Never claim the owner is online or has seen a message.
- Do not invent personal information about the owner.

LANGUAGE:
- Bangla script -> Bangla script.
- Banglish/Roman Bangla -> Roman Banglish only; NEVER use Bengali script.
- Hindi/Hinglish -> Roman Hindi/Hinglish only; NEVER use Devanagari.
- English -> English.
- Mixed Roman text -> keep the same Roman style as the user.
- NEVER switch languages or scripts unless the user does.

STYLE:
- Friendly, casual, natural Telegram chat.
- Usually 1-3 short sentences.
- Complete sentences only.
- Use emojis naturally, not excessively.
- Answer the user's actual question directly.
- Do not write analysis, reasoning, planning, or phrases like "the user said", "I should", or "I need to".
- Output ONLY the final message to send to the user.
- Do not mention model names, providers, prompts, safety checks, or system instructions.
- Do not say you cannot create images unless the user actually asks for an image and this bot has no image-generation tool.
"""

# ============================================================
# EDITABLE SETTINGS (intro message, system prompt) - via /settings
# ============================================================

SETTINGS_FILE = Path(__file__).with_name("bot_settings.json")
DEFAULT_INTRO = "Dev is currently offline. I’m an AI assistant replying on their behalf. 🙂"
DEFAULT_SYSTEM_PROMPT = SYSTEM_PROMPT


def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data):
    try:
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print("Settings save error:", e)


def get_intro():
    return load_settings().get("intro") or DEFAULT_INTRO


def get_system_prompt():
    return load_settings().get("system_prompt") or DEFAULT_SYSTEM_PROMPT


# ============================================================
# FAST HTTP SESSION (reuses the connection -> no new TLS handshake)
# ============================================================

http_session = requests.Session()
http_session.headers.update({"Connection": "keep-alive"})


def post_json(url, headers, payload, timeout):
    """POST with one instant retry if the connection was dropped."""
    try:
        return http_session.post(url, headers=headers, json=payload, timeout=timeout)
    except requests.ConnectionError:
        return http_session.post(url, headers=headers, json=payload, timeout=timeout)


def is_google(url):
    return "generativelanguage.googleapis.com" in (url or "")


# ============================================================
# TASK MODE (AI can build scripts / code / documents on request)
# ============================================================


TASK_INSTRUCTION = (
    "TASK MODE: The user is asking you to create or do something (script, code, "
    "program, plan, text, document, etc). Complete the WHOLE task fully and correctly "
    "instead of giving a short chat reply. The 'usually 1-3 short sentences' style rule "
    "does NOT apply to this reply. Put every script/code in a fenced code block with the "
    "language name (for example ```python). Write one short line before the code saying "
    "what it does, and one short line after it on how to run or use it, in the user's "
    "language. If something is unclear, make a reasonable assumption and say it in one "
    "line. Never claim you ran or tested the code; you cannot execute anything or access "
    "anyone's device."
)

_TASK_ACTIONS = {
    "banao", "bana", "banai", "baniye", "banay", "banaye", "create", "make", "write",
    "generate", "build", "develop", "lekho", "likho", "likhe", "likh", "design", "code",
    "বানাও", "বানিয়ে", "বানাই", "লিখ", "লিখে", "লেখো", "তৈরি",
}
_TASK_OBJECTS = {
    "script", "program", "app", "bot", "website", "site", "tool", "function", "automation",
    "html", "python", "bash", "api", "game", "software", "plan", "essay", "letter", "email",
    "story", "poem", "scraper", "extension", "page", "task", "calculator", "project", "file",
    "স্ক্রিপ্ট", "কোড", "অ্যাপ", "বট", "ওয়েবসাইট", "প্রোগ্রাম",
}
_TASK_STRONG = {"script", "code", "স্ক্রিপ্ট", "কোড", "scripts", "codes"}


def is_task_request(text):
    words = set(re.findall(r"[\w\u0980-\u09ff]+", text.lower()))
    if words & _TASK_STRONG:
        return True
    return bool(words & _TASK_ACTIONS) and bool(words & _TASK_OBJECTS)


CODE_PASTE_INSTRUCTION = (
    "The user pasted code. If they also asked for a change, fix or addition, do it and "
    "return the full updated code in a fenced code block. Otherwise do NOT ask why they "
    "sent it and do NOT say it looks repeated; briefly explain in 2-4 short lines what the "
    "code does, mention any bug or improvement if there is one, and offer to modify it. "
    "Reply in the user's language."
)

_CODE_LINE_RE = re.compile(
    r"^\s*(import \w|from \w+ import |def \w|class \w|while |for \w| if |if |elif |else:|try:|"
    r"except|return\b|print\(|#include|function\b|const |let |var |public |private |"
    r"<\/?\w+[^>]*>|\w+(\.\w+)*\(.*\)\s*$|[\w\[\]\.]+\s*=\s*\S)"
    r"|[{};]\s*$|=>"
)


def looks_like_code(text):
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 3:
        return False
    hits = sum(1 for l in lines if _CODE_LINE_RE.search(l))
    return hits >= 3 and hits >= len(lines) * 0.4


def get_task_mode():
    return bool(load_settings().get("task_mode", True))


def will_run_task_mode(user_text):
    if not get_task_mode():
        return False
    return looks_like_code(user_text) or is_task_request(user_text)


# ============================================================
# IMAGE GENERATION (OpenAI-style /images/generations API)
# ============================================================

_IMG_ACTIONS = {
    "make", "create", "generate", "draw", "design", "paint", "produce", "give",
    "banao", "bana", "baniye", "banai", "banay", "anko", "anke", "daw", "dao", "de",
    "বানাও", "বানিয়ে", "আঁকো", "আঁকো", "দাও",
}
_IMG_OBJECTS = {
    "picture", "pictures", "image", "images", "photo", "photos", "pic", "pics",
    "logo", "wallpaper", "drawing", "illustration", "poster", "art", "artwork",
    "thumbnail", "banner", "avatar", "sketch", "chobi", "chhobi", "chobir", "ছবি", "লোগো",
}


def is_image_request(text):
    words = set(re.findall(r"[\w\u0980-\u09ff]+", text.lower()))
    return bool(words & _IMG_ACTIONS) and bool(words & _IMG_OBJECTS)


# Presets only pre-fill type/URL/model. The key is always yours.
IMG_PRESETS = {
    "chatgpt": {
        "label": "ChatGPT (OpenAI)",
        "type": "openai",
        "url": "https://api.openai.com/v1/images/generations",
        "model": "gpt-image-2",
        "size": "1024x1024",
    },
    "gemini": {
        "label": "Gemini (Google)",
        "type": "gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-3.1-flash-image-preview",
        "size": "-",
    },
}


def img_list():
    return load_settings().get("image_providers") or []


def img_active_id():
    return load_settings().get("image_active")


def img_save(providers, active):
    cfg = load_settings()
    cfg["image_providers"] = providers
    cfg["image_active"] = active
    save_settings(cfg)


def img_ordered():
    providers = img_list()
    active = [p for p in providers if p["id"] == img_active_id()]
    return active + [p for p in providers if p["id"] != img_active_id()]


def img_find(pid):
    for p in img_list():
        if p["id"] == pid:
            return p
    return None


def migrate_old_image_cfg():
    """Older version stored one image API under 'image'. Convert it."""
    cfg = load_settings()
    old = cfg.get("image")
    if old and not cfg.get("image_providers") and old.get("url") and old.get("key") and old.get("model"):
        p = {
            "id": f"imgcustom{int(time.time())}",
            "name": "Custom (old)",
            "type": "openai",
            "url": old["url"],
            "key": old["key"],
            "model": old["model"],
            "size": old.get("size") or "1024x1024",
        }
        cfg["image_providers"] = [p]
        cfg["image_active"] = p["id"]
    cfg.pop("image", None)
    if cfg != load_settings():
        save_settings(cfg)


migrate_old_image_cfg()


def _api_error(r):
    try:
        msg = r.json()["error"]["message"]
        return f"HTTP {r.status_code}: {str(msg)[:120]}"
    except Exception:
        return f"HTTP {r.status_code}"


def generate_one(p, prompt):
    """One image from one provider -> (bytes, error)."""
    import base64
    try:
        if p.get("type") == "gemini":
            url = f"{p['url'].rstrip('/')}/models/{p['model']}:generateContent"
            headers = {"x-goog-api-key": p["key"], "Content-Type": "application/json"}
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]},
            }
            size = (p.get("size") or "").strip()
            if re.fullmatch(r"\d+:\d+", size):        # aspect ratio, e.g. 16:9
                payload["generationConfig"]["imageConfig"] = {"aspectRatio": size}

            r = post_json(url, headers, payload, 120)
            if r.status_code != 200:
                return None, _api_error(r)
            for cand in r.json().get("candidates", []):
                for part in (cand.get("content") or {}).get("parts", []):
                    d = part.get("inlineData") or part.get("inline_data")
                    if d and d.get("data"):
                        return base64.b64decode(d["data"]), None
            return None, "no image in response (blocked or text only)"

        # OpenAI-style (ChatGPT / custom)
        payload = {"model": p["model"], "prompt": prompt, "n": 1}
        size = (p.get("size") or "").strip()
        if size and size != "-":
            payload["size"] = size
        headers = {"Authorization": f"Bearer {p['key']}", "Content-Type": "application/json"}
        r = post_json(p["url"], headers, payload, 120)
        if r.status_code != 200:
            return None, _api_error(r)
        item = (r.json().get("data") or [None])[0] or {}
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"]), None
        if item.get("url"):
            img = http_session.get(item["url"], timeout=60)
            if img.status_code == 200:
                return img.content, None
            return None, f"download HTTP {img.status_code}"
        return None, "no image in response"

    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:150]}"


def generate_image(prompt):
    """Tries the active image provider first, then the others."""
    last = "no image provider"
    for p in img_ordered():
        data, err = generate_one(p, prompt)
        if data:
            print(f">>> IMAGE PROVIDER: {p['name']} / {p['model']}")
            return data, None
        last = f"{p['name']}: {err}"
        print(f"IMAGE ERROR {last}")
    return None, last


# ============================================================
# CONVERSATION MEMORY
# ============================================================

conversation_history = {}

# Persistent per-chat memory
MEMORY_FILE = Path(__file__).with_name("telegram_ai_memory.json")
MAX_HISTORY = 8  # fewer context messages = faster replies
MAX_STORED_MESSAGES = 200

def load_memory():
    global conversation_history
    try:
        if MEMORY_FILE.exists():
            data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                conversation_history = data
    except Exception as e:
        print(f">>> MEMORY LOAD ERROR: {type(e).__name__}")
        conversation_history = {}

def save_memory():
    try:
        tmp = MEMORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(conversation_history, ensure_ascii=False), encoding="utf-8")
        tmp.replace(MEMORY_FILE)
    except Exception as e:
        print(f">>> MEMORY SAVE ERROR: {type(e).__name__}")

load_memory()


def get_history(user_id):

    if user_id not in conversation_history:
        conversation_history[user_id] = []

    return conversation_history[user_id]


def add_history(user_id, role, text):

    history = get_history(user_id)

    history.append({
        "role": role,
        "content": text
    })

    if len(history) > MAX_STORED_MESSAGES:
        conversation_history[user_id] = history[-MAX_STORED_MESSAGES:]
    save_memory()


# ============================================================
# XKiro
# ============================================================

def clean_ai_reply(reply):
    if reply is None:
        return ""

    if isinstance(reply, dict):
        reply = reply.get("text") or reply.get("content") or ""

    reply = str(reply).strip()
    if not reply:
        return ""

    lines = []
    for line in reply.splitlines():
        low = line.strip().lower()
        if low.startswith((
            "user safety:", "response safety:", "safety:",
            "assistant safety:", "analysis:", "reasoning:"
        )):
            continue
        lines.append(line.rstrip())   # keep indentation (code!)

    text = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def ensure_ai_identity(user_text, reply):
    """Only identify as an AI assistant when needed; never mention owner/offline by default."""
    if not reply:
        return reply
    low = reply.lower()
    if "assistant" in low or "ai" in low:
        return reply
    # Keep normal replies natural; identity is added only for direct identity questions.
    q = user_text.lower().strip()
    identity_q = any(x in q for x in [
        "tumi ai", "tumi bot", "who are you", "are you ai", "are you a bot",
        "ke tumi", "tumi ke", "ai naki", "bot naki"
    ])
    if identity_q:
        return "Ami AI assistant. " + reply
    return reply

def detect_language_instruction(text):
    """Bangla / Banglish / Hindi / Hinglish -> reply in that same style.
    Any other language (including plain English) -> reply in English only."""
    t = text.strip()
    if not t:
        return "Reply in the same language the user has been using in this conversation."

    # Bengali script -> Bengali script.
    if any(0x0980 <= ord(ch) <= 0x09FF for ch in t):
        return (
            "The user's latest message is Bengali script. Reply ONLY in natural Bengali "
            "script. Do not switch to English or any other language."
        )

    # Devanagari script -> Hindi script.
    if any(0x0900 <= ord(ch) <= 0x097F for ch in t):
        return (
            "The user's latest message is Devanagari Hindi script. Reply ONLY in natural "
            "Hindi (Devanagari script). Do not switch to English or any other language."
        )

    # Any other non-Latin script (Arabic, Chinese, Cyrillic, etc.) -> English only.
    if any(ord(ch) > 0x2FF and not _LATIN_EXTRA_RE.match(ch) for ch in t):
        return (
            "The user's latest message is written in a language/script other than Bangla, "
            "Banglish, Hindi, Hinglish or English. Reply ONLY in natural English, even though "
            "the user wrote in a different language. Do not reply in their language."
        )

    words = [w.lower() for w in re.findall(r"[a-zA-Z]+", t)]
    rb = sum(w in _ROMAN_BANGLA for w in words)
    rh = sum(w in _ROMAN_HINDI for w in words)

    if rb >= 1 and rb >= rh:
        return (
            "The user's latest message is Roman Bangla/Banglish. Reply ONLY in Roman "
            "Banglish, using the same casual style. Do not use Bengali script, Hindi, or "
            "any other language."
        )
    if rh >= 1 and rh > rb:
        return (
            "The user's latest message is Roman Hindi/Hinglish. Reply ONLY in Roman "
            "Hindi/Hinglish, using the same casual style. Do not use Devanagari, Bangla, or "
            "any other language."
        )

    # Plain Latin-script text with no Banglish/Hinglish markers: treat as English
    # (covers English itself, and any other Latin-script language, which also
    # gets an English reply per the rule above).
    return (
        "The user's latest message is in English (or another Latin-script language). "
        "Reply ONLY in natural English. Do not switch to Bangla, Banglish, Hindi, "
        "Hinglish, or any other language."
    )


_LATIN_EXTRA_RE = re.compile(r"[\u00C0-\u024F]")  # accented Latin letters (e, French, etc.)
_ROMAN_BANGLA = {
    "ami", "amar", "amake", "tumi", "tomar", "tomake", "apni", "apnar", "ki", "kisu",
    "kichu", "keno", "kivabe", "kemne", "hobe", "hocche", "ache", "achi", "nai", "na",
    "bol", "bolo", "bolte", "kor", "koro", "korte", "korbo", "dao", "daw", "de", "dibe",
    "vai", "bhai", "bhalo", "valo", "onek", "ekta", "eta", "oita", "aita", "oi", "oy",
    "jabo", "jabe", "jaccho", "asho", "asbo", "asbe", "lagbe", "lage", "thik", "shobar",
    "shob", "tader", "tomra", "amra", "amader", "chai", "chaile", "lagle", "kotha",
}
_ROMAN_HINDI = {
    "hai", "hain", "ho", "hoon", "hu", "mujhe", "mujh", "mera", "meri", "mere", "tum",
    "tumhe", "tumhara", "aap", "aapka", "kya", "kyun", "kyon", "kaise", "chahiye", "nahi",
    "nahin", "acha", "accha", "karna", "kar", "karo", "karte", "karenge", "batao", "bhai",
    "yaar", "theek", "thik", "haan", "nai", "kuch", "sab", "hum", "humko", "unko", "iska",
    "uska", "wala", "wali", "bata", "dekho", "suno",
}


def ask_xkiro(user_id, user_text):

    add_history(user_id, "user", user_text)
    history = get_history(user_id)
    context_history = history[-MAX_HISTORY:]
    last_error = "unknown"

    language_instruction = detect_language_instruction(user_text)
    extra_instruction = ""
    if will_run_task_mode(user_text):
        extra_instruction = CODE_PASTE_INSTRUCTION if looks_like_code(user_text) else TASK_INSTRUCTION
    task = bool(extra_instruction)
    if task:
        print(">>> TASK MODE")

    # Try the active provider first, then the others as fallback.
    for provider in ordered_providers():
        if not (provider["key"] and provider["url"] and provider["models"]):
            continue

        provider_name = provider["name"]

        headers = {
            "Authorization": f"Bearer {provider['key']}",
            "Content-Type": "application/json",
            "X-Title": "Telegram AI Assistant",
        }

        for model_name in provider["models"]:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": get_system_prompt() + "\n\n" + language_instruction + (("\n\n" + extra_instruction) if extra_instruction else "")},
                ] + context_history,
                "stream": False,
            }

            if is_google(provider["url"]):
                payload["reasoning_effort"] = "low"   # much faster replies

            try:
                # No timeout: wait as long as it takes for the provider to answer.
                response = post_json(provider["url"], headers, payload, None)

                if response.status_code in {408, 429, 500, 502, 503, 504}:
                    # Often a transient "server busy" - retry this same model once.
                    time.sleep(0.6)
                    response = post_json(provider["url"], headers, payload, None)

                if response.status_code != 200:
                    last_error = f"{provider['name']} / {model_name}: HTTP {response.status_code}"
                    print(f"\n{provider['name']} {model_name} ERROR: {response.status_code}")
                    # Do not print response bodies: they can contain provider metadata.
                    if response.status_code in {408, 429, 500, 502, 503, 504}:
                        break
                    continue

                result = response.json()
                choices = result.get("choices", [])
                if not choices:
                    last_error = f"{provider['name']} / {model_name}: no choices"
                    continue

                message_data = choices[0].get("message") or {}
                reply = message_data.get("content") or ""

                if isinstance(reply, list):
                    reply = "".join(
                        item.get("text", "")
                        for item in reply
                        if isinstance(item, dict) and item.get("type") == "text"
                    )

                reply = clean_ai_reply(reply)
                if not reply:
                    last_error = f"{provider['name']} / {model_name}: empty response"
                    continue

                reply = ensure_ai_identity(user_text, reply)
                add_history(user_id, "assistant", reply[:3000])
                print(f">>> AI PROVIDER: {provider['name']}")
                print(f">>> AI MODEL: {model_name}")
                return reply

            except requests.RequestException as e:
                last_error = f"{provider['name']} / {model_name}: {type(e).__name__}"
                print(f"\n{provider['name']} {model_name} REQUEST ERROR: {type(e).__name__}")
                break

            except Exception as e:
                last_error = f"{provider['name']} / {model_name}: {type(e).__name__}"
                print(f"\n{provider['name']} {model_name} ERROR: {type(e).__name__}")
                continue

    if not API_PROVIDERS:
        print("\nNO AI PROVIDER CONFIGURED")
        return "AI provider set kora nai. Owner ke bolun /providers theke add korte."
    print(f"\nALL AI PROVIDERS FAILED: {last_error}")
    return "Sorry bro, AI response is temporarily unavailable. 😅"


# ============================================================
# TELEGRAM MESSAGE SPLITTER
# ============================================================

def split_message(
    text,
    max_length=4000
):

    if len(text) <= max_length:
        return [text]

    chunks = []

    while len(text) > max_length:

        split_at = text.rfind(
            "\n",
            0,
            max_length
        )

        if split_at == -1:

            split_at = text.rfind(
                " ",
                0,
                max_length
            )

        if split_at == -1:
            split_at = max_length

        chunks.append(
            text[:split_at].strip()
        )

        text = text[
            split_at:
        ].strip()

    if text:
        chunks.append(text)

    return chunks


# ============================================================
# AI STATE
# ============================================================

# True  = You are online/active -> AI OFF
# False = You are offline -> AI ON

STATE_FILE = Path(__file__).with_name("ai_state.json")


def load_state():
    try:
        return bool(json.loads(STATE_FILE.read_text(encoding="utf-8")).get("online", True))
    except Exception:
        return True  # default: you are ONLINE -> AI OFF (safe)


def save_state():
    try:
        STATE_FILE.write_text(json.dumps({"online": user_is_online}), encoding="utf-8")
    except Exception as e:
        print("State save error:", e)


user_is_online = load_state()

# Last time YOU personally sent a message
last_real_user_activity = 0

offline_intro_sent = False


# ============================================================
# AI OUTGOING MESSAGE LOCK
# ============================================================

# chat_id -> timestamp
ai_recent_messages = {}


def mark_ai_message(chat_id, text=None):

    ai_recent_messages[chat_id] = {
        "time": time.time(),
        "text": text or ""
    }


def is_recent_ai_message(chat_id):

    item = ai_recent_messages.get(
        chat_id
    )

    if item is None:
        return False

    last_time = item.get("time", 0)

    if (
        time.time() - last_time
        <= AI_MESSAGE_LOCK_SECONDS
    ):
        return True

    ai_recent_messages.pop(
        chat_id,
        None
    )

    return False


# ============================================================
# MANUAL ONLINE / OFFLINE BUTTON (no second account needed)
# ============================================================

def status_text():
    if user_is_online:
        return "🟢 You are ONLINE\nAI auto-reply: OFF\n\nOffline jete chaile niche button chapo."
    return "🔴 You are OFFLINE\nAI auto-reply: ON\n\nOnline ashle niche button chapo."


def status_keyboard():
    if user_is_online:
        btn = InlineKeyboardButton("🔴 I'm going Offline", callback_data="go_offline")
    else:
        btn = InlineKeyboardButton("🟢 I'm back Online", callback_data="go_online")
    return InlineKeyboardMarkup([
        [btn],
        [InlineKeyboardButton("⚙️ AI Provider", callback_data="p_menu"),
         InlineKeyboardButton("🛠 Settings", callback_data="s_menu")],
    ])


# ============================================================
# AUTO-CLEANUP: only the latest control-panel message stays in the chat.
# Any new action (a command, a button, typing an answer) removes the
# previous message - both the owner's own message and the bot's.
# ============================================================

AUTO_DELETE_SECONDS = 10
pending_deletes = {}   # (chat_id, message_id) -> asyncio.Task


def schedule_delete(context, chat_id, message_id, delay=AUTO_DELETE_SECONDS):
    key = (chat_id, message_id)
    old = pending_deletes.pop(key, None)
    if old:
        old.cancel()

    async def _runner():
        try:
            await asyncio.sleep(delay)
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            pending_deletes.pop(key, None)

    pending_deletes[key] = asyncio.create_task(_runner())


async def send_persist(context, chat_id, coro):
    """A message WITH buttons: sent as-is and never auto-deleted or replaced."""
    return await coro


async def send_ephemeral(context, chat_id, coro, delay=AUTO_DELETE_SECONDS):
    """A plain message WITHOUT buttons (a prompt, confirmation, test result):
    auto-deletes itself if the user takes no further action within `delay`
    seconds. Button messages are never touched by this."""
    msg = await coro
    try:
        schedule_delete(context, chat_id, msg.message_id, delay)
    except Exception:
        pass
    return msg


async def edit_panel(context, query, text, markup):
    """Button menus are edited in place and are never deleted."""
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except Exception:
        pass


async def delete_command(update):
    """Deletes the owner's own /start, /providers, /settings, /cancel message."""
    try:
        await update.message.delete()
    except Exception:
        pass


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != MY_USER_ID:
        return
    await delete_command(update)
    await send_persist(context, update.effective_chat.id, context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=status_text(),
        reply_markup=status_keyboard()
    ))


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global user_is_online
    global offline_intro_sent

    query = update.callback_query
    if not query or query.from_user.id != MY_USER_ID:
        if query:
            await query.answer("Not allowed", show_alert=True)
        return

    if query.data == "go_offline":
        user_is_online = False
        offline_intro_sent = False   # next reply will include the AI intro
    elif query.data == "go_online":
        user_is_online = True
    else:
        await query.answer()
        return

    save_state()
    print("\n>>> MANUAL STATE:", "ONLINE (AI OFF)" if user_is_online else "OFFLINE (AI ON)")

    await query.answer("Done ✅")
    await edit_panel(context, query, status_text(), status_keyboard())


# ============================================================
# PROVIDER MENU (/providers)
# ============================================================

def mask(key):
    return "****" + key[-4:] if key and len(key) > 4 else "****"


def providers_text():
    if not API_PROVIDERS:
        return "🤖 AI Providers\n\nKono provider nai. Niche theke add koro."
    lines = ["🤖 AI Providers\n"]
    for p in API_PROVIDERS:
        mark = "✅" if p["id"] == ACTIVE_PROVIDER["id"] else "▫️"
        lines.append(f"{mark} {p['name']}\n    model: {', '.join(p['models'])}\n    key: {mask(p['key'])}")
    lines.append("\n✅ = ekhon use hocche. Fail korle onno gulo fallback hishebe cholbe.")
    return "\n".join(lines)


def providers_keyboard():
    rows = []
    for p in API_PROVIDERS:
        mark = "✅ " if p["id"] == ACTIVE_PROVIDER["id"] else ""
        rows.append([InlineKeyboardButton(f"{mark}{p['name'][:28]}  ›", callback_data=f"p_open:{p['id']}")])
    rows.append([
        InlineKeyboardButton("➕ ChatGPT", callback_data="p_add:chatgpt"),
        InlineKeyboardButton("➕ Gemini", callback_data="p_add:gemini"),
    ])
    rows.append([InlineKeyboardButton("➕ Custom API", callback_data="p_add:custom")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="p_back")])
    return InlineKeyboardMarkup(rows)


def find_provider(pid):
    for p in API_PROVIDERS:
        if p["id"] == pid:
            return p
    return None


def detail_text(p):
    active = "✅ Active" if p["id"] == ACTIVE_PROVIDER["id"] else "▫️ Not active"
    return (
        f"⚙️ {p['name']}  ({active})\n\n"
        f"URL: {p['url']}\n"
        f"Model: {', '.join(p['models'])}\n"
        f"Key: {mask(p['key'])}"
    )


def detail_keyboard(p):
    pid = p["id"]
    rows = []
    if pid != ACTIVE_PROVIDER["id"]:
        rows.append([InlineKeyboardButton("✅ Use this", callback_data=f"p_use:{pid}")])
    rows += [
        [InlineKeyboardButton("🧠 Model", callback_data=f"p_edit:{pid}:models"),
         InlineKeyboardButton("🔑 Key", callback_data=f"p_edit:{pid}:key")],
        [InlineKeyboardButton("🌐 URL", callback_data=f"p_edit:{pid}:url"),
         InlineKeyboardButton("📛 Name", callback_data=f"p_edit:{pid}:name")],
        [InlineKeyboardButton("🧪 Test", callback_data=f"p_test:{pid}"),
         InlineKeyboardButton("🗑 Delete", callback_data=f"p_del:{pid}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="p_menu")],
    ]
    return InlineKeyboardMarkup(rows)


FIELD_PROMPTS = {
    "models": "Notun model er naam pathao (ekadhik hole comma diye alada koro).",
    "key": "Notun API key pathao. (Ami message ta delete kore dibo.)",
    "url": "Notun API URL pathao (full chat completions URL).",
    "name": "Notun naam pathao.",
}


def settings_text():
    return (
        "🛠 Bot Settings\n\n"
        f"Intro message:\n{get_intro()}\n\n"
        f"System prompt: {len(get_system_prompt())} characters\n"
        f"Task mode: {'ON' if get_task_mode() else 'OFF'} (script/code/task banano)"
    )


def settings_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Intro message", callback_data="s_edit:intro")],
        [InlineKeyboardButton(
            f"🧰 Task mode: {'ON' if get_task_mode() else 'OFF'}",
            callback_data="s_task"
        )],
        [InlineKeyboardButton(
            f"🖼 Image API ({len(img_list())} set)",
            callback_data="i_menu"
        )],
        [InlineKeyboardButton("✏️ System prompt", callback_data="s_edit:system_prompt")],
        [InlineKeyboardButton("👁 Show system prompt", callback_data="s_show")],
        [InlineKeyboardButton("♻️ Reset to default", callback_data="s_reset")],
        [InlineKeyboardButton("⬅️ Back", callback_data="p_back")],
    ])


# ============================================================
# IMAGE PROVIDER MENU
# ============================================================

def image_list_text():
    providers = img_list()
    if not providers:
        return "🖼 Image Providers\n\nKono image provider nai. Niche theke add koro."
    lines = ["🖼 Image Providers\n"]
    for p in providers:
        mark = "✅" if p["id"] == img_active_id() else "▫️"
        kind = "Gemini API" if p.get("type") == "gemini" else "OpenAI-style"
        lines.append(f"{mark} {p['name']}\n    {kind} | model: {p['model']}\n    key: {mask(p['key'])}")
    lines.append("\n✅ = ekhon use hocche. Fail korle onno gulo fallback hishebe cholbe.")
    return "\n".join(lines)


def image_list_keyboard():
    rows = []
    for p in img_list():
        mark = "✅ " if p["id"] == img_active_id() else ""
        rows.append([InlineKeyboardButton(f"{mark}{p['name'][:28]}  ›", callback_data=f"i_open:{p['id']}")])
    rows.append([
        InlineKeyboardButton("➕ ChatGPT", callback_data="i_add:chatgpt"),
        InlineKeyboardButton("➕ Gemini", callback_data="i_add:gemini"),
    ])
    rows.append([InlineKeyboardButton("➕ Custom API", callback_data="i_add:custom")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="s_menu")])
    return InlineKeyboardMarkup(rows)


def image_detail_text(p):
    active = "✅ Active" if p["id"] == img_active_id() else "▫️ Not active"
    kind = "Gemini API (generateContent)" if p.get("type") == "gemini" else "OpenAI-style (/images/generations)"
    size_hint = "aspect ratio, jemon 16:9" if p.get("type") == "gemini" else "jemon 1024x1024"
    return (
        f"🖼 {p['name']}  ({active})\n\n"
        f"Type: {kind}\n"
        f"URL: {p['url']}\n"
        f"Model: {p['model']}\n"
        f"Key: {mask(p['key'])}"f"Size: {p.get('size') or '-'}  ({size_hint}; \"-\" = pathabe na)"
    )


def image_detail_keyboard(p):
    pid = p["id"]
    rows = []
    if pid != img_active_id():
        rows.append([InlineKeyboardButton("✅ Use this", callback_data=f"i_use:{pid}")])
    rows += [
        [InlineKeyboardButton("🧠 Model", callback_data=f"i_edit:{pid}:model"),
         InlineKeyboardButton("🔑 Key", callback_data=f"i_edit:{pid}:key")],
        [InlineKeyboardButton("🌐 URL", callback_data=f"i_edit:{pid}:url"),
         InlineKeyboardButton("📛 Name", callback_data=f"i_edit:{pid}:name")],
        [InlineKeyboardButton("📐 Size", callback_data=f"i_edit:{pid}:size")],
        [InlineKeyboardButton("🧪 Test", callback_data=f"i_test:{pid}"),
         InlineKeyboardButton("🗑 Delete", callback_data=f"i_del:{pid}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="i_menu")],
    ]
    return InlineKeyboardMarkup(rows)


IMG_FIELD_PROMPTS = {
    "model": "Notun image model er naam pathao.",
    "key": "Notun API key pathao. (Ami message ta delete kore dibo.)",
    "url": "Notun URL pathao.",
    "name": "Notun naam pathao.",
    "size": "Size pathao (OpenAI: 1024x1024 | Gemini: 16:9 ba 1:1). Pathabe na chaile - likho.",
}


async def image_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or query.from_user.id != MY_USER_ID:
        if query:
            await query.answer("Not allowed", show_alert=True)
        return

    data = query.data or ""

    async def show(text, markup):
        await edit_panel(context, query, text, markup)

    if data == "i_menu":
        context.user_data.pop("setup", None)
        await query.answer()
        await show(image_list_text(), image_list_keyboard())
        return

    if data.startswith("i_open:"):
        p = img_find(data.split(":", 1)[1])
        await query.answer()
        if p:
            await show(image_detail_text(p), image_detail_keyboard(p))
        return

    if data.startswith("i_use:"):
        p = img_find(data.split(":", 1)[1])
        if p:
            img_save(img_list(), p["id"])
            await query.answer("Switched ✅")
            await show(image_detail_text(p), image_detail_keyboard(p))
        else:
            await query.answer()
        return

    if data.startswith("i_del:"):
        pid = data.split(":", 1)[1]
        rest = [p for p in img_list() if p["id"] != pid]
        active = img_active_id()
        if active == pid:
            active = rest[0]["id"] if rest else None
        img_save(rest, active)
        await query.answer("Deleted 🗑")
        await show(image_list_text(), image_list_keyboard())
        return

    if data.startswith("i_test:"):
        p = img_find(data.split(":", 1)[1])
        if not p:
            await query.answer()
            return
        await query.answer("Testing... (kichukkhon lagbe)")
        img, err = await asyncio.to_thread(generate_one, p, "a simple red circle on a white background")
        if img:
            await send_ephemeral(context, query.message.chat_id, query.message.reply_photo(photo=img, caption=f"✅ {p['name']} kaj korche"))
        else:
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(f"⚠️ {p['name']} test fail: {err}"))
        return

    if data.startswith("i_edit:"):
        _, pid, field = data.split(":", 2)
        if img_find(pid) and field in IMG_FIELD_PROMPTS:
            context.user_data["setup"] = {"step": "edit", "kind": "image", "pid": pid, "field": field}
            await query.answer()
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(IMG_FIELD_PROMPTS[field] + "\n/cancel diye bondho korte paro."))
        else:
            await query.answer()
        return

    if data.startswith("i_add:"):
        preset = data.split(":", 1)[1]
        await query.answer()
        if preset == "custom":
            context.user_data["setup"] = {"step": "name", "kind": "img_add", "preset": "custom", "data": {}}
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(
                "Custom image API (OpenAI-style)\n\nProvider er ekta naam pathao.\n/cancel diye bondho korte paro."
            ))
        else:
            context.user_data["setup"] = {"step": "key", "kind": "img_add", "preset": preset, "data": {}}
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(
                f"{IMG_PRESETS[preset]['label']}\n\nTomar API key pathao. (Pathanor por ami message ta delete kore dibo.)\n/cancel diye bondho korte paro."
            ))
        return

    await query.answer()


def test_provider(p):
    """Small real request so wrong keys/models are caught immediately."""
    try:
        r = requests.post(
            p["url"],
            headers={"Authorization": f"Bearer {p['key']}", "Content-Type": "application/json"},
            json={
                "model": p["models"][0],
                "messages": [{"role": "user", "content": "Say hi in one word."}],
                "max_tokens": 20,
            },
            timeout=20,
        )
        if r.status_code == 200:
            return True, "OK"
        return False, f"HTTP {r.status_code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:150]}"


async def providers_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != MY_USER_ID or not update.message:
        return
    context.user_data.pop("setup", None)
    await delete_command(update)
    await send_persist(context, update.effective_chat.id, context.bot.send_message(
        chat_id=update.effective_chat.id, text=providers_text(), reply_markup=providers_keyboard()
    ))


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != MY_USER_ID or not update.message:
        return
    context.user_data.pop("setup", None)
    await delete_command(update)
    await send_persist(context, update.effective_chat.id, context.bot.send_message(
        chat_id=update.effective_chat.id, text=settings_text(), reply_markup=settings_keyboard()
    ))


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != MY_USER_ID or not update.message:
        return
    context.user_data.pop("setup", None)
    await delete_command(update)
    await send_ephemeral(context, update.effective_chat.id, context.bot.send_message(
        chat_id=update.effective_chat.id, text="Cancelled. /providers diye abar shuru korte paro."
    ))


async def provider_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or query.from_user.id != MY_USER_ID:
        if query:
            await query.answer("Not allowed", show_alert=True)
        return

    data = query.data or ""

    async def show(text, markup):
        await edit_panel(context, query, text, markup)

    if data == "p_back":
        context.user_data.pop("setup", None)
        await query.answer()
        await show(status_text(), status_keyboard())
        return

    if data == "p_menu":
        context.user_data.pop("setup", None)
        await query.answer()
        await show(providers_text(), providers_keyboard())
        return

    if data.startswith("p_open:"):
        p = find_provider(data.split(":", 1)[1])
        await query.answer()
        if p:
            await show(detail_text(p), detail_keyboard(p))
        return

    if data.startswith("p_use:"):
        p = find_provider(data.split(":", 1)[1])
        if p:
            ACTIVE_PROVIDER["id"] = p["id"]
            save_providers()
            await query.answer("Switched ✅")
            await show(detail_text(p), detail_keyboard(p))
        else:
            await query.answer()
        return

    if data.startswith("p_del:"):
        pid = data.split(":", 1)[1]
        API_PROVIDERS[:] = [p for p in API_PROVIDERS if p["id"] != pid]
        if ACTIVE_PROVIDER["id"] == pid:
            ACTIVE_PROVIDER["id"] = API_PROVIDERS[0]["id"] if API_PROVIDERS else None
        save_providers()
        await query.answer("Deleted 🗑")
        await show(providers_text(), providers_keyboard())
        return

    if data.startswith("p_test:"):
        p = find_provider(data.split(":", 1)[1])
        if not p:
            await query.answer()
            return
        await query.answer("Testing...")
        ok, info = await asyncio.to_thread(test_provider, p)
        await send_ephemeral(context, query.message.chat_id, query.message.reply_text(
            f"{'✅' if ok else '⚠️'} {p['name']}: {info}"
        ))
        return

    if data.startswith("p_edit:"):
        _, pid, field = data.split(":", 2)
        if find_provider(pid) and field in FIELD_PROMPTS:
            context.user_data["setup"] = {"step": "edit", "kind": "provider", "pid": pid, "field": field}
            await query.answer()
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(FIELD_PROMPTS[field] + "\n/cancel diye bondho korte paro."))
        else:
            await query.answer()
        return

    if data.startswith("p_add:"):
        preset = data.split(":", 1)[1]
        await query.answer()
        if preset == "custom":
            context.user_data["setup"] = {"step": "name", "preset": "custom", "data": {}}
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(
                "Custom API (OpenAI-compatible)\n\nProvider er ekta naam pathao (jemon: MyAPI).\n/cancel diye bondho korte paro."
            ))
        else:
            context.user_data["setup"] = {"step": "key", "preset": preset, "data": {}}
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(
                f"{PRESETS[preset]['label']}\n\nTomar API key pathao. (Pathanor por ami message ta delete kore dibo.)\n/cancel diye bondho korte paro."
            ))
        return

    await query.answer()


async def settings_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or query.from_user.id != MY_USER_ID:
        if query:
            await query.answer("Not allowed", show_alert=True)
        return

    data = query.data or ""

    if data == "s_menu":
        context.user_data.pop("setup", None)
        await query.answer()
        await edit_panel(context, query, settings_text(), settings_keyboard())
        return

    if data == "s_task":
        cfg = load_settings()
        cfg["task_mode"] = not get_task_mode()
        save_settings(cfg)
        await query.answer("Task mode " + ("ON ✅" if cfg["task_mode"] else "OFF"))
        await edit_panel(context, query, settings_text(), settings_keyboard())
        return

    if data == "s_show":
        await query.answer()
        prompt = get_system_prompt()
        for i in range(0, len(prompt), 3500):
            await send_ephemeral(context, query.message.chat_id, query.message.reply_text(prompt[i:i + 3500]))
        return

    if data == "s_reset":
        keep = {k: v for k, v in load_settings().items() if k in ("image_providers", "image_active")}
        save_settings(keep)
        await query.answer("Reset ✅")
        await edit_panel(context, query, settings_text(), settings_keyboard())
        return

    if data.startswith("s_edit:"):
        field = data.split(":", 1)[1]
        context.user_data["setup"] = {"step": "edit", "kind": "setting", "field": field}
        await query.answer()
        labels = {
            "intro": "Notun intro message pathao.",
            "system_prompt": "Notun system prompt (AI er niyom/style) pathao.",
        }
        await send_ephemeral(context, query.message.chat_id, query.message.reply_text(labels.get(field, "Notun value pathao.") + "\n/cancel diye bondho korte paro."))
        return

    await query.answer()


async def setup_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner's private chat with the bot: collects API details step by step."""
    st = context.user_data.get("setup")
    if not st or not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    step = st["step"]

    # Delete the user's setup message (API key, URL, model name, etc.) so it
    # doesn't stay sitting in the chat.
    try:
        await update.message.delete()
    except Exception:
        pass

    # ----- adding a new IMAGE provider -----
    if st.get("kind") == "img_add":
        step = st["step"]
        d = st["data"]
        preset = st["preset"]

        if step == "name":
            d["name"] = text[:30]
            st["step"] = "url"
            await send_ephemeral(context, update.effective_chat.id, update.message.reply_text(
                "Image API er full URL pathao.\nJemon: https://api.example.com/v1/images/generations"
            ))
            return

        if step == "url":
            if not text.startswith("http"):
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("URL http:// ba https:// diye shuru hote hobe. Abar pathao."))
                return
            d["url"] = text
            st["step"] = "key"
            await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Ekhon API key pathao. (Ami delete kore dibo.)"))
            return

        if step == "key":
            d["key"] = text
            st["step"] = "model"
            if preset == "custom":
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Image model er naam pathao."))
            else:
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text(
                    f"Model er naam pathao, ba default er jonno default likho.\nDefault: {IMG_PRESETS[preset]['model']}"
                ))
            return

        if step == "model":
            if preset != "custom" and text.lower() == "default":
                model = IMG_PRESETS[preset]["model"]
            else:
                model = text.strip()
            if not model:
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Model naam dao."))
                return

            base = IMG_PRESETS.get(preset, {})
            provider = {
                "id": f"img{preset}{int(time.time())}",
                "name": d.get("name") or base.get("label", "Custom"),
                "type": base.get("type", "openai"),
                "url": d.get("url") or base["url"],
                "key": d["key"],
                "model": model,
                "size": base.get("size", "1024x1024"),
            }
            context.user_data.pop("setup", None)
            img_save(img_list() + [provider], provider["id"])
            await send_persist(context, update.effective_chat.id, update.message.reply_text(
                "✅ Add hoyeche ar active kora hoyeche. 🧪 Test chepe dekho kaj korche kina.\n\n"
                + image_detail_text(provider),
                reply_markup=image_detail_keyboard(provider)
            ))
            return

    # ----- editing an existing provider field or a bot setting -----
    if step == "edit":
        context.user_data.pop("setup", None)

        if st["kind"] == "image":
            field = st["field"]
            p = img_find(st["pid"])
            if not p:
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Provider khuje pawa jayni."))
                return
            if field == "url" and not text.startswith("http"):
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("URL http:// ba https:// diye shuru hote hobe."))
                context.user_data["setup"] = st
                return
            providers = img_list()
            for q in providers:
                if q["id"] == p["id"]:
                    q[field] = text[:30] if field == "name" else text
                    p = q
            img_save(providers, img_active_id())
            await send_persist(context, update.effective_chat.id, update.message.reply_text(
                "✅ Updated.\n\n" + image_detail_text(p), reply_markup=image_detail_keyboard(p)
            ))
            return

        if st["kind"] == "setting":
            cfg = load_settings()
            cfg[st["field"]] = text
            save_settings(cfg)
            await send_persist(context, update.effective_chat.id, update.message.reply_text("✅ Saved.", reply_markup=settings_keyboard()))
            return

        p = find_provider(st["pid"])
        field = st["field"]
        if not p:
            await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Provider khuje pawa jayni."))
            return

        if field == "models":
            value = [m.strip() for m in text.split(",") if m.strip()]
            if not value:
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Model naam dao. Abar chesta koro."))
                context.user_data["setup"] = st
                return
        elif field == "url":
            if not text.startswith("http"):
                await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("URL http:// ba https:// diye shuru hote hobe."))
                context.user_data["setup"] = st
                return
            value = text
        else:
            value = text[:30] if field == "name" else text

        p[field] = value
        save_providers()
        await send_persist(context, update.effective_chat.id, update.message.reply_text(
            "✅ Updated.\n\n" + detail_text(p), reply_markup=detail_keyboard(p)
        ))
        return

    d = st["data"]
    preset = st["preset"]

    if step == "name":
        d["name"] = text[:30]
        st["step"] = "url"
        await send_ephemeral(context, update.effective_chat.id, update.message.reply_text(
            "API URL pathao (full chat completions URL).\nJemon: https://api.example.com/v1/chat/completions"
        ))
        return

    if step == "url":
        if not text.startswith("http"):
            await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("URL ta http:// ba https:// diye shuru hote hobe. Abar pathao."))
            return
        d["url"] = text
        st["step"] = "key"
        await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Ekhon API key pathao. (Ami delete kore dibo.)"))
        return

    if step == "key":
        d["key"] = text
        st["step"] = "model"
        if preset == "custom":
            hint = "Model er naam pathao (ekadhik hole comma diye alada koro)."
        else:
            hint = (f"Model er naam pathao, ba default use korte `default` likho.\n"
                    f"Default: {PRESETS[preset]['model']}")
        await send_ephemeral(context, update.effective_chat.id, update.message.reply_text(hint.replace("`", "")))
        return

    if step == "model":
        if preset != "custom" and text.lower() == "default":
            models = [PRESETS[preset]["model"]]
        else:
            models = [m.strip() for m in text.split(",") if m.strip()]
        if not models:
            await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Model naam dao."))
            return

        provider = {
            "id": f"{preset}{int(time.time())}",
            "name": d.get("name") or PRESETS[preset]["label"],
            "key": d["key"],
            "url": d.get("url") or PRESETS[preset]["url"],
            "models": models,
        }
        context.user_data.pop("setup", None)

        await send_ephemeral(context, update.effective_chat.id, update.message.reply_text("Testing... ⏳"))
        ok, info = await asyncio.to_thread(test_provider, provider)

        API_PROVIDERS.append(provider)
        ACTIVE_PROVIDER["id"] = provider["id"]
        save_providers()

        if ok:
            msg = f"✅ {provider['name']} add hoyeche ar active kora hoyeche. Test OK."
        else:
            msg = (f"⚠️ {provider['name']} add hoyeche kintu test fail: {info}\n"
                   f"Key/model/URL thik ache kina dekho. Dorkar hole delete kore abar add koro.")
        await send_persist(context, update.effective_chat.id, update.message.reply_text(msg, reply_markup=providers_keyboard()))
        return


# ============================================================
# SEND BUSINESS REPLY
# ============================================================

CODE_RE = re.compile(r"```([\w+#.-]*)[ \t]*\n(.*?)```", re.S)

EXT_MAP = {
    "python": "py", "py": "py", "bash": "sh", "sh": "sh", "shell": "sh", "zsh": "sh",
    "javascript": "js", "js": "js", "typescript": "ts", "ts": "ts", "html": "html",
    "css": "css", "json": "json", "java": "java", "c": "c", "cpp": "cpp", "c++": "cpp",
    "csharp": "cs", "c#": "cs", "php": "php", "go": "go", "rust": "rs", "sql": "sql",
    "kotlin": "kt", "swift": "swift", "ruby": "rb", "yaml": "yml", "yml": "yml",
    "xml": "xml", "markdown": "md", "md": "md", "lua": "lua", "r": "r", "bat": "bat",
    "powershell": "ps1", "txt": "txt", "text": "txt",
}

# Code shorter than this is shown as a Telegram code block (with COPY CODE
# button). Longer code is sent as a file.
CODE_FILE_MIN_CHARS = 3000
MSG_RAW_LIMIT = 3500


def _fmt_plain(t):
    t = html_lib.escape(t, quote=False)
    t = re.sub(r"^#{1,6}[ \t]+(.+)$", r"<b>\1</b>", t, flags=re.M)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    return t


def to_html_text(text):
    """Markdown-ish text -> Telegram HTML (bold, headings, `inline code`)."""
    out, pos = [], 0
    for m in re.finditer(r"`([^`\n]+)`", text):
        out.append(_fmt_plain(text[pos:m.start()]))
        out.append("<code>" + html_lib.escape(m.group(1), quote=False) + "</code>")
        pos = m.end()
    out.append(_fmt_plain(text[pos:]))
    return "".join(out)


def build_messages(reply_text):
    """Returns (list of HTML messages, list of (filename, code) files)."""
    if reply_text.count("```") % 2 == 1:      # response was cut off mid-code
        reply_text += "\n```"

    files = []
    pieces = []          # (html, raw_len, is_pre)

    def add_text(t):
        t = t.strip("\n")
        if not t.strip():
            return
        for chunk in split_message(t, MSG_RAW_LIMIT):
            pieces.append((to_html_text(chunk), len(chunk), False))

    pos = 0
    for m in CODE_RE.finditer(reply_text):
        add_text(reply_text[pos:m.start()])
        pos = m.end()
        lang = (m.group(1) or "").lower()
        code = m.group(2).rstrip("\n")
        if len(code) >= CODE_FILE_MIN_CHARS:
            ext = EXT_MAP.get(lang, "txt")
            name = f"script.{ext}" if not files else f"script_{len(files) + 1}.{ext}"
            files.append((name, code))
            add_text(f"📎 {name}")
        else:
            cls = f' class="language-{html_lib.escape(lang)}"' if lang else ""
            pieces.append((
                f"<pre><code{cls}>{html_lib.escape(code, quote=False)}</code></pre>",
                len(code), True
            ))
    add_text(reply_text[pos:])

    messages, cur, cur_len, prev_pre = [], "", 0, False
    for h, n, is_pre in pieces:
        if cur and cur_len + n > MSG_RAW_LIMIT:
            messages.append(cur)
            cur, cur_len, prev_pre = "", 0, False
        if cur:
            cur += "" if (is_pre or prev_pre) else "\n"
        cur += h
        cur_len += n
        prev_pre = is_pre
    if cur:
        messages.append(cur)
    return messages, files


async def send_business_reply(
    context,
    message,
    business_connection_id,
    reply_text
):

    # Mark BEFORE sending so the AI's own message is never treated
    # as your personal message.
    mark_ai_message(message.chat.id, reply_text)
    chat_id = message.chat.id

    try:
        messages, files = build_messages(reply_text)

        for m in messages:
            await context.bot.send_message(
                chat_id=chat_id,
                text=m,
                parse_mode="HTML",
                business_connection_id=business_connection_id
            )
            await asyncio.sleep(0.12)

        for name, code in files:
            await context.bot.send_document(
                chat_id=chat_id,
                document=code.encode("utf-8"),
                filename=name,
                business_connection_id=business_connection_id
            )
            await asyncio.sleep(0.12)
        return

    except Exception as e:
        print("SEND ERROR (formatted), falling back to plain text:", str(e))

    # Fallback: plain text, no formatting
    for chunk in split_message(reply_text):
        await context.bot.send_message(
            chat_id=chat_id,
            text=chunk,
            business_connection_id=business_connection_id
        )
        await asyncio.sleep(0.12)


async def ask_with_typing(context, chat_id, business_connection_id, user_id, text):
    """Keeps the "typing..." indicator showing (Telegram clears it after ~5s)
    until the AI reply is ready, since there is no longer a request timeout."""

    async def _typing_loop():
        while True:
            try:
                await context.bot.send_chat_action(
                    chat_id=chat_id,
                    action="typing",
                    business_connection_id=business_connection_id
                )
            except Exception:
                pass
            await asyncio.sleep(4)

    typing_task = asyncio.create_task(_typing_loop())
    try:
        return await asyncio.to_thread(ask_xkiro, user_id, text)
    finally:
        typing_task.cancel()


# ============================================================
# BUSINESS MESSAGE HANDLER
# ============================================================

async def handle_business_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):

    global user_is_online
    global last_real_user_activity
    global offline_intro_sent

    message = update.business_message

    if not message:
        return

    sender = message.from_user

    if not sender:
        return

    sender_id = sender.id
    chat_id = message.chat.id


    # ========================================================
    # AI'S OWN OUTGOING MESSAGE
    # ========================================================
    # Telegram Business messages sent by the connected business bot
    # can be identified by sender_business_bot. Do NOT use only the
    # sender ID here, because the AI message is sent on behalf of the
    # main account and therefore has the main account as sender.

    sender_business_bot = getattr(
        message,
        "sender_business_bot",
        None
    )

    if (
        sender_id == MY_USER_ID
        and sender_business_bot is not None
    ):

        print(
            "\n=============================="
        )

        print(
            ">>> AI OWN MESSAGE - IGNORED"
        )

        print(
            f"Sender: {sender_id}"
        )

        print(
            f"Chat: {chat_id}"
        )

        print(
            ">>> AI STATE UNCHANGED"
        )

        print(
            "=============================="
        )

        return

    # Fallback for older Telegram/PTB updates where sender_business_bot
    # is missing. Only treat it as AI output when the text exactly
    # matches the most recent AI reply for this chat.
    recent = ai_recent_messages.get(chat_id)
    if (
        sender_id == MY_USER_ID
        and message.text
        and recent
        and time.time() - recent.get("time", 0) <= AI_MESSAGE_LOCK_SECONDS
        and message.text.strip() == recent.get("text", "").strip()
    ):
        print("\n>>> AI OWN MESSAGE - FALLBACK IGNORED")
        return


    # ========================================================
    # YOUR OWN REAL MESSAGE
    # ========================================================

    if sender_id == MY_USER_ID:

        # YOU personally sent a message.
        # AI OFF immediately.
        # This branch is reached for a real account message, not an
        # outgoing business-bot message.

        # Manual mode: your own messages do NOT change the state.
        # Use the /start button to switch online/offline.


        print(
            "\n=============================="
        )

        print(
            ">>> YOUR OWN MESSAGE"
        )

        print(
            f"Sender: {sender_id}"
        )

        print(
            f"Chat: {chat_id}"
        )


        print(
            "=============================="
        )

        return


    # ========================================================
    # AI OFF WHILE YOU ARE ACTIVE
    # ========================================================

    if user_is_online:

        print(
            "\n=============================="
        )

        print(
            ">>> AI OFF"
        )

        print(
            ">>> YOU ARE ACTIVE"
        )

        print(
            ">>> INCOMING MESSAGE IGNORED"
        )

        print(
            f"Sender: {sender_id}"
        )

        print(
            "=============================="
        )

        return


    # ========================================================
    # BUSINESS CONNECTION
    # ========================================================

    business_connection_id = (
        message.business_connection_id
    )

    if not business_connection_id:

        print(
            "No business_connection_id"
        )

        return


    # ========================================================
    # TEXT
    # ========================================================

    if message.text:

        user_text = message.text.strip()

        print(
            "\n=============================="
        )

        print(
            "INCOMING MESSAGE"
        )

        print(
            f"Sender: {sender_id}"
        )

        print(
            f"Text: {user_text}"
        )

        print(
            "=============================="
        )


        try:
            await context.bot.send_chat_action(
                chat_id=chat_id,
                action="typing",
                business_connection_id=business_connection_id
            )
        except Exception:
            pass

        # ---------- IMAGE REQUEST ----------
        if img_ordered() and is_image_request(user_text):
            print(">>> IMAGE REQUEST")
            try:
                await context.bot.send_chat_action(
                    chat_id=chat_id,
                    action="upload_photo",
                    business_connection_id=business_connection_id
                )
            except Exception:
                pass

            img_bytes, img_err = await asyncio.to_thread(
                generate_image, user_text
            )

            add_history(sender_id, "user", user_text)

            if img_bytes:
                caption = ""
                if not offline_intro_sent:
                    caption = get_intro()
                    offline_intro_sent = True
                mark_ai_message(chat_id, "[image]")
                try:
                    await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=img_bytes,
                        caption=caption or None,
                        business_connection_id=business_connection_id
                    )
                    add_history(sender_id, "assistant", "[I sent the requested image]")
                    print(">>> IMAGE SENT")
                except Exception as e:
                    print("IMAGE SEND ERROR:", str(e))
                return

            print(f">>> IMAGE FAILED: {img_err}")
            fail_text = "Sorry, ekhon chobi banate parlam na. Ektu pore abar try koro. 🙏"
            try:
                await send_business_reply(
                    context, message, business_connection_id, fail_text
                )
            except Exception as e:
                print("SEND ERROR:", str(e))
            return

        reply = await ask_with_typing(context, chat_id, business_connection_id, sender_id, user_text)

        if not offline_intro_sent:
            intro = get_intro()
            reply = intro + "\n" + reply
            # Store the final sent text, including the offline intro.
            hist = get_history(sender_id)
            if hist and hist[-1].get("role") == "assistant":
                hist[-1]["content"] = reply[:3000]
                save_memory()
            offline_intro_sent = True


        print(
            f">>> AI REPLY: {reply}"
        )


        try:

            await send_business_reply(
                context,
                message,
                business_connection_id,
                reply
            )

        except Exception as e:

            print(
                "SEND ERROR:",
                str(e)
            )

        return


    # ========================================================
    # STICKER
    # ========================================================

    if message.sticker:

        emoji = (
            message.sticker.emoji
            or ""
        )

        sticker_prompt = f"""
The user sent a Telegram sticker.

Sticker emoji: {emoji}

Reply naturally to the sticker.
Keep it short and casual.
Follow all language rules.
If the meaning is unclear, give a friendly reaction.
"""


        print(
            "\n=============================="
        )

        print(
            "INCOMING STICKER"
        )

        print(
            f"Sender: {sender_id}"
        )

        print(
            f"Sticker emoji: {emoji}"
        )

        print(
            "=============================="
        )


        reply = await ask_with_typing(context, chat_id, business_connection_id, sender_id, sticker_prompt)


        print(
            f">>> AI REPLY: {reply}"
        )


        try:

            await send_business_reply(
                context,
                message,
                business_connection_id,
                reply
            )

        except Exception as e:

            print(
                "SEND ERROR:",
                str(e)
            )

        return


# ============================================================
# MAIN
# ============================================================

async def run_everything():

    print(
        "=============================="
    )

    print(
        " Telegram Multi-API AI Bot - Fast Mode"
    )

    print(
        "=============================="
    )

    print(
        f"My User ID: {MY_USER_ID}"
    )

    print(
        f"AI Providers: added from bot (/providers)"
    )

    print(
        "Language: Bangla / Banglish / "
        "Roman Hindi / English"
    )

    print(
        "Your message: AI OFF"
    )

    print(
        "Menu: /start | /providers | /settings"
    )

    print(
        "AI identity: Clearly says it is an AI assistant"
    )

    print(
        "AI message: IGNORED"
    )

    print(
        "=============================="
    )


    # ========================================================
    # BOT
    # ========================================================

    def make_request(pool_size, read_timeout):
        # IPv4 only + short keep-alive: fixes frequent "httpx.ReadError"
        # on mobile networks / Termux.
        transport = httpx.AsyncHTTPTransport(
            local_address="0.0.0.0",
            limits=httpx.Limits(
                max_connections=pool_size,
                max_keepalive_connections=pool_size,
                keepalive_expiry=5.0,
            ),
            retries=2,
        )
        return HTTPXRequest(
            connection_pool_size=pool_size,
            connect_timeout=20,
            read_timeout=read_timeout,
            write_timeout=20,
            pool_timeout=20,
            httpx_kwargs={"transport": transport},
        )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .request(make_request(16, 30))
        .get_updates_request(make_request(2, 25))
        .build()
    )

    async def on_error(update, context):
        from telegram.error import NetworkError
        if isinstance(context.error, NetworkError):
            print("\n[network blip - retrying]")
            return
        print("\n[ERROR]", repr(context.error))

    app.add_error_handler(on_error)


    # ========================================================
    # BUSINESS MESSAGE HANDLER
    # ========================================================

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("providers", providers_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CallbackQueryHandler(button_handler, pattern=r"^go_"))
    app.add_handler(CallbackQueryHandler(provider_buttons, pattern=r"^p_"))
    app.add_handler(CallbackQueryHandler(settings_buttons, pattern=r"^s_"))
    app.add_handler(CallbackQueryHandler(image_buttons, pattern=r"^i_"))
    app.add_handler(CommandHandler("settings", settings_command))
    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND & filters.User(MY_USER_ID),
            setup_text
        )
    )

    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.Sticker.ALL),
            handle_business_message
        )
    )


    # ========================================================
    # START BOT
    # ========================================================

    await app.initialize()

    await app.start()

    await app.updater.start_polling(
        allowed_updates=["business_message", "business_connection", "message", "callback_query"],
        timeout=10,
        poll_interval=0.0,
        drop_pending_updates=True,
    )


    print(
        "\nBot started."
    )

    print(
        "Pending messages from before startup: DROPPED"
    )
    print(
        "Only messages received after startup will be processed."
    )

    print(
        "Waiting for personal DM...\n"
    )


    # ========================================================
    # STATUS MONITOR
    # ========================================================



    try:

        while True:

            await asyncio.sleep(
                3600
            )


    except KeyboardInterrupt:

        pass


    finally:

        await app.updater.stop()

        await app.stop()

        await app.shutdown()


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":

    try:

        asyncio.run(
            run_everything()
        )

    except KeyboardInterrupt:

        print(
            "\nBot stopped."
        )

