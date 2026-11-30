"""BhashaVoice API — AI voice studio for Indian languages, powered by Sarvam AI.

"""

import base64
import inspect
import json
import os
import re
import typing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from sarvamai import SarvamAI

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- config
env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.strip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())

if not os.environ.get("SARVAM_API_KEY"):
    raise SystemExit("SARVAM_API_KEY is not set. Put it in .env first.")

client = SarvamAI(api_subscription_key=os.environ["SARVAM_API_KEY"])

CHAT_MODEL = "sarvam-105b-conversations"
STT_MODEL = "saaras:v3"
TRANSLATE_MODEL = "sarvam-translate:v1"
TTS_CHUNK_CHARS = 1000      # text is split into chunks of at most this size, then stitched
TTS_MAX_CHARS = 5000

LANGUAGES = {  # code -> (English name, native name)
    "hi-IN": ("Hindi", "हिन्दी"), "en-IN": ("English", "English"),
    "bn-IN": ("Bengali", "বাংলা"), "ta-IN": ("Tamil", "தமிழ்"),
    "te-IN": ("Telugu", "తెలుగు"), "mr-IN": ("Marathi", "मराठी"),
    "gu-IN": ("Gujarati", "ગુજરાતી"), "kn-IN": ("Kannada", "ಕನ್ನಡ"),
    "ml-IN": ("Malayalam", "മലയാളം"), "pa-IN": ("Punjabi", "ਪੰਜਾਬੀ"),
    "od-IN": ("Odia", "ଓଡ଼ିଆ"), "as-IN": ("Assamese", "অসমীয়া"),
    "ur-IN": ("Urdu", "اردو"), "ne-IN": ("Nepali", "नेपाली"),
    "kok-IN": ("Konkani", "कोंकणी"), "ks-IN": ("Kashmiri", "कॉशुर"),
    "sd-IN": ("Sindhi", "سنڌي"), "sa-IN": ("Sanskrit", "संस्कृतम्"),
    "sat-IN": ("Santali", "ᱥᱟᱱᱛᱟᱲᱤ"), "mni-IN": ("Manipuri", "মৈতৈলোন্"),
    "brx-IN": ("Bodo", "बड़ो"), "mai-IN": ("Maithili", "मैथिली"),
    "doi-IN": ("Dogri", "डोगरी"),
}
TTS_LANGS = ["hi-IN", "en-IN", "bn-IN", "ta-IN", "te-IN", "mr-IN",
             "gu-IN", "kn-IN", "ml-IN", "pa-IN", "od-IN"]
SHORT_LANG = {"hi": "Hindi", "en": "English", "enhi": "Hinglish", "bn": "Bengali",
              "gu": "Gujarati", "kn": "Kannada", "mr": "Marathi", "pa": "Punjabi",
              "ta": "Tamil", "te": "Telugu", "ml": "Malayalam", "od": "Odia"}


def _literals(annotation):
    """Collect every Literal value inside a (possibly nested) type annotation."""
    out = []
    if typing.get_origin(annotation) is typing.Literal:
        return list(typing.get_args(annotation))
    for arg in typing.get_args(annotation):
        out += _literals(arg)
    return out


def build_voice_library():
    """Read the voice list straight from the installed SDK so it never goes stale.
    Plain names (e.g. 'shubh') belong to bulbul:v3, styled ones
    (e.g. 'simran_hi_news') to bulbul:v4-flash."""
    names = _literals(inspect.signature(client.text_to_speech.convert).parameters["speaker"].annotation)
    voices = []
    for name in names:
        parts = name.split("_")
        if len(parts) == 1:
            voices.append({"id": name, "name": name.title(), "model": "bulbul:v3",
                           "lang": "Multilingual", "style": "General"})
        else:
            voices.append({"id": name, "name": parts[0].title(), "model": "bulbul:v4-flash",
                           "lang": SHORT_LANG.get(parts[1], parts[1]),
                           "style": " ".join(parts[2:]).title() or "General"})
    return voices


VOICES = build_voice_library()
VOICE_MODEL = {v["id"]: v["model"] for v in VOICES}

CODEC_BY_MIME = {"audio/webm": "webm", "video/webm": "webm", "audio/ogg": "ogg",
                 "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
                 "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "mp4",
                 "audio/x-m4a": "x-m4a", "audio/m4a": "x-m4a", "audio/aac": "aac",
                 "audio/flac": "flac", "audio/x-flac": "flac", "audio/opus": "opus"}


# ---------------------------------------------------------------- core features
def split_text(text, limit=TTS_CHUNK_CHARS):
    """Split on sentence boundaries (., !, ?, Hindi danda ।) into chunks <= limit."""
    sentences = re.split(r"(?<=[.!?।॥])\s+", text.strip())
    chunks, current = [], ""
    for s in sentences:
        while len(s) > limit:                       # very long sentence: hard split
            chunks.append(s[:limit]); s = s[limit:]
        if len(current) + len(s) + 1 > limit and current:
            chunks.append(current); current = s
        else:
            current = f"{current} {s}".strip()
    if current:
        chunks.append(current)
    return chunks


