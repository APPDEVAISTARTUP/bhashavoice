import httpx

from backend import accounts, billing, referrals


def me(c):
    return c.get("/api/me").json()["user"]


def signup(base_url, email, ref=None, monkeypatch=None):
    # Referral tests use the same verified-signup flow as production, but capture
    # the one-time code instead of sending a real email.
    sent = {}
    if monkeypatch is not None:
        monkeypatch.setattr(accounts, "RESEND_API_KEY", "test-resend-key")
        monkeypatch.setattr(accounts, "EMAIL_FROM", "BhashaVoice Test <test@example.com>")
        monkeypatch.setattr(accounts, "_send_signup_code",
                            lambda to, name, code: sent.__setitem__(to, code))
    c = httpx.Client(base_url=base_url, timeout=30)
    r = c.post("/api/signup", json={"email": email, "password": "password123", "name": "Friend " + email[:3],
                                    "accept_terms": True, "ref": ref})
    assert r.status_code == 200 and r.json().get("verification_required"), r.text
    verified = c.post("/api/signupverify",
                      json={"email": email, "verification_code": sent[email]})
    assert verified.status_code == 200, verified.text
    return c


def pay(user, admin, rupees, utr):
    p = user.post("/api/paycreate", json={"kind": "payg", "item": rupees}).json()
    user.post("/api/paysubmit", json={"id": p["id"], "utr": utr})
    assert admin.post("/api/adminpayment", json={"id": p["id"], "action": "approve"}).status_code == 200


def test_invite_bonus_then_reward_once_on_first_payment(base_url, make_user, monkeypatch):
    admin = make_user("admin@example.com")
    inviter = make_user("inviter@example.com", name="Riya Sharma")
    r = inviter.get("/api/referral").json()
    assert r == {"code": r["code"], "joined": 0, "paid": 0, "earned": 0, "bonus": referrals.BONUS, "reward": referrals.REWARD}
    assert inviter.get("/api/referral").json()["code"] == r["code"]  # stable
    info = httpx.get(base_url + "/api/refinfo", params={"code": r["code"].lower()}).json()
    assert info["inviter"] == {"name": "Riya", "bonus": referrals.BONUS}

    friend = signup(base_url, "friend@example.com", r["code"], monkeypatch)
    assert me(friend)["credits"] == billing.SIGNUP_CREDITS + referrals.BONUS
    before = me(inviter)["credits"]
    assert inviter.get("/api/referral").json()["joined"] == 1

    pay(friend, admin, 10, "100020003000")
    assert me(inviter)["credits"] == before + referrals.REWARD
    pay(friend, admin, 20, "100020003001")
    assert me(inviter)["credits"] == before + referrals.REWARD  # only the first payment counts
    s = inviter.get("/api/referral").json()
    assert (s["joined"], s["paid"], s["earned"]) == (1, 1, referrals.REWARD)


def test_unknown_or_bad_codes_are_ignored(base_url, monkeypatch):
    c = signup(base_url, "nobody@example.com", "ZZZZZZ", monkeypatch)
    assert me(c)["credits"] == billing.SIGNUP_CREDITS
    c = signup(base_url, "weird@example.com", "../'; DROP", monkeypatch)
    assert me(c)["credits"] == billing.SIGNUP_CREDITS
    assert httpx.get(base_url + "/api/refinfo", params={"code": "nope!"}).json()["inviter"] is None
