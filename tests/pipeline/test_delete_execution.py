"""Delete execution (#59, design #52 and #53).

execute() runs a confirmed delete: one SMS after another, Sure first
(both legs of a transfer) when the owner ticked the Sure box, then the
local hard delete. A Sure failure keeps the local row. The result is one
entry per SMS. Sure is the stub server over real HTTP. Synthetic data
only (public repo).
"""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

import app.ledger
import app.sure.client
from app.ledger import SECURO, SURE
from app.models import LlmParse, Message, ParsedTransaction, Write
from app.pipeline import auth_episode, manual_delete
from app.rules.engine import Transaction
from helpers import serve_stub
from stubs.stub_sure import SureStubState, make_sure_app

KEY = "sure-key-synthetic"
SURE_ACCOUNT = "00000000-0000-4000-8000-000000000001"
DESTINATION = "00000000-0000-4000-8000-000000000002"


@pytest.fixture(scope="module")
def stub_server():
    # One stub server per module; each test resets its state.
    state = SureStubState(key=KEY)
    thread, server, port = serve_stub(make_sure_app(state))
    yield state, f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def sure(stub_server, monkeypatch, redis_url):
    """Sure configured against a fresh stub state; Redis holds the auth
    episode flag."""
    state, url = stub_server
    state.__init__(key=KEY)
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("SURE_API_URL", url)
    monkeypatch.setenv("SURE_API_KEY", KEY)
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 2.0)
    auth_episode.clear(SURE)
    return state


def _sms(session, status="parsed", day=1):
    # One synthetic SMS, with its parsed transaction when parsed.
    message = Message(
        sender="BANK-A", body="paid 10.00 USD at SHOP %d" % day, status=status,
        received_at=datetime(2026, 11, day, 9, 0, tzinfo=timezone.utc),
    )
    session.add(message)
    session.flush()
    if status == "parsed":
        session.add(ParsedTransaction(
            message_id=message.id, type="outflow", date="2026-11-%02d" % day,
            amount=Decimal("10.00"), currency="USD", description="SHOP", payee="SHOP",
        ))
    session.commit()
    return message


def _in_sure(sure, session, message, transfer=False):
    """Write the SMS to the stub Sure the normal way and store the
    succeeded write with Sure's ids."""
    fields = dict(
        account_id=SURE_ACCOUNT, amount=Decimal("10"), currency="USD", date="2026-11-01",
        payee="SHOP", description="SHOP", type="outflow", category_id=None,
    )
    if transfer:
        fields["to_account_id"] = DESTINATION
    result = app.ledger.get(SURE).write(Transaction(**fields), message.id, False, set())
    session.add(Write(
        message_id=message.id, ledger=SURE, status="succeeded", attempts=1,
        ledger_transaction_id=result.transaction_id,
        ledger_transfer_leg_id=result.transfer_leg_id,
    ))
    session.commit()
    return result


def _stored(session, message_id) -> bool:
    session.expire_all()
    return session.get(Message, message_id) is not None


def _by_id(results):
    return {r.message_id: r for r in results}


def test_ticked_sure_deletes_in_sure_then_locally(sure, db_session):
    m = _sms(db_session)
    _in_sure(sure, db_session, m)

    results = manual_delete.execute([m.id], delete_sure=True)

    # Sure lost the transaction, then the SMS and its children went.
    assert sure.transactions == {}
    assert not _stored(db_session, m.id)
    assert db_session.query(Write).count() == 0
    assert db_session.query(ParsedTransaction).count() == 0
    assert results[0].deleted and results[0].sure == manual_delete.SURE_DELETED


def test_unticked_sure_deletes_only_locally(sure, db_session):
    m = _sms(db_session)
    _in_sure(sure, db_session, m)

    results = manual_delete.execute([m.id], delete_sure=False)

    # Sure keeps its copy; Ledgerline's row is gone.
    assert sure.deletes == []
    assert len(sure.transactions) == 1
    assert not _stored(db_session, m.id)
    assert results[0].deleted and results[0].sure == manual_delete.SURE_KEPT


def test_transfer_deletes_both_legs(sure, db_session):
    m = _sms(db_session)
    legs = _in_sure(sure, db_session, m, transfer=True)

    manual_delete.execute([m.id], delete_sure=True)

    assert sure.deletes == [legs.transaction_id, legs.transfer_leg_id]
    assert sure.transactions == {}
    assert not _stored(db_session, m.id)


@pytest.mark.parametrize("status", [404, 422])
def test_a_sure_rejection_keeps_the_local_row(sure, db_session, status):
    m = _sms(db_session)
    _in_sure(sure, db_session, m)
    sure.fail_deletes_status = status

    [result] = manual_delete.execute([m.id], delete_sure=True)

    # 404 and 422 are failures (#52): the SMS and its write stay.
    assert _stored(db_session, m.id)
    assert db_session.query(Write).count() == 1
    assert not result.deleted
    assert result.sure == manual_delete.SURE_FAILED
    assert str(status) in result.reason


def test_a_refused_key_marks_the_auth_episode_and_keeps_the_row(sure, db_session):
    m = _sms(db_session)
    _in_sure(sure, db_session, m)
    sure.fail_deletes_status = 403

    [result] = manual_delete.execute([m.id], delete_sure=True)

    assert _stored(db_session, m.id)
    assert not result.deleted
    assert auth_episode.started(SURE) is not None
    assert "key" in result.reason.lower()


