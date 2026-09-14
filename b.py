import os
import asyncio
import json
import time
import requests
from pathlib import Path

from dotenv import load_dotenv

from telegram import Update
from telegram.ext import (
    Application,
    MessageHandler,
    ContextTypes,
    filters,
)

from telethon import TelegramClient
from telethon.tl.types import (
    UserStatusOffline,
)


# ============================================================
# CONFIG
# ============================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
XKIRO_API_KEY = os.getenv("XKIRO_API_KEY")

TELEGRAM_API_ID = int(
    os.getenv("TELEGRAM_API_ID", "0")
)

TELEGRAM_API_HASH = os.getenv(
    "TELEGRAM_API_HASH"
)

STATUS_PHONE = os.getenv(
    "STATUS_PHONE"
)

# MAIN ACCOUNT
MY_USER_ID = 6112143500

# xKiro account rotation
# Account 1 uses the existing XKIRO_API_KEY. Accounts 2 and 3 only
# need their keys in .env; URL and models are shared automatically.
XKIRO_URL = "https://api.xkiro.com/v1/chat/completions"
XKIRO_MODELS = [
    "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v3.2",
    "deepseek/deepseek-chat-v3.1",
    "deepseek/deepseek-v4-pro",
]

API_PROVIDERS = []
for i, key_name in enumerate(("XKIRO_API_KEY", "XKIRO_API_KEY_2", "XKIRO_API_KEY_3"), 1):
    key = os.getenv(key_name)
    if key:
        API_PROVIDERS.append({
            "name": f"xKiro Account {i}",
            "key": key,
            "url": XKIRO_URL,
            "models": XKIRO_MODELS,
        })

# Per-account temporary cooldowns
api_cooldowns = {}

# AI own message protection
AI_MESSAGE_LOCK_SECONDS = 30

# After your own message, ignore immediate offline status
OFFLINE_GRACE_SECONDS = 40

# Temporarily skip an xKiro account after service/rate-limit errors.
# This avoids hammering the same unavailable account and reduces reply delay.
API_COOLDOWN_SECONDS = 30


# ============================================================
# CHECK CONFIG
# ============================================================

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN missing in .env")

if not any(p["key"] and p["url"] and p["models"] for p in API_PROVIDERS):
    raise ValueError("No xKiro API key configured. Add XKIRO_API_KEY to .env")

if not TELEGRAM_API_ID:
    raise ValueError("TELEGRAM_API_ID missing in .env")

if not TELEGRAM_API_HASH:
    raise ValueError("TELEGRAM_API_HASH missing in .env")

if not STATUS_PHONE:
    raise ValueError("STATUS_PHONE missing in .env")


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
# CONVERSATION MEMORY
# ============================================================

conversation_history = {}

# Persistent per-chat memory
MEMORY_FILE = Path(__file__).with_name("telegram_ai_memory.json")
MAX_HISTORY = 20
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
        line = line.strip()
        low = line.lower()
        if not line:
            continue
        if low.startswith((
            "user safety:", "response safety:", "safety:",
            "assistant safety:", "analysis:", "reasoning:"
        )):
            continue
        lines.append(line)

    return "\n".join(lines).strip()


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

def quick_reply(user_text):
    """Instant replies for common greetings/questions; avoids an API round-trip."""
    t = user_text.strip().lower()
    if t in {"hi", "hello", "hey", "yo", "hiya", "hello bro", "hi bro"}:
        return "Hi bro! 👋"
    if t in {"hello?", "hi?", "are you there?", "you there?"}:
        return "Haan bro, ami ekhane achi. 😊"
    return None


def detect_language_instruction(text):
    """Return a strict language/style instruction based on the user's latest message."""
    t = text.strip()
    if not t:
        return "Reply in the same language/style as the user."

    # Bengali Unicode block
    if any("\u0980" <= ch <= "\u09ff" for ch in t):
        return "The latest user message is Bengali script. Reply ONLY in natural Bengali script. Do not use English unless the user switches language."

    # Strong English-only signal: mostly ASCII words and common English structure.
    words = [w.lower() for w in __import__('re').findall(r"[a-zA-Z]+", t)]
    roman_hindi = {"hai", "hain", "ho", "mujhe", "mera", "meri", "tum", "aap", "kya", "kyun", "kaise", "chahiye", "nahi", "nahin", "acha", "accha", "mujh", "karna", "karo", "batao", "bhai"}
    roman_bangla = {"ami", "amar", "tumi", "tomar", "apni", "ki", "kisu", "kichu", "keno", "kivabe", "hobe", "ache", "nai", "na", "bol", "bolo", "kor", "koro", "dao", "daw", "vai", "bhai", "bhalo", "onek", "ekta", "aita", "eta", "oi", "oy"}
    english = {"the", "is", "are", "was", "were", "you", "your", "i", "need", "want", "what", "why", "how", "can", "could", "please", "help", "with", "this", "that", "and", "or", "but", "for", "do", "does", "did", "not", "yes", "no", "thanks", "thank", "nice", "hello", "hey"}

    rb = sum(w in roman_bangla for w in words)
    rh = sum(w in roman_hindi for w in words)
    en = sum(w in english for w in words)

    if rb >= 1 and rb >= rh and rb >= en:
        return "The latest user message is Roman Bangla/Banglish. Reply ONLY in Roman Banglish, using the same casual style. Do not use Bengali script."
    if rh >= 1 and rh > rb and rh >= en:
        return "The latest user message is Roman Hindi/Hinglish. Reply ONLY in Roman Hindi/Hinglish, using the same casual style. Do not use Devanagari."

    return "The latest user message is English. Reply ONLY in natural English. Do not switch to Bangla, Banglish, Hindi, or another language unless the user does."


