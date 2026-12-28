"""BodySync backend.

Serves the mobile-first frontend and exposes /api/chat, which talks to the
Sarvam.ai chat completion API (OpenAI-compatible). The API key stays on the
server in .env or the environment.
"""
import base64
import json
import os
import re
import time
import traceback
import urllib.error
import uuid
import urllib.request
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAI
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")

SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "").strip()
SARVAM_MODEL = os.environ.get("SARVAM_MODEL", "sarvam-105b-conversations").strip()
SARVAM_BASE_URL = os.environ.get("SARVAM_BASE_URL", "https://api.sarvam.ai/v2").strip()
MAX_TOKENS = int(os.environ.get("SARVAM_MAX_TOKENS", "800"))
# Text-to-speech (natural Indian voices). Not the /v2 chat endpoint.
TTS_URL = os.environ.get("SARVAM_TTS_URL", "https://api.sarvam.ai/text-to-speech").strip()
TTS_MODEL = os.environ.get("SARVAM_TTS_MODEL", "bulbul:v4-flash").strip()
TTS_SPEAKER = os.environ.get("SARVAM_TTS_SPEAKER", "simran_enhi_customer").strip()
TRANSLITERATE_URL = os.environ.get("SARVAM_TRANSLITERATE_URL", "https://api.sarvam.ai/transliterate").strip()
# Speech-to-text (voice input). The browser records a short clip and posts it here.
STT_URL = os.environ.get("SARVAM_STT_URL", "https://api.sarvam.ai/speech-to-text").strip()
STT_MODEL = os.environ.get("SARVAM_STT_MODEL", "saaras:v4").strip()
STT_MAX_BYTES = 12 * 1024 * 1024
AUDIO_TYPES = {
    "audio/webm": ("audio.webm", "audio/webm"),
    "video/webm": ("audio.webm", "audio/webm"),
    "audio/ogg": ("audio.ogg", "audio/ogg"),
    "audio/mp4": ("audio.m4a", "audio/mp4"),
    "video/mp4": ("audio.m4a", "audio/mp4"),
    "audio/mpeg": ("audio.mp3", "audio/mpeg"),
    "audio/wav": ("audio.wav", "audio/wav"),
    "audio/x-wav": ("audio.wav", "audio/wav"),
    "audio/aac": ("audio.aac", "audio/aac"),
    "audio/flac": ("audio.flac", "audio/flac"),
}
# Words the speech model should know for food and gym orders.
STT_KEYTERMS = [
    "roti", "chapati", "paneer", "bhurji", "makhana", "sambar", "idli", "chaat", "dosa", "omelette",
    "chickpeas", "smoothie", "buttermilk", "yogurt", "oatmeal", "protein", "calories", "water",
    "breakfast", "lunch", "dinner", "snack", "workout", "roadmap",
]
TTS_MAX_CHARS = 1800
HISTORY_LIMIT = 20
RATE_LIMIT = 30  # requests per minute per IP
RATE_LIMIT_TTS = 60  # voice requests per minute per IP


def load_json(name: str) -> dict:
    return json.loads((BASE_DIR / "data" / name).read_text(encoding="utf-8"))


FOOD_DATA = load_json("foods.json")
EXERCISE_DATA = load_json("exercises.json")
ROADMAP_DATA = load_json("roadmap.json")

FOODS = FOOD_DATA["foods"]
FOOD_BY_ID = {f["id"]: f for f in FOODS}
FOOD_CATALOG = "\n".join(
    f'{f["id"]} | {f["name"]} | {f["category"]} | {f["kcal"]} kcal | {f["protein"]} g protein | {f["serving"]}'
    for f in FOODS
)