def test_partial_success_reports_each_row(sure, db_session):
    good, bad, plain = _sms(db_session, day=1), _sms(db_session, day=2), _sms(db_session, "duplicate", day=3)
    _in_sure(sure, db_session, good)
    failing = _in_sure(sure, db_session, bad)
    sure.fail_delete_ids = {failing.transaction_id: 422}

    good_id, bad_id, plain_id = good.id, bad.id, plain.id

    results = _by_id(manual_delete.execute([good_id, bad_id, plain_id], delete_sure=True))

    # The failure stops only its own row; the others still delete.
    assert results[good_id].deleted
    assert not results[bad_id].deleted
    assert results[plain_id].deleted and results[plain_id].sure == manual_delete.SURE_NONE
    assert _stored(db_session, bad_id)
    assert not _stored(db_session, good_id) and not _stored(db_session, plain_id)


def test_a_half_deleted_transfer_stores_only_the_remaining_leg(sure, db_session):
    m = _sms(db_session)
    legs = _in_sure(sure, db_session, m, transfer=True)
    sure.fail_delete_ids = {legs.transfer_leg_id: 500}

    [first] = manual_delete.execute([m.id], delete_sure=True)

    # The account leg is gone from Sure; the write now names only the
    # destination leg, and the result warns about it.
    assert not first.deleted
    assert any("leg" in w for w in first.warnings)
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert (write.ledger_transaction_id, write.ledger_transfer_leg_id) == (legs.transfer_leg_id, None)

    # So a retry deletes the remaining leg instead of meeting a 404.
    sure.fail_delete_ids = {}
    [again] = manual_delete.execute([m.id], delete_sure=True)

    assert again.deleted
    assert sure.transactions == {}


def test_a_pending_sure_write_deletes_locally_with_a_warning(sure, db_session):
    m = _sms(db_session)
    db_session.add(Write(message_id=m.id, ledger=SURE, status="pending", attempts=1))
    db_session.commit()

    [result] = manual_delete.execute([m.id], delete_sure=True)

    # No Sure call while the write may still land; the warning says so.
    assert sure.deletes == []
    assert result.deleted
    assert any("may still land" in w for w in result.warnings)


def test_a_securo_write_deletes_locally_and_warns_its_row_stays(sure, db_session):
    m = _sms(db_session)
    db_session.add(Write(message_id=m.id, ledger=SECURO, status="succeeded", attempts=1,
                         ledger_transaction_id="securo-synthetic-1"))
    db_session.commit()

    [result] = manual_delete.execute([m.id], delete_sure=True)

    assert result.deleted
    assert any("Securo" in w for w in result.warnings)


def test_a_pending_sms_deletes_with_its_parse(sure, db_session):
    m = _sms(db_session, status="accepted")
    db_session.add(LlmParse(message_id=m.id, attempts=0))
    db_session.commit()

    [result] = manual_delete.execute([m.id], delete_sure=True)

    assert result.deleted
    assert db_session.query(LlmParse).count() == 0


def test_an_sms_already_gone_is_reported(sure, db_session):
    message_id = _sms(db_session).id
    manual_delete.execute([message_id], delete_sure=False)

    [result] = manual_delete.execute([message_id], delete_sure=False)

    assert not result.deleted
    assert result.gone


def test_a_refused_key_stops_sure_calls_for_the_rest_of_the_batch(sure, db_session):
    first, second = _sms(db_session, day=1), _sms(db_session, day=2)
    _in_sure(sure, db_session, first)
    _in_sure(sure, db_session, second)
    first_id, second_id = first.id, second.id
    sure.fail_deletes_status = 403

    results = _by_id(manual_delete.execute([first_id, second_id], delete_sure=True))

    # One refused call; the second SMS never reaches Sure and stays.
    assert len(sure.deletes) == 1
    assert not results[second_id].deleted
    assert "refused the key" in results[second_id].reason
    assert _stored(db_session, first_id) and _stored(db_session, second_id)


def test_a_failed_local_delete_after_sure_retries_as_local_only(sure, db_session, monkeypatch):
    m = _sms(db_session)
    _in_sure(sure, db_session, m)
    message_id = m.id

    # The local delete fails once, after Sure already deleted its copy.
    from sqlalchemy.exc import OperationalError
    real = manual_delete.sql_delete
    calls = []

    def failing(model):
        calls.append(model)
        if len(calls) == 1:
            raise OperationalError("DELETE", {}, Exception("synthetic deadlock"))
        return real(model)

    monkeypatch.setattr(manual_delete, "sql_delete", failing)
    [first] = manual_delete.execute([message_id], delete_sure=True)

    # The row stays and the result says why, with no 500.
    assert not first.deleted and "Ledgerline delete failed" in first.reason
    assert _stored(db_session, message_id)

    # Sure no longer holds it, so the retry is local-only, not a 404.
    [again] = manual_delete.execute([message_id], delete_sure=True)
    assert again.deleted
    assert sure.deletes == [sure.deletes[0]]


def test_a_failed_write_that_may_have_reached_sure_warns(sure, db_session):
    m = _sms(db_session)
    db_session.add(Write(message_id=m.id, ledger=SURE, status="dead", attempts=3,
                         error_kind="timeout", last_error="timed out"))
    db_session.commit()

    [result] = manual_delete.execute([m.id], delete_sure=True)

    assert result.deleted
    assert any("may have reached Sure" in w for w in result.warnings)
