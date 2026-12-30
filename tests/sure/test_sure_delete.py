"""Sure delete (#56): the client's transaction delete and the both-leg
ledger delete, run against the stub Sure server over real HTTP.

Sure answers DELETE /api/v1/transactions/:id with 200 on success; a 404
(missing) or a 422 (a split part Sure will not delete alone) is a failure,
and a 401/403 joins Sure's auth episode. Every id here is synthetic; the
repo is public.
"""

from decimal import Decimal

import pytest

import app.ledger
import app.sure.client
from app.ledger import SURE, LedgerAuthError, LedgerError, LedgerRejectedError
from app.pipeline import auth_episode
from app.rules.engine import Transaction
from app.sure.client import SureAuthError, SureClient, SureError, SureRejectedError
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
    episode flag the 403 test reads."""
    state, url = stub_server
    state.__init__(key=KEY)
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("SURE_API_URL", url)
    monkeypatch.setenv("SURE_API_KEY", KEY)
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 2.0)
    return state


def txn(**overrides) -> Transaction:
    # A synthetic parsed outflow on the Sure account.
    fields = dict(
        account_id=SURE_ACCOUNT,
        amount=Decimal("500"),
        currency="USD",
        date="2026-06-15",
        payee="CAFE NILE",
        description="CAFE NILE",
        type="outflow",
        category_id=None,
    )
    fields.update(overrides)
    return Transaction(**fields)


def client(stub_server) -> SureClient:
    return SureClient(stub_server[1], KEY)


def written(sure, message_id: int, **overrides):
    # Store one transaction (or a transfer pair) in the stub the normal
    # way, so the delete targets real stub ids. Taking the `sure` fixture
    # makes every caller configure Sure first.
    return app.ledger.get(SURE).write(txn(**overrides), message_id, False, set())


# --- the client call ---


def test_delete_removes_the_transaction(sure, stub_server):
    result = written(sure, 41)

    client(stub_server).delete_transaction(result.transaction_id)

    assert sure.deletes == [result.transaction_id]
    assert sure.transactions == {}


def test_a_404_is_a_rejected_failure(sure, stub_server):
    with pytest.raises(SureRejectedError) as caught:
        client(stub_server).delete_transaction("20000000-0000-4000-8000-000000000999")

    assert caught.value.status == 404


def test_a_422_is_a_rejected_failure(sure, stub_server):
    result = written(sure, 41)
    sure.fail_deletes_status = 422

    with pytest.raises(SureRejectedError) as caught:
        client(stub_server).delete_transaction(result.transaction_id)

    # Sure kept the transaction; the caller keeps its local row.
    assert caught.value.status == 422
    assert len(sure.transactions) == 1


def test_a_403_is_an_auth_error_that_marks_the_episode(sure, stub_server):
    result = written(sure, 41)
    sure.scopes = ["read"]

    with pytest.raises(SureAuthError) as caught:
        client(stub_server).delete_transaction(result.transaction_id)

    # The refusal starts Sure's read-only auth episode, and Sure kept the row.
    assert caught.value.status == 403
    assert caught.value.episode is True
    assert auth_episode.started(SURE) is not None
    assert len(sure.transactions) == 1


def test_a_successful_delete_ends_the_auth_episode(sure, stub_server):
    result = written(sure, 41)
    auth_episode.mark(SURE, read_only=True)

    client(stub_server).delete_transaction(result.transaction_id)

    # A delete is a write: it proves the key may write again.
    assert auth_episode.started(SURE) is None


def test_a_5xx_is_a_plain_sure_error(sure, stub_server):
    result = written(sure, 41)
    sure.fail_deletes_status = 500

    with pytest.raises(SureError) as caught:
        client(stub_server).delete_transaction(result.transaction_id)

    assert caught.value.status == 500
    assert not isinstance(caught.value, (SureRejectedError, SureAuthError))


def test_an_empty_success_body_still_counts_as_deleted(sure, stub_server):
    result = written(sure, 41)
    sure.empty_delete_body = True

    # A 2xx means Sure deleted it; a missing message is no reason to fail.
    client(stub_server).delete_transaction(result.transaction_id)

    assert sure.transactions == {}


def test_a_success_with_a_non_json_body_is_malformed(sure, stub_server, monkeypatch):
    # A proxy page answering 200 is not proof of a delete, so it fails.
    monkeypatch.setattr(
        app.sure.client.httpx,
        "request",
        lambda *a, **k: app.sure.client.httpx.Response(200, text="<html>proxy</html>"),
    )

    with pytest.raises(SureError, match="invalid JSON"):
        client(stub_server).delete_transaction("20000000-0000-4000-8000-000000000001")


# --- the ledger delete ---


def test_ledger_delete_of_a_plain_write_deletes_one_id(sure):
    result = written(sure, 41)

    app.ledger.get(SURE).delete(result.transaction_id, None)

    assert sure.deletes == [result.transaction_id]
    assert sure.transactions == {}


def test_ledger_delete_of_a_transfer_deletes_both_legs(sure):
    result = written(sure, 41, to_account_id=DESTINATION)
    assert len(sure.transactions) == 2

    app.ledger.get(SURE).delete(result.transaction_id, result.transfer_leg_id)

    # The account leg goes first, then the destination leg; nothing else.
    assert sure.deletes == [result.transaction_id, result.transfer_leg_id]
    assert sure.transactions == {}
    assert sure.unserved == []


def test_a_failed_first_leg_stops_before_the_second(sure):
    result = written(sure, 41, to_account_id=DESTINATION)
    sure.fail_delete_ids = {result.transaction_id: 422}

    with pytest.raises(LedgerRejectedError) as caught:
        app.ledger.get(SURE).delete(result.transaction_id, result.transfer_leg_id)

    # Nothing was deleted, so the error names no deleted leg.
    assert sure.deletes == [result.transaction_id]
    assert len(sure.transactions) == 2
    assert caught.value.deleted_leg is None


def test_a_failed_second_leg_names_the_deleted_first_leg(sure):
    result = written(sure, 41, to_account_id=DESTINATION)
    sure.fail_delete_ids = {result.transfer_leg_id: 404}

    with pytest.raises(LedgerError) as caught:
        app.ledger.get(SURE).delete(result.transaction_id, result.transfer_leg_id)

    # The account leg is gone from Sure, the destination leg stays; the
    # error names the deleted leg so the caller can report it.
    assert caught.value.deleted_leg == result.transaction_id
    remaining = [t["id"] for t in sure.transactions.values()]
    assert remaining == [result.transfer_leg_id]


def test_a_refused_second_leg_names_the_deleted_first_leg_and_marks_the_episode(sure):
    result = written(sure, 41, to_account_id=DESTINATION)
    sure.fail_delete_ids = {result.transfer_leg_id: 403}

    with pytest.raises(LedgerAuthError) as caught:
        app.ledger.get(SURE).delete(result.transaction_id, result.transfer_leg_id)

    # The refusal is an auth error for the caller's episode handling, and
    # it still names the account leg Sure already deleted.
    assert caught.value.deleted_leg == result.transaction_id
    assert auth_episode.started(SURE) is not None


def test_a_retry_after_a_one_leg_delete_fails_on_the_missing_leg(sure):
    result = written(sure, 41, to_account_id=DESTINATION)
    sure.fail_delete_ids = {result.transfer_leg_id: 500}
    with pytest.raises(LedgerError):
        app.ledger.get(SURE).delete(result.transaction_id, result.transfer_leg_id)

    # A retry meets a 404 on the deleted account leg: per #52 a 404 is a
    # failure, so the call stops there and the caller keeps its row.
    sure.fail_delete_ids = {}
    with pytest.raises(LedgerRejectedError) as caught:
        app.ledger.get(SURE).delete(result.transaction_id, result.transfer_leg_id)

    assert caught.value.status == 404
    assert [t["id"] for t in sure.transactions.values()] == [result.transfer_leg_id]


def test_deleting_does_not_change_a_later_write(sure):
    result = written(sure, 41)
    app.ledger.get(SURE).delete(result.transaction_id, None)

    # A fresh write of the same SMS creates a new copy, not the deleted one.
    again = written(sure, 41)

    assert again.transaction_id != result.transaction_id
    assert len(sure.transactions) == 1
