"""Stale-job contract (#58, design #52): an SMS deleted while its job runs.

The owner may delete a queued or running SMS at once. The jobs re-check the
row before each ledger call and before each parse commit; when it is gone
they deliver nothing: no ledger call, no stored rows, no notification, no
retry. Fake ledgers and LLM answers only; synthetic SMS bodies only.
"""

import json
from decimal import Decimal

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

import app.config
import app.ledger
import app.pipeline.categorize
import app.pipeline.jobs as jobs
import app.pipeline.llm
from app.ledger import WriteResult
from app.models import LlmParse, Message, ParsedTransaction, Rule, Suggestion, Write

# Synthetic SMS shape; the repo is public, never real bank text.
REGEX = (
    r"Payment of (?P<currency>[A-Z]{3}) (?P<amount>[\d.]+) to (?P<payee>.+?)"
    r" on (?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2}) received"
)
BODY = "Payment of AED 42.50 to CAFE on 2026-12-01 received"
SENDER = "ALERTS-BANK"

LLM_ANSWER = json.dumps(
    {
        "verdict": "new",
        "kind": "outflow",
        "amount": 42.5,
        "currency": "AED",
        "date": "2026-12-01",
        "payee": "CAFE",
        "category": "Groceries",
        "proposed_category": None,
        "account": "Main",
        "proposed_regex": REGEX,
    }
)


class FakeLedger:
    """A ledger that records its calls; ``during_write`` runs inside a write."""

    label = "Fake"

    def __init__(self):
        self.writes = []
        self.during_write = None

    def reference_lists(self):
        return [{"id": "cat-1", "name": "Groceries"}], [{"id": "acct-1", "name": "Main"}]

    def write(self, transaction, message_id, check_existing, claimed):
        # Record the call, then run the test's hook as if mid-request.
        self.writes.append(message_id)
        if self.during_write is not None:
            self.during_write()
        return WriteResult(transaction_id="txn-1")


@pytest.fixture
def fake_ledger(monkeypatch):
    # Every job's ledger lookup lands on the fake, whatever the name.
    fake = FakeLedger()
    monkeypatch.setattr(app.ledger, "get", lambda name: fake)
    return fake


@pytest.fixture
def events(monkeypatch):
    """Every notification and enqueue the jobs try; a stale job sends none."""
    sent = []

    # Each notification event appends its own name.
    for name in (
        "event_dead_letter", "event_unparsed", "event_suggestion_waiting",
        "event_format_variation", "event_no_account",
    ):
        monkeypatch.setattr(
            jobs.notify, name, lambda *args, _name=name, **kwargs: sent.append(_name)
        )

    # A queued write and an auth episode start count as deliveries too.
    monkeypatch.setattr(jobs, "enqueue_write", lambda *args, **kwargs: sent.append("enqueue"))
    monkeypatch.setattr(jobs.auth_episode, "notify_start", lambda *a: sent.append("auth"))
    return sent


@pytest.fixture
def delete_sms(engine):
    """Delete one SMS on its own connection, as the owner's request would."""

    def delete(message_id: int) -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM messages WHERE id = :m"), {"m": message_id})

    return delete


def _store_message(db_session, status: str = "accepted") -> int:
    message = Message(sender=SENDER, body=BODY, status=status)
    db_session.add(message)
    db_session.commit()
    return message.id


def _assert_nothing_left(db_session) -> None:
    # The cascade removed the children, and the job stored none again.
    db_session.expire_all()
    for model in (Message, Write, ParsedTransaction, LlmParse, Suggestion):
        assert db_session.query(model).count() == 0


# --- parse job -------------------------------------------------------------


def test_parse_skips_its_commit_when_the_sms_is_deleted_during_the_parse(
    db_session, monkeypatch, delete_sms, events
):
    # A rule matches, and the SMS is deleted while its category is picked.
    db_session.add(Rule(
        sender=SENDER, position=1, regex=REGEX, type="outflow", securo_account_id="acct-1",
    ))
    message_id = _store_message(db_session)

    # The category step deletes the SMS, then settles on a category.
    def delete_then_settle(session, message, txn, ledger_name="securo"):
        delete_sms(message_id)
        txn.category_id = "cat-1"

    monkeypatch.setattr(app.pipeline.categorize, "assign_category", delete_then_settle)
    # Securo is the active ledger whatever keys this environment sets.
    monkeypatch.setattr(app.ledger, "active_ledger", lambda session: "securo")

    # The job ends quietly: no rows, no queued write.
    jobs.parse_message(message_id)

    _assert_nothing_left(db_session)
    assert events == []


@pytest.fixture
def llm_provider(monkeypatch, fake_ledger):
    """One configured provider whose answer the test supplies."""
    monkeypatch.setattr(app.config, "llm_providers", lambda: [{"name": "stub"}])


