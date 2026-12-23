"""BhashaVoice API — AI voice studio for Indian languages, powered by Sarvam AI.

"""

import base64
from datetime import datetime
import time
import tempfile
import contextvars
import inspect
import json
import os
import re
import typing
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx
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

# The backend package reads its settings from the environment, so import it after .env is loaded.
import sys  # noqa: E402
sys.path.insert(0, str(ROOT))
from backend import accounts, audiobook, billing, db, payments, referrals, wallet  # noqa: E402
from backend.billing import Bill, InsufficientCredits, price  # noqa: E402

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
    kwargs["with_timestamps"] = True  # always: the timestamps also give the billable duration
    r = client.speech_to_text.transcribe(**kwargs)
    out = {"transcript": r.transcript, "language_code": r.language_code,
           "language_probability": r.language_probability}
    ts = getattr(r, "timestamps", None)
    if ts and getattr(ts, "words", None):
        out["segments"] = [{"text": t, "start": s, "end": e} for t, s, e in
                           zip(ts.words, ts.start_time_seconds, ts.end_time_seconds)]
    out["seconds"] = _audio_seconds(out.get("segments"), audio_bytes)
    if not timestamps:
        out.pop("segments", None)
    return out


def _audio_seconds(segments, data):
    """Billable length of a clip: the last timestamp, else the WAV header, else a size estimate."""
    ends = [s["end"] for s in segments or [] if s.get("end")]
    if ends:
        return max(ends)
    if data[:4] == b"RIFF" and len(data) > 44:
        byte_rate = int.from_bytes(data[28:32], "little")
        if byte_rate:
            return (len(data) - 44) / byte_rate
    return min(30.0, len(data) / 4000)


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


# ================================================================ request context
CURRENT_USER = contextvars.ContextVar("user", default=None)
ACCOUNTS = accounts.ENABLED


def _user():
    return CURRENT_USER.get()


def _uid():
    user = CURRENT_USER.get()
    return user["id"] if user else None


# ================================================================ quick features (billed per request)
def api_audiobook_translate(body):
    """Translate each audiobook text segment into the user's selected narration language."""
    text = (body.get("text") or "").strip()
    source = (body.get("source_language_code") or "").strip()
    target = (body.get("target_language_code") or "").strip()
    if not text:
        raise ValueError("Text is empty.")
    if source not in TTS_LANGS:
        raise ValueError("Choose a supported book language.")
    if not target or target not in TTS_LANGS:
        raise ValueError("Choose a supported audiobook narration language.")
    if len(text) > 5000:
        raise ValueError("Translation segment is too long.")
    # Translation is charged only when the selected book and narration languages differ.
    if source == target:
        return {"translated_text": text, "source_language_code": source,
                "target_language_code": target, "credits_used": 0}
    with Bill(_uid(), "audiobook_translate_char", units=len(text)) as bill:
        translated = translate(text, source, target)
        if not translated or not translated.strip():
            raise RuntimeError("Translation returned empty text.")
    return {"translated_text": translated, "source_language_code": source,
            "target_language_code": target, "credits_used": bill.charged}


def api_tts(body):
    text = (body.get("text") or "").strip()
    if not text:
        raise ValueError("Text is empty.")
    if len(text) > TTS_MAX_CHARS:
        raise ValueError(f"Text is longer than {TTS_MAX_CHARS} characters.")
    with Bill(_uid(), "tts_char", len(text)) as bill:
        audio = tts(text, body.get("language_code", "hi-IN"), body.get("speaker", "shubh"),
                    float(body.get("pace", 1.0)), body.get("temperature"), float(body.get("pitch") or 0))
    return {"audio": b64(audio), "mime": "audio/mpeg", "chars": len(text), "credits_used": bill.charged}


def api_clone(body):
    """Instant voice cloning: a short reference recording (or a saved voice) + text -> speech."""
    text = (body.get("text") or "").strip()
    if not text:
        raise ValueError("Type the text the cloned voice should speak.")
    if len(text) > 1500:
        raise ValueError("Keep cloned-voice text under 1500 characters.")
    kwargs = dict(text=text, language_code=body.get("language_code", "hi-IN"),
                  output_audio_codec="mp3", pace=float(body.get("pace", 1.0)))
    if body.get("voice_id"):
        _check_voice(body["voice_id"])
        kwargs["voice_id"] = body["voice_id"]
    elif body.get("audio"):
        kwargs["ref_audio"] = _audio_file(body, "reference")
        if (body.get("ref_text") or "").strip():
            kwargs["ref_text"] = body["ref_text"].strip()
    else:
        raise ValueError("Record a reference voice or pick one of your saved voices.")
    with Bill(_uid(), "clone_char", len(text)) as bill:
        r = client.voice_cloning.convert(**kwargs)
    return {"audio": r.audio_b64, "mime": "audio/mpeg", "duration": r.audio_duration, "credits_used": bill.charged}


def _audio_file(body, stem):
    base_mime = (body.get("mime") or "audio/wav").split(";")[0].strip().lower()
    ext = CODEC_BY_MIME.get(base_mime, "wav")
    return (f"{stem}.{ext}", base64.b64decode(body["audio"]), base_mime)


def _sarvam_voices():
    out, offset = [], 0
    while True:
        page = client.voice_cloning.list_voices(limit=100, offset=offset).data.voices or []
        out += [v for v in page if v.status != "deleted"]
        if len(page) < 100:
            return out
        offset += 100


def _voice_json(v, name=None):
    return {"id": v.id, "name": name or re.sub(r" ~[0-9a-f]{8}$", "", v.name or ""), "language": v.language,
            "duration": v.sample_duration_seconds, "created_at": v.created_at.isoformat() if v.created_at else None}


