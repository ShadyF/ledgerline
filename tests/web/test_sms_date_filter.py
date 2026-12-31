"""SMS list date filter (#60, design #54).

Route-level tests: one from/to range applies to the Received time or the
parsed Transaction date, with last 7 / last 30 day presets and an inline
refusal for an invalid range. Both ledgers' lists are stubbed so no Securo
or Sure endpoint is contacted. Synthetic data only (public repo).
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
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


# --- The one-calendar picker (#60): the server-rendered parts ----------------
# The calendar itself is plain JS (app/static/datepicker.js); these tests cover
# what the server prints: the trigger, the row placement, the no-JS inputs,
# the presets and today's date.


def _picker(html):
    """The markup of the date filter row, from its opening tag to the toggle."""
    start = html.index('class="sl-date"')
    return html[start:html.index("</header>", start)]


def _trigger_label(html):
    """The text inside the trigger button's value span."""
    return re.search(r'<button type="button" class="dp-btn[^"]*"[^>]*>.*?<span class="v[^"]*">([^<]*)</span>', html, re.S).group(1)


def test_trigger_shows_the_range_when_one_is_set(client, db_session):
    _sms(db_session, "synthetic a", _utc(1, 9))
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-12-24", "date_to": "2026-12-31"}).text

    # The label folds the shared year, and the border turns amber ("on").
    assert _trigger_label(html) == "24 Dec – 31 Dec 2026"
    assert re.search(r'class="dp-btn on"', html)
    # A screen reader hears what the trigger holds, not just a date.
    assert 'aria-label="Date range: 24 Dec – 31 Dec 2026"' in html
    # The calendar reads the range and today from data attributes.
    assert 'data-from="2026-12-24"' in html and 'data-to="2026-12-31"' in html


def test_trigger_says_any_date_without_a_range(client, db_session):
    db_session.commit()

    html = client.get("/sms").text

    assert _trigger_label(html) == "Any date"
    assert 'class="dp-btn on"' not in html
    assert 'data-from=""' in html and 'data-to=""' in html


@pytest.mark.parametrize(
    "params, label",
    [
        ({"date_from": "2026-12-24"}, "From 24 Dec 2026"),
        ({"date_to": "2026-12-31"}, "Until 31 Dec 2026"),
        ({"date_from": "2026-12-31", "date_to": "2026-12-31"}, "31 Dec 2026"),
        ({"date_from": "2025-12-30", "date_to": "2026-01-03"}, "30 Dec 2025 – 03 Jan 2026"),
    ],
)
def test_trigger_label_for_one_sided_single_day_and_year_spanning_ranges(client, db_session, params, label):
    db_session.commit()

    assert _trigger_label(client.get("/sms", params=params).text) == label


def test_date_row_sits_below_the_sender_and_parse_controls(client, db_session):
    db_session.commit()

    html = client.get("/sms").text

    # Sender, then Parse, then the date row, which is not inside the tools row.
    assert html.index('name="sender"') < html.index('name="status"') < html.index('class="sl-date"')
    tools = html[html.index('class="sl-tools"'):html.index('<div class="sl-date"')]
    assert tools.count("<div") == 0 and tools.count("</div>") == 1
    # The Received / Transaction toggle sits in the date row.
    assert 'name="date_field" value="received"' in _picker(html)


def test_the_real_inputs_still_submit_without_javascript(client, db_session):
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-12-24", "date_to": "2026-12-31"}).text

    # Plain text inputs inside the form carry the ISO values; the script
    # hides them and fills them, but never replaces them.
    assert re.search(r'<input[^>]*type="text"[^>]*name="date_from"[^>]*value="2026-12-24"', html)
    assert re.search(r'<input[^>]*type="text"[^>]*name="date_to"[^>]*value="2026-12-31"', html)
    assert html.index('<form class="filters"') < html.index('name="date_from"')


def test_presets_are_last_7_and_last_30_days_only_and_mark_the_current_one(client, db_session, monkeypatch):
    monkeypatch.setattr(sms_browser, "today", lambda: date(2026, 11, 30))
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-11-23", "date_to": "2026-11-30"}).text

    chips = re.findall(r'<a class="dp-chip"([^>]*)>([^<]*)</a>', html)
    assert [label for _, label in chips] == ["Last 7 days", "Last 30 days"]
    assert "This month" not in html
    # Only the preset that equals the set range is marked current.
    assert [("aria-current" in attrs) for attrs, _ in chips] == [True, False]


def test_today_comes_from_the_server_clock(client, db_session, monkeypatch):
    monkeypatch.setattr(sms_browser, "today", lambda: date(2026, 11, 30))
    db_session.commit()

    html = client.get("/sms").text

    assert 'data-today="2026-11-30"' in html


