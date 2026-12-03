"""UPI payments with manual verification (no gateway).

The buyer pays the shown amount to UPI_ID from any UPI app, then enters the 12-digit UPI
reference (UTR). An admin checks it against their bank/UPI app and approves; approval
applies the plan or credits in the same transaction that marks the payment approved.
"""

import io
import os
import re
import secrets
import urllib.parse
import uuid

import psycopg

from . import billing, db, referrals

UPI_ID = os.environ.get("UPI_ID", "").strip()
UPI_NAME = os.environ.get("UPI_NAME", "BhashaVoice").strip()
ENABLED = bool(UPI_ID) and db.ENABLED
MAX_OPEN = 3
UTR_RE = re.compile(r"^\d{12}$")
_REF_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def catalog(kind, item):
    if kind == "plan" and item in billing.PLANS and billing.PLANS[item]["price_inr"] > 0:
        p = billing.PLANS[item]
        return p["name"] + " plan · 30 days", p["price_inr"], p["monthly_credits"]
    if kind == "pack" and item in billing.PACKS:
        p = billing.PACKS[item]
        return p["name"], p["price_inr"], p["credits"]
    if kind == "payg":
        rupees = int(item) if str(item or "").strip().isdigit() else 0
        lo, hi = billing.PAYG["min_inr"], billing.PAYG["max_inr"]
        if not lo <= rupees <= hi:
            raise ValueError(f"Enter a whole amount from ₹{lo} to ₹{hi:,}.")
        return f"Pay as you go · ₹{rupees:,}", rupees, rupees * billing.PAYG["credits_per_rupee"]
    raise ValueError("That plan or pack is not for sale.")


def upi_uri(ref, amount):
    q = urllib.parse.urlencode({"pa": UPI_ID, "pn": UPI_NAME, "am": f"{amount:.2f}", "cu": "INR",
                                "tn": f"BhashaVoice {ref}"}, quote_via=urllib.parse.quote)
    return "upi://pay?" + q


def qr_svg(text):
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=5, border=2, dark="#14151a", xmldecl=False)
    return buf.getvalue().decode()


def has_paid(user_id):
    return bool(db.one("SELECT 1 AS x FROM payments WHERE user_id = %s AND status = 'approved' LIMIT 1", (user_id,)))


def _public(row, with_pay=False):
    try:
        label = catalog(row["kind"], row["item"])[0]
    except ValueError:  # an item that has since been changed or withdrawn
        label = row["item"]
    out = {"id": str(row["id"]), "ref": row["ref"], "kind": row["kind"], "item": row["item"], "label": label,
           "amount_inr": row["amount_inr"], "credits": row["credits"], "status": row["status"], "utr": row["utr"],
           "note": row["note"], "created_at": int(row["created_at"].timestamp() * 1000)}
    if with_pay and row["status"] == "pending":
        uri = upi_uri(row["ref"], row["amount_inr"])
        out.update(upi_id=UPI_ID, upi_name=UPI_NAME, upi_uri=uri, qr_svg=qr_svg(uri))
    return out


def _require_enabled():
    if not ENABLED:
        raise ValueError("UPI payments are not set up yet.")


