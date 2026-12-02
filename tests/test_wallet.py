import pytest

from backend import billing, db, wallet


def credits(c):
    return c.get("/api/me").json()["user"]["credits"]


class OutOfCredits(Exception):
    status_code = 402
    body = {"error": {"code": "insufficient_quota_error", "message": "Insufficient credits"}}


def test_free_plan_is_a_one_time_trial():
    assert billing.PLANS["free"]["monthly_credits"] == 0
    assert billing.PLANS["free"]["signup_credits"] == billing.SIGNUP_CREDITS


def test_wallet_estimate_follows_spending(make_user, sarvam):
    admin, user = make_user("admin@example.com"), make_user("u@example.com")
    assert admin.get("/api/sarvamwallet").json()["estimate"] is None
    assert user.get("/api/sarvamwallet").status_code == 403
    assert admin.post("/api/adminwallet", json={"kind": "balance", "amount": "1000"}).status_code == 200
    user.post("/api/tts", json={"text": "x" * 1000})
    w = admin.get("/api/sarvamwallet").json()
    assert w["estimate"] == pytest.approx(1000 - 1000 * billing.SARVAM_COST_PER_CREDIT, abs=0.01)
    admin.post("/api/adminwallet", json={"kind": "topup", "amount": 500})
    assert admin.get("/api/sarvamwallet").json()["estimate"] == pytest.approx(w["estimate"] + 500, abs=0.01)
    assert admin.post("/api/adminwallet", json={"kind": "topup", "amount": "-5"}).status_code == 400


def test_low_wallet_pauses_free_users_only(make_user, sarvam):
    admin, free, paid = make_user("admin@example.com"), make_user("f@example.com"), make_user("p@example.com")
    db.execute("UPDATE users SET plan = 'starter', plan_expires_at = now() + interval '30 days' WHERE email = 'p@example.com'")
    admin.post("/api/adminwallet", json={"kind": "balance", "amount": 10})
    r = free.post("/api/tts", json={"text": "hello"})
    assert r.status_code == 503 and "paused" in r.json()["error"]
    assert credits(free) == billing.SIGNUP_CREDITS
    assert paid.post("/api/tts", json={"text": "hello"}).status_code == 200
    admin.post("/api/adminwallet", json={"kind": "topup", "amount": 5000})
    assert free.post("/api/tts", json={"text": "hello"}).status_code == 200


def test_sarvam_out_of_credits_is_friendly_refunded_and_flagged(make_user, sarvam):
    admin, user = make_user("admin@example.com"), make_user("u@example.com")
    sarvam.fail_tts = OutOfCredits("402")
    r = user.post("/api/tts", json={"text": "hello"})
    assert r.status_code == 503 and "credits were not used" in r.json()["error"]
    assert credits(user) == billing.SIGNUP_CREDITS
    assert admin.get("/api/sarvamwallet").json()["out_of_credits"] is True
    assert admin.get("/api/adminpayments").json()["wallet_alert"]["out"] is True
    admin.post("/api/adminwallet", json={"kind": "topup", "amount": 1000})
    assert admin.get("/api/sarvamwallet").json()["out_of_credits"] is False


def test_pay_as_you_go_customers_are_not_paused(make_user, sarvam):
    admin, user = make_user("admin@example.com"), make_user("g@example.com")
    p = user.post("/api/paycreate", json={"kind": "payg", "item": 10}).json()
    user.post("/api/paysubmit", json={"id": p["id"], "utr": "999988887777"})
    admin.post("/api/adminpayment", json={"id": p["id"], "action": "approve"})
    admin.post("/api/adminwallet", json={"kind": "balance", "amount": 10})
    assert user.post("/api/tts", json={"text": "hello"}).status_code == 200