def tts(text, language_code, speaker, pace=1.0, temperature=None, pitch=None):
    """Text -> MP3 bytes. Long text is synthesized in chunks; MP3 frames concatenate cleanly."""
    model = VOICE_MODEL.get(speaker, "bulbul:v3")
    audio = b""
    for chunk in split_text(text):
        kwargs = dict(text=chunk, language_code=language_code, speaker=speaker,
                      model=model, pace=pace, output_audio_codec="mp3")
        if temperature is not None:
            kwargs["temperature"] = temperature
        if pitch:
            kwargs["pitch"] = pitch
        resp = client.text_to_speech.convert(**kwargs)
        audio += b"".join(base64.b64decode(a) for a in resp.audios)
    return audio


def stt(audio_bytes, mime, language_code="unknown", mode="transcribe", timestamps=False):
    base_mime = (mime or "audio/wav").split(";")[0].strip().lower()
    codec = CODEC_BY_MIME.get(base_mime)
    ext = codec or "wav"
    kwargs = dict(file=(f"audio.{ext}", audio_bytes, base_mime), model=STT_MODEL,
                  mode=mode, language_code=language_code)
    if codec:
        kwargs["input_audio_codec"] = codec
    if timestamps:
        kwargs["with_timestamps"] = True
    r = client.speech_to_text.transcribe(**kwargs)
    out = {"transcript": r.transcript, "language_code": r.language_code,
           "language_probability": r.language_probability}
    ts = getattr(r, "timestamps", None)
    if ts and getattr(ts, "words", None):
        out["segments"] = [{"text": t, "start": s, "end": e} for t, s, e in
                           zip(ts.words, ts.start_time_seconds, ts.end_time_seconds)]
    return out


def translate(text, source, target):
    if source == target:
        return text
    return client.text.translate(input=text, source_language_code=source,
                                 target_language_code=target, model=TRANSLATE_MODEL).translated_text