def create(user, kind, item):
    _require_enabled()
    label, amount, credits = catalog(kind, item)
    open_count = db.one("SELECT count(*) AS n FROM payments WHERE user_id = %s AND status IN ('pending','submitted')",
                        (user["id"],))["n"]
    if open_count >= MAX_OPEN:
        raise ValueError("You already have payments waiting. Finish or cancel them first.")
    for _ in range(5):
        ref = "BV" + "".join(secrets.choice(_REF_CHARS) for _ in range(6))
        try:
            row = db.one("INSERT INTO payments (id, user_id, email, ref, kind, item, amount_inr, credits) "
                         "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                         (uuid.uuid4(), user["id"], user["email"], ref, kind, item, amount, credits))
            return _public(row, with_pay=True)
        except psycopg.errors.UniqueViolation:
            continue
    raise RuntimeError("Could not create a payment reference. Try again.")


def _own(user, payment_id):
    try:
        pid = uuid.UUID(str(payment_id))
    except ValueError:
        raise ValueError("Unknown payment.")
    row = db.one("SELECT * FROM payments WHERE id = %s AND user_id = %s", (pid, user["id"]))
    if not row:
        raise ValueError("Unknown payment.")
    return row


def show(user, payment_id):
    return _public(_own(user, payment_id), with_pay=True)


def submit(user, payment_id, utr):
    _require_enabled()
    row = _own(user, payment_id)
    utr = re.sub(r"\s+", "", utr or "")
    if not UTR_RE.match(utr):
        raise ValueError("Enter the 12-digit UPI reference number (UTR) from your payment app.")
    if row["status"] != "pending":
        raise ValueError("This payment has already been submitted.")
    try:
        row = db.one("UPDATE payments SET status = 'submitted', utr = %s, submitted_at = now() "
                     "WHERE id = %s AND status = 'pending' RETURNING *", (utr, row["id"]))
    except psycopg.errors.UniqueViolation:
        raise ValueError("That UTR has already been used for another payment.")
    return _public(row)


def cancel(user, payment_id):
    row = _own(user, payment_id)
    if row["status"] != "pending":
        raise ValueError("Only unpaid requests can be cancelled.")
    db.execute("UPDATE payments SET status = 'cancelled' WHERE id = %s", (row["id"],))


def list_for(user):
    return [_public(r) for r in db.all_rows("SELECT * FROM payments WHERE user_id = %s AND status <> 'cancelled' "
                                            "ORDER BY created_at DESC LIMIT 50", (user["id"],))]


def admin_list(status="submitted"):
    rows = db.all_rows("SELECT * FROM payments WHERE (%s = 'all' OR status = %s) ORDER BY "
                       "coalesce(submitted_at, created_at) DESC LIMIT 200", (status, status))
    return [{**_public(r), "email": r["email"], "user_id": str(r["user_id"]) if r["user_id"] else None,
             "decided_by": r["decided_by"]} for r in rows]


def decide(admin, payment_id, approve, note=""):
    """Approve (apply the plan/credits) or reject a payment, exactly once."""
    try:
        pid = uuid.UUID(str(payment_id))
    except ValueError:
        raise ValueError("Unknown payment.")

    def go(c):
        with c.transaction():
            p = c.execute("SELECT * FROM payments WHERE id = %s FOR UPDATE", (pid,)).fetchone()
            if not p or p["status"] not in ("pending", "submitted"):
                raise ValueError("This payment was already decided or cancelled.")
            c.execute("UPDATE payments SET status = %s, note = %s, decided_at = now(), decided_by = %s WHERE id = %s",
                      ("approved" if approve else "rejected", (note or "")[:300] or None, admin["email"], pid))
            if not approve or not p["user_id"]:
                return p["status"]
            uid = p["user_id"]
            if p["kind"] in ("pack", "payg"):
                billing._apply(c, uid, p["credits"], "purchase", ref=p["ref"], note=f"Bought {p['credits']:,} credits")
            else:
                u = c.execute("SELECT plan, credits, plan_expires_at FROM users WHERE id = %s FOR UPDATE", (uid,)).fetchone()
                renewing = u["plan"] == p["item"] and u["plan_expires_at"]
                c.execute("UPDATE users SET plan = %s, period_start = now(), plan_expires_at = "
                          "(CASE WHEN %s THEN greatest(plan_expires_at, now()) ELSE now() END) + %s WHERE id = %s",
                          (p["item"], bool(renewing), billing.PERIOD, uid))
                if u["credits"] < p["credits"]:
                    billing._apply(c, uid, p["credits"] - u["credits"], "purchase", ref=p["ref"],
                                   note=f"{billing.PLANS[p['item']]['name']} plan for 30 days")
            referrals.reward_on_payment(c, uid, p["ref"])
            return "approved"
    return db.run(go)
