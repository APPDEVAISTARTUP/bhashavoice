"""Credits: plans, prices and an append-only ledger.

Every balance change happens in one transaction that updates users.credits with a
guarded UPDATE (so two requests can't both spend the same credits) and appends a
credit_ledger row with the balance after the change.
"""

import math
import os
from datetime import timedelta

from . import db

# Free accounts get a one-time trial grant at sign-up and no monthly refill.
SIGNUP_CREDITS = int(os.environ.get("FREE_SIGNUP_CREDITS") or 2500)

# Monthly credit allowance per paid plan (bought by UPI, see payments.py).
PLANS = {
    "free":    {"name": "Free",    "monthly_credits": 0,         "price_inr": 0, "signup_credits": SIGNUP_CREDITS},
    "starter": {"name": "Starter", "monthly_credits": 100_000,   "price_inr": 499},
    "creator": {"name": "Creator", "monthly_credits": 450_000,   "price_inr": 1_999},
    "pro":     {"name": "Pro",     "monthly_credits": 1_400_000, "price_inr": 5_999},
}
PERIOD = timedelta(days=30)

# Fixed one-time packs (none for now: pay as you go covers top-ups).
PACKS = {}

# Pay as you go: add any amount (Rs 10 and up) by UPI and get credits at a flat rate.
#
# Credits per rupee, cheapest for the user last. Every option stays above our worst-case Sarvam
# cost of Rs 0.00354 a credit (282 credits per rupee), so no way of buying loses money:
#   Pay as you go  150 / Rs  (Rs 0.0067 a credit, ~47% margin)
#   Starter        200 / Rs  (Rs 0.0050, ~29%)
#   Creator        225 / Rs  (Rs 0.0044, ~20%)
#   Pro            233 / Rs  (Rs 0.0043, ~17%)
# Subscriptions give more per rupee, but their credits reset monthly; pay-as-you-go credits never expire.
PAYG = {"credits_per_rupee": int(os.environ.get("CREDITS_PER_RUPEE") or 150), "min_inr": 10, "max_inr": 10_000}

# What each feature costs, in credits. Set from Sarvam's pay-as-you-go rates (+18% GST) so that
# no feature costs us more than SARVAM_COST_PER_CREDIT for each credit it charges:
#   Bulbul v3 TTS    Rs 3.00 / 1,000 chars  -> 1 credit per character   (Rs 0.00354 / credit)
#   Cloned voice TTS Rs 2.00 / 1,000 chars  -> 2 credits per character  (Rs 0.00118 / credit)
#   Speech to text   Rs 0.49-0.59 / minute  -> 5 credits per second     (Rs 0.0023 / credit)
#   Voice translate  STT + translation (Rs 2.00 / 1,000 chars, ~13 chars/s) -> 15 credits per second
#   Agent reply      sarvam-105b Rs 10 in / Rs 25 out per 1M tokens + language id -> 20 credits
#   Video dubbing    Rs 40 / minute per language -> 200 credits per second (Rs 0.00393 / credit)
PRICES = {
    "tts_char":           {"credits": 1,   "unit": "character",          "label": "Text to Speech"},
    "clone_char":         {"credits": 2,   "unit": "character",          "label": "Cloned voice speech"},
    "save_voice":         {"credits": 1000, "unit": "voice",             "label": "Save to My Voices"},
    "stt_second":         {"credits": 5,   "unit": "second of audio",    "label": "Speech to Text"},
    "dub_clip_second":    {"credits": 15,  "unit": "second of audio",    "label": "Voice translate (plus speech characters)"},
    "interpret_second":   {"credits": 15,  "unit": "second of speech",   "label": "Live interpreter (plus speech characters)"},
    "agent_turn":         {"credits": 20,  "unit": "reply",              "label": "Voice Agent reply (plus speech)"},
    "creator_analysis":   {"credits": 50,  "unit": "analysis",           "label": "Podcast content analysis"},
    "video_dub_second":   {"credits": 200, "unit": "second per language", "label": "Video dubbing"},
    "audiobook_translate_char": {"credits": 1, "unit": "input character", "label": "Audiobook translation"},
}


# Upper bound of what one spent credit costs on the Sarvam bill (Bulbul v3 incl. GST). Used to
# estimate the Sarvam wallet balance; most features cost less than this per credit.
SARVAM_COST_PER_CREDIT = 3.0 / 1000 * 1.18

# Sarvam pay-as-you-go rates (excl. GST), shown to admins next to the wallet estimate.
SARVAM_RATES = [
    ("Text to Speech (Bulbul v3)", "Rs 3.00 / 1,000 characters"),
    ("Text to Speech (Bulbul v4 Flash)", "Rs 2.00 / 1,000 characters"),
    ("Cloned voice speech", "Rs 2.00 / 1,000 characters"),
    ("Speech to Text", "Rs 0.49 / minute (Rs 0.59 with speakers)"),
    ("Translation", "Rs 2.00 / 1,000 characters"),
    ("Language detection", "Rs 0.35 / 1,000 characters"),
    ("Chat (sarvam-105b)", "Rs 10 in / Rs 25 out per 1M tokens"),
    ("Dubbing", "Rs 40 / minute per language"),
]


def price(key, units=1):
    return max(1, math.ceil(PRICES[key]["credits"] * units))


class InsufficientCredits(Exception):
    def __init__(self, needed, balance):
        self.needed, self.balance = needed, balance
        super().__init__(f"Not enough credits: this needs {needed:,} and you have {max(balance, 0):,}. "
                         "Add money or pick a plan on the Billing page.")


