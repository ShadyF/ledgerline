"""Duplicate count in the Parse select and the tick-bar hint (#61, design #53).

Route-level tests: 'Duplicate (N)' counts the duplicates the other active
filters keep, so N is what Tick all selects under the duplicate filter;
the bar hints 'Tick all, then Preview delete' only with that filter on.
Both ledgers' lists are stubbed. Synthetic data only (public repo).
"""

from datetime import datetime, timezone
import re

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.securo.lists
import app.sure.lists
from app.models import Message

HINT = "Tick all, then Preview delete"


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


def _sms(session, sender, status, day):
    message = Message(
        sender=sender, body="synthetic %s %d" % (sender, day), status=status,
        received_at=datetime(2026, 11, day, 9, 0, tzinfo=timezone.utc),
    )
    session.add(message)
    session.flush()
    return message


def _seed(session):
    """Three BANK-A duplicates (one early in the month), one BANK-B
    duplicate, and SMS in other stages."""
    _sms(session, "BANK-A", "duplicate", 1)
    _sms(session, "BANK-A", "duplicate", 10)
    _sms(session, "BANK-A", "duplicate", 11)
    _sms(session, "BANK-B", "duplicate", 12)
    _sms(session, "BANK-A", "unparsed", 13)
    _sms(session, "BANK-B", "accepted", 14)
    session.commit()


def _duplicate_option(html):
    select = re.search(r'<select name="status".*?</select>', html, re.S).group(0)
    return re.search(r'<option value="duplicate"[^>]*>([^<]*)</option>', select).group(1)


def _ticked_by_tick_all(client, params):
    html = client.get("/sms", params={**params, "status": "duplicate", "all": "1", "step": "preview", "to": "sure"}).text
    return len(re.findall(r'name="write_ids" value="\d+"', html))


@pytest.mark.parametrize(
    "params, expected",
    [
        ({}, 4),
        ({"sender": "BANK-A"}, 3),
        ({"sender": "BANK-A", "date_from": "2026-11-05"}, 2),
        # Duplicates are never written: they can't go to a ledger.
        ({"securo": "cant"}, 4),
        ({"securo": "written"}, 0),
    ],
)
def test_duplicate_option_counts_what_tick_all_would_select(client, db_session, params, expected):
    _seed(db_session)

    html = client.get("/sms", params=params).text

    assert _duplicate_option(html) == "Duplicate (%d)" % expected
    if expected:
        assert _ticked_by_tick_all(client, params) == expected


def test_count_ignores_the_parse_filter_itself(client, db_session):
    _seed(db_session)

    # With another stage picked, the option still says what picking it lists.
    html = client.get("/sms", params={"status": "unparsed"}).text

    assert _duplicate_option(html) == "Duplicate (4)"


def test_hint_shows_only_with_the_duplicate_filter(client, db_session):
    _seed(db_session)

    on = client.get("/sms", params={"status": "duplicate"}).text
    off = client.get("/sms", params={"status": "unparsed"}).text
    none = client.get("/sms").text

    assert HINT in on
    assert HINT not in off and HINT not in none
    # The bar shows with the hint before anything is ticked.
    assert re.search(r'id="sms-page" class="sl[^"]*\bsl-duplicate\b', on)
    assert "sl-duplicate" not in off


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"sender": "BANK-A", "date_from": "2026-11-05"}, 2),
        ({"securo": "cant"}, 4),
        ({"securo": "written"}, 0),
    ],
)
def test_count_under_another_stage_still_honours_the_other_filters(client, db_session, params, expected):
    _seed(db_session)

    html = client.get("/sms", params={"status": "unparsed", **params}).text

    assert _duplicate_option(html) == "Duplicate (%d)" % expected


def test_a_stage_filter_loads_only_that_stage_and_the_duplicates(client, db_session, monkeypatch):
    # The page must not read every SMS to count duplicates: under a stage
    # filter it loads that stage's SMS and the duplicates, nothing else.
    # Every duplicate still loads, because the ledger states are worked out
    # in Python; with no stage filter the page lists every SMS anyway.
    import app.web.sms_browser as sms_browser

    _seed(db_session)
    for day in range(15, 25):
        _sms(db_session, "BANK-C", "parsed", day)
    db_session.commit()
    loaded = []
    real = sms_browser.ledger_rows

    def spy(*args, **kwargs):
        rows = real(*args, **kwargs)
        loaded.extend(row["status"] for row in rows)
        return rows

    monkeypatch.setattr(sms_browser, "ledger_rows", spy)

    client.get("/sms", params={"status": "unparsed"})

    assert set(loaded) <= {"unparsed", "duplicate"}
    assert "parsed" not in loaded
