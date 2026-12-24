"""Accounts: email + password (or Google) users in Postgres, signed session cookies, throttling, admin."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from datetime import timedelta

import httpx

from . import billing, db, referrals

SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
SIGNUP_CODE = os.environ.get("SIGNUP_CODE", "")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
EMAIL_FROM = os.environ.get("EMAIL_FROM", "").strip()
ENABLED = bool(SESSION_SECRET)
SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
USER_COLS = ("id, email, name, plan, plan_expires_at, credits, period_start, is_admin, disabled, session_version, "
             "created_at, has_password")


class AuthError(Exception):
    """A user-facing sign-in problem (wrong password, throttled, ...)."""


# ---------------------------------------------------------------- sessions
def _sign(data):
    return hmac.new(SESSION_SECRET.encode(), data.encode(), "sha256").hexdigest()


def session_cookie(user=None):
    secure = "; Secure" if os.environ.get("VERCEL") else ""
    if not user:
        return {"Set-Cookie": f"bv_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{secure}"}
    max_age = SESSION_DAYS * 86400
    payload = base64.urlsafe_b64encode(json.dumps(
        {"uid": str(user["id"]), "v": user["session_version"], "exp": int(time.time()) + max_age}
    ).encode()).decode().rstrip("=")
    return {"Set-Cookie": f"bv_session={payload}.{_sign(payload)}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"}


def _cookie(cookie_header, name):
    """Read one cookie by hand. SimpleCookie gives up on the whole header when any other cookie
    has an unusual value (Google's sign-in script sets g_state={"i_l":0}), losing ours too."""
    for part in (cookie_header or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value.strip().strip('"')
    return None


def _parse(cookie_header):
    if not ENABLED or not cookie_header:
        return None
    value = _cookie(cookie_header, "bv_session")
    if not value or "." not in value:
        return None
    payload, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(payload)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    return data if data.get("exp", 0) > time.time() and data.get("uid") else None


def current_user(cookie_header):
    """The signed-in user's row (with this period's credits refilled), or None."""
    data = _parse(cookie_header)
    if not data or not db.ENABLED:
        return None
    try:
        uid = uuid.UUID(data["uid"])
    except ValueError:
        return None
    user = db.one(f"SELECT {USER_COLS} FROM users WHERE id = %s", (uid,))
    if not user or user["disabled"] or user["session_version"] != data.get("v"):
        return None
    if not user["is_admin"] and user["email"] in ADMIN_EMAILS:  # promoted after signing in
        db.execute("UPDATE users SET is_admin = true WHERE id = %s", (uid,))
        user["is_admin"] = True
    user["credits"] = billing.refill_if_due(uid)
    user.update(db.one("SELECT plan, plan_expires_at FROM users WHERE id = %s", (uid,)))  # refill may end a plan
    return user


def public(user):
    if not user:
        return None
    plan = billing.PLANS.get(user["plan"], billing.PLANS["free"])
    return {"id": str(user["id"]), "email": user["email"], "name": user["name"], "plan": user["plan"],
            "plan_name": plan["name"], "monthly_credits": plan["monthly_credits"], "credits": user["credits"],
            "period_end": (user["period_start"] + billing.PERIOD).isoformat(), "is_admin": user["is_admin"],
            "plan_expires_at": user["plan_expires_at"].isoformat() if user.get("plan_expires_at") else None,
            "has_password": user.get("has_password", True)}


# ---------------------------------------------------------------- throttling
def allow(key, limit, window_seconds):
    """Fixed-window counter. True while `key` has made fewer than `limit` calls in the window."""
    row = db.one("""
        INSERT INTO rate_limits (key, window_start, count) VALUES (%s, now(), 1)
        ON CONFLICT (key) DO UPDATE SET
          count = CASE WHEN rate_limits.window_start < now() - make_interval(secs => %s) THEN 1 ELSE rate_limits.count + 1 END,
          window_start = CASE WHEN rate_limits.window_start < now() - make_interval(secs => %s) THEN now() ELSE rate_limits.window_start END
        RETURNING count""", (key, window_seconds, window_seconds))
    return row["count"] <= limit


def _check_login_throttle(email, ip):
    rows = db.one("""SELECT
        count(*) FILTER (WHERE key = %s AND NOT ok) AS by_email,
        count(*) FILTER (WHERE key = %s AND NOT ok) AS by_ip
        FROM auth_attempts WHERE created_at > now() - interval '15 minutes' AND key IN (%s, %s)""",
                  (f"email:{email}", f"ip:{ip}", f"email:{email}", f"ip:{ip}"))
    if rows["by_email"] >= 8 or rows["by_ip"] >= 40:
        raise AuthError("Too many sign-in attempts. Please wait 15 minutes and try again.")


def _record_attempt(email, ip, ok):
    db.execute("INSERT INTO auth_attempts (key, ok) VALUES (%s, %s), (%s, %s)", (f"email:{email}", ok, f"ip:{ip}", ok))
    if ok:
        db.execute("DELETE FROM auth_attempts WHERE key = %s AND NOT ok", (f"email:{email}",))


# ---------------------------------------------------------------- passwords
def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)


def _create_user(c, uid, email, name, salt, pw_hash):
    allowance = billing.SIGNUP_CREDITS
    user = c.execute(f"INSERT INTO users (id, email, name, pw_salt, pw_hash, is_admin, credits) VALUES (%s, %s, %s, %s, %s, %s, 0) "
                     f"RETURNING {USER_COLS}", (uid, email, name, salt, pw_hash, email in ADMIN_EMAILS)).fetchone()
    user["credits"] = billing._apply(c, uid, allowance, "grant", note="Free trial credits")
    return user


def _verification_digest(email, code):
    return hashlib.sha256(f"{email}:{code}:{SESSION_SECRET}".encode()).hexdigest()


def _send_signup_code(email, name, code):
    if not RESEND_API_KEY or not EMAIL_FROM:
        raise AuthError("Email verification is not configured yet. Please try again later.")
    html = (
        "<div style='font-family:Arial,sans-serif;max-width:520px;margin:auto;color:#172033'>"
        "<h2 style='color:#ff6a1a'>Verify your BhashaVoice email</h2>"
        f"<p>Hi {name.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')},</p>"
        "<p>Use this one-time code to finish creating your account:</p>"
        f"<p style='font-size:32px;font-weight:700;letter-spacing:8px'>{code}</p>"
        "<p>This code expires in 10 minutes. If you did not request it, you can ignore this email.</p>"
        "<p>— BhashaVoice</p></div>"
    )
    try:
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
            json={"from": EMAIL_FROM, "to": [email], "subject": "Your BhashaVoice verification code",
                  "html": html},
            timeout=15,
        )
        if response.status_code >= 300:
            raise AuthError("We couldn't send the verification email. Please try again shortly.")
    except httpx.HTTPError:
        raise AuthError("We couldn't send the verification email. Please try again shortly.")


