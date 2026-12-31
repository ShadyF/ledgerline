"""POST /sms/delete (#59): the delete confirm runs and shows a per-row
result drawer.

The Sure ledger is a recording stand-in here; the Sure HTTP path is covered
in tests/pipeline/test_delete_execution.py. Synthetic data only (public
repo).
"""

from datetime import datetime, timezone
from decimal import Decimal
from html import unescape
import re

import pytest
from fastapi.testclient import TestClient

import app.ledger
import app.main as main_module
import app.securo.lists
import app.sure.lists
from app.ledger import LedgerRejectedError, SURE
from app.models import Message, ParsedTransaction, Write


class FakeSure:
    """Records Sure deletes; ids in ``refuse`` answer a 404."""

    def __init__(self):
        self.deleted: list[tuple] = []
        self.refuse: set[str] = set()

    def delete(self, transaction_id, transfer_leg_id=None):
        if transaction_id in self.refuse:
            error = LedgerRejectedError("DELETE: HTTP 404")
            error.status = 404
            raise error
        self.deleted.append((transaction_id, transfer_leg_id))


@pytest.fixture(autouse=True)
def fake_sure(monkeypatch):
    # Both ledgers have keys; their lists answer with nothing; Sure deletes
    # go to the stand-in.
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setenv("SURE_API_URL", "http://sure.example.test")
    monkeypatch.setenv("SURE_API_KEY", "sure-key-synthetic")
    monkeypatch.setattr(app.securo.lists, "get_list", lambda tool, mcp, now=None: [])
    monkeypatch.setattr(app.sure.lists, "accounts", lambda: ([], True))
    monkeypatch.setattr(app.sure.lists, "categories", lambda: ([], True))
    fake = FakeSure()
    real_get = app.ledger.get
    monkeypatch.setattr(app.ledger, "get", lambda name: fake if name == SURE else real_get(name))
    return fake


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def _sms(session, status="parsed", day=1, sure_id=None):
    # One synthetic SMS; with ``sure_id`` it has a succeeded Sure write.
    message = Message(
        sender="BANK-A", body="paid 10.00 USD at SHOP on %02d/11/26" % day, status=status,
        received_at=datetime(2026, 11, day, 9, 0, tzinfo=timezone.utc),
    )
    session.add(message)
    session.flush()
    if status == "parsed":
        session.add(ParsedTransaction(
            message_id=message.id, type="outflow", date="2026-11-%02d" % day,
            amount=Decimal("10.00"), currency="USD", description="SHOP", payee="SHOP",
        ))
    if sure_id:
        session.add(Write(message_id=message.id, ledger=SURE, status="succeeded", attempts=1,
                          ledger_transaction_id=sure_id))
    session.commit()
    return message.id


def _stored(session, message_id):
    session.expire_all()
    return session.get(Message, message_id) is not None


def _result(html):
    match = re.search(r'<aside class="sl-drawer" aria-label="Delete result">(.*?)</aside>', html, re.S)
    assert match, "no delete result drawer"
    return unescape(match.group(1))


def _post(client, ids, origin="bulk", **extra):
    data = {"origin": origin, "delete_ids": [str(i) for i in ids], **extra}
    return client.post("/sms/delete", data=data)


def test_confirm_deletes_locally_and_lists_each_row(client, db_session, fake_sure):
    first, second = _sms(db_session, day=1), _sms(db_session, "duplicate", day=2)

    response = _post(client, [first, second])

    # Both rows are gone and the result names each one.
    assert response.status_code == 200
    assert not _stored(db_session, first) and not _stored(db_session, second)
    drawer = _result(response.text)
    assert "Deleted 2 of 2 SMS" in drawer
    assert fake_sure.deleted == []


def test_ticked_sure_box_deletes_in_sure_first(client, db_session, fake_sure):
    message_id = _sms(db_session, sure_id="sure-txn-1")

    _post(client, [message_id], delete_sure="1")

    assert fake_sure.deleted == [("sure-txn-1", None)]
    assert not _stored(db_session, message_id)


def test_the_sure_ledger_filter_never_ticks_the_sure_box(client, db_session, fake_sure):
    # The Sure column filter rides along as ``sure``; it must not be read
    # as the confirm's Sure box.
    message_id = _sms(db_session, sure_id="sure-txn-1")

    _post(client, [message_id], sure="succeeded")

    assert fake_sure.deleted == []
    assert not _stored(db_session, message_id)


def test_a_sure_failure_keeps_the_row_and_reports_it(client, db_session, fake_sure):
    kept = _sms(db_session, day=1, sure_id="sure-txn-gone")
    fake_sure.refuse = {"sure-txn-gone"}
    other = _sms(db_session, day=2)

    drawer = _result(_post(client, [kept, other], delete_sure="1").text)

    assert _stored(db_session, kept) and not _stored(db_session, other)
    assert "Deleted 1 of 2 SMS" in drawer
    assert "HTTP 404" in drawer


def test_deleting_the_open_sms_closes_its_detail(client, db_session):
    message_id = _sms(db_session)

    response = _post(client, [message_id], origin="card", sms=str(message_id))

    # The row detail of a deleted SMS cannot open: the page renders the
    # list, and the address bar drops the open row.
    assert response.status_code == 200
    _result(response.text)
    assert "sms=" not in response.headers["HX-Push-Url"]


def test_drawer_sure_box_is_named_apart_from_the_filter(client, db_session):
    message_id = _sms(db_session, sure_id="sure-txn-1")

    html = client.get("/sms", params={"delete": message_id}).text

    assert 'name="delete_sure"' in html
