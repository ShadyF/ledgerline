"""SMS list date filter (#60, design #54).

Route-level tests: one from/to range applies to the Received time or the
parsed Transaction date, with last 7 / last 30 day presets and an inline
refusal for an invalid range. Both ledgers' lists are stubbed so no Securo
or Sure endpoint is contacted. Synthetic data only (public repo).
"""

from datetime import date, datetime, timezone
from decimal import Decimal
import re

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.securo.lists
import app.sure.lists
import app.web.sms_browser as sms_browser
from app.models import Message, ParsedTransaction


@pytest.fixture(autouse=True)
def _ledgers(monkeypatch):
    # Both ledgers have keys; their lists answer empty, never a live call.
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


def _sms(session, body, received, status="parsed", txn_date=None, sender="BANK-A"):
    """One stored SMS received at ``received`` (UTC); a ``txn_date`` gives
    it a parsed transaction with that date."""
    message = Message(sender=sender, body=body, status=status, received_at=received)
    session.add(message)
    session.flush()
    if txn_date is not None:
        session.add(ParsedTransaction(
            message_id=message.id, rule_id=None, type="outflow", date=txn_date,
            amount=Decimal("10.00"), currency="USD", description="SHOP", payee="SHOP",
        ))
    session.flush()
    return message


def _utc(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


def _listed(html):
    """The ids of the listed rows, in order."""
    return [int(i) for i in re.findall(r'<tr class="[^"]*" data-id="(\d+)">', html)]


def test_received_range_uses_local_calendar_days(client, db_session, monkeypatch):
    # Local time is UTC+2: 23:30 UTC on the 9th is the 10th locally, and
    # 22:30 UTC on the 10th is already the 11th.
    monkeypatch.setenv("LOCAL_TZ", "Africa/Cairo")
    early = _sms(db_session, "synthetic a", _utc(9, 21, 30))
    first = _sms(db_session, "synthetic b", _utc(9, 23, 30))
    last = _sms(db_session, "synthetic c", _utc(10, 21, 30))
    late = _sms(db_session, "synthetic d", _utc(10, 22, 30))
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-11-10", "date_to": "2026-11-10"}).text

    assert _listed(html) == [last.id, first.id]
    assert early.id not in _listed(html) and late.id not in _listed(html)


def test_transaction_range_compares_parsed_dates_and_drops_rows_without_one(client, db_session):
    # Received dates point the other way, so only the parsed date can decide.
    inside = _sms(db_session, "synthetic a", _utc(1, 9), txn_date="2026-11-20")
    outside = _sms(db_session, "synthetic b", _utc(20, 9), txn_date="2026-11-01")
    undated = _sms(db_session, "synthetic c", _utc(20, 9), status="unparsed")
    db_session.commit()

    params = {"date_from": "2026-11-15", "date_to": "2026-11-25", "date_field": "transaction"}
    html = client.get("/sms", params=params).text

    assert _listed(html) == [inside.id]
    assert outside.id not in _listed(html) and undated.id not in _listed(html)
    # The toggle shows Transaction picked.
    assert 'name="date_field" value="transaction" checked' in html


def test_picking_transaction_alone_drops_rows_without_a_parsed_date(client, db_session):
    dated = _sms(db_session, "synthetic a", _utc(1, 9), txn_date="2026-11-01")
    _sms(db_session, "synthetic b", _utc(2, 9), status="unparsed")
    db_session.commit()

    html = client.get("/sms", params={"date_field": "transaction"}).text

    assert _listed(html) == [dated.id]


def test_received_is_the_default_field(client, db_session):
    _sms(db_session, "synthetic a", _utc(1, 9))
    db_session.commit()

    html = client.get("/sms").text

    assert 'name="date_field" value="received" checked' in html
    assert 'name="date_field" value="transaction" checked' not in html


@pytest.mark.parametrize(
    "params",
    [
        {"date_from": "2026-11-20", "date_to": "2026-11-10"},
        {"date_from": "not-a-date"},
        {"date_to": "2026-13-40"},
    ],
)
def test_an_invalid_range_is_refused_and_not_applied(client, db_session, params):
    a = _sms(db_session, "synthetic a", _utc(1, 9), sender="BANK-A")
    b = _sms(db_session, "synthetic b", _utc(25, 9), sender="BANK-B")
    db_session.commit()

    html = client.get("/sms", params=params).text

    # Every SMS still lists, and the header says why the dates are ignored.
    assert sorted(_listed(html)) == sorted([a.id, b.id])
    assert "Invalid date range" in html
    # Other filters still work alongside the refused range.
    html = client.get("/sms", params={**params, "sender": "BANK-B"}).text
    assert _listed(html) == [b.id]


def test_one_sided_range_is_open_on_the_other_side(client, db_session):
    old = _sms(db_session, "synthetic a", _utc(1, 9))
    new = _sms(db_session, "synthetic b", _utc(25, 9))
    db_session.commit()

    assert _listed(client.get("/sms", params={"date_from": "2026-11-10"}).text) == [new.id]
    assert _listed(client.get("/sms", params={"date_to": "2026-11-10"}).text) == [old.id]


def test_presets_set_from_and_to_for_the_picked_field(client, db_session, monkeypatch):
    monkeypatch.setattr(sms_browser, "today", lambda: date(2026, 11, 30))
    db_session.commit()

    html = client.get("/sms", params={"date_field": "transaction", "sender": "BANK-A"}).text

    # Each preset keeps the field and other filters and sets only from/to:
    # from = today - N, to = today.
    seven = re.search(r'<a[^>]*href="([^"]*)"[^>]*>Last 7 days</a>', html).group(1).replace("&amp;", "&")
    thirty = re.search(r'<a[^>]*href="([^"]*)"[^>]*>Last 30 days</a>', html).group(1).replace("&amp;", "&")
    assert "date_from=2026-11-23" in seven and "date_to=2026-11-30" in seven
    assert "date_from=2026-10-31" in thirty and "date_to=2026-11-30" in thirty
    for href in (seven, thirty):
        assert "date_field=transaction" in href and "sender=BANK-A" in href
        assert "preset" not in href


def test_empty_range_says_so_and_clear_filters_drops_the_dates(client, db_session):
    _sms(db_session, "synthetic a", _utc(1, 9))
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-12-01"}).text

    assert "No SMS in this date range." in html
    assert '<a class="btn ghost" href="/sms">Clear filters</a>' in html


def test_tick_all_takes_every_sms_in_the_range_past_the_cap(client, db_session, monkeypatch):
    monkeypatch.setattr(sms_browser, "LIST_LIMIT", 1)
    inside = [_sms(db_session, "synthetic %d" % day, _utc(day, 9)) for day in (10, 11, 12)]
    _sms(db_session, "synthetic out", _utc(1, 9))
    db_session.commit()

    params = {"date_from": "2026-11-10", "all": "1", "step": "preview", "to": "sure"}
    html = client.get("/sms", params=params).text

    # The header counts the range, and the preview takes all three in it.
    assert "1 of 3" in html
    ticked = re.findall(r'name="write_ids" value="(\d+)"', html)
    assert sorted(int(i) for i in ticked) == sorted(m.id for m in inside)