def begin_signup(body, ip):
    email = (body.get("email") or "").strip().lower()
    name = re.sub(r"\s+", " ", body.get("name") or "").strip()[:40] or email.split("@")[0]
    password = body.get("password") or ""
    if not EMAIL_RE.match(email) or len(email) > 200:
        raise AuthError("Enter a valid email address.")
    if len(password) < 8:
        raise AuthError("Use a password with at least 8 characters.")
    if not body.get("accept_terms"):
        raise AuthError("Please accept the Terms and Privacy Policy to create an account.")
    if SIGNUP_CODE and not hmac.compare_digest((body.get("code") or "").strip(), SIGNUP_CODE):
        raise AuthError("That invite code is not valid.")
    if not allow(f"signup:{ip}", 10, 3600):
        raise AuthError("Too many new accounts from this network. Try again in an hour.")
    if db.one("SELECT 1 FROM users WHERE email = %s", (email,)):
        raise AuthError("An account with this email already exists. Sign in instead.")
    if not RESEND_API_KEY or not EMAIL_FROM:
        raise AuthError("Email verification is not configured yet. Please try again later.")

    salt = os.urandom(16)
    pw_hash = _hash(password, salt)
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.execute(
        """INSERT INTO signup_verifications
           (email, name, pw_salt, pw_hash, code_hash, ref_code, expires_at, attempts, created_at)
           VALUES (%s, %s, %s, %s, %s, %s, now() + interval '10 minutes', 0, now())
           ON CONFLICT (email) DO UPDATE SET name = EXCLUDED.name, pw_salt = EXCLUDED.pw_salt,
             pw_hash = EXCLUDED.pw_hash, code_hash = EXCLUDED.code_hash, ref_code = EXCLUDED.ref_code,
             expires_at = EXCLUDED.expires_at, attempts = 0, created_at = now()""",
        (email, name, salt, pw_hash, _verification_digest(email, code), body.get("ref")),
    )
    try:
        _send_signup_code(email, name, code)
    except Exception:
        db.execute("DELETE FROM signup_verifications WHERE email = %s", (email,))
        raise
    return {"verification_required": True, "email": email}