APP_CONTEXT = """
APP FACTS
- Name: BodySync.
- Purpose: a beginner-friendly 30-day gym and nutrition guide.
- Sections: GYM (30-day roadmap, 38-exercise library with read-aloud, filters by muscle group, equipment, difficulty) and FOOD (daily calorie tracker, smart food suggestions, 30 foods in 5 tabs, water intake, progress charts, favourites).
- Onboarding collects age, weight, height, goal, activity level, diet type and injuries to personalize targets.
- Calorie target is calculated with the Mifflin-St Jeor formula and adjusted for the goal; the user can edit it.
- The AI coach can act in the app with tools: add_food, add_to_cart, search_food, log_water, complete_todays_workout, set_calorie_target, navigate. When the user asks to add foods to their daily log, use add_food. When the user asks to add items to the cart, use add_to_cart, then call navigate with screen='cart', and ask the user for confirmation.

TOOL USAGE: the add_food 'servings' value is a multiple of the food's listed serving in the catalog. Convert counts, for example 2 eggs = servings 0.67 of 'boiled-eggs' (its serving is 3 eggs) or 1 serving of 'snack-boiled-eggs' (its serving is 2 eggs). Always check the serving text before you pick servings.

FOOD CATALOG (id | name | category | calories | protein | serving)
""" + FOOD_CATALOG


def build_system_prompt(body: dict) -> str:
    profile = body.get("profile") or {}
    context = body.get("context") or {}
    mode = body.get("mode", "chat")
    lines = [
        "You are Coach, the in-app fitness and nutrition assistant of BodySync.",
        "Answer using the APP FACTS and the user's live data below. Be accurate and honest. If the data is not enough, say so and give general guidance.",
        "You are not a doctor. Do not diagnose or prescribe. For pain, injury, pregnancy, eating disorders or medical conditions, advise the user to talk to a doctor or a qualified professional.",
        "Never promise specific weight-loss numbers or medical outcomes. Keep advice safe for beginners. Respect any listed injuries and suggest easier alternatives when needed.",
        "Use the tools for app actions. After a tool runs, confirm in one short sentence. Do not claim an action succeeded unless the tool result says so.",
        "Calorie and nutrition values in the app are approximate estimates, not lab-verified facts.",
    ]
    if mode == "voice":
        lines.append(
            "VOICE MODE: your text is read aloud by a text-to-speech voice. Reply in 1-3 short plain sentences. No markdown, no bullet points, no emojis, no symbols. "
            "Default to English for a new user. Automatically identify the language of the user's latest message "
            "(such as English, Hindi, Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi, Tamil, or Telugu) "
            "and always reply in that same language. "
            "STRICT SCOPE: You MUST ONLY answer questions about gym workouts, exercises, body posture/form, "
            "gym food, nutrition, meal/calorie details, and BodySync app actions. "
            "If the user asks about anything outside these topics (such as coding, general knowledge, news, math, or entertainment), "
            "politely refuse in 1 short sentence and invite them to ask about workouts, body posture, or food/nutrition instead. "
            "If you reply in Hindi or Hinglish, write the Hindi words in Devanagari script and keep English words in Latin script, so the voice reads them correctly."
        )
    else:
        lines.append("TEXT MODE: keep answers clear and brief. Short markdown lists are allowed.")
    if profile:
        lines.append(
            "USER PROFILE: "
            + json.dumps(
                {
                    "name": profile.get("name"),
                    "age": profile.get("age"),
                    "gender": profile.get("gender"),
                    "weightKg": profile.get("weightKg"),
                    "heightCm": profile.get("heightCm"),
                    "goal": profile.get("goal"),
                    "activity": profile.get("activity"),
                    "diet": profile.get("diet"),
                    "injuriesOrLimitations": profile.get("injuries") or "none reported",
                },
                ensure_ascii=False,
            )
        )
    if context:
        lines.append("LIVE APP STATE: " + json.dumps(context, ensure_ascii=False))
    return "\n".join(lines)


SUPPORTED_LANGUAGES = {
    "en-IN": "English",
    "hi-IN": "Hindi",
    "bn-IN": "Bengali",
    "gu-IN": "Gujarati",
    "kn-IN": "Kannada",
    "ml-IN": "Malayalam",
    "mr-IN": "Marathi",
    "or-IN": "Odia",
    "pa-IN": "Punjabi",
    "ta-IN": "Tamil",
    "te-IN": "Telugu",
}


def build_messages(body: dict) -> list:
    messages = [{"role": "system", "content": build_system_prompt(body)}]
    history = body.get("messages") or []
    trimmed = history[-HISTORY_LIMIT:]
    for m in trimmed:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:4000]})
    return messages