def clean_for_speech(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    return re.sub(r"[*#_`>|]", "", text).strip()


def b64(data):
    return base64.b64encode(data).decode()


# ---------------------------------------------------------------- API handlers
def api_meta(_):
    return {"languages": [{"code": c, "name": n, "native": nat} for c, (n, nat) in LANGUAGES.items()],
            "tts_languages": TTS_LANGS, "voices": VOICES}


def api_tts(body):
    text = (body.get("text") or "").strip()
    if not text:
        raise ValueError("Text is empty.")
    if len(text) > TTS_MAX_CHARS:
        raise ValueError(f"Text is longer than {TTS_MAX_CHARS} characters.")
    audio = tts(text, body.get("language_code", "hi-IN"), body.get("speaker", "shubh"),
                float(body.get("pace", 1.0)), body.get("temperature"), float(body.get("pitch") or 0))
    return {"audio": b64(audio), "mime": "audio/mpeg", "chars": len(text)}


def api_clone(body):
    """Instant voice cloning: a short reference recording + text -> speech in that voice."""
    text = (body.get("text") or "").strip()
    if not text:
        raise ValueError("Type the text the cloned voice should speak.")
    if len(text) > 1500:
        raise ValueError("Keep cloned-voice text under 1500 characters.")
    kwargs = dict(text=text, language_code=body.get("language_code", "hi-IN"),
                  output_audio_codec="mp3", pace=float(body.get("pace", 1.0)))
    if body.get("voice_id"):
        kwargs["voice_id"] = body["voice_id"]
    elif body.get("audio"):
        kwargs["ref_audio"] = _audio_file(body, "reference")
        if (body.get("ref_text") or "").strip():
            kwargs["ref_text"] = body["ref_text"].strip()
    else:
        raise ValueError("Record a reference voice or pick one of your saved voices.")
    r = client.voice_cloning.convert(**kwargs)
    return {"audio": r.audio_b64, "mime": "audio/mpeg", "duration": r.audio_duration}


def _audio_file(body, stem):
    base_mime = (body.get("mime") or "audio/wav").split(";")[0].strip().lower()
    ext = CODEC_BY_MIME.get(base_mime, "wav")
    return (f"{stem}.{ext}", base64.b64decode(body["audio"]), base_mime)


def api_my_voices(_):
    """Voices the account has saved with voice cloning."""
    data = client.voice_cloning.list_voices(limit=100).data
    return {"voices": [{"id": v.id, "name": v.name, "language": v.language,
                        "duration": v.sample_duration_seconds,
                        "created_at": v.created_at.isoformat() if v.created_at else None}
                       for v in (data.voices or []) if v.status != "deleted"]}


def api_save_voice(body):
    name = (body.get("name") or "").strip()
    if not name:
        raise ValueError("Give your voice a name.")
    if not body.get("audio"):
        raise ValueError("Record or upload at least 5 seconds of speech first.")
    r = client.voice_cloning.create_voice(file=_audio_file(body, "voice"), name=name[:60],
                                          language=body.get("language_code", "hi-IN"),
                                          remove_background_noise=True)
    return {"id": r.data.voice_id, "name": name[:60], "language": body.get("language_code", "hi-IN")}


def api_delete_voice(body):
    if not body.get("id"):
        raise ValueError("Missing voice id.")
    client.voice_cloning.delete_voice(body["id"])
    return {"deleted": body["id"]}


def api_stt(body):
    audio = base64.b64decode(body["audio"])
    return stt(audio, body.get("mime"), body.get("language_code", "unknown"),
               body.get("mode", "transcribe"), bool(body.get("timestamps")))


def api_dub(body):
    """Voice translation: speech (any Indian language) -> text -> translated text -> speech."""
    target = body.get("target_language_code", "en-IN")
    heard = stt(base64.b64decode(body["audio"]), body.get("mime"),
                body.get("source_language_code", "unknown"))
    source = heard["language_code"] or "hi-IN"
    translated = translate(heard["transcript"], source, target)
    audio = tts(translated, target, body.get("speaker", "shubh"), float(body.get("pace", 1.0)))
    return {"source_text": heard["transcript"], "source_language_code": source,
            "translated_text": translated, "target_language_code": target,
            "audio": b64(audio), "mime": "audio/mpeg"}


def api_agent(body):
    """One conversational turn: (voice or text) -> Sarvam LLM -> spoken reply."""
    history = body.get("history") or []
    if body.get("audio"):
        heard = stt(base64.b64decode(body["audio"]), body.get("mime"))
        user_text, lang = heard["transcript"], heard["language_code"]
    else:
        user_text = (body.get("text") or "").strip()
        lang = body.get("language_code") or "hi-IN"
        if not user_text:
            raise ValueError("Say or type something first.")
        if body.get("detect_language", True):
            try:
                lang = client.text.identify_language(input=user_text).language_code or lang
            except Exception:
                pass
    reply_lang = lang if lang in TTS_LANGS else "hi-IN"
    lang_name = LANGUAGES.get(reply_lang, ("Hindi",))[0]
    persona = body.get("system_prompt") or "You are BhashaVoice, a warm and helpful voice assistant."
    system = (f"{persona}\nYou are speaking out loud. Reply in the user's language ({lang_name}), "
              "unless the user asks you to speak in another language: then reply only in that "
              "language, written in its native script. Keep it to 1-3 short sentences, "
              "plain text only: no markdown, lists or emojis.")
    messages = [{"role": "system", "content": system}]
    messages += [m for m in history if m.get("role") in ("user", "assistant")][-20:]
    messages.append({"role": "user", "content": user_text})
    r = client.chat.completions(model=CHAT_MODEL, messages=messages)
    reply = clean_for_speech(r.choices[0].message.content or "")
    try:  # speak the reply in whatever language it actually came out in
        detected = client.text.identify_language(input=reply[:500]).language_code
        if detected in TTS_LANGS:
            reply_lang = detected
    except Exception:
        pass
    audio = tts(reply, reply_lang, body.get("speaker", "shubh"))
    return {"user_text": user_text, "reply": reply, "language_code": reply_lang,
            "audio": b64(audio), "mime": "audio/mpeg"}


ROUTES = {"/api/tts": api_tts, "/api/clone": api_clone, "/api/savevoice": api_save_voice,
          "/api/deletevoice": api_delete_voice, "/api/stt": api_stt, "/api/dub": api_dub, "/api/agent": api_agent}


# ---------------------------------------------------------------- HTTP server
class Handler(BaseHTTPRequestHandler):
    def _send(self, status, payload, ctype="application/json", headers=None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self):
        path = self.path.split("?")[0].rstrip("/")
        return "/api/" + path.rsplit("/", 1)[-1] if path.startswith("/api/") else (path or "/")

    def do_GET(self):
        if self._route() == "/api/meta":
            return self._send(200, api_meta(None))
        if self._route() == "/api/myvoices":
            try:
                return self._send(200, api_my_voices(None))
            except Exception as e:
                return self._send(*self._error(e))
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        handler = ROUTES.get(self._route())
        if not handler:
            return self._send(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > 30 * 1024 * 1024:
                return self._send(413, {"error": "Request too large (max 30 MB)."})
            body = json.loads(self.rfile.read(length) or b"{}")
            self._send(200, handler(body))
        except ValueError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:  # surface Sarvam API errors to the UI
            self._send(*self._error(e))

    @staticmethod
    def _error(e):
        status = getattr(e, "status_code", 500) or 500
        detail = getattr(e, "body", None)
        if isinstance(detail, dict):
            err = detail.get("error") or {}
            reasons = err.get("failure_reasons") or []
            detail = " ".join([err.get("message") or ""] + reasons).strip() or json.dumps(detail)
        return (status if 400 <= status < 600 else 500, {"error": str(detail or e)})

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")


handler = Handler  # entry point name Vercel's Python runtime looks for
