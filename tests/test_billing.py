import concurrent.futures as cf
import uuid

import pytest

from backend import billing, db


def new_user(credits=1000):
    uid = uuid.uuid4()
    db.execute("INSERT INTO users (id, email, name, pw_salt, pw_hash, credits) VALUES (%s, %s, 'T', '\\x00', '\\x00', %s)",
               (uid, f"{uid}@example.com", credits))
    return uid


def balance(uid):
    return db.one("SELECT credits FROM users WHERE id = %s", (uid,))["credits"]


def test_bill_charges_up_front_and_refunds_on_failure():
    uid = new_user(1000)
    with pytest.raises(RuntimeError):
        with billing.Bill(uid, "tts_char", 100):
            assert balance(uid) == 900
            raise RuntimeError("provider failed")
    assert balance(uid) == 1000
    kinds = [r["kind"] for r in db.all_rows("SELECT kind FROM credit_ledger WHERE user_id = %s ORDER BY id", (uid,))]
    assert kinds == ["usage", "refund"]


def test_settle_moves_the_charge_to_actual_usage():
    uid = new_user(1000)
    with billing.Bill(uid, "stt_second", 30) as bill:   # 150 held
        bill.settle(billing.price("stt_second", 4.3))     # 21.5 -> 22 actually used (rounded up)
    assert bill.charged == 22 and balance(uid) == 978


def test_insufficient_credits_raises_and_changes_nothing():
    uid = new_user(10)
    with pytest.raises(billing.InsufficientCredits):
        with billing.Bill(uid, "tts_char", 50):
            pass
    assert balance(uid) == 10


def test_parallel_spending_never_overdraws():
    uid = new_user(100)

    def spend(_):
        try:
            billing.change(uid, -10, "usage", "tts_char")
            return 1
        except billing.InsufficientCredits:
            return 0
    with cf.ThreadPoolExecutor(25) as ex:
        assert sum(ex.map(spend, range(25))) == 10
    assert balance(uid) == 0


def test_monthly_refill_tops_up_to_the_plan_allowance():
    uid = new_user(5)
    db.execute("UPDATE users SET plan = 'starter', plan_expires_at = now() + interval '60 days', "
               "period_start = now() - interval '31 days' WHERE id = %s", (uid,))
    assert billing.refill_if_due(uid) == billing.PLANS["starter"]["monthly_credits"]
    assert billing.refill_if_due(uid) == billing.PLANS["starter"]["monthly_credits"]  # once per period


def test_free_trial_does_not_refill():
    uid = new_user(5)
    db.execute("UPDATE users SET period_start = now() - interval '31 days' WHERE id = %s", (uid,))
    assert billing.refill_if_due(uid) == 5


def test_flexible_hold_uses_what_is_left_then_settles():
    uid = new_user(100)
    with billing.Bill(uid, "stt_second", 30, at_least=billing.price("stt_second", 2)) as bill:
        assert bill.charged == 100 and balance(uid) == 0
        bill.settle(billing.price("stt_second", 4))
    assert balance(uid) == 80
    with pytest.raises(billing.InsufficientCredits):
        with billing.Bill(uid, "stt_second", 30, at_least=billing.price("stt_second", 20)):
            pass
    assert balance(uid) == 80


def test_job_is_settled_exactly_once():
    uid = new_user(1000)
    billing.hold_job(uid, "job-1", "stt", "a.mp3", "", 200, {})
    assert balance(uid) == 800
    assert billing.finish_job("job-1", ok=True, actual_amount=150) == 150
    assert billing.finish_job("job-1", ok=True, actual_amount=150) is None
    assert balance(uid) == 850


def test_failed_job_is_fully_refunded():
    uid = new_user(1000)
    billing.hold_job(uid, "job-2", "dub", "v.mp4", "", 400, {})
    billing.finish_job("job-2", ok=False)
    assert balance(uid) == 1000