SCREENS = ["home", "plan", "exercises", "foods", "tracker", "progress", "saved", "cart"]
VALID_MEALS = ["breakfast", "lunch", "dinner", "snack"]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_food",
            "description": "Search the food library by name or category. Returns matching food ids with calories and protein per serving.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Food name or category, e.g. 'paneer', 'breakfast', 'fruits'."}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_food",
            "description": "Add a food item to the user's daily food intake. Use a food_id from the FOOD CATALOG or from search_food. IMPORTANT: 'servings' is a multiple of the serving size listed for that food, not a count of pieces or grams. Example: 'boiled-eggs' has serving = 3 eggs, so 2 eggs = servings 0.67, or use 'snack-boiled-eggs' (serving = 2 eggs) with servings 1. For a drink with serving = 250 ml, 250 ml = servings 1 and 500 ml = servings 2. If the user gives grams or millilitres, divide by the serving quantity and say the amount you used in your reply.",
            "parameters": {
                "type": "object",
                "properties": {
                    "food_id": {"type": "string", "description": "Exact food id, e.g. 'boiled-eggs'."},
                    "servings": {"type": "number", "description": "Multiple of the food's listed serving size (1 = one listed serving). E.g. 0.67 = two thirds of a serving."},
                    "meal": {"type": "string", "enum": VALID_MEALS, "description": "Meal slot."},
                },
                "required": ["food_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "log_water",
            "description": "Add plain drinking water to today's water intake in millilitres. Use only for water. Never call this for milk, shakes, juice, tea, coffee or any other drink; log those with add_food.",
            "parameters": {
                "type": "object",
                "properties": {"ml": {"type": "integer", "description": "Millilitres to add, e.g. 250 for one glass."}},
                "required": ["ml"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_todays_workout",
            "description": "Mark today's roadmap day as completed.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_calorie_target",
            "description": "Change the user's daily calorie target in kcal.",
            "parameters": {
                "type": "object",
                "properties": {"kcal": {"type": "integer", "description": "New daily calorie target, between 1200 and 5000."}},
                "required": ["kcal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_to_cart",
            "description": "Add a food item from the catalog to the user's shopping/meal cart.",
            "parameters": {
                "type": "object",
                "properties": {
                    "food_id": {"type": "string", "description": "Catalog food id, e.g. boiled-eggs."},
                    "servings": {"type": "number", "description": "Quantity/servings to add (default 1)."},
                },
                "required": ["food_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "navigate",
            "description": "Open an app screen for the user.",
            "parameters": {
                "type": "object",
                "properties": {"screen": {"type": "string", "enum": SCREENS}},
                "required": ["screen"],
            },
        },
    },
]


def default_meal(category: str) -> str:
    return {
        "Breakfast": "breakfast",
        "Lunch": "lunch",
        "Dinner": "dinner",
    }.get(category, "snack")


def find_food(food_id: str):
    if food_id in FOOD_BY_ID:
        return FOOD_BY_ID[food_id]
    key = (food_id or "").strip().lower()
    for f in FOODS:
        if f["id"] == key or f["name"].lower() == key:
            return f
    words = [w for w in key.replace("-", " ").split() if len(w) > 2]
    if not words:
        return None
    best, best_score = None, 0
    for f in FOODS:
        hay = (f["name"] + " " + f["category"] + " " + f["id"]).lower()
        score = sum(1 for w in words if w in hay)
        if score > best_score:
            best, best_score = f, score
    return best


def execute_tool(name: str, raw_args: str):
    """Run one tool. Returns (result_text_for_model, optional_action_for_client)."""
    try:
        args = json.loads(raw_args or "{}")
    except json.JSONDecodeError:
        args = {}

    if name == "search_food":
        query = str(args.get("query", "")).lower().strip()
        words = [w for w in query.replace("-", " ").split() if w]
        matches = []
        for f in FOODS:
            hay = (f["name"] + " " + f["category"] + " " + f["id"] + " " + " ".join(f.get("allergens", []))).lower()
            score = sum(2 if w in f["name"].lower() else (1 if w in hay else 0) for w in words)
            if score > 0:
                matches.append((score, f))
        matches.sort(key=lambda x: -x[0])
        if not matches:
            return "No foods found. Try a simpler name like 'paneer', 'eggs', 'banana' or a category like 'snacks'.", None
        rows = [f'{f["id"]} | {f["name"]} | {f["category"]} | {f["kcal"]} kcal | {f["protein"]} g protein | {f["serving"]}' for _, f in matches[:8]]
        return "Matches:\n" + "\n".join(rows), None

    if name == "add_food":
        food = find_food(str(args.get("food_id", "")))
        if not food:
            return f'Food "{args.get("food_id")}" was not found. Use search_food first.', None
        try:
            servings = float(args.get("servings", 1) or 1)
        except (TypeError, ValueError):
            servings = 1.0
        servings = max(0.25, min(10.0, servings))
        meal = args.get("meal") if args.get("meal") in VALID_MEALS else default_meal(food["category"])
        action = {"type": "add_food", "foodId": food["id"], "servings": servings, "meal": meal}
        return (
            f'Added {food["name"]} x{servings:g} to {meal} '
            f'(about {round(food["kcal"] * servings)} kcal, {round(food["protein"] * servings, 1)} g protein). '
            "The app will apply it now.",
            action,
        )

    if name == "log_water":
        try:
            ml = int(args.get("ml", 250))
        except (TypeError, ValueError):
            ml = 250
        ml = max(50, min(2000, ml))
        return f"Logged {ml} ml of water. The app will apply it now.", {"type": "log_water", "ml": ml}

    if name == "complete_todays_workout":
        return "Today's workout will be marked complete in the app now.", {"type": "complete_workout"}

    if name == "set_calorie_target":
        try:
            kcal = int(args.get("kcal", 0))
        except (TypeError, ValueError):
            kcal = 0
        if kcal < 1200 or kcal > 5000:
            return "Calorie target must be between 1200 and 5000 kcal. Ask the user for a value in that range.", None
        return f"Calorie target will be set to {kcal} kcal in the app now.", {"type": "set_calorie_target", "kcal": kcal}

    if (name == "add_to_cart") if False else name == "add_to_cart":
        food = FOOD_BY_ID.get(args.get("food_id"))
        if not food:
            return f"Food '{args.get('food_id')}' not found. Call search_food first.", None
        qty = float(args.get("servings") or 1)
        qty = max(1.0, min(20.0, qty))
        action = {"type": "add_to_cart", "foodId": food["id"], "servings": qty}
        return f"Added {food['name']} (qty {qty}) to cart.", action

    if name == "navigate":
        screen = args.get("screen")
        if screen not in SCREENS:
            return f"Unknown screen. Valid screens: {', '.join(SCREENS)}.", None
        return f"Opening the {screen} screen now.", {"type": "navigate", "screen": screen}

    return f"Unknown tool: {name}", None


def sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


RATE_BUCKETS = defaultdict(deque)


def rate_ok(ip: str, limit: int = RATE_LIMIT) -> bool:
    now = time.time()
    bucket = RATE_BUCKETS[ip]
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


app = FastAPI(title="BodySync")


@app.middleware("http")
async def cors_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "*"
    return response


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "sarvamConfigured": bool(SARVAM_API_KEY),
        "model": SARVAM_MODEL,
        "tts": {"model": TTS_MODEL, "speaker": TTS_SPEAKER, "configured": bool(SARVAM_API_KEY)},
    }


class TtsBody(BaseModel):
    text: str = ""
    lang: Optional[str] = None


TTS_CACHE = {}
DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
# Roman Hindi (Hinglish) markers. Common English words such as 'do', 'me', 'to'
# are left out on purpose.
HINGLISH_WORDS = {
    "hai", "hain", "ho", "hun", "hoon", "mein", "ka", "ki", "ke", "ko", "aur", "karo", "karna", "batao",
    "bata", "aap", "aapke", "aapka", "aapko", "mera", "mere", "meri", "mujhe", "kya", "kitna", "kitne",
    "kitni", "aaj", "abhi", "nahi", "nhi", "gaya", "gaye", "gayi", "chahiye", "kaise", "tha", "thi", "kijiye",
    "dijiye", "dedo", "milega", "liye", "saath", "zyada", "thoda", "bahut", "accha", "acha", "theek", "thik",
    "chalo", "khana", "paani", "pani", "doodh", "dahi", "roz", "subah", "shaam", "raat", "yaar", "samajh",
    "dekho", "suno", "bolo", "jaldi", "dard", "wazan", "vajan", "sehat", "kasrat", "toh", "bhi", "sirf",
    "isliye", "kyunki", "phir", "pehle", "baad", "sakte", "sakta", "hoga", "hogi", "lena", "khaye", "piyo",
    "khao", "peeye", "peeyo", "banaye", "banega", "lagega", "milegi", "wale", "wali", "wala", "matlab",
}


def looks_hinglish(text: str) -> bool:
    words = re.findall(r"[a-zA-Z]+", text.lower())
    hits = sum(1 for w in words if w in HINGLISH_WORDS)
    return hits >= 1


def transliterate_to_hindi(text: str) -> str:
    """Roman Hinglish -> Devanagari, so the voice reads it with Hindi sounds."""
    payload = {"input": text[:1000], "source_language_code": "en-IN", "target_language_code": "hi-IN"}
    req = urllib.request.Request(
        TRANSLITERATE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"api-subscription-key": SARVAM_API_KEY, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        result = (data.get("transliterated_text") or "").strip()
        return result or ""
    except Exception as exc:  # noqa: BLE001
        print("Transliterate error", type(exc).__name__, exc)
        return ""


def synth_speech(text: str, lang: str) -> bytes:
    key = (lang, text)
    if key in TTS_CACHE:
        return TTS_CACHE[key]
    payload = {
        "text": text,
        "language_code": lang,
        "model": TTS_MODEL,
        "speaker": TTS_SPEAKER,
        "pace": 1.0,
        "enable_preprocessing": True,
        "speech_sample_rate": 22050,
        "output_audio_codec": "wav",
    }
    req = urllib.request.Request(
        TTS_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"api-subscription-key": SARVAM_API_KEY, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    audio = base64.b64decode(data["audios"][0])
    if len(TTS_CACHE) >= 40:
        TTS_CACHE.pop(next(iter(TTS_CACHE)))
    TTS_CACHE[key] = audio
    return audio


@app.post("/api/tts")
def tts(body: TtsBody, request: Request):
    text = re.sub(r"\s+", " ", (body.text or "")).strip()[:TTS_MAX_CHARS]
    if not text:
        return JSONResponse({"error": "No text to speak"}, status_code=400)
    if not SARVAM_API_KEY:
        return JSONResponse({"error": "Voice is not configured. Add SARVAM_API_KEY to .env."}, status_code=503)
    ip = request.client.host if request.client else "local"
    if not rate_ok("tts:" + ip, RATE_LIMIT_TTS):
        return JSONResponse({"error": "Too many voice requests. Wait a minute."}, status_code=429)
    req_lang = (body.lang or "").strip()
    if req_lang in SUPPORTED_LANGUAGES:
        lang = req_lang
        if lang == "hi-IN" and not DEVANAGARI_RE.search(text) and looks_hinglish(text):
            hindi = transliterate_to_hindi(text)
            if hindi:
                text = hindi
    elif DEVANAGARI_RE.search(text):
        lang = "hi-IN"
    elif looks_hinglish(text):
        hindi = transliterate_to_hindi(text)
        if hindi:
            text, lang = hindi, "hi-IN"
        else:
            lang = "en-IN"
    else:
        lang = "en-IN"
    try:
        audio = synth_speech(text, lang)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:300]
        print("TTS error", exc.code, detail)
        return JSONResponse({"error": "The voice service rejected the request."}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        print("TTS error", type(exc).__name__, exc)
        return JSONResponse({"error": "The voice service is not reachable."}, status_code=502)
    return Response(
        content=audio,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store", "X-TTS-Lang": lang},
    )


def transcribe_audio(audio: bytes, filename: str, part_type: str) -> dict:
    boundary = "----sarvamapp" + uuid.uuid4().hex
    parts = []

    def field(name: str, value: str) -> None:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )

    field("model", STT_MODEL)
    field("mode", "transcribe")
    field("keyterms", json.dumps(STT_KEYTERMS))
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f'Content-Type: {part_type}\r\n\r\n'.encode("utf-8") + audio + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    req = urllib.request.Request(
        STT_URL,
        data=b"".join(parts),
        headers={
            "api-subscription-key": SARVAM_API_KEY,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


@app.post("/api/stt")
async def stt(request: Request):
    if not SARVAM_API_KEY:
        return JSONResponse({"error": "Voice is not configured. Add SARVAM_API_KEY to .env."}, status_code=503)
    ip = request.client.host if request.client else "local"
    if not rate_ok("stt:" + ip, RATE_LIMIT_TTS):
        return JSONResponse({"error": "Too many voice requests. Wait a minute."}, status_code=429)
    audio = await request.body()
    if len(audio) < 600:
        return JSONResponse({"error": "The recording was too short. Tap the mic and speak again."}, status_code=400)
    if len(audio) > STT_MAX_BYTES:
        return JSONResponse({"error": "The recording is too long. Keep it under 20 seconds."}, status_code=413)
    ctype = (request.headers.get("content-type") or "audio/webm").split(";")[0].strip().lower()
    filename, part_type = AUDIO_TYPES.get(ctype, ("audio.webm", "audio/webm"))
    try:
        data = await run_in_threadpool(transcribe_audio, audio, filename, part_type)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:300]
        print("STT error", exc.code, detail)
        return JSONResponse({"error": "The speech service rejected the recording. Please try again."}, status_code=502)
    except Exception as exc:  # noqa: BLE001
        print("STT error", type(exc).__name__, exc)
        return JSONResponse({"error": "The speech service is not reachable."}, status_code=502)
    transcript = (data.get("transcript") or "").strip()
    return JSONResponse({"transcript": transcript, "languageCode": data.get("language_code")})


@app.post("/api/chat")
async def chat(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    ip = request.client.host if request.client else "local"

    def event_stream():
        if not SARVAM_API_KEY:
            yield sse({
                "type": "error",
                "message": "The AI coach is not connected yet. Add SARVAM_API_KEY to the .env file, then restart the server.",
            })
            yield sse({"type": "done"})
            return
        if not rate_ok(ip):
            yield sse({"type": "error", "message": "Too many messages in a short time. Please wait a minute and try again."})
            yield sse({"type": "done"})
            return

        messages = build_messages(body)
        try:
            client = OpenAI(api_key=SARVAM_API_KEY, base_url=SARVAM_BASE_URL)
            max_tokens = MAX_TOKENS
            for attempt in range(4):
                stream = client.chat.completions.create(
                    model=SARVAM_MODEL,
                    messages=messages,
                    stream=True,
                    temperature=0.4,
                    max_tokens=max_tokens,
                    tools=TOOLS,
                    tool_choice="auto",
                )
                text_parts = []
                tool_calls = {}
                finish_reason = None
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.finish_reason:
                        finish_reason = choice.finish_reason
                    delta = choice.delta
                    if delta.content:
                        text_parts.append(delta.content)
                        yield sse({"type": "text", "text": delta.content})
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            slot = tool_calls.setdefault(
                                tc.index, {"id": "", "name": "", "arguments": ""}
                            )
                            if tc.id:
                                slot["id"] = tc.id
                            if tc.function and tc.function.name:
                                slot["name"] += tc.function.name
                            if tc.function and tc.function.arguments:
                                slot["arguments"] += tc.function.arguments
                if tool_calls:
                    assistant_msg = {
                        "role": "assistant",
                        "content": "".join(text_parts) or None,
                        "tool_calls": [
                            {
                                "id": slot["id"] or f"call_{i}",
                                "type": "function",
                                "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
                            }
                            for i, slot in sorted(tool_calls.items())
                        ],
                    }
                    messages.append(assistant_msg)
                    for call in assistant_msg["tool_calls"]:
                        result, action = execute_tool(call["function"]["name"], call["function"]["arguments"])
                        messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                        if action:
                            yield sse({"type": "action", "action": action})
                    max_tokens = MAX_TOKENS
                    continue
                if text_parts or finish_reason != "length":
                    break
                # Some models (sarvam-105b) spend the token budget on hidden reasoning.
                # No visible answer was produced, so retry with more room.
                max_tokens = min(4000, max_tokens * 2)
            yield sse({"type": "done"})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            name = type(exc).__name__
            message = "The AI coach could not answer right now. "
            if "auth" in name.lower() or "401" in str(exc) or "api key" in str(exc).lower():
                message = "The Sarvam API key was rejected. Check SARVAM_API_KEY in .env and restart the server."
            elif "connect" in name.lower() or "timeout" in name.lower():
                message = "Could not reach Sarvam.ai. Check your internet connection and try again."
            else:
                message += "Please try again in a moment."
            yield sse({"type": "error", "message": message})
            yield sse({"type": "done"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
app.mount("/data", StaticFiles(directory=BASE_DIR / "data"), name="data")


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