def resend_signup_code(body, ip):
    email = (body.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("Enter a valid email address.")
    if not allow(f"signup_resend:{email}", 3, 900):
        raise AuthError("Too many verification emails. Please wait 15 minutes.")
    row = db.one("SELECT name FROM signup_verifications WHERE email = %s AND expires_at > now()", (email,))
    if not row:
        raise AuthError("Your verification request expired. Please start signup again.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    # Deliver first; only rotate the stored code after Resend accepts the email.
    # If delivery fails, the previous code remains usable instead of locking the user out.
    _send_signup_code(email, row["name"], code)
    db.execute("UPDATE signup_verifications SET code_hash = %s, expires_at = now() + interval '10 minutes', attempts = 0 WHERE email = %s",
               (_verification_digest(email, code), email))
    return {"sent": True, "email": email}


def verify_signup(body, ip):
    email = (body.get("email") or "").strip().lower()
    code = re.sub(r"\D", "", body.get("verification_code") or "")
    if not EMAIL_RE.match(email) or len(code) != 6:
        raise AuthError("Enter the 6-digit code sent to your email.")
    if not allow(f"signup_verify:{ip}", 30, 900):
        raise AuthError("Too many verification attempts. Please wait and try again.")
    row = db.one("""SELECT email, name, pw_salt, pw_hash, code_hash, ref_code
                    FROM signup_verifications
                    WHERE email = %s AND expires_at > now() AND attempts < 5""", (email,))
    if not row:
        raise AuthError("That code expired or is no longer valid. Request a new one.")
    if not hmac.compare_digest(row["code_hash"], _verification_digest(email, code)):
        db.execute("UPDATE signup_verifications SET attempts = attempts + 1 WHERE email = %s", (email,))
        raise AuthError("That verification code is incorrect.")
    if db.one("SELECT 1 FROM users WHERE email = %s", (email,)):
        db.execute("DELETE FROM signup_verifications WHERE email = %s", (email,))
        raise AuthError("An account with this email already exists. Sign in instead.")

    def go(c):
        with c.transaction():
            pending = c.execute(
                "SELECT * FROM signup_verifications WHERE email = %s AND expires_at > now() AND attempts < 5 FOR UPDATE",
                (email,),
            ).fetchone()
            if not pending or not hmac.compare_digest(pending["code_hash"], _verification_digest(email, code)):
                raise AuthError("That verification code expired or is no longer valid. Request a new one.")
            if c.execute("SELECT 1 FROM users WHERE email = %s", (email,)).fetchone():
                raise AuthError("An account with this email already exists. Sign in instead.")
            user = _create_user(c, uuid.uuid4(), email, pending["name"], bytes(pending["pw_salt"]), bytes(pending["pw_hash"]))
            c.execute("UPDATE users SET terms_accepted_at = now() WHERE id = %s", (user["id"],))
            referrals.attach(c, user, pending["ref_code"])
            c.execute("DELETE FROM signup_verifications WHERE email = %s", (email,))
            return user
    return db.run(go)

def login(body, ip, legacy_lookup=None):
    """legacy_lookup(email) -> old Blob-stored record, used once to move pre-database accounts."""
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    if not EMAIL_RE.match(email):
        raise AuthError("Wrong email or password.")
    _check_login_throttle(email, ip)
    user = db.one(f"SELECT {USER_COLS}, pw_salt, pw_hash FROM users WHERE email = %s", (email,))
    if not user and legacy_lookup:
        old = legacy_lookup(email)
        if old and hmac.compare_digest(bytes.fromhex(old["hash"]), _hash(password, bytes.fromhex(old["salt"]))):
            def go(c):
                with c.transaction():
                    return _create_user(c, uuid.UUID(hex=old["uid"]), email, old.get("name") or email.split("@")[0],
                                        bytes.fromhex(old["salt"]), bytes.fromhex(old["hash"]))
            db.run(go)
            user = db.one(f"SELECT {USER_COLS}, pw_salt, pw_hash FROM users WHERE email = %s", (email,))
    if user and not user["has_password"]:
        raise AuthError("This account uses Google. Tap \"Continue with Google\" to sign in.")
    ok = bool(user) and hmac.compare_digest(bytes(user["pw_hash"]), _hash(password, bytes(user["pw_salt"])))
    _record_attempt(email, ip, ok)
    if not ok:
        raise AuthError("Wrong email or password.")
    if user["disabled"]:
        raise AuthError("This account has been disabled.")
    is_admin = user["is_admin"] or email in ADMIN_EMAILS
    db.execute("UPDATE users SET last_login_at = now(), is_admin = %s WHERE id = %s", (is_admin, user["id"]))
    user["is_admin"] = is_admin
    return user


def _google_tokeninfo(credential):
    """Ask Google to check a Sign in with Google ID token. Returns its claims, or None."""
    # POST so the token never appears in a URL (and so in request logs).
    r = httpx.post("https://oauth2.googleapis.com/tokeninfo", data={"id_token": credential}, timeout=10)
    return r.json() if r.status_code == 200 else None


def google_login(body, ip):
    """Sign in, or create the account on first use, with a Google ID token from the browser."""
    if not GOOGLE_CLIENT_ID:
        raise AuthError("Google sign-in is not set up.")
    credential = body.get("credential") or ""
    claims = _google_tokeninfo(credential) if 20 < len(credential) < 8000 else None
    if (not claims or claims.get("aud") != GOOGLE_CLIENT_ID
            or claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com")
            or str(claims.get("email_verified")).lower() != "true" or int(claims.get("exp") or 0) < time.time()):
        raise AuthError("Google sign-in failed. Please try again.")
    email = (claims.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("Google did not share a usable email address.")
    sub = str(claims.get("sub") or "")
    user = db.one(f"SELECT {USER_COLS} FROM users WHERE email = %s", (email,))
    if not user:
        if SIGNUP_CODE:
            raise AuthError("New accounts need an invite code. Create your account with email instead.")
        if not allow(f"signup:{ip}", 10, 3600):
            raise AuthError("Too many new accounts from this network. Try again in an hour.")
        name = re.sub(r"\s+", " ", claims.get("name") or "").strip()[:40] or email.split("@")[0]
        salt = os.urandom(16)

        def go(c):
            with c.transaction():
                if c.execute("SELECT 1 FROM users WHERE email = %s", (email,)).fetchone():
                    return None  # created by a parallel request; fall through to sign-in
                u = _create_user(c, uuid.uuid4(), email, name, salt, _hash(os.urandom(32).hex(), salt))
                c.execute("UPDATE users SET has_password = false, google_sub = %s, terms_accepted_at = now() "
                          "WHERE id = %s", (sub, u["id"]))
                u["has_password"] = False
                referrals.attach(c, u, body.get("ref"))
                return u
        user = db.run(go) or db.one(f"SELECT {USER_COLS} FROM users WHERE email = %s", (email,))
        user["new"] = True
    if user["disabled"]:
        raise AuthError("This account has been disabled.")
    is_admin = user["is_admin"] or email in ADMIN_EMAILS
    db.execute("UPDATE users SET last_login_at = now(), is_admin = %s, google_sub = coalesce(google_sub, %s) "
               "WHERE id = %s", (is_admin, sub, user["id"]))
    user["is_admin"] = is_admin
    return user


def verify_password(user_id, password):
    row = db.one("SELECT pw_salt, pw_hash, has_password FROM users WHERE id = %s", (user_id,))
    if row and not row["has_password"]:  # Google-only account: no password to ask for
        if (password or "").strip().upper() != "DELETE":
            raise AuthError("Type DELETE to confirm.")
        return
    if not row or not hmac.compare_digest(bytes(row["pw_hash"]), _hash(password or "", bytes(row["pw_salt"]))):
        raise AuthError("That password is not correct.")


def delete_user(user_id):
    """Erase the account. Ledger, jobs and voice rows go with it (ON DELETE CASCADE)."""
    db.execute("DELETE FROM users WHERE id = %s", (user_id,))


def sign_out_everywhere(user_id):
    db.execute("UPDATE users SET session_version = session_version + 1 WHERE id = %s", (user_id,))


# ---------------------------------------------------------------- admin
def admin_users(query=""):
    q = f"%{query.strip().lower()}%"
    return db.all_rows("""
        SELECT u.id, u.email, u.name, u.plan, u.credits, u.is_admin, u.disabled, u.created_at, u.last_login_at,
               coalesce(-sum(l.delta) FILTER (WHERE l.kind IN ('usage','adjust','refund') AND l.created_at > u.period_start), 0) AS used_this_period
        FROM users u LEFT JOIN credit_ledger l ON l.user_id = u.id
        WHERE u.email LIKE %s OR lower(u.name) LIKE %s
        GROUP BY u.id ORDER BY u.created_at DESC LIMIT 200""", (q, q))


def admin_delete_user(user_id):
    """Permanently remove a non-admin account; payment rows remain for accounting."""
    row = db.one("SELECT is_admin FROM users WHERE id = %s", (user_id,))
    if not row:
        return False
    if row["is_admin"]:
        raise ValueError("Admin accounts cannot be deleted from this panel.")
    db.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return True


def admin_set_plan(user_id, plan):
    if plan not in billing.PLANS:
        raise ValueError("Unknown plan.")
    db.execute("UPDATE users SET plan = %s WHERE id = %s", (plan, user_id))


def admin_set_disabled(user_id, disabled):
    db.execute("UPDATE users SET disabled = %s, session_version = session_version + 1 WHERE id = %s", (disabled, user_id))