def _owned_voices():
    """Saved voices of the signed-in user (all saved voices in single-user mode)."""
    live = _sarvam_voices()
    user = _user()
    if not user:
        return [_voice_json(v) for v in live]
    mine = {r["id"]: r["name"] for r in db.all_rows("SELECT id, name FROM voices WHERE user_id = %s", (user["id"],))}
    tag = f" ~{user['id'].hex[:8]}"
    for v in live:  # adopt voices saved before the database existed (their names carry the owner tag)
        if v.id not in mine and (v.name or "").endswith(tag):
            name = (v.name or "")[:-len(tag)]
            db.execute("INSERT INTO voices (id, user_id, name, language) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                       (v.id, user["id"], name, v.language))
            mine[v.id] = name
    return [_voice_json(v, mine[v.id]) for v in live if v.id in mine]


def api_my_voices(_):
    return {"voices": _owned_voices()}


def api_save_voice(body):
    name = re.sub(r"\s+", " ", (body.get("name") or "")).strip()[:48]
    if not name:
        raise ValueError("Give your voice a name.")
    if not body.get("audio"):
        raise ValueError("Record or upload at least 5 seconds of speech first.")
    user, lang = _user(), body.get("language_code", "hi-IN")
    tag = f" ~{user['id'].hex[:8]}" if user else ""
    with Bill(_uid(), "save_voice") as bill:
        r = client.voice_cloning.create_voice(file=_audio_file(body, "voice"), name=name + tag,
                                              language=lang, remove_background_noise=True)
    if user:
        db.execute("INSERT INTO voices (id, user_id, name, language) VALUES (%s, %s, %s, %s)",
                   (r.data.voice_id, user["id"], name, lang))
    return {"id": r.data.voice_id, "name": name, "language": lang, "credits_used": bill.charged}


def _check_voice(voice_id):
    user = _user()
    if user and not db.one("SELECT 1 FROM voices WHERE id = %s AND user_id = %s", (voice_id, user["id"])):
        if not any(v["id"] == voice_id for v in _owned_voices()):
            raise PermissionError("That voice is not in your My Voices.")


def api_delete_voice(body):
    if not body.get("id"):
        raise ValueError("Missing voice id.")
    _check_voice(body["id"])
    client.voice_cloning.delete_voice(body["id"])
    if _user():
        db.execute("DELETE FROM voices WHERE id = %s", (body["id"],))
    return {"deleted": body["id"]}


def api_stt(body):
    audio = base64.b64decode(body["audio"])
    with Bill(_uid(), "stt_second", 30, at_least=price("stt_second", 2)) as bill:  # clips are at most 30 s; settled to the real length below
        out = stt(audio, body.get("mime"), body.get("language_code", "unknown"),
                  body.get("mode", "transcribe"), bool(body.get("timestamps")))
        bill.settle(price("stt_second", out["seconds"]), units=round(out["seconds"], 2))
    out["credits_used"] = bill.charged
    return out


def api_dub(body):
    """Voice translation: speech (any Indian language) -> text -> translated text -> speech."""
    target = body.get("target_language_code", "en-IN")
    with Bill(_uid(), "dub_clip_second", amount=price("dub_clip_second", 30) + price("tts_char", 600),
              at_least=price("dub_clip_second", 2) + price("tts_char", 30)) as bill:
        heard = stt(base64.b64decode(body["audio"]), body.get("mime"), body.get("source_language_code", "unknown"))
        source = heard["language_code"] or "hi-IN"
        translated = translate(heard["transcript"], source, target)
        audio = tts(translated, target, body.get("speaker", "shubh"), float(body.get("pace", 1.0)))
        bill.settle(price("dub_clip_second", heard["seconds"]) + price("tts_char", len(translated)),
                    units=round(heard["seconds"], 2))
    return {"source_text": heard["transcript"], "source_language_code": source,
            "translated_text": translated, "target_language_code": target,
            "audio": b64(audio), "mime": "audio/mpeg", "credits_used": bill.charged}


def api_interpret(body):
    """Bhasha Bridge, one turn of a two-language conversation: hear who spoke (language A or B),
    translate into the other person's language and speak it in that speaker's voice."""
    lang_a, lang_b = body.get("lang_a"), body.get("lang_b")
    if lang_a not in TTS_LANGS or lang_b not in TTS_LANGS or lang_a == lang_b:
        raise ValueError("Pick two different languages.")
    with Bill(_uid(), "interpret_second", amount=price("interpret_second", 30) + price("tts_char", 600),
              at_least=price("interpret_second", 2) + price("tts_char", 30)) as bill:
        hint = body.get("side") if body.get("side") in ("a", "b") else None
        heard = stt(base64.b64decode(body["audio"]), body.get("mime"),
                    {"a": lang_a, "b": lang_b}[hint] if hint else "unknown")
        text = (heard["transcript"] or "").strip()
        spoken = heard["language_code"]
        # Tap-to-talk says who spoke. Otherwise whoever did not speak language B is taken to be
        # person A (covers Hinglish, accents, etc.).
        side = hint or ("b" if spoken == lang_b else "a")
        source, target = (lang_b, lang_a) if side == "b" else (lang_a, lang_b)
        if not text:
            bill.settle(price("interpret_second", heard["seconds"]), units=round(heard["seconds"], 2))
            return {"side": side, "source_text": "", "translated_text": "", "credits_used": bill.charged}
        translated = translate(text, spoken if spoken and spoken != target else source, target)
        voice = body.get("voice_b" if side == "b" else "voice_a") or ("ritu" if side == "b" else "shubh")
        audio = tts(translated, target, voice if VOICE_MODEL.get(voice) == "bulbul:v3" else "shubh")
        bill.settle(price("interpret_second", heard["seconds"]) + price("tts_char", len(translated)),
                    units=round(heard["seconds"], 2))
    return {"side": side, "source_text": text, "source_language_code": source, "translated_text": translated,
            "target_language_code": target, "audio": b64(audio), "mime": "audio/mpeg", "credits_used": bill.charged}


def api_agent(body):
    """One conversational turn: (voice or text) -> Sarvam LLM -> spoken reply."""
    history = body.get("history") or []
    speak = body.get("speak", True)
    estimate = (price("stt_second", 30) if body.get("audio") else 0) + price("agent_turn") + (price("tts_char", 600) if speak else 0)
    with Bill(_uid(), "agent_turn", amount=estimate,
              at_least=price("agent_turn") + (price("stt_second", 2) if body.get("audio") else 0)) as bill:
        seconds = 0
        if body.get("audio"):
            heard = stt(base64.b64decode(body["audio"]), body.get("mime"))
            user_text, lang, seconds = heard["transcript"], heard["language_code"], heard["seconds"]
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
        r = client.chat.completions(model=CHAT_MODEL, messages=messages, reasoning_effort="low")
        reply = clean_for_speech(r.choices[0].message.content or "")
        try:  # speak the reply in whatever language it actually came out in
            detected = client.text.identify_language(input=reply[:500]).language_code
            if detected in TTS_LANGS:
                reply_lang = detected
        except Exception:
            pass
        out = {"user_text": user_text, "reply": reply, "language_code": reply_lang}
        if speak:  # live-call mode asks for text only and fetches audio per sentence
            out.update(audio=b64(tts(reply, reply_lang, body.get("speaker", "shubh"))), mime="audio/mpeg")
        bill.settle((price("stt_second", seconds) if seconds else 0) + price("agent_turn")
                    + (price("tts_char", len(reply)) if speak else 0))
    out["credits_used"] = bill.charged
    return out


# ================================================================ storage
# Large files (long audio, videos) arrive in <=4 MB chunks because Vercel caps request
# bodies at 4.5 MB. Chunks are parked in Vercel Blob (or ./data locally) and then streamed
# in one go to Sarvam's upload URL. Account records live in the same store.
BLOB_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN", "")
BLOB_API = "https://vercel.com/api/blob"
DATA_DIR = ROOT / "data"
MAX_CHUNK = 4_400_000
MAX_UPLOAD = 300 * 1024 * 1024
_ID = re.compile(r"^[0-9a-f]{32}$")


class Store:
    def __init__(self):
        self.blob = bool(BLOB_TOKEN)
        if self.blob:
            self.store_id = BLOB_TOKEN.split("_")[3]
            self.base = f"https://{self.store_id.lower()}.public.blob.vercel-storage.com/"

    def _blob(self, method, path, **kw):
        headers = {"authorization": f"Bearer {BLOB_TOKEN}", "x-api-version": "13",
                   "x-vercel-blob-store-id": self.store_id, **kw.pop("headers", {})}
        r = httpx.request(method, BLOB_API + path, headers=headers, timeout=120, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"Storage error {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else {}

    def _local(self, key):
        path = (DATA_DIR / key).resolve()
        if not path.is_relative_to(DATA_DIR.resolve()):
            raise ValueError("Bad storage key.")
        return path

    def put(self, key, data, overwrite=False):
        if self.blob:
            j = self._blob("PUT", "/?" + urllib.parse.urlencode({"pathname": key}), content=data, headers={
                "x-vercel-blob-access": "public", "x-add-random-suffix": "0",
                "x-allow-overwrite": "1" if overwrite else "0",
                "x-content-type": "application/octet-stream", "x-content-length": str(len(data))})
            return j["url"]
        path = self._local(key)
        if path.exists() and not overwrite:
            raise FileExistsError(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return "local:" + key

    def get(self, key):
        """Small records only. Returns bytes or None."""
        if self.blob:
            r = httpx.get(self.base + key, timeout=30)
            return r.content if r.status_code == 200 else None
        path = self._local(key)
        return path.read_bytes() if path.exists() else None

    def check_ref(self, ref, upload_id):
        prefix = f"uploads/{upload_id}/"
        ok = (ref.lower().startswith((self.base + prefix).lower()) if self.blob
              else ref.startswith("local:" + prefix))
        if not ok or not re.fullmatch(r"\d{1,4}", ref.rsplit("/", 1)[-1]):
            raise ValueError("Upload is incomplete or invalid. Please upload the file again.")

    def size(self, ref):
        if self.blob:
            r = httpx.head(ref, timeout=30)
            r.raise_for_status()
            return int(r.headers["content-length"])
        return self._local(ref[6:]).stat().st_size

    def iter(self, ref):
        if self.blob:
            with httpx.stream("GET", ref, timeout=120) as r:
                r.raise_for_status()
                yield from r.iter_bytes(1 << 20)
        else:
            with open(self._local(ref[6:]), "rb") as f:
                while chunk := f.read(1 << 20):
                    yield chunk

    def cleanup(self, prefix, max_age_seconds):
        """Delete files under `prefix` older than max_age_seconds (abandoned uploads). Returns the count."""
        cutoff, old = time.time() - max_age_seconds, []
        if self.blob:
            cursor = None
            while True:
                q = {"prefix": prefix, "limit": "1000", **({"cursor": cursor} if cursor else {})}
                page = self._blob("GET", "/?" + urllib.parse.urlencode(q))
                for b in page.get("blobs") or []:
                    if datetime.fromisoformat(b["uploadedAt"].replace("Z", "+00:00")).timestamp() < cutoff:
                        old.append(b["url"])
                if not page.get("hasMore"):
                    break
                cursor = page.get("cursor")
        elif (DATA_DIR / prefix).exists():
            old = ["local:" + str(f.relative_to(DATA_DIR)) for f in (DATA_DIR / prefix).rglob("*")
                   if f.is_file() and f.stat().st_mtime < cutoff]
        for i in range(0, len(old), 100):
            self.delete(old[i:i + 100])
        return len(old)

    def delete(self, refs):
        try:
            if self.blob:
                self._blob("POST", "/delete", json={"urls": refs}, headers={"content-type": "application/json"})
            else:
                for ref in refs:
                    self._local(ref[6:]).unlink(missing_ok=True)
        except Exception as e:  # cleanup is best-effort
            print("cleanup failed:", e)


STORE = Store()


def api_upload(query, data):
    """One chunk of a large file. Query: u=<upload id or empty>, i=<chunk index>."""
    upload_id = query.get("u") or uuid.uuid4().hex
    index = int(query.get("i", "0"))
    if not _ID.match(upload_id) or not 0 <= index < MAX_UPLOAD // 1_000_000:
        raise ValueError("Bad upload request.")
    if not data or len(data) > MAX_CHUNK:
        raise ValueError("Chunks must be between 1 byte and 4.4 MB.")
    return {"u": upload_id, "i": index, "ref": STORE.put(f"uploads/{upload_id}/{index}", data, overwrite=True)}


def _upload_refs(body):
    upload_id, refs = body.get("upload_id") or "", body.get("refs") or []
    if not _ID.match(upload_id) or not refs:
        raise ValueError("Upload the file first.")
    for ref in refs:
        STORE.check_ref(ref, upload_id)
    return refs


def api_audiobook_extract(body):
    """Extract a supported document from temporary upload chunks; never retain the source."""
    refs = _upload_refs(body)
    filename = (body.get("filename") or "").strip()
    try:
        chunks, total = [], 0
        for ref in refs:
            for chunk in STORE.iter(ref):
                total += len(chunk)
                if total > audiobook.MAX_DOCUMENT_BYTES:
                    raise ValueError("Documents can be at most 25 MB.")
                chunks.append(chunk)
        data = b"".join(chunks)
        return audiobook.extract_document(data, filename)
    finally:
        STORE.delete(refs)


def _push_to(url, refs, content_type=None):
    """Upload stored chunks to Sarvam's signed URL without relying on HEAD metadata.

    Vercel Blob HEAD responses may omit Content-Length. Spool the chunks to a
    temporary file so we know the exact byte count before the Azure Blob PUT.
    SpooledTemporaryFile keeps small videos in memory and rolls larger ones to
    disk, avoiding a full 300 MB in-memory allocation.
    """
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as media:
        total = 0
        for ref in refs:
            for chunk in STORE.iter(ref):
                total += len(chunk)
                if total > MAX_UPLOAD:
                    raise ValueError("Files can be at most 300 MB.")
                media.write(chunk)
        if total == 0:
            raise ValueError("The uploaded video is empty. Please upload it again.")
        media.seek(0)

        headers = {"Content-Length": str(total), "x-ms-blob-type": "BlockBlob"}
        if content_type:
            headers["Content-Type"] = content_type

        response = httpx.put(
            url, content=media, headers=headers,
            timeout=httpx.Timeout(280, connect=30),
        )
        if response.status_code >= 300:
            detail = response.text[:500]
            raise RuntimeError(f"Upload to Sarvam failed ({response.status_code}): {detail}")
        print(f"Sarvam media upload complete: {total} bytes (HTTP {response.status_code}).")


def _safe_name(name, fallback, exts):
    stem, _, ext = (name or "").rpartition(".")
    ext = ext.lower() if ext.lower() in exts else exts[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem or fallback).strip("-")[:40] or fallback
    return f"{stem}.{ext}"


# ================================================================ background jobs (credits held, then settled)
AUDIO_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/x-m4a", "aac": "audio/aac",
               "ogg": "audio/ogg", "opus": "audio/opus", "flac": "audio/flac", "webm": "audio/webm",
               "mp4": "audio/mp4", "amr": "audio/amr", "wma": "audio/x-ms-wma", "aiff": "audio/aiff"}
AUDIO_EXTS = list(AUDIO_TYPES)
MAX_SECONDS = 6 * 3600


def _client_seconds(body, refs):
    """Length the browser measured; if unavailable, estimate without relying on Blob HEAD headers.

    Vercel Blob HEAD responses may omit Content-Length, so STORE.size() is not reliable
    for uploaded media. Count bytes from the streamed objects instead.
    """
    try:
        seconds = float(body.get("duration_sec") or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        total_bytes = sum(len(chunk) for ref in refs for chunk in STORE.iter(ref))
        seconds = total_bytes / 16000  # conservative ~128 kbps estimate
    return max(1.0, min(seconds, MAX_SECONDS))


def _precheck(amount):
    user = _user()
    if user and user["credits"] < amount:
        raise InsufficientCredits(amount, user["credits"])


def _own_job(job_id, kind):
    user = _user()
    if not user:
        return None
    job = db.one("SELECT * FROM jobs WHERE id = %s", (job_id,))
    if not job or job["user_id"] != user["id"] or job["kind"] != kind:
        raise PermissionError("That job does not belong to your account.")
    return job


def _run_job(kind, job_id, name, detail, amount, params, upload):
    """Hold credits for a new Sarvam job, then upload + start it; refund if that fails."""
    if _uid():
        billing.hold_job(_uid(), job_id, kind, name, detail, amount, params)
    try:
        upload()
    except Exception:
        if _uid():
            billing.finish_job(job_id, ok=False)
        raise


def api_longstt(body):
    refs = _upload_refs(body)
    name = _safe_name(body.get("filename"), "audio", AUDIO_EXTS)
    seconds = _client_seconds(body, refs)
    hold = price("stt_second", seconds)
    params = {"model": STT_MODEL, "mode": body.get("mode") or "transcribe",
              "language_code": body.get("language_code") or "unknown", "with_timestamps": True}
    if body.get("diarization"):
        params["with_diarization"] = True
        if int(body.get("num_speakers") or 0) > 0:
            params["num_speakers"] = int(body["num_speakers"])
    try:
        _precheck(hold)
        job = client.speech_to_text_job.initialise(job_parameters=params)

        def upload():
            url = client.speech_to_text_job.get_upload_links(job_id=job.job_id, files=[name]).upload_urls[name].file_url
            _push_to(url, refs, AUDIO_TYPES[name.rsplit(".", 1)[1]])
            client.speech_to_text_job.start(job.job_id)
        _run_job("stt", job.job_id, body.get("filename") or name, f"{round(seconds / 60, 1)} min", hold, params, upload)
    finally:
        STORE.delete(refs)
    return {"job_id": job.job_id, "filename": name, "credits_held": hold if _uid() else 0}


def api_longstt_status(query):
    job_id = query.get("job", "")
    if not re.fullmatch(r"[0-9]{8}_[0-9a-f-]{36}", job_id):
        raise ValueError("Bad job id.")
    job = _own_job(job_id, "stt")
    st = client.speech_to_text_job.get_status(job_id)
    out = {"state": st.job_state, "error": st.error_message or None}
    if st.job_state == "Failed" or (st.job_state == "Completed" and not st.successful_files_count):
        details = [d.error_message for d in st.job_details or [] if d.error_message]
        out.update(state="Failed", error=(details or [st.error_message or "Transcription failed."])[0])
        if job:
            billing.finish_job(job_id, ok=False)
    elif st.job_state == "Completed":
        files = [o.file_name for d in st.job_details or [] for o in d.outputs or []]
        links = client.speech_to_text_job.get_download_links(job_id=job_id, files=files).download_urls
        transcript, segments, speakers, lang = [], [], [], None
        for f in files:
            j = httpx.get(links[f].file_url, timeout=60).json()
            transcript.append(j.get("transcript") or "")
            lang = lang or j.get("language_code")
            ts = j.get("timestamps") or {}
            segments += [{"text": t, "start": a, "end": b} for t, a, b in
                         zip(ts.get("words") or [], ts.get("start_time_seconds") or [], ts.get("end_time_seconds") or [])]
            speakers += [{"speaker": e.get("speaker_id"), "text": e.get("transcript"),
                          "start": e.get("start_time_seconds"), "end": e.get("end_time_seconds")}
                         for e in ((j.get("diarized_transcript") or {}).get("entries") or [])]
        seconds = max([s["end"] or 0 for s in segments + speakers] or [0])
        out.update(transcript=" ".join(transcript).strip(), segments=segments, speakers=speakers,
                   language_code=lang, seconds=seconds)
        if job:
            billing.finish_job(job_id, ok=True, actual_amount=price("stt_second", max(seconds, 1)), units=round(seconds, 2))
    return out


# ---------------------------------------------------------------- video dubbing
DUB_API = "https://api.sarvam.ai/dubbing/"
DUB_TARGETS = ["hi-IN", "en-IN", "bn-IN", "ta-IN", "te-IN", "mr-IN", "gu-IN", "kn-IN", "ml-IN", "pa-IN", "or-IN", "as-IN"]
DUB_SOURCES = DUB_TARGETS + ["auto", "kok-IN", "ne-IN", "ur-IN", "ar-SA", "zh-CN", "fr-FR", "de-DE", "es-ES",
                             "it-IT", "ja-JP", "ko-KR", "pt-BR", "ru-RU", "id-ID", "tr-TR", "vi-VN", "nl-NL", "pl-PL"]


def _dub_call(method, path):
    # Called directly: the SDK cannot parse the current /start response.
    r = httpx.request(method, DUB_API + path, headers={"api-subscription-key": os.environ["SARVAM_API_KEY"]}, timeout=60)
    j = r.json() if r.content else {}
    if r.status_code >= 400:
        msg = j.get("message") or (j.get("error") or {}).get("message") if isinstance(j, dict) else None
        err = RuntimeError(msg or f"Dubbing service error ({r.status_code}).")
        err.status_code = r.status_code
        raise err
    return j.get("data") or {}


def api_dubjob(body):
    refs = _upload_refs(body)
    to_dub = lambda c: "or-IN" if c == "od-IN" else c
    targets = list(dict.fromkeys(to_dub(t) for t in body.get("target_language_codes") or [] if to_dub(t) in DUB_TARGETS))[:5]
    source = to_dub(body.get("source_language_code") or "auto")
    if not targets:
        raise ValueError("Pick at least one language to dub into.")
    if source not in DUB_SOURCES:
        source = "auto"
    name = _safe_name(body.get("filename"), "video", ["mp4"])
    seconds = _client_seconds(body, refs)
    hold = price("video_dub_second", seconds * len(targets))
    # Video dubbing must preserve the source speakers automatically. Never fall
    # back to a generic selectable TTS voice for this workflow.
    kwargs = dict(source_language_code=source, target_language_codes=targets,
                  export_options=["video", "audio", "srt"], job_name=name[:-4],
                  voice_cloning=True)
    if int(body.get("num_speakers") or 0) > 0:
        kwargs["num_speakers"] = int(body["num_speakers"])
    try:
        _precheck(hold)
        job = client.dubbing.create(**kwargs).data

        def upload():
            _push_to(job.upload_url, refs, "video/mp4")
            _dub_call("POST", f"jobs/{job.job_id}/start")
        _run_job("dub", job.job_id, body.get("filename") or name, ", ".join(targets), hold,
                 {**kwargs, "seconds": seconds}, upload)
    finally:
        STORE.delete(refs)
    return {"job_id": job.job_id, "targets": targets, "credits_held": hold if _uid() else 0}


def api_dubjob_status(query):
    job_id = query.get("job", "")
    if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
        raise ValueError("Bad job id.")
    job = _own_job(job_id, "dub")
    live = _dub_call("GET", f"jobs/{job_id}/live-status")
    exports, durations = {}, []
    for e in live.get("exports") or []:
        exports.setdefault(e["target_language"], {"status": e.get("status")})["video"] = e.get("dubbed_video_url")
        if e.get("duration"):
            durations.append(float(e["duration"]))
    failed = live.get("status") == "failed" or bool(live.get("error_message"))
    if live.get("status") == "completed":
        for e in _dub_call("GET", f"jobs/{job_id}/export-status").get("exports") or []:
            slot = exports.setdefault(e["target_language"], {})
            if e.get("status") == "completed" and e.get("download_url"):
                slot[e["export_type"]] = e["download_url"]
    if job and (failed or live.get("status") == "completed"):
        if failed:
            billing.finish_job(job_id, ok=False)
        elif durations:
            n = max(1, len(exports))
            billing.finish_job(job_id, ok=True, actual_amount=price("video_dub_second", max(durations) * n),
                               units=round(max(durations) * n, 2))
        elif exports and all(v.get("video") for v in exports.values()):
            billing.finish_job(job_id, ok=True)  # no duration reported: keep the reserved amount
    return {"status": live.get("status"), "progress": live.get("progress") or 0,
            "step": live.get("current_step_label"), "error": live.get("error_message"), "exports": exports}



def api_creator_insights(body):
    """Turn a completed podcast transcript into a structured creator content pack."""
    transcript = (body.get("transcript") or "").strip()
    if not transcript:
        raise ValueError("A transcript is required.")
    if len(transcript) > 20000:
        raise ValueError("Keep the transcript under 20,000 characters for this analysis.")
    language = (body.get("language") or "the language of the transcript").strip()[:80]
    prompt = (
        "Analyze this podcast transcript and return ONLY valid JSON with keys: "
        "title (string), summary (string), key_moments (array of objects with start_seconds (number), "
        "end_seconds (number), title (string), reason (string)), captions (array of 5 concise social captions), "
        "show_notes (string), and hashtags (array of strings). "
        "Use only moments whose timestamps can be reasonably inferred from the supplied word timestamps. "
        "If exact timestamps are unavailable, use conservative estimates and explain that they are estimates. "
        "Do not invent facts or quotes. Keep captions suitable for Instagram/YouTube. "
        f"Write the output in {language}.\n\nTRANSCRIPT:\n{transcript}"
    )
    with Bill(_uid(), "creator_analysis") as bill:
        result = client.chat.completions(
            model=CHAT_MODEL,
            messages=[{"role": "system", "content": "You are a precise podcast editor and content strategist. Return valid JSON only."},
                      {"role": "user", "content": prompt}],
            reasoning_effort="low",
        )
        raw = (result.choices[0].message.content or "").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError("The content analysis returned an invalid response. Please try again.")
    if not isinstance(data, dict):
        raise RuntimeError("The content analysis returned an unexpected response.")
    data["credits_used"] = bill.charged
    return data

def api_jobs(query):
    user = _user()
    if not user:
        return {"jobs": None}  # single-user mode: the browser keeps its own list
    rows = db.all_rows("SELECT id, name, detail, status, credits_charged, created_at FROM jobs "
                       "WHERE user_id = %s AND kind = %s AND NOT hidden ORDER BY created_at DESC LIMIT 30",
                       (user["id"], query.get("kind", "stt")))
    return {"jobs": [{"id": r["id"], "name": r["name"], "detail": r["detail"], "status": r["status"],
                      "credits": r["credits_charged"], "at": int(r["created_at"].timestamp() * 1000)} for r in rows]}


def api_hide_job(body):
    if _user():
        db.execute("UPDATE jobs SET hidden = true WHERE id = %s AND user_id = %s", (body.get("id"), _uid()))
    return {"ok": True}


# ================================================================ accounts, credits, admin
def _legacy_user(email):
    """Accounts created before the database lived in Blob storage under an HMAC of the email."""
    key = hmac_hex(email)
    raw = STORE.get(f"users/{key}.json")
    return json.loads(raw) if raw else None


def hmac_hex(email):
    import hmac as _h
    return _h.new(accounts.SESSION_SECRET.encode(), email.lower().encode(), "sha256").hexdigest()[:32]


def api_signup(body):
    return accounts.begin_signup(body, CLIENT_IP.get())


def api_signup_verify(body):
    user = accounts.verify_signup(body, CLIENT_IP.get())
    user["credits"] = billing.refill_if_due(user["id"])
    return ({"user": accounts.public(user)}, accounts.session_cookie(user))


def api_signup_resend(body):
    return accounts.resend_signup_code(body, CLIENT_IP.get())


def api_login(body):
    user = accounts.login(body, CLIENT_IP.get(), _legacy_user)
    user["credits"] = billing.refill_if_due(user["id"])
    return ({"user": accounts.public(user)}, accounts.session_cookie(user))


def api_google(body):
    user = accounts.google_login(body, CLIENT_IP.get())
    user["credits"] = billing.refill_if_due(user["id"])
    return ({"user": accounts.public(user), "new": bool(user.get("new"))}, accounts.session_cookie(user))


def api_referral(_):
    return referrals.summary(_signed_in()["id"])


def api_refinfo(query):
    return {"inviter": referrals.inviter(query.get("code")) if db.ENABLED else None}


def api_logout(body):
    if body.get("everywhere") and _user():
        accounts.sign_out_everywhere(_uid())
    return ({"ok": True}, accounts.session_cookie(None))


def api_delete_account(body):
    """Right to erasure: removes the user's saved voices from Sarvam, then every row we keep about them."""
    user = _user()
    if not user:
        raise ValueError("Accounts are not enabled.")
    accounts.verify_password(user["id"], body.get("password"))
    for row in db.all_rows("SELECT id FROM voices WHERE user_id = %s", (user["id"],)):
        try:
            client.voice_cloning.delete_voice(row["id"])
        except Exception as e:  # already gone on Sarvam's side
            print("delete account: voice", row["id"], repr(e)[:120])
    accounts.delete_user(user["id"])
    return ({"deleted": True}, accounts.session_cookie(None))


def _pricing():
    return {"prices": billing.PRICES, "plans": billing.PLANS, "packs": billing.PACKS, "payg": billing.PAYG,
            "period_days": billing.PERIOD.days,
            "payments": {"enabled": payments.ENABLED, "upi_name": payments.UPI_NAME if payments.ENABLED else None}}


# ---------------------------------------------------------------- UPI payments
def _signed_in():
    user = _user()
    if not user:
        raise ValueError("Sign in to buy credits.")
    return user


def api_pay_create(body):
    item = body.get("item")
    return payments.create(_signed_in(), body.get("kind"), str(item) if item is not None else "")


def api_pay_show(query):
    return payments.show(_signed_in(), query.get("id"))


def api_pay_submit(body):
    return payments.submit(_signed_in(), body.get("id"), body.get("utr"))


def api_pay_cancel(body):
    payments.cancel(_signed_in(), body.get("id"))
    return {"ok": True}


def api_payments(_):
    return {"payments": payments.list_for(_signed_in())}


def api_admin_payments(query):
    _admin()
    return {"payments": payments.admin_list(query.get("status") or "submitted"),
            "waiting": db.one("SELECT count(*) AS n FROM payments WHERE status = 'submitted'")["n"],
            "wallet_alert": wallet.alert()}


def api_admin_payment(body):
    _admin()
    if body.get("action") not in ("approve", "reject"):
        raise ValueError("Choose approve or reject.")
    return {"status": payments.decide(_user(), body.get("id"), body["action"] == "approve", body.get("note"))}


def api_me(_):
    return {"accounts": ACCOUNTS, "database": db.ENABLED, "signup_code": bool(accounts.SIGNUP_CODE),
            "google_client_id": accounts.GOOGLE_CLIENT_ID or None,
            "user": accounts.public(_user()), **_pricing()}


KIND_LABEL = {"grant": "Credits added", "usage": "Used", "refund": "Refund", "adjust": "Adjusted to actual use",
              "admin": "Added by admin", "purchase": "Purchase", "referral": "Referral bonus"}


def api_usage(query):
    user = _user()
    if not user:
        return {"user": None, **_pricing(), "ledger": []}
    rows = db.all_rows("SELECT delta, balance_after, kind, feature, units, note, created_at FROM credit_ledger "
                       "WHERE user_id = %s ORDER BY id DESC LIMIT %s", (user["id"], min(int(query.get("limit", 100)), 500)))
    used = db.one("SELECT coalesce(-sum(delta), 0) AS used FROM credit_ledger WHERE user_id = %s "
                  "AND kind IN ('usage','adjust','refund') AND created_at > %s", (user["id"], user["period_start"]))
    return {"user": accounts.public(user), "used_this_period": int(used["used"]), **_pricing(),
            "has_paid": payments.has_paid(user["id"]) if payments.ENABLED else False,
            "ledger": [{"delta": r["delta"], "balance": r["balance_after"], "kind": KIND_LABEL.get(r["kind"], r["kind"]),
                        "feature": (billing.PRICES.get(r["feature"]) or {}).get("label") or
                                   {"stt_job": "Long audio transcription", "dub_job": "Video dubbing"}.get(r["feature"], r["feature"]),
                        "units": float(r["units"]) if r["units"] is not None else None, "note": r["note"],
                        "at": int(r["created_at"].timestamp() * 1000)} for r in rows]}


def _admin():
    user = _user()
    if not user or not user["is_admin"]:
        raise PermissionError("Admins only.")
    return user


def api_admin_users(query):
    _admin()
    return {"users": [{"id": str(u["id"]), "email": u["email"], "name": u["name"], "plan": u["plan"],
                       "credits": u["credits"], "used": int(u["used_this_period"]), "is_admin": u["is_admin"],
                       "disabled": u["disabled"], "created_at": int(u["created_at"].timestamp() * 1000),
                       "last_login_at": int(u["last_login_at"].timestamp() * 1000) if u["last_login_at"] else None}
                      for u in accounts.admin_users(query.get("q", ""))]}


def api_admin_delete_user(body):
    _admin()
    try:
        target = uuid.UUID(body.get("user_id") or "")
    except ValueError:
        raise ValueError("Bad user id.")
    if target == _uid():
        raise PermissionError("You can't delete your own admin account.")
    target_row = db.one("SELECT is_admin FROM users WHERE id = %s", (target,))
    if not target_row:
        raise ValueError("User not found.")
    if target_row["is_admin"]:
        raise PermissionError("Admin accounts cannot be deleted from this panel.")
    rows = db.all_rows("SELECT id FROM voices WHERE user_id = %s", (target,))
    for row in rows:
        try:
            client.voice_cloning.delete_voice(row["id"])
        except Exception as e:
            print("admin delete user: voice", row["id"], repr(e)[:120])
    deleted = accounts.admin_delete_user(target)
    if not deleted:
        raise ValueError("User not found.")
    return {"deleted": True}


def api_admin_update(body):
    _admin()
    try:
        target = uuid.UUID(body.get("user_id") or "")
    except ValueError:
        raise ValueError("Bad user id.")
    if body.get("credits"):
        amount = int(body["credits"])
        if not -10_000_000 <= amount <= 10_000_000:
            raise ValueError("That amount is out of range.")
        billing.change(target, amount, "admin", note=(body.get("note") or "Admin adjustment")[:200], guard=False)
    if body.get("plan"):
        accounts.admin_set_plan(target, body["plan"])
    if "disabled" in body:
        accounts.admin_set_disabled(target, bool(body["disabled"]))
    return {"ok": True}


def api_health(_):
    """Round-trips a tiny file through storage and pings the database."""
    out = {"storage": "vercel-blob" if STORE.blob else "local", "accounts": ACCOUNTS, "database": db.ENABLED}
    key, data = f"health/{uuid.uuid4().hex}", b"ok"
    try:
        ref = STORE.put(key, data)
        out["storage_ok"] = STORE.get(key) == data and STORE.size(ref) == 2
        STORE.delete([ref])
    except Exception as e:
        out.update(storage_ok=False, storage_error=str(e)[:200])
    if db.ENABLED:
        try:
            t = time.time()
            db.one("SELECT 1")
            out.update(database_ok=True, database_ms=round((time.time() - t) * 1000))
        except Exception as e:
            out.update(database_ok=False, database_error=type(e).__name__)
    out["ok"] = out["storage_ok"] and out.get("database_ok", not ACCOUNTS)
    return out


# ================================================================ maintenance (Vercel Cron, daily)
CRON_SECRET = os.environ.get("CRON_SECRET", "")
AUTH_HEADER = contextvars.ContextVar("authorization", default="")
STALE_JOB_DAYS = 3


def api_admin_stats(_):
    """Headline numbers for the Admin page, counted in Indian time (IST)."""
    _admin()
    ist = "(now() AT TIME ZONE 'Asia/Kolkata')::date"
    u = db.one(f"""SELECT count(*) AS total,
        count(*) FILTER (WHERE (created_at AT TIME ZONE 'Asia/Kolkata')::date = {ist}) AS today,
        count(*) FILTER (WHERE created_at > now() - interval '7 days') AS week,
        count(*) FILTER (WHERE created_at > now() - interval '30 days') AS month
        FROM users WHERE NOT is_admin""")
    active = db.one("""SELECT count(DISTINCT l.user_id) FILTER (WHERE l.created_at > now() - interval '1 day') AS day,
        count(DISTINCT l.user_id) AS week FROM credit_ledger l JOIN users u ON u.id = l.user_id
        WHERE l.kind = 'usage' AND l.created_at > now() - interval '7 days' AND NOT u.is_admin""")
    pay = db.one("""SELECT count(DISTINCT user_id) AS customers, COALESCE(SUM(amount_inr), 0) AS revenue,
        COALESCE(SUM(amount_inr) FILTER (WHERE decided_at > now() - interval '30 days'), 0) AS revenue_30d
        FROM payments WHERE status = 'approved'""")
    days = db.all_rows(f"""SELECT d::date AS day, count(u.id) AS n
        FROM generate_series({ist} - 13, {ist}, interval '1 day') d
        LEFT JOIN users u ON (u.created_at AT TIME ZONE 'Asia/Kolkata')::date = d::date AND NOT u.is_admin
        GROUP BY d ORDER BY d""")
    return {"users": {k: int(u[k]) for k in ("total", "today", "week", "month")},
            "active": {"day": int(active["day"]), "week": int(active["week"])},
            "customers": int(pay["customers"]), "revenue": float(pay["revenue"]), "revenue_30d": float(pay["revenue_30d"]),
            "signups": [{"day": r["day"].isoformat(), "n": int(r["n"])} for r in days]}


def api_admin_wallet(_):
    _admin()
    return wallet.status()


def api_admin_wallet_record(body):
    return wallet.record(_admin(), body.get("kind"), body.get("amount"), body.get("note") or "")


def api_cron(_):
    """Clean up abandoned uploads and old throttle rows, and settle background jobs nobody reopened.
    Allowed for Vercel Cron (Authorization: Bearer CRON_SECRET) or a signed-in admin."""
    import hmac as _hmac
    by_cron = bool(CRON_SECRET) and _hmac.compare_digest(AUTH_HEADER.get(), f"Bearer {CRON_SECRET}")
    if not by_cron and not (_user() and _user()["is_admin"]):
        raise PermissionError("Not allowed.")
    out = {"uploads_deleted": STORE.cleanup("uploads/", 3600), "health_files_deleted": STORE.cleanup("health/", 600)}
    if not db.ENABLED:
        return out
    out["auth_attempts_deleted"] = db.execute("DELETE FROM auth_attempts WHERE created_at < now() - interval '1 day'")
    out["rate_limits_deleted"] = db.execute("DELETE FROM rate_limits WHERE window_start < now() - interval '1 day'")
    settled = expired = errors = 0
    jobs = db.all_rows(f"""SELECT j.id AS job_id, j.kind, j.created_at < now() - interval '{STALE_JOB_DAYS} days' AS stale,
                                  {", ".join("u." + c.strip() for c in accounts.USER_COLS.split(","))}
                           FROM jobs j JOIN users u ON u.id = j.user_id
                           WHERE j.status = 'running' AND j.created_at < now() - interval '2 minutes'
                           ORDER BY j.created_at LIMIT 50""")
    for row in jobs:
        token = CURRENT_USER.set(row)  # check the job as its owner, which settles it if Sarvam is done
        try:
            (api_longstt_status if row["kind"] == "stt" else api_dubjob_status)({"job": row["job_id"]})
        except Exception as e:
            errors += 1
            print("cron: job check failed", row["job_id"], repr(e)[:200])
        finally:
            CURRENT_USER.reset(token)
        if db.one("SELECT status FROM jobs WHERE id = %s", (row["job_id"],))["status"] != "running":
            settled += 1
        elif row["stale"]:
            billing.finish_job(row["job_id"], ok=False)  # never finished: give the credits back
            expired += 1
    out.update(jobs_checked=len(jobs), jobs_settled=settled, jobs_expired_and_refunded=expired, job_errors=errors)
    return out


# ================================================================ routing
CLIENT_IP = contextvars.ContextVar("ip", default="")
AI_ROUTES = {"/api/creator-insights", "/api/tts", "/api/clone", "/api/savevoice", "/api/longstt", "/api/dubjob",
             "/api/stt", "/api/dub", "/api/agent", "/api/interpret"}
PUBLIC_ROUTES = {"/api/meta", "/api/me", "/api/health", "/api/signup", "/api/signupverify", "/api/signupresend", "/api/login", "/api/google", "/api/logout",
                 "/api/cron", "/api/refinfo"}
ROUTES = {"/api/audiobook-translate": api_audiobook_translate, "/api/tts": api_tts, "/api/clone": api_clone, "/api/savevoice": api_save_voice,
          "/api/deletevoice": api_delete_voice, "/api/longstt": api_longstt, "/api/dubjob": api_dubjob,
          "/api/signup": api_signup, "/api/signupverify": api_signup_verify, "/api/signupresend": api_signup_resend,
          "/api/login": api_login, "/api/google": api_google, "/api/logout": api_logout,
          "/api/stt": api_stt, "/api/dub": api_dub, "/api/agent": api_agent, "/api/interpret": api_interpret, "/api/audiobook-extract": api_audiobook_extract, "/api/hidejob": api_hide_job,
          "/api/creator-insights": api_creator_insights, "/api/adminupdate": api_admin_update,
          "/api/adminuserdelete": api_admin_delete_user, "/api/deleteaccount": api_delete_account,
          "/api/paycreate": api_pay_create, "/api/paysubmit": api_pay_submit, "/api/paycancel": api_pay_cancel,
          "/api/adminpayment": api_admin_payment, "/api/adminwallet": api_admin_wallet_record}
GET_ROUTES = {"/api/meta": api_meta, "/api/health": api_health, "/api/myvoices": api_my_voices, "/api/me": api_me,
              "/api/longsttstatus": api_longstt_status, "/api/dubjobstatus": api_dubjob_status,
              "/api/jobs": api_jobs, "/api/usage": api_usage, "/api/adminusers": api_admin_users, "/api/cron": api_cron,
              "/api/payment": api_pay_show, "/api/payments": api_payments, "/api/adminpayments": api_admin_payments,
              "/api/sarvamwallet": api_admin_wallet, "/api/adminstats": api_admin_stats,
              "/api/referral": api_referral, "/api/refinfo": api_refinfo}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, payload, ctype="application/json", headers=None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if ctype == "application/json":
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):  # the browser left before the reply arrived
            pass

    def _route(self):
        path = self.path.split("?")[0].rstrip("/")
        return "/api/" + path.rsplit("/", 1)[-1] if path.startswith("/api/") else (path or "/")

    def _query(self):
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

    def _ip(self):
        fwd = self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP") or ""
        return fwd.split(",")[0].strip() or self.client_address[0]

    def _run(self, fn, arg, method):
        route = self._route()
        ip_token, user_token = CLIENT_IP.set(self._ip()), CURRENT_USER.set(None)
        auth_token = AUTH_HEADER.set(self.headers.get("Authorization") or "")
        try:
            if ACCOUNTS and not db.ENABLED and route not in ("/api/meta", "/api/me", "/api/health"):
                return self._send(503, {"error": "The database is not connected yet. Add DATABASE_URL (Neon) and redeploy."})
            user = accounts.current_user(self.headers.get("Cookie")) if ACCOUNTS else None
            CURRENT_USER.set(user)
            if ACCOUNTS and route not in PUBLIC_ROUTES and not user:
                return self._send(401, {"error": "Please sign in to continue.", "auth": True})
            if user and method == "POST":
                limit = (900, "up") if route == "/api/upload" else (120, "rq")
                if not accounts.allow(f"{limit[1]}:{user['id']}", limit[0], 60):
                    return self._send(429, {"error": "Too many requests. Please slow down for a minute."})
            if (user and method == "POST" and route in AI_ROUTES and user["plan"] == "free"
                    and not user.get("is_admin") and wallet.free_paused() and not payments.has_paid(user["id"])):
                return self._send(503, {"error": "Free trial usage is paused right now because of high demand. "
                                                 "Add money (from ₹10) or pick a plan on the Billing page to keep going."})
            result = fn(arg() if callable(arg) else arg)
            payload, headers = result if isinstance(result, tuple) else (result, {})
            headers = dict(headers or {})
            if user:
                bal = db.one("SELECT credits FROM users WHERE id = %s", (user["id"],))
                if bal:
                    headers["X-Credits"] = str(bal["credits"])
            self._send(200, payload, headers=headers)
        except InsufficientCredits as e:
            self._send(402, {"error": str(e), "credits": True, "needed": e.needed, "balance": e.balance})
        except accounts.AuthError as e:
            self._send(400, {"error": str(e)})
        except (ValueError, PermissionError) as e:
            self._send(403 if isinstance(e, PermissionError) else 400, {"error": str(e)})
        except Exception as e:  # surface Sarvam API errors to the UI
            self._send(*self._error(e))
        finally:
            CURRENT_USER.reset(user_token)
            CLIENT_IP.reset(ip_token)
            AUTH_HEADER.reset(auth_token)

    def do_GET(self):
        fn = GET_ROUTES.get(self._route())
        if not fn:
            return self._send(404, {"error": "Not found"})
        self._run(fn, self._query, "GET")

    def do_POST(self):
        route = self._route()
        length = int(self.headers.get("Content-Length", 0))
        if length > 30 * 1024 * 1024:
            return self._send(413, {"error": "Request too large."})
        if route == "/api/upload":
            return self._run(lambda data: api_upload(self._query(), data), lambda: self.rfile.read(length), "POST")
        fn = ROUTES.get(route)
        if not fn:
            return self._send(404, {"error": "Not found"})
        self._run(fn, lambda: json.loads(self.rfile.read(length) or b"{}"), "POST")

    @staticmethod
    def _error(e):
        status = getattr(e, "status_code", 500) or 500
        if status == 402 or "insufficient_quota" in str(getattr(e, "body", "") or e):
            print("Sarvam wallet is out of credits:", repr(e)[:300])
            try:
                wallet.mark_out_of_credits()
            except Exception:
                pass
            return 503, {"error": "BhashaVoice is briefly unavailable. Your credits were not used, "
                                  "please try again in a little while."}
        detail = getattr(e, "body", None)
        if isinstance(detail, dict):
            err = detail.get("error") or {}
            reasons = err.get("failure_reasons") or []
            detail = " ".join([err.get("message") or ""] + reasons).strip() or json.dumps(detail)
        if not detail:
            print("error:", repr(e))
        return (status if 400 <= status < 600 else 500, {"error": str(detail or e) or "Something went wrong."})

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")


handler = Handler  # entry point name Vercel's Python runtime looks for