def _apply(c, user_id, delta, kind, feature=None, units=None, ref=None, note=None, guard=True):
    """Change the balance by delta inside the caller's transaction. Returns the new balance."""
    if delta < 0 and guard:
        row = c.execute("UPDATE users SET credits = credits + %s WHERE id = %s AND credits >= %s RETURNING credits",
                        (delta, user_id, -delta)).fetchone()
        if not row:
            bal = c.execute("SELECT credits FROM users WHERE id = %s", (user_id,)).fetchone()
            raise InsufficientCredits(-delta, bal["credits"] if bal else 0)
    else:
        row = c.execute("UPDATE users SET credits = credits + %s WHERE id = %s RETURNING credits",
                        (delta, user_id)).fetchone()
    c.execute("INSERT INTO credit_ledger (user_id, delta, balance_after, kind, feature, units, ref, note) "
              "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
              (user_id, delta, row["credits"], kind, feature, units, ref, note))
    return row["credits"]


def change(user_id, delta, kind, feature=None, units=None, ref=None, note=None, guard=True):
    def go(c):
        with c.transaction():
            return _apply(c, user_id, delta, kind, feature, units, ref, note, guard)
    return db.run(go)


def refill_if_due(user_id):
    """Monthly allowance: once a period has passed, top the balance up to the plan's amount
    (unused credits don't roll over; a balance above the allowance is kept)."""
    def go(c):
        with c.transaction():
            u = c.execute("SELECT plan, credits, period_start, plan_expires_at FROM users WHERE id = %s FOR UPDATE",
                          (user_id,)).fetchone()
            if not u:
                return None
            now = c.execute("SELECT now() AS t").fetchone()["t"]
            if now < u["period_start"] + PERIOD:
                return u["credits"]
            periods = int((now - u["period_start"]) / PERIOD)
            c.execute("UPDATE users SET period_start = period_start + %s WHERE id = %s", (PERIOD * periods, user_id))
            if u["plan"] != "free" and u["plan_expires_at"] and u["plan_expires_at"] <= now:
                c.execute("UPDATE users SET plan = 'free', plan_expires_at = NULL WHERE id = %s", (user_id,))
                u["plan"] = "free"  # a paid month that wasn't renewed
            allowance = PLANS.get(u["plan"], PLANS["free"])["monthly_credits"]
            if u["credits"] < allowance:
                return _apply(c, user_id, allowance - u["credits"], "grant", note=f"Monthly {u['plan']} credits")
            return u["credits"]
    return db.run(go)


class Bill:
    """Charge up front, settle to the real cost afterwards, refund everything on failure.

        with Bill(user_id, "tts_char", units=len(text)) as bill:
            ...do the work...
            bill.settle(price("tts_char", actual_units), units=actual_units)   # optional
    """

    def __init__(self, user_id, feature, units=1, amount=None, ref=None, at_least=None):
        self.user_id, self.feature, self.units, self.ref = user_id, feature, units, ref
        self.amount = amount if amount is not None else price(feature, units)
        # When the up-front amount is only a worst-case guess (e.g. a clip of unknown length), a
        # balance of at least `at_least` is enough to start: we hold what there is and settle after.
        self.at_least = min(at_least, self.amount) if at_least else None
        self.charged = 0
        self.balance = None

    def __enter__(self):
        if self.user_id:
            amount = self.amount
            try:
                self.balance = change(self.user_id, -amount, "usage", self.feature, self.units, self.ref)
            except InsufficientCredits as e:
                if not self.at_least or e.balance < self.at_least:
                    raise InsufficientCredits(self.at_least or amount, e.balance) from None
                amount = e.balance
                self.balance = change(self.user_id, -amount, "usage", self.feature, self.units, self.ref)
            self.charged = amount
        return self

    def settle(self, amount, units=None, feature=None):
        """Bring the total charge to `amount` (work is done, so this may go below zero)."""
        if not self.user_id:
            return
        diff = amount - self.charged
        if diff:
            self.balance = change(self.user_id, -diff, "adjust", feature or self.feature, units, self.ref,
                                  "Actual usage", guard=False)
            self.charged = amount

    def __exit__(self, exc_type, *_):
        if exc_type and self.user_id and self.charged:
            self.balance = change(self.user_id, self.charged, "refund", self.feature, self.units, self.ref,
                                  "Refunded: the request failed")
            self.charged = 0
        return False


def hold_job(user_id, job_id, kind, name, detail, amount, params):
    """Reserve credits for a background job and record it."""
    def go(c):
        with c.transaction():
            bal = _apply(c, user_id, -amount, "usage", f"{kind}_job", ref=job_id, note=f"Reserved for {name}")
            c.execute("INSERT INTO jobs (id, user_id, kind, name, detail, credits_held, credits_charged, params) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                      (job_id, user_id, kind, name, detail, amount, amount, db.Jsonb(params)))
            return bal
    return db.run(go)


def finish_job(job_id, ok, actual_amount=None, units=None):
    """Settle a job exactly once: charge the real cost (or refund all of it on failure)."""
    def go(c):
        with c.transaction():
            job = c.execute("UPDATE jobs SET status = %s, finished_at = now() WHERE id = %s AND status = 'running' "
                            "RETURNING user_id, kind, name, credits_charged", ("done" if ok else "failed", job_id)).fetchone()
            if not job:
                return None
            target = (actual_amount if actual_amount is not None else job["credits_charged"]) if ok else 0
            diff = target - job["credits_charged"]
            if diff:
                _apply(c, job["user_id"], -diff, "adjust" if ok else "refund", f"{job['kind']}_job", units, job_id,
                       f"Final cost for {job['name']}" if ok else f"Refunded: {job['name']} failed", guard=False)
                c.execute("UPDATE jobs SET credits_charged = %s WHERE id = %s", (target, job_id))
            return target
    return db.run(go)
