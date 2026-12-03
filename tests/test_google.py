import time

import httpx
import pytest

from backend import accounts, billing

CLIENT = "test-client.apps.googleusercontent.com"


@pytest.fixture
def google(monkeypatch):
    """Pretend Google's tokeninfo endpoint: the 'credential' is a key into this dict."""
    tokens = {}
    monkeypatch.setattr(accounts, "_google_tokeninfo", lambda cred: tokens.get(cred))

    def token(email, aud=CLIENT, verified="true", name="Asha Devi", exp=None):
        cred = f"cred-{len(tokens)}-" + "x" * 30
        tokens[cred] = {"aud": aud, "iss": "https://accounts.google.com", "email": email, "email_verified": verified,
                        "sub": "1234" + email, "name": name, "exp": str(exp or int(time.time()) + 600)}
        return cred
    return token


def client(base_url):
    return httpx.Client(base_url=base_url, timeout=30)


def test_first_google_sign_in_creates_the_account(base_url, google):
    c = client(base_url)
    r = c.post("/api/google", json={"credential": google("asha@gmail.com")})
    assert r.status_code == 200 and r.json()["new"] is True
    me = c.get("/api/me").json()
    assert me["google_client_id"] == CLIENT
    u = me["user"]
    assert u["email"] == "asha@gmail.com" and u["name"] == "Asha Devi" and u["has_password"] is False
    assert u["credits"] == billing.SIGNUP_CREDITS
    again = client(base_url).post("/api/google", json={"credential": google("asha@gmail.com")}).json()
    assert again["new"] is False and again["user"]["id"] == u["id"]


@pytest.mark.parametrize("kw", [{"aud": "someone-else"}, {"verified": "false"}, {"exp": 1}])
def test_bad_google_tokens_are_rejected(base_url, google, kw):
    r = client(base_url).post("/api/google", json={"credential": google("x@gmail.com", **kw)})
    assert r.status_code == 400 and "Google sign-in failed" in r.json()["error"]
    assert client(base_url).post("/api/google", json={"credential": "nonsense" * 5}).status_code == 400


def test_google_signs_into_an_existing_password_account(base_url, make_user, google):
    c = make_user("ravi@gmail.com")
    uid = c.get("/api/me").json()["user"]["id"]
    r = client(base_url).post("/api/google", json={"credential": google("ravi@gmail.com")})
    assert r.json()["user"]["id"] == uid and r.json()["user"]["has_password"] is True


def test_google_only_account_has_no_password_login_and_deletes_with_DELETE(base_url, google, sarvam):
    c = client(base_url)
    c.post("/api/google", json={"credential": google("g@gmail.com")})
    r = client(base_url).post("/api/login", json={"email": "g@gmail.com", "password": "anything123"})
    assert r.status_code == 400 and "Google" in r.json()["error"]
    assert c.post("/api/deleteaccount", json={"password": "nope"}).status_code == 400
    assert c.post("/api/deleteaccount", json={"password": "DELETE"}).status_code == 200


def test_admin_email_via_google_becomes_admin(base_url, google):
    r = client(base_url).post("/api/google", json={"credential": google("admin@example.com")})
    assert r.json()["user"]["is_admin"] is True


def test_google_sign_up_through_an_invite_gets_the_bonus(base_url, make_user, google):
    from backend import referrals
    code = make_user("host@example.com").get("/api/referral").json()["code"]
    r = client(base_url).post("/api/google", json={"credential": google("newbie@gmail.com"), "ref": code})
    assert r.json()["user"]["credits"] == billing.SIGNUP_CREDITS + referrals.BONUS


def test_session_survives_googles_g_state_cookie(base_url, google):
    """Google's script sets g_state={"i_l":0} on our site; it must not hide our session cookie."""
    c = client(base_url)
    c.post("/api/google", json={"credential": google("cookie@gmail.com")})
    session = c.cookies.get("bv_session")
    raw = httpx.get(base_url + "/api/me", headers={"Cookie": 'g_state={"i_l":0,"i_ll":1796311921000}; bv_session=' + session})
    assert raw.json()["user"]["email"] == "cookie@gmail.com"
