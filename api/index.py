"""BhashaVoice API — AI voice studio for Indian languages, powered by Sarvam AI.

"""

import base64
import contextvars
import hashlib
import hmac
import inspect
import json
import os
import re
import time
import typing
import urllib.parse
import uuid
from http.cookies import SimpleCookie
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
        _check_voice(body["voice_id"])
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


def _voice_tag():
    user = CURRENT_USER.get()
    return f" ~{user['uid'][:8]}" if user else ""


def _owned_voices():
    """Saved voices visible to the current user. With accounts on, each voice name carries
    a short owner tag; without accounts every saved voice on the Sarvam account is shown."""
    tag = _voice_tag()
    data = client.voice_cloning.list_voices(limit=100).data
    out = []
    for v in data.voices or []:
        if v.status == "deleted" or (tag and not (v.name or "").endswith(tag)):
            continue
        name = re.sub(r" ~[0-9a-f]{8}$", "", v.name or "")
        out.append({"id": v.id, "name": name, "language": v.language,
                    "duration": v.sample_duration_seconds,
                    "created_at": v.created_at.isoformat() if v.created_at else None})
    return out


def api_my_voices(_):
    return {"voices": _owned_voices()}


def api_save_voice(body):
    name = re.sub(r"\s+", " ", (body.get("name") or "")).strip()[:48]
    if not name:
        raise ValueError("Give your voice a name.")
    if not body.get("audio"):
        raise ValueError("Record or upload at least 5 seconds of speech first.")
    r = client.voice_cloning.create_voice(file=_audio_file(body, "voice"), name=name + _voice_tag(),
                                          language=body.get("language_code", "hi-IN"),
                                          remove_background_noise=True)
    return {"id": r.data.voice_id, "name": name, "language": body.get("language_code", "hi-IN")}


def _check_voice(voice_id):
    if ACCOUNTS and not any(v["id"] == voice_id for v in _owned_voices()):
        raise PermissionError("That voice is not in your My Voices.")


def api_delete_voice(body):
    if not body.get("id"):
        raise ValueError("Missing voice id.")
    _check_voice(body["id"])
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
    r = client.chat.completions(model=CHAT_MODEL, messages=messages, reasoning_effort="low")
    reply = clean_for_speech(r.choices[0].message.content or "")
    try:  # speak the reply in whatever language it actually came out in
        detected = client.text.identify_language(input=reply[:500]).language_code
        if detected in TTS_LANGS:
            reply_lang = detected
    except Exception:
        pass
    out = {"user_text": user_text, "reply": reply, "language_code": reply_lang}
    if body.get("speak", True):  # live-call mode asks for text only and fetches audio per sentence
        out.update(audio=b64(tts(reply, reply_lang, body.get("speaker", "shubh"))), mime="audio/mpeg")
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


def _push_to(url, refs, content_type=None):
    """Stream the stored chunks, in order, as one PUT to a presigned upload URL."""
    total = sum(STORE.size(r) for r in refs)
    if total > MAX_UPLOAD:
        raise ValueError("Files can be at most 300 MB.")
    headers = {"Content-Length": str(total)}
    if content_type:
        headers["Content-Type"] = content_type

    def body():
        for ref in refs:
            yield from STORE.iter(ref)

    r = httpx.put(url, content=body(), headers=headers, timeout=httpx.Timeout(280, connect=30))
    if r.status_code >= 300:
        raise RuntimeError(f"Upload to Sarvam failed ({r.status_code}).")


def _safe_name(name, fallback, exts):
    stem, _, ext = (name or "").rpartition(".")
    ext = ext.lower() if ext.lower() in exts else exts[0]
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", stem or fallback).strip("-")[:40] or fallback
    return f"{stem}.{ext}"


# ================================================================ long audio (batch STT)
AUDIO_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/x-m4a", "aac": "audio/aac",
               "ogg": "audio/ogg", "opus": "audio/opus", "flac": "audio/flac", "webm": "audio/webm",
               "mp4": "audio/mp4", "amr": "audio/amr", "wma": "audio/x-ms-wma", "aiff": "audio/aiff"}
AUDIO_EXTS = list(AUDIO_TYPES)


def api_longstt(body):
    refs = _upload_refs(body)
    name = _safe_name(body.get("filename"), "audio", AUDIO_EXTS)
    params = {"model": STT_MODEL, "mode": body.get("mode") or "transcribe",
              "language_code": body.get("language_code") or "unknown", "with_timestamps": True}
    if body.get("diarization"):
        params["with_diarization"] = True
        if int(body.get("num_speakers") or 0) > 0:
            params["num_speakers"] = int(body["num_speakers"])
    try:
        job = client.speech_to_text_job.initialise(job_parameters=params)
        url = client.speech_to_text_job.get_upload_links(job_id=job.job_id, files=[name]).upload_urls[name].file_url
        _push_to(url, refs, AUDIO_TYPES[name.rsplit(".", 1)[1]])
        client.speech_to_text_job.start(job.job_id)
    finally:
        STORE.delete(refs)
    return {"job_id": job.job_id, "filename": name}


