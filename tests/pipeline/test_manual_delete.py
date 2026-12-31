"""The delete plan (#57, design #52 and #53).

plan() sorts every SMS of a delete into what the confirm can offer for it:
a Sure delete beside the local one, the local delete only, or a Sure
delete that is blocked. It never blocks the local delete. Synthetic data
only (public repo).
"""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.models import Message, ParsedTransaction, Write
from app.pipeline import manual_delete
from app.pipeline.jobs import LEG_NOTE_MARK


@pytest.fixture(autouse=True)
def _sure_key(monkeypatch):
    # Sure has a key unless a test removes it.
    monkeypatch.setenv("SURE_API_URL", "http://sure.example.test")
    monkeypatch.setenv("SURE_API_KEY", "sure-key-synthetic")


def _sms(session, status="parsed", body="paid 10.00 USD at SHOP", day=1):
    message = Message(
        sender="BANK-A", body=body, status=status,
        received_at=datetime(2026, 11, day, 9, 0, tzinfo=timezone.utc),
    )
    session.add(message)
    session.flush()
    if status == "parsed":
        session.add(ParsedTransaction(
            message_id=message.id, type="outflow", date="2026-11-%02d" % day,
            amount=Decimal("10.00"), currency="USD", description="SHOP", payee="SHOP",
        ))
        session.flush()
    return message


def _write(session, message, ledger, status, **extra):
    session.add(Write(message_id=message.id, ledger=ledger, status=status, attempts=1, **extra))
    session.flush()


def _plan(session, ids):
    return {p.message_id: p for p in manual_delete.plan(session, ids)}


def test_succeeded_sure_write_offers_the_sure_delete(db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "succeeded", ledger_transaction_id="SR-1")

    item = _plan(db_session, [m.id])[m.id]

    assert item.kind == manual_delete.SURE
    assert item.sure_ids == ("SR-1",)
    assert item.warnings == []


def test_sure_transfer_names_both_legs(db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "succeeded", ledger_transaction_id="SR-1", ledger_transfer_leg_id="SR-2")

    item = _plan(db_session, [m.id])[m.id]

    assert item.kind == manual_delete.SURE
    assert item.sure_ids == ("SR-1", "SR-2")
    assert "both legs" in item.reason


def test_never_written_and_duplicate_are_local_only(db_session):
    never = _sms(db_session, day=1)
    dup = _sms(db_session, status="duplicate", day=2)
    dead = _sms(db_session, day=3)
    _write(db_session, dead, "sure", "dead", last_error="Sure HTTP 503")

    plans = _plan(db_session, [never.id, dup.id, dead.id])

    assert {p.kind for p in plans.values()} == {manual_delete.LOCAL}
    assert all(p.sure_ids == () for p in plans.values())
    assert plans[dup.id].reason == "Duplicate: stored, never written"
    assert plans[never.id].reason == "Not in Sure"
    assert plans[dead.id].reason == "The Sure write failed: nothing in Sure"


def test_pending_sure_write_blocks_only_the_sure_delete(db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "pending")

    item = _plan(db_session, [m.id])[m.id]

    assert item.kind == manual_delete.BLOCKED
    assert item.reason == "A Sure write is in progress"
    assert item.sure_ids == ()


def test_partial_transfer_write_warns_the_first_leg_may_remain(db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "dead",
           last_error="Sure HTTP 500 · Leg SR-9 %s Sure." % LEG_NOTE_MARK)

    item = _plan(db_session, [m.id])[m.id]

    assert item.kind == manual_delete.BLOCKED
    assert item.sure_ids == ()
    assert item.warnings == ["The first transfer leg may remain in Sure"]


def test_sure_without_a_key_blocks_the_sure_delete(db_session, monkeypatch):
    monkeypatch.delenv("SURE_API_KEY")
    m = _sms(db_session)
    _write(db_session, m, "sure", "succeeded", ledger_transaction_id="SR-1")

    item = _plan(db_session, [m.id])[m.id]

    assert item.kind == manual_delete.BLOCKED
    assert item.reason == "Sure has no key set"


def test_securo_write_is_flagged_and_never_deleted(db_session):
    m = _sms(db_session)
    _write(db_session, m, "securo", "succeeded", ledger_transaction_id="SC-1")

    item = _plan(db_session, [m.id])[m.id]

    assert item.securo_written is True
    assert item.kind == manual_delete.LOCAL


def test_originals_are_every_non_duplicate(db_session):
    original = _sms(db_session, day=1)
    dup = _sms(db_session, status="duplicate", day=2)
    queued = _sms(db_session, status="accepted", body="other text", day=3)

    plans = _plan(db_session, [original.id, dup.id, queued.id, 999999])

    assert plans[original.id].original is True
    assert plans[queued.id].original is True
    assert plans[dup.id].original is False
    assert 999999 not in plans


def test_counts_and_status_breakdown(db_session):
    a = _sms(db_session, day=1)
    _write(db_session, a, "sure", "succeeded", ledger_transaction_id="SR-1")
    b = _sms(db_session, status="duplicate", day=2)
    c = _sms(db_session, status="duplicate", day=3)

    plans = manual_delete.plan(db_session, [a.id, b.id, c.id])

    assert manual_delete.counts(plans) == {"sure": 1, "local": 2, "blocked": 0}
    assert manual_delete.status_counts(plans) == {"parsed": 1, "duplicate": 2}
