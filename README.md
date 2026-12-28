# BodySync

**BodySync** is a mobile-first 30-day beginner gym and nutrition guide with an integrated AI Coach (chat and voice).

## Goals & Features

- **30-Day Fitness Roadmap**: Structured beginner workout and nutrition plan.
- **Exercise & Food Catalog**: Browse exercises by muscle group, equipment, and difficulty, and explore foods with macro/calorie details.
- **Meal Cart & Daily Tracker**: Add foods to your daily log, track calories and macros, and monitor progress over time.
- **Saved Favourites & Explore**: Bookmark favourite exercises and foods and search across the catalog.
- **AI Coach (Chat & Voice)**: Personalized fitness and nutrition guidance powered by Sarvam.ai, aware of your profile and today's logged data.

## How & Where Sarvam.ai is Used

All Sarvam.ai API calls are handled server-side in `app.py` so that `SARVAM_API_KEY` never leaves the backend:

| Feature | Endpoint | Sarvam.ai API & Model | Why It Is Used |
| :--- | :--- | :--- | :--- |
| **AI Coach Chat** | `POST /api/chat` | Chat Completions (`https://api.sarvam.ai/v2`, `sarvam-105b-conversations`) | Handles conversational fitness/nutrition coaching, tool calling (`add_food`, `add_to_cart`, `navigate`, etc.), and multilingual replies. |
| **Text-to-Speech** | `POST /api/tts` | Text-to-Speech (`https://api.sarvam.ai/text-to-speech`, `bulbul:v4-flash`, speaker `simran_enhi_customer`) & Transliterate (`https://api.sarvam.ai/transliterate`) | Provides low-latency, natural voice output across Indian languages and English, and transliterates Hinglish to Devanagari for clearer pronunciation. |
| **Speech-to-Text** | `POST /api/stt` | Speech-to-Text (`https://api.sarvam.ai/speech-to-text`, `saaras:v4`) | Transcribes user voice input accurately in Voice mode across supported languages. |
| **Health Check** | `GET /api/health` | — | Reports whether `SARVAM_API_KEY` is configured along with active model and TTS settings. |

### Supported Languages (11 Languages)

BodySync's AI Coach (Chat and Voice) supports **11 languages** with both automatic script detection and a manual language selector:

- English (`en-IN`)
- Hindi (`hi-IN`)
- Bengali (`bn-IN`)
- Gujarati (`gu-IN`)
- Kannada (`kn-IN`)
- Malayalam (`ml-IN`)
- Marathi (`mr-IN`)
- Odia (`or-IN`)
- Punjabi (`pa-IN`)
- Tamil (`ta-IN`)
- Telugu (`te-IN`)

## Project Structure

- `app.py` — Single-file FastAPI backend serving the frontend, static assets, and Sarvam.ai API proxies.
- `static/index.html` — Single-file frontend containing all HTML, CSS, and JavaScript.
- `static/img/` — Exercise, food, hero, and favicon (`favicon.png`) images.
- `data/` — JSON datasets (`exercises.json`, `foods.json`, `roadmap.json`).

## Running Locally

1. Copy `.env.example` to `.env` and add your `SARVAM_API_KEY`.
2. Start the server:
   ```bash
   python -m uvicorn app:app --host 127.0.0.1 --port 8080 --reload
   ```
3. Open `http://127.0.0.1:8080` in your browser.
