"""Test setup: a real Postgres (DATABASE_URL), the real HTTP handler, and a fake Sarvam client.

Run:  DATABASE_URL=postgresql://user:pass@localhost:5432/bhashavoice_test pytest -q
The database is wiped at the start of every test.
"""

import base64
import os
import pathlib
import sys
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace as NS

import httpx
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Set before importing the app (its .env loader only fills in missing values).
os.environ["SARVAM_API_KEY"] = "test-key"
os.environ["SESSION_SECRET"] = "test-secret"
os.environ["ADMIN_EMAILS"] = "admin@example.com"
os.environ["CRON_SECRET"] = "cron-test"
os.environ["UPI_ID"] = "bhashavoice@testupi"
os.environ["UPI_NAME"] = "BhashaVoice Test"
os.environ.pop("BLOB_READ_WRITE_TOKEN", None)
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")
os.environ.setdefault("FREE_SIGNUP_CREDITS", "10000")  # roomy balance for the API tests
os.environ.setdefault("DATABASE_URL", "postgresql://bv:bv@127.0.0.1:5432/bhashavoice_test")
sys.path.insert(0, str(ROOT))

from api import index  # noqa: E402
from backend import wallet, db, accounts  # noqa: E402
from server import LocalHandler  # noqa: E402

FAKE_MP3 = b"ID3" + b"\x00" * 64


class FakeSarvam:
    """Just enough of the Sarvam SDK for the API's code paths."""

    def __init__(self):
        self.voices = {}
        self.fail_tts = False
        self.stt_seconds = 4.0
        self.stt_lang = "hi-IN"
        self.jobs = {}
        self.text_to_speech = NS(convert=self.tts)
        self.speech_to_text = NS(transcribe=self.stt)
        self.text = NS(translate=lambda **k: NS(translated_text="translated " + k["input"]),
                       identify_language=lambda **k: NS(language_code="hi-IN"))
        self.chat = NS(completions=lambda **k: NS(choices=[NS(message=NS(content="नमस्ते! कैसे मदद करूँ?"))]))
        self.voice_cloning = NS(create_voice=self.create_voice, convert=self.clone, list_voices=self.list_voices,
                                delete_voice=self.voices.pop)
        self.speech_to_text_job = NS(
            initialise=lambda job_parameters: self.jobs.setdefault("job", NS(job_id="20261201_" + "a" * 8 + "-" + "b" * 4 + "-" + "c" * 4 + "-" + "d" * 4 + "-" + "e" * 12)),
            get_upload_links=lambda job_id, files: NS(upload_urls={files[0]: NS(file_url="https://upload.test/x")}),
            start=lambda job_id: None,
            get_status=self.job_status,
            get_download_links=lambda job_id, files: NS(download_urls={f: NS(file_url="https://download.test/" + f) for f in files}))

    def tts(self, **kw):
        if self.fail_tts:
            raise self.fail_tts if isinstance(self.fail_tts, Exception) else RuntimeError("Sarvam is down")
        return NS(audios=[base64.b64encode(FAKE_MP3).decode()])

    def stt(self, **kw):
        return NS(transcript="नमस्ते", language_code=self.stt_lang, language_probability=0.99,
                  timestamps=NS(words=["नमस्ते"], start_time_seconds=[0.0], end_time_seconds=[self.stt_seconds]))

    def create_voice(self, file, name, language, **kw):
        vid = f"svc-{len(self.voices) + 1}"
        self.voices[vid] = NS(id=vid, name=name, language=language, status="active",
                              sample_duration_seconds=6.0, created_at=None)
        return NS(data=NS(voice_id=vid))

    def clone(self, **kw):
        return NS(audio_b64=base64.b64encode(FAKE_MP3).decode(), audio_duration=1.2)

    def list_voices(self, limit=100, offset=0):
        return NS(data=NS(voices=list(self.voices.values())[offset:offset + limit]))

    def job_status(self, job_id):
        return NS(job_state="Completed", error_message="", successful_files_count=1,
                  job_details=[NS(error_message="", outputs=[NS(file_name="0.json")])])


@pytest.fixture
def sarvam(monkeypatch):
    fake = FakeSarvam()
    monkeypatch.setattr(index, "client", fake)
    real_get = httpx.get

    def fake_get(url, *a, **k):  # batch-job results
        if url.startswith("https://download.test/"):
            return NS(json=lambda: {"transcript": "लंबा ऑडियो", "language_code": "hi-IN",
                                    "timestamps": {"words": ["लंबा ऑडियो"], "start_time_seconds": [0], "end_time_seconds": [30.2]}})
        return real_get(url, *a, **k)
    monkeypatch.setattr(index.httpx, "get", fake_get)
    monkeypatch.setattr(index, "_push_to", lambda url, refs, content_type=None: None)
    return fake


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "DATA_DIR", tmp_path)
    c = db.conn()
    c.execute("DROP SCHEMA public CASCADE")
    c.execute("CREATE SCHEMA public")
    db._schema_ready = False
    db.ensure_schema()
    wallet._cache["at"] = 0
    yield


@pytest.fixture(scope="session")
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def make_user(base_url, monkeypatch):
    codes = {}
    monkeypatch.setattr(accounts, "RESEND_API_KEY", "test-resend-key")
    monkeypatch.setattr(accounts, "EMAIL_FROM", "BhashaVoice Test <test@example.com>")
    monkeypatch.setattr(accounts, "_send_signup_code", lambda email, name, code: codes.__setitem__(email, code))
    def make(email="user@example.com", password="password123", name="Test"):
        c = httpx.Client(base_url=base_url, timeout=30)
        r = c.post("/api/signup", json={"email": email, "password": password, "name": name, "accept_terms": True})
        assert r.status_code == 200 and r.json().get("verification_required"), r.text
        v = c.post("/api/signupverify", json={"email": email, "verification_code": codes[email]})
        assert v.status_code == 200, v.text
        return c
    return make