def ask_xkiro(user_id, user_text):

    instant = quick_reply(user_text)
    if instant:
        add_history(user_id, "user", user_text)
        add_history(user_id, "assistant", instant)
        print(">>> FAST LOCAL REPLY")
        return instant

    add_history(user_id, "user", user_text)
    history = get_history(user_id)
    context_history = history[-MAX_HISTORY:]
    last_error = "unknown"

    language_instruction = detect_language_instruction(user_text)

    # Try xKiro accounts/models in order. Temporary service/rate-limit
    # failures put that account on cooldown so replies do not become slow.
    now = time.time()
    for provider in API_PROVIDERS:
        if not (provider["key"] and provider["url"] and provider["models"]):
            continue

        provider_name = provider["name"]
        cooldown_until = api_cooldowns.get(provider_name, 0)
        if cooldown_until > now:
            remaining = int(cooldown_until - now)
            print(f">>> {provider_name} COOLDOWN ({remaining}s left) - skipped")
            continue

        headers = {
            "Authorization": f"Bearer {provider['key']}",
            "Content-Type": "application/json",
            "X-Title": "Telegram AI Assistant",
        }

        for model_name in provider["models"]:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "system", "content": language_instruction},
                ] + context_history,
                "max_tokens": 60,
                "stream": False,
            }

            try:
                response = requests.post(
                    provider["url"],
                    headers=headers,
                    json=payload,
                    timeout=6,
                )

                if response.status_code != 200:
                    last_error = f"{provider['name']} / {model_name}: HTTP {response.status_code}"
                    print(f"\n{provider['name']} {model_name} ERROR: {response.status_code}")
                    # Do not print response bodies: they can contain provider metadata.
                    if response.status_code in {408, 429, 500, 502, 503, 504}:
                        api_cooldowns[provider_name] = time.time() + API_COOLDOWN_SECONDS
                        print(f">>> {provider_name} COOLDOWN: {API_COOLDOWN_SECONDS}s")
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
                add_history(user_id, "assistant", reply)
                print(f">>> AI PROVIDER: {provider['name']}")
                print(f">>> AI MODEL: {model_name}")
                return reply

            except requests.RequestException as e:
                last_error = f"{provider['name']} / {model_name}: {type(e).__name__}"
                print(f"\n{provider['name']} {model_name} REQUEST ERROR: {type(e).__name__}")
                api_cooldowns[provider_name] = time.time() + API_COOLDOWN_SECONDS
                print(f">>> {provider_name} COOLDOWN: {API_COOLDOWN_SECONDS}s")
                break

            except Exception as e:
                last_error = f"{provider['name']} / {model_name}: {type(e).__name__}"
                print(f"\n{provider['name']} {model_name} ERROR: {type(e).__name__}")
                continue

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

user_is_online = False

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
# SECOND ACCOUNT STATUS MONITOR
# ============================================================

status_client = TelegramClient(
    "status_monitor",
    TELEGRAM_API_ID,
    TELEGRAM_API_HASH
)


