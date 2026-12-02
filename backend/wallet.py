"""Sarvam wallet tracker.

All AI calls run on the owner's single Sarvam account. Sarvam has no API to read the balance,
so the admin records what the Sarvam dashboard shows (or a recharge) and we estimate the
balance since then from credits spent, at SARVAM_COST_PER_CREDIT (an upper bound).

When the estimate falls below LOW_BALANCE, free-plan users are paused so the remaining
balance is kept for paying customers. When Sarvam itself answers "out of credits" (402),
we remember it and show an alert until the admin records a recharge.
"""

import os
import time

from . import billing, db

LOW_BALANCE = float(os.environ.get("SARVAM_LOW_BALANCE") or 300)  # rupees
_cache = {"at": 0.0, "value": None}


def record(admin, kind, amount, note=""):
    if kind not in ("balance", "topup"):
        raise ValueError("Unknown entry type.")
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        raise ValueError("Enter an amount in rupees.") from None
    if not 0 <= amount <= 10_000_000 or (kind == "topup" and amount <= 0):
        raise ValueError("Enter an amount in rupees.")
    db.execute("INSERT INTO sarvam_wallet (kind, amount_inr, note, created_by) VALUES (%s, %s, %s, %s)",
               (kind, amount, (note or "")[:200], admin["email"]))
    db.execute("DELETE FROM app_flags WHERE key = 'sarvam_out'")
    _cache["at"] = 0
    return status()


def mark_out_of_credits():
    db.execute("INSERT INTO app_flags (key, value) VALUES ('sarvam_out', '{}') "
               "ON CONFLICT (key) DO UPDATE SET updated_at = now()")
    _cache["at"] = 0


def _spent_credits_since(since):
    """Net credits spent on AI calls since a time (usage minus refunds and adjustments)."""
    sql = ("SELECT COALESCE(-SUM(delta), 0) AS n FROM credit_ledger WHERE kind IN ('usage', 'adjust', 'refund')"
           + (" AND created_at > %s" if since else ""))
    return int(db.one(sql, (since,) if since else ())["n"])


def status():
    base = db.one("SELECT amount_inr, created_at FROM sarvam_wallet WHERE kind = 'balance' "
                  "ORDER BY created_at DESC LIMIT 1")
    since = base["created_at"] if base else None
    topups = db.one("SELECT COALESCE(SUM(amount_inr), 0) AS s FROM sarvam_wallet WHERE kind = 'topup'"
                    + (" AND created_at > %s" if since else ""), (since,) if since else ())["s"]
    cost_since = _spent_credits_since(since) * billing.SARVAM_COST_PER_CREDIT
    estimate = round(float(base["amount_inr"]) + float(topups) - cost_since, 2) if base else None
    out_flag = db.one("SELECT updated_at FROM app_flags WHERE key = 'sarvam_out'")

    month_credits = int(db.one("SELECT COALESCE(-SUM(delta), 0) AS n FROM credit_ledger WHERE kind IN "
                               "('usage', 'adjust', 'refund') AND created_at > now() - interval '30 days'")["n"])
    revenue = float(db.one("SELECT COALESCE(SUM(amount_inr), 0) AS s FROM payments WHERE status = 'approved' "
                           "AND decided_at > now() - interval '30 days'")["s"])
    month_cost = round(month_credits * billing.SARVAM_COST_PER_CREDIT, 2)
    history = db.all_rows("SELECT kind, amount_inr, note, created_by, created_at FROM sarvam_wallet "
                          "ORDER BY created_at DESC LIMIT 8")
    return {
        "estimate": estimate, "as_of": since.isoformat() if since else None,
        "low": LOW_BALANCE, "is_low": estimate is not None and estimate < LOW_BALANCE,
        "out_of_credits": bool(out_flag), "out_since": out_flag["updated_at"].isoformat() if out_flag else None,
        "last_30_days": {"credits_used": month_credits, "sarvam_cost": month_cost, "revenue": revenue,
                         "profit": round(revenue - month_cost, 2)},
        "cost_per_credit": billing.SARVAM_COST_PER_CREDIT,
        "rates": [{"service": s, "rate": r} for s, r in billing.SARVAM_RATES],
        "history": [{**h, "amount_inr": float(h["amount_inr"]), "created_at": h["created_at"].isoformat()}
                    for h in history],
    }


def alert():
    """Cheap check (cached for a minute): is the wallet out or running low?"""
    if time.time() - _cache["at"] > 60:
        s = status()
        _cache.update(at=time.time(), value={"out": s["out_of_credits"], "low": s["is_low"]})
    return _cache["value"]


def free_paused():
    a = alert()
    return bool(a and (a["low"] or a["out"]))
