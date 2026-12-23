import base64
import os
import time

import httpx

from api import index
from backend import billing, db

WAV = base64.b64encode(b"RIFF" + b"\x00" * 24 + (32000).to_bytes(4, "little") + b"\x00" * 64000).decode()


def credits(c):
    return c.get("/api/me").json()["user"]["credits"]



def test_signup_requires_email_verification(base_url, monkeypatch):
    from backend import accounts
    sent = {}
    monkeypatch.setattr(accounts, "RESEND_API_KEY", "test-resend-key")
    monkeypatch.setattr(accounts, "EMAIL_FROM", "BhashaVoice Test <test@example.com>")
    monkeypatch.setattr(accounts, "_send_signup_code", lambda email, name, code: sent.__setitem__(email, code))
    payload = {"email": "verify@example.com", "password": "password123", "name": "Verify",
               "accept_terms": True}
    r = httpx.post(base_url + "/api/signup", json=payload)
    assert r.status_code == 200 and r.json()["verification_required"]
    assert db.one("SELECT 1 FROM users WHERE email = %s", ("verify@example.com",)) is None
    v = httpx.post(base_url + "/api/signupverify",
                   json={"email": "verify@example.com", "verification_code": sent["verify@example.com"]})
    assert v.status_code == 200 and v.json()["user"]["email"] == "verify@example.com"


def test_failed_resend_keeps_previous_signup_code(base_url, monkeypatch):
    from backend import accounts
    sent = {}
    monkeypatch.setattr(accounts, "RESEND_API_KEY", "test-resend-key")
    monkeypatch.setattr(accounts, "EMAIL_FROM", "BhashaVoice Test <test@example.com>")
    monkeypatch.setattr(accounts, "_send_signup_code", lambda email, name, code: sent.__setitem__(email, code))
    payload = {"email": "resend@example.com", "password": "password123", "name": "Resend",
               "accept_terms": True}
    r = httpx.post(base_url + "/api/signup", json=payload)
    assert r.status_code == 200 and r.json()["verification_required"]
    original_code = sent["resend@example.com"]

    def fail_delivery(email, name, code):
        raise accounts.AuthError("Email delivery failed")
    monkeypatch.setattr(accounts, "_send_signup_code", fail_delivery)
    failed = httpx.post(base_url + "/api/signupresend", json={"email": "resend@example.com"})
    assert failed.status_code == 400

    verified = httpx.post(base_url + "/api/signupverify",
                          json={"email": "resend@example.com", "verification_code": original_code})
    assert verified.status_code == 200
    assert verified.json()["user"]["email"] == "resend@example.com"


def test_signup_needs_terms_and_grants_welcome_credits(base_url, make_user):
    r = httpx.post(base_url + "/api/signup", json={"email": "a@example.com", "password": "password123"})
    assert r.status_code == 400 and "Terms" in r.json()["error"]
    c = make_user("a@example.com")
    assert credits(c) == billing.SIGNUP_CREDITS
    assert db.one("SELECT terms_accepted_at FROM users")["terms_accepted_at"] is not None


def test_api_requires_sign_in(base_url, sarvam):
    r = httpx.post(base_url + "/api/tts", json={"text": "hi"})
    assert r.status_code == 401 and r.json()["auth"]


def test_tts_charges_per_character_and_reports_balance(make_user, sarvam):
    c = make_user()
    r = c.post("/api/tts", json={"text": "नमस्ते दुनिया", "speaker": "shubh"})
    assert r.status_code == 200 and r.json()["credits_used"] == len("नमस्ते दुनिया")
    assert int(r.headers["X-Credits"]) == 10_000 - len("नमस्ते दुनिया")


def test_failed_request_is_refunded(make_user, sarvam):
    c = make_user()
    sarvam.fail_tts = True
    assert c.post("/api/tts", json={"text": "hello"}).status_code == 500
    assert credits(c) == 10_000


def test_out_of_credits_is_402(make_user, sarvam):
    c = make_user()
    db.execute("UPDATE users SET credits = 3")
    r = c.post("/api/tts", json={"text": "hello world"})
    assert r.status_code == 402 and r.json()["credits"]


def test_quick_stt_settles_to_audio_length(make_user, sarvam):
    c = make_user()
    sarvam.stt_seconds = 4.0
    r = c.post("/api/stt", json={"audio": WAV, "mime": "audio/wav"}).json()
    assert r["credits_used"] == billing.price("stt_second", 4.0)


def test_saved_voices_belong_to_their_owner(make_user, sarvam):
    alice, bob = make_user("alice@example.com"), make_user("bob@example.com")
    vid = alice.post("/api/savevoice", json={"audio": WAV, "mime": "audio/wav", "name": "Alice"}).json()["id"]
    assert credits(alice) == 10_000 - billing.price("save_voice")
    assert [v["id"] for v in alice.get("/api/myvoices").json()["voices"]] == [vid]
    assert bob.get("/api/myvoices").json()["voices"] == []
    assert bob.post("/api/clone", json={"voice_id": vid, "text": "hi"}).status_code == 403
    assert bob.post("/api/deletevoice", json={"id": vid}).status_code == 403
    assert alice.post("/api/clone", json={"voice_id": vid, "text": "hi"}).status_code == 200


