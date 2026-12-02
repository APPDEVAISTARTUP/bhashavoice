from backend import billing, db


def me(c):
    return c.get("/api/me").json()["user"]


def buy(c, kind="plan", item="starter"):
    r = c.post("/api/paycreate", json={"kind": kind, "item": item})
    assert r.status_code == 200, r.text
    return r.json()


def test_payment_request_shows_upi_details(make_user):
    c = make_user()
    p = buy(c)
    assert p["amount_inr"] == billing.PLANS["starter"]["price_inr"] and p["status"] == "pending"
    assert p["upi_uri"].startswith("upi://pay?pa=bhashavoice%40testupi") and "am=499.00" in p["upi_uri"]
    assert p["ref"] in p["upi_uri"] and p["qr_svg"].startswith("<svg")


def test_plan_purchase_flow(make_user):
    user, admin = make_user("buyer@example.com"), make_user("admin@example.com")
    p = buy(user)
    assert user.post("/api/paysubmit", json={"id": p["id"], "utr": "12345"}).status_code == 400   # not 12 digits
    assert user.post("/api/paysubmit", json={"id": p["id"], "utr": "4123 5678 9012"}).json()["status"] == "submitted"
    assert user.post("/api/adminpayment", json={"id": p["id"], "action": "approve"}).status_code == 403
    waiting = admin.get("/api/adminpayments").json()
    assert waiting["waiting"] == 1 and waiting["payments"][0]["utr"] == "412356789012"
    assert admin.post("/api/adminpayment", json={"id": p["id"], "action": "approve"}).json()["status"] == "approved"
    assert admin.post("/api/adminpayment", json={"id": p["id"], "action": "approve"}).status_code == 400  # only once
    u = me(user)
    assert u["plan"] == "starter" and u["credits"] == billing.PLANS["starter"]["monthly_credits"] and u["plan_expires_at"]
    assert user.get("/api/payments").json()["payments"][0]["status"] == "approved"


def test_same_utr_cannot_be_used_twice(make_user):
    a, b = make_user("a@example.com"), make_user("b@example.com")
    pa, pb = buy(a), buy(b)
    assert a.post("/api/paysubmit", json={"id": pa["id"], "utr": "999988887777"}).status_code == 200
    r = b.post("/api/paysubmit", json={"id": pb["id"], "utr": "999988887777"})
    assert r.status_code == 400 and "already been used" in r.json()["error"]


def test_top_up_adds_credits_and_reject_adds_nothing(make_user):
    user, admin = make_user("p@example.com"), make_user("admin@example.com")
    good, bad = buy(user, "payg", "100"), buy(user, "payg", "300")
    user.post("/api/paysubmit", json={"id": good["id"], "utr": "111122223333"})
    user.post("/api/paysubmit", json={"id": bad["id"], "utr": "444455556666"})
    admin.post("/api/adminpayment", json={"id": good["id"], "action": "approve"})
    admin.post("/api/adminpayment", json={"id": bad["id"], "action": "reject", "note": "No such payment received"})
    assert me(user)["credits"] == 10_000 + 100 * billing.PAYG["credits_per_rupee"]


def test_others_cannot_touch_my_payment_and_limits(make_user):
    a, b = make_user("a@example.com"), make_user("b@example.com")
    p = buy(a)
    assert b.post("/api/paysubmit", json={"id": p["id"], "utr": "123412341234"}).status_code == 400
    assert b.get("/api/payment", params={"id": p["id"]}).status_code == 400
    buy(a), buy(a)
    assert a.post("/api/paycreate", json={"kind": "plan", "item": "pro"}).status_code == 400   # max 3 open
    assert a.post("/api/paycancel", json={"id": p["id"]}).status_code == 200
    assert a.post("/api/paycreate", json={"kind": "plan", "item": "free"}).status_code == 400  # not for sale


def test_unrenewed_plan_falls_back_to_free(make_user):
    user, admin = make_user("r@example.com"), make_user("admin@example.com")
    p = buy(user, "plan", "creator")
    user.post("/api/paysubmit", json={"id": p["id"], "utr": "555566667777"})
    admin.post("/api/adminpayment", json={"id": p["id"], "action": "approve"})
    db.execute("UPDATE users SET credits = 5, period_start = now() - interval '31 days', "
               "plan_expires_at = now() - interval '1 day' WHERE email = 'r@example.com'")
    u = me(user)
    assert u["plan"] == "free" and u["credits"] == 5  # trial credits never refill


def test_deleting_an_account_keeps_payment_records(make_user):
    user = make_user("leaver@example.com", "password123")
    buy(user, "payg", "50")
    user.post("/api/deleteaccount", json={"password": "password123"})
    row = db.one("SELECT email, user_id FROM payments")
    assert row["email"] == "leaver@example.com" and row["user_id"] is None


def test_pay_as_you_go_any_amount_from_ten_rupees(make_user):
    user, admin = make_user("payg@example.com"), make_user("admin@example.com")
    for bad in ("9", "0", "abc", "10.5", "100001"):
        assert user.post("/api/paycreate", json={"kind": "payg", "item": bad}).status_code == 400
    p = user.post("/api/paycreate", json={"kind": "payg", "item": 37}).json()
    rate = billing.PAYG["credits_per_rupee"]
    assert p["amount_inr"] == 37 and p["credits"] == 37 * rate and "am=37.00" in p["upi_uri"]
    before = me(user)["credits"]
    user.post("/api/paysubmit", json={"id": p["id"], "utr": "123412341234"})
    assert admin.post("/api/adminpayment", json={"id": p["id"], "action": "approve"}).json()["status"] == "approved"
    u = me(user)
    assert u["credits"] == before + 37 * rate and u["plan"] == "free"
    assert user.get("/api/usage").json()["has_paid"] is True
