"""Referrals: invite friends with a link, both sides earn credits.

- The friend who signs up through someone's link gets BONUS extra credits straight away.
- The person who invited them gets REWARD credits once, when that friend's first payment is
  approved. Paying first keeps fake sign-ups from farming free credits.
"""

import os
import re
import secrets

import psycopg

from . import billing, db

BONUS = int(os.environ.get("REFERRAL_BONUS") or 250)     # for the new friend, at sign-up
REWARD = int(os.environ.get("REFERRAL_REWARD") or 1000)  # for the inviter, on the friend's first payment
_CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"^[A-Z0-9]{4,12}$")


def code_for(user_id):
    """The user's invite code, created on first use."""
    row = db.one("SELECT ref_code FROM users WHERE id = %s", (user_id,))
    if row and row["ref_code"]:
        return row["ref_code"]
    for _ in range(8):
        code = "".join(secrets.choice(_CODE_CHARS) for _ in range(6))
        try:
            row = db.one("UPDATE users SET ref_code = coalesce(ref_code, %s) WHERE id = %s RETURNING ref_code",
                         (code, user_id))
            return row["ref_code"]
        except psycopg.errors.UniqueViolation:
            continue
    raise RuntimeError("Could not create an invite code. Try again.")


def _clean(code):
    code = (code or "").strip().upper()
    return code if CODE_RE.match(code) else None


def inviter(code):
    """Public details of the person behind an invite code, for the sign-up page."""
    code = _clean(code)
    row = db.one("SELECT name FROM users WHERE ref_code = %s AND NOT disabled", (code,)) if code else None
    return {"name": row["name"].split(" ")[0], "bonus": BONUS} if row else None


def attach(c, new_user, code):
    """Inside the sign-up transaction: link the new account to its inviter and add the bonus."""
    code = _clean(code)
    if not code:
        return
    ref = c.execute("SELECT id, email FROM users WHERE ref_code = %s AND NOT disabled", (code,)).fetchone()
    if not ref or ref["id"] == new_user["id"] or ref["email"] == new_user["email"]:
        return
    c.execute("UPDATE users SET referred_by = %s WHERE id = %s", (ref["id"], new_user["id"]))
    if BONUS > 0:
        new_user["credits"] = billing._apply(c, new_user["id"], BONUS, "referral",
                                             note="Bonus for joining with a friend's invite")


def reward_on_payment(c, user_id, payment_ref):
    """Inside the payment-approval transaction: pay the inviter once, on the friend's first payment."""
    u = c.execute("SELECT referred_by, referral_rewarded, name FROM users WHERE id = %s FOR UPDATE",
                  (user_id,)).fetchone()
    if not u or not u["referred_by"] or u["referral_rewarded"]:
        return
    c.execute("UPDATE users SET referral_rewarded = true WHERE id = %s", (user_id,))
    inviter_row = c.execute("SELECT id FROM users WHERE id = %s AND NOT disabled", (u["referred_by"],)).fetchone()
    if inviter_row and REWARD > 0:
        billing._apply(c, inviter_row["id"], REWARD, "referral", ref=payment_ref,
                       note=f"Your friend {u['name'].split(' ')[0]} made their first payment")


def summary(user_id):
    code = code_for(user_id)
    s = db.one("""SELECT count(*) AS joined, count(*) FILTER (WHERE referral_rewarded) AS paid
                  FROM users WHERE referred_by = %s""", (user_id,))
    earned = db.one("SELECT COALESCE(SUM(delta), 0) AS n FROM credit_ledger WHERE user_id = %s AND kind = 'referral' "
                    "AND ref IS NOT NULL", (user_id,))
    return {"code": code, "joined": int(s["joined"]), "paid": int(s["paid"]), "earned": int(earned["n"]),
            "bonus": BONUS, "reward": REWARD}