async def monitor_main_account():

    global user_is_online
    global last_real_user_activity

    print(
        "\nStarting status monitor..."
    )

    # --------------------------------------------------------
    # LOGIN SECOND ACCOUNT
    # --------------------------------------------------------

    try:

        await status_client.start(
            phone=STATUS_PHONE
        )

        monitor_me = await (
            status_client.get_me()
        )

        print(
            "Status monitor connected as:",
            monitor_me.first_name or "",
            monitor_me.id
        )

    except Exception as e:

        print(
            "\nSTATUS ACCOUNT LOGIN ERROR:"
        )

        print(str(e))

        return


    # --------------------------------------------------------
    # FIND MAIN ACCOUNT
    # --------------------------------------------------------

    try:

        main_user = await (
            status_client.get_entity(
                MY_USER_ID
            )
        )

        print(
            "Monitoring main account:",
            getattr(
                main_user,
                "first_name",
                ""
            ),
            MY_USER_ID
        )

    except Exception as e:

        print(
            "\nCould not find main account:"
        )

        print(str(e))

        return


    # --------------------------------------------------------
    # MONITOR
    # --------------------------------------------------------

    while True:

        try:

            main_user = await (
                status_client.get_entity(
                    MY_USER_ID
                )
            )

            status = main_user.status


            # =================================================
            # IMPORTANT
            #
            # ONLINE STATUS IS COMPLETELY IGNORED.
            #
            # AI will NOT turn OFF just because Telegram
            # reports the main account as Online.
            # =================================================

            if not isinstance(
                status,
                UserStatusOffline
            ):

                print(
                    "\n>>> STATUS: ONLINE/UNKNOWN"
                )

                print(
                    ">>> ONLINE DETECTION IGNORED"
                )

                print(
                    ">>> AI STATE UNCHANGED"
                )


            else:

                now = time.time()

                time_since_user_message = (
                    now - last_real_user_activity
                )


                # =================================================
                # GRACE PERIOD
                #
                # Prevent Telegram's delayed status from
                # immediately switching AI ON after your message.
                # =================================================

                if (
                    last_real_user_activity > 0
                    and
                    time_since_user_message
                    < OFFLINE_GRACE_SECONDS
                ):

                    remaining = (
                        OFFLINE_GRACE_SECONDS
                        - time_since_user_message
                    )

                    print(
                        "\n>>> OFFLINE DETECTED"
                    )

                    print(
                        f">>> Ignored for now "
                        f"({remaining:.0f}s grace)"
                    )

                else:

                    if user_is_online:

                        user_is_online = False

                        print(
                            "\n>>> MAIN ACCOUNT OFFLINE"
                        )

                        print(
                            ">>> AI AUTO-REPLY: ON"
                        )

                    else:

                        print(
                            "\n>>> MAIN ACCOUNT OFFLINE"
                        )

                        print(
                            ">>> AI ALREADY ON"
                        )


        except Exception as e:

            print(
                "\nSTATUS CHECK ERROR:",
                str(e)
            )


        await asyncio.sleep(10)


# ============================================================
# SEND BUSINESS REPLY
# ============================================================

async def send_business_reply(
    context,
    message,
    business_connection_id,
    reply_text
):

    # Mark BEFORE sending.
    # AI's own outgoing message will not be treated
    # as your personal message.

    mark_ai_message(
        message.chat.id,
        reply_text
    )

    chunks = split_message(
        reply_text
    )

    for chunk in chunks:

        await context.bot.send_message(
            chat_id=message.chat.id,
            text=chunk,
            business_connection_id=(
                business_connection_id
            )
        )

        await asyncio.sleep(0.3)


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

        user_is_online = True

        last_real_user_activity = time.time()
        offline_intro_sent = False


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
            ">>> AI AUTO-REPLY: OFF"
        )

        print(
            ">>> OFFLINE GRACE TIMER STARTED"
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

        reply = await asyncio.to_thread(
            ask_xkiro,
            sender_id,
            user_text
        )

        if not offline_intro_sent:
            intro = "Dev is currently offline. I’m an AI assistant replying on their behalf. 🙂"
            reply = intro + "\n" + reply
            # Store the final sent text, including the offline intro.
            hist = get_history(sender_id)
            if hist and hist[-1].get("role") == "assistant":
                hist[-1]["content"] = reply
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


        try:
            await context.bot.send_chat_action(
                chat_id=chat_id,
                action="typing",
                business_connection_id=business_connection_id
            )
        except Exception:
            pass

        reply = await asyncio.to_thread(
            ask_xkiro,
            sender_id,
            sticker_prompt
        )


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
        f"AI Providers: xKiro -> API 2 -> API 3 (automatic fallback)"
    )

    print(
        "Language: Bangla / Banglish / "
        "Roman Hindi / English"
    )

    print(
        "Your message: AI OFF"
    )

    print(
        "Your offline: AI ON"
    )

    print(
        "AI identity: Clearly says it is an AI assistant"
    )

    print(
        "Online detection: IGNORED"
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

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )


    # ========================================================
    # BUSINESS MESSAGE HANDLER
    # ========================================================

    app.add_handler(
        MessageHandler(
            filters.UpdateType.BUSINESS_MESSAGE
            & (
                filters.TEXT
                | filters.Sticker.ALL
            ),
            handle_business_message
        )
    )


    # ========================================================
    # START BOT
    # ========================================================

    await app.initialize()

    await app.start()

    await app.updater.start_polling(
        allowed_updates=["business_message"]
    )


    print(
        "\nBot started."
    )

    print(
        "Waiting for personal DM...\n"
    )


    # ========================================================
    # STATUS MONITOR
    # ========================================================

    status_task = asyncio.create_task(
        monitor_main_account()
    )


    try:

        while True:

            await asyncio.sleep(
                3600
            )


    except KeyboardInterrupt:

        pass


    finally:

        status_task.cancel()

        try:

            await status_client.disconnect()

        except:

            pass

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