def api_longstt_status(query):
    job_id = query.get("job", "")
    if not re.fullmatch(r"[0-9]{8}_[0-9a-f-]{36}", job_id):
        raise ValueError("Bad job id.")
    st = client.speech_to_text_job.get_status(job_id)
    out = {"state": st.job_state, "error": st.error_message or None}
    if st.job_state == "Failed" or (st.job_state == "Completed" and not st.successful_files_count):
        details = [d.error_message for d in st.job_details or [] if d.error_message]
        out.update(state="Failed", error=(details or [st.error_message or "Transcription failed."])[0])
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
        out.update(transcript=" ".join(transcript).strip(), segments=segments, speakers=speakers, language_code=lang)
    return out


# ================================================================ video dubbing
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
        raise RuntimeError(msg or f"Dubbing service error ({r.status_code}).")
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
    kwargs = dict(source_language_code=source, target_language_codes=targets,
                  export_options=["video", "audio", "srt"], job_name=name[:-4],
                  voice_cloning=bool(body.get("voice_cloning")))
    if int(body.get("num_speakers") or 0) > 0:
        kwargs["num_speakers"] = int(body["num_speakers"])
    try:
        job = client.dubbing.create(**kwargs).data
        _push_to(job.upload_url, refs, "video/mp4")
        _dub_call("POST", f"jobs/{job.job_id}/start")
    finally:
        STORE.delete(refs)
    return {"job_id": job.job_id, "targets": targets}


def api_dubjob_status(query):
    job_id = query.get("job", "")
    if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
        raise ValueError("Bad job id.")
    live = _dub_call("GET", f"jobs/{job_id}/live-status")
    exports = {}
    for e in live.get("exports") or []:
        exports.setdefault(e["target_language"], {"status": e.get("status")})["video"] = e.get("dubbed_video_url")
    if live.get("status") == "completed":
        for e in _dub_call("GET", f"jobs/{job_id}/export-status").get("exports") or []:
            slot = exports.setdefault(e["target_language"], {})
            if e.get("status") == "completed" and e.get("download_url"):
                slot[e["export_type"]] = e["download_url"]
    return {"status": live.get("status"), "progress": live.get("progress") or 0,
            "step": live.get("current_step_label"), "error": live.get("error_message"), "exports": exports}


# ================================================================ accounts
# Off unless SESSION_SECRET is set. Passwords: PBKDF2-SHA256. Sessions: signed cookie.
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
SIGNUP_CODE = os.environ.get("SIGNUP_CODE", "")
ACCOUNTS = bool(SESSION_SECRET)
SESSION_DAYS = 30
CURRENT_USER = contextvars.ContextVar("user", default=None)
PUBLIC_ROUTES = {"/api/meta", "/api/me", "/api/health", "/api/signup", "/api/login", "/api/logout"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _uid(email):
    return hmac.new(SESSION_SECRET.encode(), email.lower().encode(), "sha256").hexdigest()[:32]


def _sign(data):
    return hmac.new(SESSION_SECRET.encode(), data.encode(), "sha256").hexdigest()


def _session_cookie(user, max_age):
    payload = base64.urlsafe_b64encode(json.dumps(
        {**user, "exp": int(time.time()) + max_age}).encode()).decode().rstrip("=")
    secure = "; Secure" if os.environ.get("VERCEL") else ""
    value = f"{payload}.{_sign(payload)}" if max_age else ""
    return {"Set-Cookie": f"bv_session={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"}


def read_session(cookie_header):
    if not ACCOUNTS or not cookie_header:
        return None
    morsel = SimpleCookie(cookie_header).get("bv_session")
    if not morsel or "." not in morsel.value:
        return None
    payload, sig = morsel.value.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:
        return None
    return data if data.get("exp", 0) > time.time() else None


def _pw_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000).hex()


def _start_session(user):
    return ({"user": user}, _session_cookie(user, SESSION_DAYS * 86400))


