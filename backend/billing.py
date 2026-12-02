"""Credits: plans, prices and an append-only ledger.

Every balance change happens in one transaction that updates users.credits with a
guarded UPDATE (so two requests can't both spend the same credits) and appends a
credit_ledger row with the balance after the change.
"""

import math
from datetime import timedelta

from . import db

# Monthly credit allowance per plan. Prices are display-only until payments are added.
PLANS = {
    "free":    {"name": "Free",    "monthly_credits": 10_000,    "price_inr": 0},
    "starter": {"name": "Starter", "monthly_credits": 100_000,   "price_inr": 499},
    "creator": {"name": "Creator", "monthly_credits": 500_000,   "price_inr": 1_999},
    "pro":     {"name": "Pro",     "monthly_credits": 2_000_000, "price_inr": 5_999},
}
PERIOD = timedelta(days=30)

# One-time credit top-ups, bought on top of any plan.
PACKS = {
    "pack_20k": {"name": "20,000 credits", "credits": 20_000, "price_inr": 99},
    "pack_60k": {"name": "60,000 credits", "credits": 60_000, "price_inr": 249},
}

# What each feature costs, in credits. Tune these against the Sarvam bill.
PRICES = {
    "tts_char":           {"credits": 1,   "unit": "character",          "label": "Text to Speech"},
    "clone_char":         {"credits": 2,   "unit": "character",          "label": "Cloned voice speech"},
    "save_voice":         {"credits": 1000, "unit": "voice",             "label": "Save to My Voices"},
    "stt_second":         {"credits": 5,   "unit": "second of audio",    "label": "Speech to Text"},
    "dub_clip_second":    {"credits": 10,  "unit": "second of audio",    "label": "Voice translate (plus speech characters)"},
    "agent_turn":         {"credits": 20,  "unit": "reply",              "label": "Voice Agent reply (plus speech)"},
    "video_dub_second":   {"credits": 40,  "unit": "second per language", "label": "Video dubbing"},
}


def price(key, units=1):
    return max(1, math.ceil(PRICES[key]["credits"] * units))


class InsufficientCredits(Exception):
    def __init__(self, needed, balance):
        self.needed, self.balance = needed, balance
        super().__init__(f"Not enough credits: this needs {needed:,} and you have {max(balance, 0):,}. "
                         "Your credits refill every 30 days, or ask for a plan upgrade.")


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

    def __init__(self, user_id, feature, units=1, amount=None, ref=None):
        self.user_id, self.feature, self.units, self.ref = user_id, feature, units, ref
        self.amount = amount if amount is not None else price(feature, units)
        self.charged = 0
        self.balance = None

    def __enter__(self):
        if self.user_id:
            self.balance = change(self.user_id, -self.amount, "usage", self.feature, self.units, self.ref)
            self.charged = self.amount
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