def test_llm_parse_skips_its_commit_when_the_sms_is_deleted_during_the_call(
    db_session, monkeypatch, delete_sms, events, llm_provider
):
    # No rule matches, so the LLM parses; the SMS goes during the call.
    message_id = _store_message(db_session)

    def delete_then_answer(provider, messages):
        delete_sms(message_id)
        return LLM_ANSWER

    monkeypatch.setattr(app.pipeline.llm, "chat", delete_then_answer)

    # No suggestion is stored and nothing is notified.
    jobs.parse_message(message_id)

    _assert_nothing_left(db_session)
    assert events == []


def test_failed_llm_parse_of_a_deleted_sms_neither_retries_nor_notifies(
    db_session, monkeypatch, delete_sms, events, llm_provider
):
    # The LLM call fails after the SMS was deleted, on the last attempt.
    message_id = _store_message(db_session)
    db_session.add(LlmParse(message_id=message_id, attempts=jobs.MAX_ATTEMPTS - 1))
    db_session.commit()

    def delete_then_fail(provider, messages):
        delete_sms(message_id)
        raise app.pipeline.llm.LlmError("synthetic provider failure")

    monkeypatch.setattr(app.pipeline.llm, "chat", delete_then_fail)

    # The job returns instead of raising, so RQ schedules no retry.
    jobs.parse_message(message_id)

    _assert_nothing_left(db_session)
    assert events == []


# --- write job -------------------------------------------------------------


def _store_pending_write(db_session) -> int:
    # A parsed SMS with its stored transaction and a pending write.
    message_id = _store_message(db_session, status="parsed")
    db_session.add_all([
        ParsedTransaction(
            message_id=message_id, type="outflow", date="2026-12-01",
            amount=Decimal("42.50"), currency="AED", description="CAFE", payee="CAFE",
        ),
        Write(
            message_id=message_id, ledger="securo", status="pending", attempts=0,
            account_id="acct-1", category_id="cat-1",
        ),
    ])
    db_session.commit()
    return message_id


def test_write_makes_no_ledger_call_when_the_sms_is_deleted_before_it(
    db_session, fake_ledger, delete_sms, events
):
    message_id = _store_pending_write(db_session)

    # The SMS goes right after the job's first commit, before the ledger call.
    fired = []

    def delete_once(session):
        if not fired:
            fired.append(True)
            delete_sms(message_id)

    event.listen(Session, "after_commit", delete_once)
    try:
        jobs.write_message(message_id, "securo", automatic=True)
    finally:
        event.remove(Session, "after_commit", delete_once)

    assert fake_ledger.writes == []
    _assert_nothing_left(db_session)
    assert events == []


def test_write_records_nothing_when_the_sms_is_deleted_during_the_ledger_call(
    db_session, fake_ledger, delete_sms, events
):
    # The ledger call already ran when the SMS went: nothing is recorded.
    message_id = _store_pending_write(db_session)
    fake_ledger.during_write = lambda: delete_sms(message_id)

    jobs.write_message(message_id, "securo", automatic=True)

    assert fake_ledger.writes == [message_id]
    _assert_nothing_left(db_session)
    assert events == []


def test_failed_write_of_a_deleted_sms_neither_retries_nor_notifies(
    db_session, fake_ledger, delete_sms, events
):
    # The last attempt fails after the SMS was deleted during the call.
    message_id = _store_pending_write(db_session)
    db_session.query(Write).update({"attempts": jobs.MAX_ATTEMPTS - 1})
    db_session.commit()

    def delete_then_fail():
        delete_sms(message_id)
        raise RuntimeError("synthetic ledger failure")

    fake_ledger.during_write = delete_then_fail

    # The job returns instead of raising, so RQ schedules no retry.
    jobs.write_message(message_id, "securo", automatic=True)

    _assert_nothing_left(db_session)
    assert events == []


def test_llm_parse_ends_quietly_when_the_sms_is_deleted_while_the_lists_load(
    db_session, monkeypatch, delete_sms, events, llm_provider, fake_ledger
):
    # The SMS goes while the ledger lists load, so building the prompt
    # finds the row gone; the LLM would answer if it were asked.
    message_id = _store_message(db_session)
    monkeypatch.setattr(app.pipeline.llm, "chat", lambda provider, messages: LLM_ANSWER)
    lists = fake_ledger.reference_lists

    def delete_then_list():
        delete_sms(message_id)
        return lists()

    monkeypatch.setattr(fake_ledger, "reference_lists", delete_then_list)

    jobs.parse_message(message_id)

    _assert_nothing_left(db_session)
    assert events == []