def api_signup(body):
    if not ACCOUNTS:
        raise ValueError("Accounts are not enabled on this server.")
    email = (body.get("email") or "").strip().lower()
    name = re.sub(r"\s+", " ", body.get("name") or "").strip()[:40]
    password = body.get("password") or ""
    if not EMAIL_RE.match(email):
        raise ValueError("Enter a valid email address.")
    if len(password) < 8:
        raise ValueError("Use a password with at least 8 characters.")
    if SIGNUP_CODE and not hmac.compare_digest((body.get("code") or "").strip(), SIGNUP_CODE):
        raise ValueError("That invite code is not valid.")
    uid = _uid(email)
    if STORE.get(f"users/{uid}.json"):
        raise ValueError("An account with this email already exists. Sign in instead.")
    salt = os.urandom(16)
    record = {"uid": uid, "email": email, "name": name or email.split("@")[0], "salt": salt.hex(),
              "hash": _pw_hash(password, salt), "created": int(time.time())}
    try:
        STORE.put(f"users/{uid}.json", json.dumps(record).encode())
    except (FileExistsError, RuntimeError):
        raise ValueError("An account with this email already exists. Sign in instead.")
    return _start_session({"uid": uid, "email": email, "name": record["name"]})


def api_login(body):
    if not ACCOUNTS:
        raise ValueError("Accounts are not enabled on this server.")
    email = (body.get("email") or "").strip().lower()
    raw = STORE.get(f"users/{_uid(email)}.json") if EMAIL_RE.match(email) else None
    record = json.loads(raw) if raw else None
    if not record or not hmac.compare_digest(record["hash"], _pw_hash(body.get("password") or "", bytes.fromhex(record["salt"]))):
        raise ValueError("Wrong email or password.")
    return _start_session({"uid": record["uid"], "email": record["email"], "name": record["name"]})


def api_logout(_):
    return ({"ok": True}, _session_cookie({}, 0))


def api_health(_):
    """Round-trips a tiny file through storage so a deployment can be checked from a browser."""
    out = {"storage": "vercel-blob" if STORE.blob else "local", "accounts": ACCOUNTS}
    key, data = f"health/{uuid.uuid4().hex}", b"ok"
    try:
        ref = STORE.put(key, data)
        out["read_back"] = STORE.get(key) == data
        out["size"] = STORE.size(ref)
        STORE.delete([ref])
        out["deleted"] = STORE.get(key) is None
        out["ok"] = out["read_back"] and out["size"] == 2
    except Exception as e:
        out.update(ok=False, error=str(e)[:300])
    return out


def api_me(_):
    return {"accounts": ACCOUNTS, "signup_code": bool(SIGNUP_CODE), "user": CURRENT_USER.get()}


ROUTES = {"/api/tts": api_tts, "/api/clone": api_clone, "/api/savevoice": api_save_voice,
          "/api/deletevoice": api_delete_voice, "/api/longstt": api_longstt, "/api/dubjob": api_dubjob,
          "/api/signup": api_signup, "/api/login": api_login, "/api/logout": api_logout, "/api/stt": api_stt, "/api/dub": api_dub, "/api/agent": api_agent}


# ---------------------------------------------------------------- HTTP server
GET_ROUTES = {"/api/meta": api_meta, "/api/health": api_health, "/api/myvoices": api_my_voices, "/api/me": api_me,
              "/api/longsttstatus": api_longstt_status, "/api/dubjobstatus": api_dubjob_status}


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
        self.wfile.write(data)

    def _route(self):
        path = self.path.split("?")[0].rstrip("/")
        return "/api/" + path.rsplit("/", 1)[-1] if path.startswith("/api/") else (path or "/")

    def _query(self):
        return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}

    def _run(self, fn, arg):
        route = self._route()
        token = CURRENT_USER.set(read_session(self.headers.get("Cookie")))
        try:
            if ACCOUNTS and route not in PUBLIC_ROUTES and not CURRENT_USER.get():
                return self._send(401, {"error": "Please sign in to continue.", "auth": True})
            result = fn(arg() if callable(arg) else arg)
            payload, headers = result if isinstance(result, tuple) else (result, None)
            self._send(200, payload, headers=headers)
        except (ValueError, PermissionError) as e:
            self._send(403 if isinstance(e, PermissionError) else 400, {"error": str(e)})
        except Exception as e:  # surface Sarvam API errors to the UI
            self._send(*self._error(e))
        finally:
            CURRENT_USER.reset(token)

    def do_GET(self):
        fn = GET_ROUTES.get(self._route())
        if not fn:
            return self._send(404, {"error": "Not found"})
        self._run(fn, self._query)

    def do_POST(self):
        route = self._route()
        length = int(self.headers.get("Content-Length", 0))
        if length > 30 * 1024 * 1024:
            return self._send(413, {"error": "Request too large."})
        if route == "/api/upload":
            return self._run(lambda data: api_upload(self._query(), data), lambda: self.rfile.read(length))
        fn = ROUTES.get(route)
        if not fn:
            return self._send(404, {"error": "Not found"})
        self._run(fn, lambda: json.loads(self.rfile.read(length) or b"{}"))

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