def test_login_is_throttled_after_repeated_failures(base_url, make_user):
    make_user("t@example.com", "rightpass1")
    c = httpx.Client(base_url=base_url)
    errors = [c.post("/api/login", json={"email": "t@example.com", "password": "wrong"}).json()["error"] for _ in range(9)]
    assert "Too many" in errors[-1]
    assert "Too many" in c.post("/api/login", json={"email": "t@example.com", "password": "rightpass1"}).json()["error"]


def test_admin_only_endpoints(make_user, sarvam):
    admin, user = make_user("admin@example.com"), make_user("u@example.com")
    assert user.get("/api/adminusers").status_code == 403
    uid = [u for u in admin.get("/api/adminusers").json()["users"] if u["email"] == "u@example.com"][0]["id"]
    assert admin.post("/api/adminupdate", json={"user_id": uid, "credits": 500, "plan": "starter"}).status_code == 200
    me = user.get("/api/me").json()["user"]
    assert me["credits"] == 10_500 and me["plan"] == "starter"
    deleted = admin.post("/api/adminuserdelete", json={"user_id": uid})
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert db.one("SELECT 1 FROM users WHERE email = %s", ("u@example.com",)) is None


def test_long_transcription_holds_then_settles(make_user, sarvam):
    c = make_user()
    up = c.post("/api/upload?u=&i=0", content=b"x" * 1000).json()
    r = c.post("/api/longstt", json={"upload_id": up["u"], "refs": [up["ref"]], "filename": "a.mp3", "duration_sec": 60}).json()
    assert r["credits_held"] == billing.price("stt_second", 60)
    assert credits(c) == 10_000 - r["credits_held"]
    status = c.get("/api/longsttstatus", params={"job": r["job_id"]}).json()
    assert status["state"] == "Completed"
    assert credits(c) == 10_000 - billing.price("stt_second", 30.2)
    c.get("/api/longsttstatus", params={"job": r["job_id"]})   # polling again must not charge again
    assert credits(c) == 10_000 - billing.price("stt_second", 30.2)


def test_cron_needs_its_secret_and_settles_jobs(base_url, make_user, sarvam):
    assert httpx.get(base_url + "/api/cron").status_code == 403
    c = make_user()
    up = c.post("/api/upload?u=&i=0", content=b"x" * 10).json()
    job = c.post("/api/longstt", json={"upload_id": up["u"], "refs": [up["ref"]], "filename": "a.mp3", "duration_sec": 60}).json()
    db.execute("UPDATE jobs SET created_at = now() - interval '10 minutes'")
    stale = index.DATA_DIR / "uploads" / ("f" * 32) / "0"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    r = httpx.get(base_url + "/api/cron", headers={"Authorization": "Bearer cron-test"}).json()
    assert r["uploads_deleted"] == 1 and r["jobs_settled"] == 1
    assert db.one("SELECT status FROM jobs WHERE id = %s", (job["job_id"],))["status"] == "done"


def test_delete_account_erases_user_and_voices(make_user, sarvam):
    c = make_user("gone@example.com", "password123")
    c.post("/api/savevoice", json={"audio": WAV, "mime": "audio/wav", "name": "Mine"})
    assert c.post("/api/deleteaccount", json={"password": "wrong-one"}).status_code == 400
    assert c.post("/api/deleteaccount", json={"password": "password123"}).status_code == 200
    assert db.one("SELECT count(*) AS n FROM users")["n"] == 0
    assert sarvam.voices == {}
    assert c.get("/api/me").json()["user"] is None


def test_static_pages_send_security_headers(base_url):
    r = httpx.get(base_url + "/")
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"
    assert httpx.get(base_url + "/legal.html").status_code == 200


def test_admin_stats_count_users_and_customers(make_user, sarvam):
    admin = make_user("admin@example.com")
    a, b = make_user("a@example.com"), make_user("b@example.com")
    a.post("/api/tts", json={"text": "hello"})
    assert a.get("/api/adminstats").status_code == 403
    s = admin.get("/api/adminstats").json()
    assert s["users"] == {"total": 2, "today": 2, "week": 2, "month": 2}
    assert s["active"]["week"] == 1 and s["customers"] == 0
    assert len(s["signups"]) == 14 and s["signups"][-1]["n"] == 2


def test_landing_for_visitors_app_for_signed_in_users(base_url, make_user):
    landing = httpx.get(base_url + "/")
    assert "Pay as you go" in landing.text and 'og:image' in landing.text and "noindex" not in landing.text
    c = make_user("someone@example.com")
    assert 'id="view-home"' in c.get("/").text
    for page in ("/billing", "/text-to-speech", "/admin"):
        assert 'id="view-home"' in httpx.get(base_url + page).text
    assert "Sitemap:" in httpx.get(base_url + "/robots.txt").text