def test_clear_dates_drops_the_whole_date_filter_and_keeps_the_other_filters(client, db_session):
    db_session.commit()

    html = client.get("/sms", params={
        "date_from": "2026-12-24", "date_to": "2026-12-31", "sender": "BANK-A", "date_field": "transaction",
    }).text

    # Transaction with no bounds still filters, so the field goes too.
    href = re.search(r'<a class="lnk" href="([^"]*)">Clear dates</a>', html).group(1).replace("&amp;", "&")
    assert "date_from" not in href and "date_to" not in href and "date_field" not in href
    assert "sender=BANK-A" in href


def test_the_summary_counts_the_days_of_the_range(client, db_session):
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-12-24", "date_to": "2026-12-31"}).text

    assert "8 days" in _picker(html)


@pytest.mark.parametrize(
    "params, shown",
    [
        ({"date_from": "2026-12-31", "date_to": "2026-12-24"}, "2026-12-31 – 2026-12-24"),
        ({"date_from": "not-a-date"}, "not-a-date – …"),
    ],
)
def test_an_invalid_range_marks_the_trigger_and_keeps_what_was_typed(client, db_session, params, shown):
    db_session.commit()

    html = client.get("/sms", params=params).text

    # The trigger turns red and shows the raw values; no range reaches the calendar.
    assert re.search(r'class="dp-btn bad"', html)
    assert _trigger_label(html) == shown
    assert 'data-from=""' in html and 'data-to=""' in html
    assert "Invalid date range" in html and 'role="alert"' in html


def test_the_calendar_script_and_icons_are_wired_into_the_page(client, db_session):
    db_session.commit()

    html = client.get("/sms").text

    assert '<script src="/static/datepicker.js" defer></script>' in html
    # The script path serves, and the sprite has the calendar icons.
    assert client.get("/static/datepicker.js").status_code == 200
    for icon in ("i-cal", "i-chev-l", "i-chev-r"):
        assert 'id="%s"' % icon in html
    # The page marks itself scripted, so CSS can swap the fallback inputs out.
    assert 'classList.add("js")' in html


# --- Review fixes (#60) -------------------------------------------------------


@pytest.mark.parametrize(
    "params",
    [
        {"date_to": "9999-12-31"},
        {"date_from": "0001-01-01"},
        {"date_from": "0001-01-01", "date_to": "9999-12-31"},
    ],
)
@pytest.mark.parametrize("zone", ["UTC", "Asia/Tokyo", "America/New_York"])
def test_bounds_at_the_year_limits_are_refused_not_a_server_error(client, db_session, monkeypatch, zone, params):
    # Adding a day to the last date, or taking the first date's midnight in
    # a zone ahead of UTC, would overflow: both must read as an invalid range.
    monkeypatch.setenv("LOCAL_TZ", zone)
    _sms(db_session, "synthetic a", _utc(1, 9))
    db_session.commit()

    for field in ("received", "transaction"):
        response = client.get("/sms", params={**params, "date_field": field})

        assert response.status_code == 200
        assert "Invalid date range" in response.text


@pytest.mark.parametrize("value", ["2026-W01-1", "20261231", "2026-12-3", "٢٠٢٦-١٢-٣١", " 2026-12-31"])
@pytest.mark.parametrize("field", ["date_from", "date_to"])
def test_only_the_yyyy_mm_dd_shape_is_a_date(client, db_session, field, value):
    # Python 3.13 reads week dates and bare digits too; the URL form is ISO only.
    a = _sms(db_session, "synthetic a", _utc(1, 9))
    db_session.commit()

    html = client.get("/sms", params={field: value}).text

    assert "Invalid date range" in html
    assert _listed(html) == [a.id]


def test_today_is_read_once_per_request(client, db_session, monkeypatch):
    # The presets, the calendar's today and the current-preset mark must all
    # agree, even if the request straddles midnight.
    calls = []

    def fake_today():
        calls.append(1)
        return date(2026, 11, 30)

    monkeypatch.setattr(sms_browser, "today", fake_today)
    db_session.commit()

    assert client.get("/sms", params={"date_from": "2026-11-23", "date_to": "2026-11-30"}).status_code == 200
    assert len(calls) == 1


def test_the_summary_line_is_a_polite_live_region(client, db_session):
    db_session.commit()

    html = client.get("/sms", params={"date_from": "2026-12-24", "date_to": "2026-12-31"}).text

    # The calendar script rewrites this line ("Now pick the end day").
    assert 'class="dp-sum" aria-live="polite"' in html


def test_the_popover_shadow_is_a_theme_token():
    # PRODUCT.md: every colour is a custom property with a dark and a light value.
    css = (Path(sms_browser.__file__).parent.parent / "static" / "app.css").read_text()
    dark = css[css.index(":root {"):css.index(':root[data-theme="light"]')]
    light = css[css.index(':root[data-theme="light"]'):css.index("* { box-sizing")]

    assert "--pop-shadow:" in dark and "--pop-shadow:" in light
    pop_rule = re.search(r"\.js \.dp-pop \{[^}]*\}", css).group(0)
    assert "var(--pop-shadow)" in pop_rule and "rgba" not in pop_rule
