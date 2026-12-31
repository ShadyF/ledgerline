"""The delete confirm drawer (#57, design #52 and #53).

Route-level tests: the Delete action in the row detail, the tick bar's
Preview delete, and the drawer both open: outcome counts, one group per
status, the Sure box (unchecked, only with succeeded Sure writes), the
disabled Securo box, transfer legs, the originals banner and the partial
transfer warning. The confirm posts to /sms/delete, which #59 implements.
Both ledgers' lists are stubbed. Synthetic data only (public repo).
"""

from datetime import datetime, timezone
from decimal import Decimal
from html import unescape
import re

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.securo.lists
import app.sure.lists
from app.models import Message, ParsedTransaction, Write
from app.pipeline.jobs import LEG_NOTE_MARK


@pytest.fixture(autouse=True)
def _ledgers(monkeypatch):
    # Both ledgers have keys; their lists answer with nothing.
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setenv("SURE_API_URL", "http://sure.example.test")
    monkeypatch.setenv("SURE_API_KEY", "sure-key-synthetic")
    monkeypatch.setattr(app.securo.lists, "get_list", lambda tool, mcp, now=None: [])
    monkeypatch.setattr(app.sure.lists, "accounts", lambda: ([], True))
    monkeypatch.setattr(app.sure.lists, "categories", lambda: ([], True))


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def _sms(session, status="parsed", day=1, body=None):
    message = Message(
        sender="BANK-A",
        body=body or "paid 10.00 USD at SHOP on %02d/11/26" % day,
        status=status,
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


def _drawer(html):
    match = re.search(r'<aside class="sl-drawer" aria-label="Delete preview">(.*?)</aside>', html, re.S)
    assert match, "no delete drawer"
    return unescape(match.group(1))


def _sums(drawer):
    found = re.findall(r'<div class="sl-sum-del-(\w+)"><b class="amt">(\d+)</b>', drawer)
    return {kind: int(count) for kind, count in found}


def _statuses(drawer):
    found = re.findall(r'<li data-status="(\w+)"><span>.*?</span><b class="amt">(\d+)</b>', drawer)
    return {status: int(count) for status, count in found}


def _ticks(*messages):
    return "&".join("ids=%d" % m.id for m in messages)


def test_row_detail_offers_delete(client, db_session):
    m = _sms(db_session)
    db_session.commit()

    html = client.get("/sms?sms=%d" % m.id).text

    assert 'href="/sms?sms=%d&amp;delete=%d"' % (m.id, m.id) in html
    assert "Delete SMS" in html


def test_tick_bar_offers_preview_delete(client, db_session):
    m = _sms(db_session)
    db_session.commit()

    html = client.get("/sms?%s" % _ticks(m)).text

    assert 'name="step" value="delete"' in html
    assert "Preview delete" in html


def test_single_delete_of_a_sure_write_offers_the_unchecked_sure_box(client, db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "succeeded", ledger_transaction_id="SR-1")
    db_session.commit()

    html = client.get("/sms?sms=%d&delete=%d" % (m.id, m.id)).text
    drawer = _drawer(html)

    assert "Delete 1 SMS" in drawer
    assert _sums(drawer) == {"sure": 1, "local": 0, "blocked": 0}
    assert '<input type="checkbox" name="delete_sure" value="1" form="sl-del">' in drawer
    assert "Also delete 1 from Sure" in drawer
    # The confirm form posts the one id to the delete route.
    assert 'action="/sms/delete"' in html
    assert '<input type="hidden" name="delete_ids" value="%d">' % m.id in html


def test_transfer_names_both_legs(client, db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "succeeded", ledger_transaction_id="SR-1", ledger_transfer_leg_id="SR-2")
    db_session.commit()

    drawer = _drawer(client.get("/sms?sms=%d&delete=%d" % (m.id, m.id)).text)

    assert "In Sure: both legs of the transfer" in drawer
    assert "SR-1 + SR-2" in drawer


def test_securo_write_shows_a_disabled_box_with_the_note(client, db_session):
    m = _sms(db_session)
    _write(db_session, m, "securo", "succeeded", ledger_transaction_id="SC-1")
    db_session.commit()

    drawer = _drawer(client.get("/sms?sms=%d&delete=%d" % (m.id, m.id)).text)

    assert '<input type="checkbox" disabled>' in drawer
    assert "Securo has no delete tool" in drawer
    assert 'name="delete_sure"' not in drawer


def test_duplicate_only_set_has_no_ledger_boxes_and_no_originals_banner(client, db_session):
    a = _sms(db_session, status="duplicate", day=1)
    b = _sms(db_session, status="duplicate", day=2)
    db_session.commit()

    drawer = _drawer(client.get("/sms?%s&step=delete" % _ticks(a, b)).text)

    assert "Delete 2 SMS" in drawer
    assert _sums(drawer) == {"sure": 0, "local": 2, "blocked": 0}
    assert _statuses(drawer) == {"duplicate": 2}
    assert 'type="checkbox"' not in drawer
    assert "processed as new" not in drawer
    assert "Delete 2 SMS from Ledgerline" in drawer


def test_mixed_duplicates_and_originals_group_by_status_with_one_banner(client, db_session):
    dup = _sms(db_session, status="duplicate", day=1)
    original = _sms(db_session, day=2)
    _write(db_session, original, "sure", "succeeded", ledger_transaction_id="SR-1")
    queued = _sms(db_session, status="accepted", day=3)
    db_session.commit()

    drawer = _drawer(client.get("/sms?%s&step=delete" % _ticks(dup, original, queued)).text)

    assert _statuses(drawer) == {"duplicate": 1, "parsed": 1, "accepted": 1}
    assert drawer.count("processed as new") == 1
    assert "2 originals" in drawer
    assert "Also delete 1 from Sure" in drawer


def test_pending_write_blocks_the_sure_box_only(client, db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "pending")
    db_session.commit()

    drawer = _drawer(client.get("/sms?sms=%d&delete=%d" % (m.id, m.id)).text)

    assert _sums(drawer) == {"sure": 0, "local": 0, "blocked": 1}
    assert "A Sure write is in progress" in drawer
    assert 'name="delete_sure"' not in drawer
    assert "Delete 1 SMS from Ledgerline" in drawer


def test_partial_transfer_warns_the_first_leg_may_remain(client, db_session):
    m = _sms(db_session)
    _write(db_session, m, "sure", "dead", last_error="Sure HTTP 500 · Leg SR-9 %s Sure." % LEG_NOTE_MARK)
    db_session.commit()

    drawer = _drawer(client.get("/sms?sms=%d&delete=%d" % (m.id, m.id)).text)

    assert "The first transfer leg may remain in Sure" in drawer
    assert 'name="delete_sure"' not in drawer


def test_tick_all_previews_every_matching_sms(client, db_session):
    for day in range(1, 4):
        _sms(db_session, status="duplicate", day=day)
    db_session.commit()

    html = client.get("/sms?status=duplicate&all=1&step=delete").text
    drawer = _drawer(html)

    assert "Delete 3 SMS" in drawer
    assert html.count('name="delete_ids"') == 3
    # The confirm carries the filters back.
    assert '<input type="hidden" name="status" value="duplicate">' in html


def test_unknown_single_delete_id_opens_no_drawer(client, db_session):
    m = _sms(db_session)
    db_session.commit()

    html = client.get("/sms?sms=%d&delete=999999" % m.id).text

    assert "Delete preview" not in html
