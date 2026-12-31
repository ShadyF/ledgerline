"""SMS list: every stored SMS with its state in each ledger (#41, spec §6).

One full-width table with a status column per ledger whose header filters
by state; clicking a row's date or text opens its detail inline: who parsed
it, the SMS with its extracted groups, the parsed transaction and one card
per ledger. Read-only views over the pipeline tables; nothing here owns
pipeline state. The matched rule comes from the stored parse, or is
recomputed through the rule engine for legacy rows.
"""

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import re
from typing import Iterable, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy.orm import Session

from app.db import db_session
from app.models import LlmParse, Message, ParsedTransaction, Rule, Suggestion, Write
from app.pipeline import categorize, manual_delete, manual_write
from app.rules.engine import evaluate
from app import config, ledger
from app.web.inbox.keys import suggestion_key

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

# Display cap for the list pane; the header reports the true total.
LIST_LIMIT = 200

# Status -> CSS tone class for dots, badges and status words. "dead" is a
# delivery outcome shown at message level: a written message whose Securo
# write died reads dead, never success.
TONES = {
    "accepted": "amb", "parsed": "blu", "written": "ok", "duplicate": "mut",
    "unparsed": "pur", "suggestion": "amb", "rejected": "bad",
    "skipped_declined": "mut", "dead": "bad",
}
WRITE_TONES = {"succeeded": "ok", "pending": "amb", "dead": "bad"}

# One palette slot per named group, cycled in pattern order: body mark and
# legend swatch share the slot, rg* solid for swatch and regex, m* pale tint
# for the body highlight.
# shortcut: flat named groups only; upgrade both parsers if rules ever nest
# groups or put parens inside character classes.
GROUP_SPAN = re.compile(r"\(\?P<(\w+)>([^()]*(?:\([^()]*\))*)\)")


def display_status(message_status: str, ledger_statuses: Iterable[str] = ()) -> str:
    """The status a row or badge shows, from the pipeline stage and the
    statuses of the SMS's ledger writes.

    A dead write reads dead, never success. Written is per ledger (ADR
    0001): a parsed SMS reads written once any ledger write succeeded.
    """
    # A failure anywhere outranks success, so a dead write is never hidden.
    statuses = set(ledger_statuses)
    if "dead" in statuses:
        return "dead"
    if message_status == "parsed" and "succeeded" in statuses:
        return "written"
    return message_status


def write_statuses(session: Session, message_ids: list[int]) -> dict[int, list[str]]:
    """Every listed message's ledger write statuses, in one query."""
    found: dict[int, list[str]] = {}
    if not message_ids:
        return found

    # Group the statuses per message; a message with no writes is absent.
    rows = session.query(Write.message_id, Write.status).filter(Write.message_id.in_(message_ids))
    for message_id, status in rows:
        found.setdefault(message_id, []).append(status)
    return found


def stored_rule_id(write: Optional[Write]) -> Optional[int]:
    """The rule the SMS's parsed transaction names; None for legacy rows."""
    if write is None or write.parsed is None:
        return None
    return write.parsed.rule_id


def highlight_regex(regex: str) -> Markup:
    """The rule regex with each named group wrapped in its palette colour."""
    out = []
    last = 0
    for index, match in enumerate(GROUP_SPAN.finditer(regex)):
        out.append(escape(regex[last:match.start()]))
        out.append('<span class="rg%d">%s</span>' % ((index % 5) + 1, escape(match.group(0))))
        last = match.end()
    out.append(escape(regex[last:]))
    return Markup("".join(out))


def highlight_body(body: str, regex: str) -> Markup:
    """The body with each captured group span wrapped in its legend colour."""
    match = re.search(regex, body, re.IGNORECASE)
    if match is None:
        return escape(body)
    spans = sorted(
        (match.span(name), index % 5 + 1, value)
        for index, (name, value) in enumerate(match.groupdict().items())
        if value
    )
    out = []
    last = 0
    for (start, end), slot, value in spans:
        out.append(escape(body[last:start]))
        out.append('<mark class="m%d">%s</mark>' % (slot, escape(value)))
        last = end
    out.append(escape(body[last:]))
    return Markup("".join(out))


def regex_legend(regex: str, body: str) -> list:
    """Captured values of the rule's named groups, in pattern order."""
    match = re.search(regex, body, re.IGNORECASE)
    if match is None:
        return []
    return [
        (name, value, "rg%d" % (index % 5 + 1))
        for index, (name, value) in enumerate(match.groupdict().items())
        if value
    ]


templates.env.filters["highlight"] = highlight_regex


def matched_rule(
    session: Session, message: Message, stored_rule_id: Optional[int] = None
) -> Optional[Rule]:
    """The rule that parsed this message.

    The stored rule_id (set when the parse step stored the write, #8) is the
    answer as-is; only rows stored before that recompute from current rules.
    One engine pass names the winner (Transaction.rule_id); the row is a
    lookup by that id — the same first-match-wins order the write path uses.
    Rows never parsed (queued or Duplicate) have no rule.
    """
    if message.status in ("accepted", "duplicate"):
        return None
    if stored_rule_id is not None:
        return session.get(Rule, stored_rule_id)
    rules = session.query(Rule).filter(Rule.sender == message.sender).all()
    winner = evaluate(rules, message.body, message.received_at).transaction
    if winner is None:
        return None
    return next((rule for rule in rules if rule.id == winner.rule_id), None)


def llm_parse_info(session: Session, message_id: int) -> Optional[dict]:
    """The LLM parse row for one message, or None when there is no row."""
    row = (
        session.query(LlmParse)
        .filter(LlmParse.message_id == message_id)
        .one_or_none()
    )
    if row is None:
        return None
    return {
        "provider": row.provider,
        "verdict": row.verdict,
        "last_error": row.last_error,
        "status": row.status,
        "parsed": row.parsed,
    }


def format_day(day: date, with_year: bool = True) -> str:
    """The one way the app writes a calendar day: "13 Dec 2026", or "13 Dec"
    when the year is left out."""
    return day.strftime("%d %b %Y" if with_year else "%d %b")


def date_label(value: Optional[str]) -> str:
    """A stored YYYY-MM-DD date as "13 Dec 2026"; anything else as stored."""
    try:
        return format_day(datetime.strptime(value or "", "%Y-%m-%d").date())
    except ValueError:
        return value or ""


# Owner-facing ledger names for column headers, cards and reasons.
LEDGER_LABELS = {ledger.SECURO: "Securo", ledger.SURE: "Sure"}

# The pipeline stages the Parse filter offers (ADR 0001: messages.status is
# the stage only; written lives per ledger in the status columns).
STAGES = [
    "accepted", "parsed", "duplicate", "unparsed",
    "suggestion", "rejected", "skipped_declined",
]

# One SMS's state in one ledger column: (label, tone, icon). The order is
# the order of the header filter options.
LEDGER_STATES = {
    "written": ("Written", "ok", "i-check"),
    "pending": ("Pending", "amb", "i-clock"),
    "failed": ("Failed", "bad", "i-alert"),
    "none": ("Not written", "mut", "i-dash"),
    "no_account": ("No account", "bad", "i-ban"),
    "cant": ("Can't write", "mut", None),
}

# Why an SMS in a stage other than parsed can't go to any ledger; the
# manual write preview gives the same reasons.
CANT_REASONS = manual_write.STAGE_REASONS

# Each write outcome's preview label and icon, in preview order.
OUTCOMES = {
    manual_write.WRITE: ("Will write", "i-send"),
    manual_write.RETRY: ("Will retry", "i-retry"),
    manual_write.SKIP: ("Will skip", "i-dash"),
    manual_write.REFUSE: ("Will refuse", "i-ban"),
}

# Each delete outcome's preview label and icon, in preview order (#57).
DELETE_OUTCOMES = {
    manual_delete.SURE: ("Ledgerline + Sure", "i-trash"),
    manual_delete.LOCAL: ("Ledgerline only", "i-trash"),
    manual_delete.BLOCKED: ("Sure delete blocked", "i-ban"),
}

# How many SMS each preview group lists by name; the count covers the rest.
GROUP_LIMIT = 50

# Seconds between status refreshes while listed writes are queued.
LIVE_SECONDS = 3

# The fields the date range can apply to (#60): the receive time, or the
# parsed transaction's date. Received is the default and rides as no param.
DATE_FIELDS = {"received": "Received", "transaction": "Transaction"}
DEFAULT_DATE_FIELD = "received"

# The date presets: label and how many days back from today they start.
PRESETS = [("Last 7 days", 7), ("Last 30 days", 30)]


def today() -> date:
    """Today's calendar date in the app's local timezone; presets count
    back from it."""
    return datetime.now(config.local_tz()).date()


def _parse_bound(value: str) -> date:
    """One date bound, strictly YYYY-MM-DD (ASCII digits).

    ``date.fromisoformat`` also reads week dates and bare digits, which the
    URL form never offers. The first and last representable days are
    refused too: the range filter adds a day to the end and converts local
    midnights to UTC, and either step overflows at those limits.
    """
    # Only the plain shape passes; everything else is "not a date".
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError(value)

    # The limits themselves cannot be filtered on safely.
    day = date.fromisoformat(value)
    if day in (date.min, date.max):
        raise ValueError(value)
    return day


def date_range(params: dict) -> dict:
    """The date filter the ?date_from / ?date_to / ?date_field params ask for.

    From and to are local calendar dates, both inclusive; either may be
    left out. An unparsable date, or from after to, sets ``error`` and the
    range is not applied. ``active`` is true for a valid range with at
    least one bound, and whenever the field is Transaction.
    """
    # An unknown or missing field reads as the default, Received.
    field = params.get("date_field") if params.get("date_field") in DATE_FIELDS else DEFAULT_DATE_FIELD
    found = {"field": field, "start": None, "end": None, "error": None, "active": False}

    # Parse each bound; any bad one refuses the whole range.
    try:
        if params.get("date_from"):
            found["start"] = _parse_bound(params["date_from"])
        if params.get("date_to"):
            found["end"] = _parse_bound(params["date_to"])
    except ValueError:
        found.update(start=None, end=None, error="use dates like 2026-11-30")
        return found

    # From after to matches nothing by definition: refuse it rather than
    # show an empty list that looks like missing data.
    if found["start"] and found["end"] and found["start"] > found["end"]:
        found.update(start=None, end=None, error="the From date is after the To date")
        return found

    # Picking Transaction filters even with no bounds: it drops SMS with no
    # parsed date (#54).
    found["active"] = bool(found["start"] or found["end"]) or field == "transaction"
    return found


def _filter_dates(query, dates: dict):
    """The message query narrowed to a valid date range.

    Received compares the stored receive time, a timezone-aware instant
    (timestamptz), against local midnights converted to UTC, so a local
    day maps to its exact 24 hours and To includes its whole day.
    Transaction compares the parsed YYYY-MM-DD text, which sorts like a
    date; the inner join drops SMS with no parsed transaction.
    """
    # Either bound may be missing; a missing one leaves that side open.
    start, end = dates["start"], dates["end"]

    # The parsed date is plain text, so ISO strings compare in date order.
    if dates["field"] == "transaction":
        query = query.join(ParsedTransaction, ParsedTransaction.message_id == Message.id)
        if start:
            query = query.filter(ParsedTransaction.date >= start.isoformat())
        if end:
            query = query.filter(ParsedTransaction.date <= end.isoformat())
        return query

    # Received: from local midnight of From to local midnight after To.
    tz = config.local_tz()
    if start:
        query = query.filter(Message.received_at >= _utc_midnight(start, tz))
    if end:
        query = query.filter(Message.received_at < _utc_midnight(end + timedelta(days=1), tz))
    return query


def _utc_midnight(day: date, tz) -> datetime:
    """The UTC instant at which ``day`` starts in the local timezone."""
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc)


def presets(params: dict, dates: dict, now: date) -> list[dict]:
    """Each preset's label and the /sms URL it opens: the current filters
    and date field with from = now - N and to = now. ``current`` marks the
    preset that equals the range already applied."""
    found = []

    # One chip per preset; it is current when the applied range matches it.
    for label, days in PRESETS:
        start = now - timedelta(days=days)
        found.append({
            "label": label,
            "href": page_url(params, date_from=start.isoformat(), date_to=now.isoformat()),
            "current": dates["start"] == start and dates["end"] == now,
        })
    return found


def date_filter(params: dict, dates: dict, now: date) -> dict:
    """What the date picker's trigger and calendar show for the applied range.

    ``label`` is the trigger text (None for no range), ``summary`` the line
    under the calendar, and ``start`` / ``end`` the ISO days the calendar
    highlights. An invalid range shows the values as typed and highlights
    nothing, because it is not applied.
    """
    start, end = dates["start"], dates["end"]
    found = {
        "today": now.isoformat(),
        "start": start.isoformat() if start else "",
        "end": end.isoformat() if end else "",
        "label": None,
        "summary": "",
    }

    # A refused range keeps what the user typed, so the fault is visible.
    if dates["error"]:
        found["label"] = "%s – %s" % (params.get("date_from") or "…", params.get("date_to") or "…")
        return found

    # A closed range folds the shared year; a single day shows once.
    if start and end:
        days = (end - start).days + 1
        if start == end:
            found["label"] = format_day(start)
        else:
            found["label"] = "%s – %s" % (format_day(start, start.year != end.year), format_day(end))
        found["summary"] = "%s · %d day%s" % (found["label"], days, "" if days == 1 else "s")

    # An open range names its one bound.
    elif start:
        found["label"] = found["summary"] = "From " + format_day(start)
    elif end:
        found["label"] = found["summary"] = "Until " + format_day(end)
    return found


def ledger_state(
    message_status: str, write: Optional[Write], rule: Optional[Rule], name: str
) -> str:
    """The LEDGER_STATES key for one SMS in one ledger.

    The write row answers when there is one (ADR 0001). Without one, only a
    parsed SMS whose rule has an account for the ledger can still be written.
    A discarded write counts as none: the SMS may be written again.
    """
    # A live write row carries the answer; a no-account refusal keeps its word.
    if write is not None and write.status != "discarded":
        if write.status == "succeeded":
            return "written"
        if write.status == "pending":
            return "pending"
        return "no_account" if write.error_kind == "no_account" else "failed"

    # No write yet: the stage, then the rule's account, decide.
    if message_status != "parsed":
        return "cant"
    if rule is None or rule.accounts_for(name)[0] is None:
        return "no_account"
    return "none"


def shown_ledgers(session: Session) -> list[str]:
    """The ledger columns: every ledger with a key or a write row, in the
    fixed LEDGERS order so columns never swap. With none, every ledger."""
    written = {name for (name,) in session.query(Write.ledger).distinct()}
    shown = [name for name in ledger.LEDGERS if ledger.configured(name) or name in written]
    return shown or list(ledger.LEDGERS)


def _signed_amount(parsed: Optional[ParsedTransaction]) -> str:
    """The parsed amount with its direction sign; empty without a parse."""
    if parsed is None:
        return ""
    sign = {"outflow": "−", "inflow": "+"}.get(parsed.type, "")
    return "%s%s" % (sign, "{:,.2f}".format(parsed.amount))


def parse_rule(
    message: Message,
    parsed: Optional[ParsedTransaction],
    rules_by_id: dict[int, Rule],
    sender_rules: list[Rule],
) -> Optional[Rule]:
    """The rule that parsed this SMS.

    A stored parse names it, and a deleted rule stays gone (rule_id NULL):
    another rule never takes its place. Only legacy parsed rows with no
    stored parse run the engine over the sender's current rules.
    """
    # The stored parse answers as-is.
    if parsed is not None:
        return rules_by_id.get(parsed.rule_id) if parsed.rule_id else None

    # Only a parsed SMS had a rule; legacy rows recompute it.
    if message.status != "parsed":
        return None
    winner = evaluate(sender_rules, message.body, message.received_at).transaction
    return rules_by_id.get(winner.rule_id) if winner else None


def ledger_rows(
    session: Session,
    names: list[str],
    sender: Optional[str],
    stage: Optional[str],
    only: Optional[list[int]] = None,
    dates: Optional[dict] = None,
) -> list[dict]:
    """Every SMS the sender, stage and date filters keep, newest first,
    with its state in each ledger column, as plain dicts. ``only`` limits
    the rows to those message ids (the live status refresh); ``dates`` is
    a date_range() and applies only when active.

    The ledger states mix write rows with the rule's current accounts, so
    they are worked out here rather than in SQL.
    shortcut: loads every matching SMS to count and filter the ledger
    columns; move the states into SQL if the table grows past a few
    thousand rows.
    """
    # The messages the plain column filters keep.
    query = session.query(Message)
    if sender:
        query = query.filter(Message.sender == sender)
    if stage:
        query = query.filter(Message.status == stage)
    if only is not None:
        query = query.filter(Message.id.in_(only))
    if dates and dates["active"]:
        query = _filter_dates(query, dates)
    messages = query.order_by(Message.received_at.desc(), Message.id.desc()).all()
    ids = [m.id for m in messages]

    # One lookup each for the parses, the write rows and the rules they name.
    parsed = {p.message_id: p for p in _in_chunks(session, ParsedTransaction, ParsedTransaction.message_id, ids)}
    writes = {(w.message_id, w.ledger): w for w in _in_chunks(session, Write, Write.message_id, ids)}
    rules = {r.id: r for r in session.query(Rule).all()}
    by_sender: dict[str, list[Rule]] = {}
    for rule in rules.values():
        by_sender.setdefault(rule.sender, []).append(rule)

    # One plain dict per SMS, with its state in every ledger column.
    rows = []
    for message in messages:
        txn = parsed.get(message.id)
        rule = parse_rule(message, txn, rules, by_sender.get(message.sender, []))
        rows.append(
            {
                "id": message.id,
                "sender": message.sender,
                "body": message.body,
                "received_at": message.received_at,
                "status": message.status,
                "amount": _signed_amount(txn),
                "currency": txn.currency if txn else None,
                "states": {
                    name: ledger_state(message.status, writes.get((message.id, name)), rule, name)
                    for name in names
                },
            }
        )
    return rows


def _in_chunks(session: Session, model, column, ids: list[int], size: int = 500):
    """Rows of ``model`` whose ``column`` is in ``ids``, a chunk per query so
    a long list stays under the database's parameter limit."""
    for start in range(0, len(ids), size):
        yield from session.query(model).filter(column.in_(ids[start:start + size]))


def state_counts(rows: list[dict], names: list[str], filters: dict) -> dict:
    """Per ledger column, how many rows each state option would show.

    A column's counts honour the other columns' filters but not its own,
    so every option says what picking it would list.
    """
    # Each column counts over the rows the other columns' filters keep.
    counts = {}
    for name in names:
        others = {k: v for k, v in filters.items() if k != name}
        pool = [row for row in rows if _keeps(row, others)]
        counts[name] = {state: sum(1 for row in pool if row["states"][name] == state) for state in LEDGER_STATES}
    return counts


def _keeps(row: dict, filters: dict) -> bool:
    """True when the row's state matches every ledger column filter."""
    return all(row["states"][name] == state for name, state in filters.items())


def find_original(session: Session, message: Message) -> Optional[int]:
    """The id of the SMS a Duplicate repeats: the oldest stored SMS with the
    same text hash that is not itself a duplicate."""
    row = (
        session.query(Message.id)
        .filter(
            Message.body_hash == message.body_hash,
            Message.id != message.id,
            Message.status != "duplicate",
        )
        .order_by(Message.id)
        .first()
    )
    return row[0] if row else None


def rule_url(rule: Rule) -> str:
    """The Rules page URL that opens this one rule's editor (spec §6)."""
    return "/rules?%s" % urlencode({"sender": rule.sender, "rule": rule.id})


def parsed_by(session: Session, message: Message, rule: Optional[Rule]) -> dict:
    """Who parsed the SMS, for the detail chip: a rule, the LLM, or why
    nothing did (duplicate, unparsed, queued). A parsed SMS whose rule was
    deleted says so."""
    # A matched rule links straight to its editor.
    if rule is not None:
        return {
            "kind": "rule",
            "position": rule.position,
            "sender": rule.sender,
            "type": "Transfer" if rule.is_transfer else rule.type.capitalize(),
            "url": rule_url(rule),
        }

    # A parsed SMS without its rule: the rule was deleted after the parse.
    if message.status == "parsed":
        return {"kind": "rule_gone"}

    # A duplicate links to the SMS it repeats.
    if message.status == "duplicate":
        return {"kind": "duplicate", "original": find_original(session, message)}

    # The LLM parse names its provider and its suggestion; only a pending
    # suggestion links to the Inbox, a decided one names its outcome.
    llm = llm_parse_info(session, message.id)
    if llm is not None and llm["verdict"]:
        suggestion = (
            session.query(Suggestion.id, Suggestion.status)
            .join(LlmParse, LlmParse.id == Suggestion.parse_id)
            .filter(LlmParse.message_id == message.id)
            .order_by(Suggestion.id.desc())
            .first()
        )
        pending = suggestion is not None and suggestion.status == "pending"
        return {
            "kind": "llm",
            "llm": llm,
            "suggestion_url": "/?item=%s" % suggestion_key(suggestion.id) if pending else None,
            "suggestion_status": suggestion.status if suggestion and not pending else None,
        }

    # Otherwise it is queued, the LLM is still on it, or nothing parsed it.
    if message.status == "accepted":
        return {"kind": "queued"}
    return {"kind": "unparsed", "llm": llm}


def shared_fields(message: Message, parsed: Optional[ParsedTransaction], rule: Optional[Rule], llm: Optional[dict]) -> list:
    """The fields every ledger gets, as (label, value, where it came from).

    A rule parse names the group (or rule setting) behind each value, read
    from the rule's current regex. When the rule is gone or its regex no
    longer matches, the sources are unknown and stay blank. An LLM parse
    waiting on its suggestion shows the LLM's own answer.
    """
    # A stored parse is what every ledger write sends.
    if parsed is not None:
        match = re.search(rule.regex, message.body, re.IGNORECASE) if rule else None
        groups = {k for k, v in match.groupdict().items() if v} if match else set()

        # The date comes from day/month(/year) groups or the receive date.
        if {"day", "month"} <= groups:
            date_note = "day + month + year groups" if "year" in groups else "day + month groups; year from receive date"
        else:
            date_note = "Receive date"

        # Each other field names its group, or what stood in for it.
        type_note = "Transfer rule" if rule and rule.is_transfer else "Rule setting"
        fields = [
            ("Date", date_label(parsed.date), date_note),
            ("Amount", _signed_amount(parsed), "amount group"),
            ("Currency", parsed.currency or "—", "currency group" if "currency" in groups else "None in the SMS"),
            ("Type", parsed.type.capitalize(), type_note),
            ("Payee", parsed.payee or "—", "payee group" if "payee" in groups else "No payee group"),
            ("Description", parsed.description, "description group" if "description" in groups else "Copied from payee"),
        ]

        # Without a match the groups behind the values are unknown.
        if match is None:
            return [(label, value, "") for label, value, _ in fields]
        return fields

    # An LLM answer with no stored parse yet: every value is the LLM's.
    answer = (llm or {}).get("parsed") or {}
    if answer.get("amount") is None:
        return []
    note = "LLM · %s" % llm["provider"]
    return [
        ("Date", date_label(answer.get("date")), note),
        ("Amount", str(answer.get("amount")), note),
        ("Currency", answer.get("currency") or "—", note),
        ("Type", (answer.get("kind") or "—").capitalize(), note),
        ("Payee", answer.get("payee") or "—", note),
    ]


# The row detail's label for each stored category source (#44).
SOURCE_LABELS = {
    categorize.SOURCE_LLM: "LLM pick",
    categorize.SOURCE_MEMORY: "Payee memory",
    categorize.SOURCE_TRANSFER: "Transfer",
    categorize.SOURCE_NONE: "None",
}


def category_source(
    session: Session, write: Optional[Write], parsed: Optional[ParsedTransaction], rule: Optional[Rule]
) -> str:
    """Where one ledger write's category came from (GLOSSARY: Payee memory).

    The write job stores the source when it sets the category (#44). Rows
    written before that have none, so it is read back from the data: the
    LLM is asked only when the payee memory has no live pick, and every LLM
    pick is remembered. The earliest write in this ledger with the same
    payee and category is therefore the LLM pick; later ones came from
    memory. That reading is wrong when a category was deleted and picked
    again in between, which only the stored source avoids.
    """
    # A stored source answers; only rows from before #44 read the data.
    if write is not None and write.category_source in SOURCE_LABELS:
        return SOURCE_LABELS[write.category_source]

    # Transfers never ask: a write knows from its destination, otherwise the
    # rule decides. A missing write has no category yet.
    if write is not None and write.to_account_id:
        return "Transfer"
    if write is None and rule is not None and rule.is_transfer:
        return "Transfer"
    if write is None:
        return "Picked when written"
    if write.category_id is None or parsed is None:
        return "None"

    # An earlier write row in this ledger with this payee and category means
    # the payee memory answered; otherwise this SMS was the LLM's pick.
    key = categorize.payee_key(parsed)
    earlier = (
        session.query(ParsedTransaction.payee, ParsedTransaction.description)
        .join(Write, Write.message_id == ParsedTransaction.message_id)
        .filter(
            Write.ledger == write.ledger,
            Write.category_id == write.category_id,
            Write.id < write.id,
        )
    )
    if any(categorize.payee_key(row) == key for row in earlier):
        return "Payee memory"
    return "LLM pick"


def ledger_fields(
    session: Session,
    names: list[str],
    writes: dict,
    parsed: Optional[ParsedTransaction],
    rule: Optional[Rule],
) -> tuple[list, dict]:
    """The per-ledger table as raw ids: account, transfer destination and
    category in each ledger, plus each ledger's category source.
    name_fields turns the ids into names once the session is closed.

    A write row shows what was fixed when the write was requested; without
    one the rule's current accounts show what a write would use now.
    """
    # The raw ids per ledger, from the write row or the rule.
    picks = {}
    for name in names:
        write = writes.get(name)
        if write is not None:
            picks[name] = (write.account_id, write.to_account_id, write.category_id)
        else:
            account, destination = rule.accounts_for(name) if rule else (None, None)
            picks[name] = (account, destination, None)

    # One table row per field; the destination only for transfers.
    labels = [("Account", 0)]
    if (rule is not None and rule.is_transfer) or any(p[1] for p in picks.values()):
        labels.append(("Transfer to", 1))
    labels.append(("Category", 2))
    rows = [(label, {name: picks[name][index] for name in names}) for label, index in labels]

    # Each ledger's category source sits under its column.
    sources = {name: category_source(session, writes.get(name), parsed, rule) for name in names}
    return rows, sources


def list_names(names: list[str]) -> dict[str, dict]:
    """Each ledger's id -> name lookup, from its cached picker lists. A
    ledger without a key has an empty lookup. Call it with no session open:
    the lists may call the ledgers."""
    # A keyed ledger answers from its lists; any other has no names.
    lookup = {}
    for name in names:
        if ledger.configured(name):
            target = ledger.get(name)
            accounts, _ = target.accounts()
            categories, _ = target.categories()
            lookup[name] = {item["id"]: item["name"] for item in accounts + categories}
        else:
            lookup[name] = {}
    return lookup


def name_fields(rows: list, names: list[str]) -> list:
    """The per-ledger rows with ids swapped for names from each ledger's
    list, marking rows whose values differ.

    Called outside the database session: the lists may call the ledgers.
    A ledger without a key, or an id that left its list, shows the raw id.
    """
    lookup = list_names(names)

    # Swap ids for names; a row differs when the ledgers show different values.
    named = []
    for label, ids in rows:
        values = {name: lookup[name].get(ids[name], ids[name]) if ids[name] else None for name in names}
        named.append((label, values, len(set(values.values())) > 1))
    return named


def ledger_card(name: str, state: str, write: Optional[Write], rule: Optional[Rule], message_status: str) -> dict:
    """One ledger card: the status, the reference or error and attempts, or
    the reason the SMS can't go to that ledger."""
    label = LEDGER_LABELS[name]
    card = {"name": name, "label": label, "state": state, "write": None, "reason": None}

    # A write row shows its references, attempts and last error.
    if write is not None:
        two_legs = bool(write.ledger_transfer_leg_id)
        card["write"] = {
            # A transfer's write holds both legs; a plain write one transaction.
            "refs": (
                [("Account leg", write.ledger_transaction_id), ("Destination leg", write.ledger_transfer_leg_id)]
                if two_legs
                else [("%s transaction" % label, write.ledger_transaction_id)]
                if write.ledger_transaction_id
                else []
            ),
            "attempts": write.attempts,
            "error": write.last_error,
            "status": write.status,
            # Sure leaves its two legs unlinked until the owner confirms them (spec §3).
            "legs_note": (
                "2 legs written · confirm the transfer in Sure"
                if two_legs and name == ledger.SURE and write.status == "succeeded"
                else None
            ),
        }
        if write.status == "discarded":
            card["reason"] = "Discarded from the Inbox"
        return card

    # Without a write row, say why it is not there.
    if state == "cant":
        card["reason"] = CANT_REASONS.get(message_status, "Not parsed")
    elif state == "no_account":
        if rule is None:
            card["reason"] = "The rule that parsed it is gone"
        elif rule.is_transfer:
            card["reason"] = "The rule has no %s account and destination" % label
        else:
            card["reason"] = "The rule has no %s account" % label
    elif not ledger.configured(name):
        card["reason"] = "Never sent · %s has no key set" % label
    else:
        card["reason"] = "Never sent"
    return card


def row_detail(session: Session, message_id: int, names: list[str]) -> Optional[dict]:
    """Everything the inline row detail shows for one SMS, as plain dicts:
    who parsed it, the SMS with its groups, the transaction and the ledgers."""
    message = session.get(Message, message_id)
    if message is None:
        return None

    # The stored parse names the rule; legacy rows recompute it.
    parsed = (
        session.query(ParsedTransaction)
        .filter(ParsedTransaction.message_id == message_id)
        .one_or_none()
    )
    sender_rules = session.query(Rule).filter(Rule.sender == message.sender).all()
    rules_by_id = {r.id: r for r in sender_rules}
    if parsed is not None and parsed.rule_id and parsed.rule_id not in rules_by_id:
        # A rule moved to another sender after the parse still parsed it.
        moved = session.get(Rule, parsed.rule_id)
        if moved is not None:
            rules_by_id[moved.id] = moved
    rule = parse_rule(message, parsed, rules_by_id, sender_rules)
    writes = {w.ledger: w for w in session.query(Write).filter(Write.message_id == message_id)}

    # Column 1: who parsed it and what the rule extracted.
    by = parsed_by(session, message, rule)

    # Column 2: the shared fields and the per-ledger table (only with a parse).
    fields, sources = ledger_fields(session, names, writes, parsed, rule) if parsed else ([], {})

    # Column 3: one card per ledger column, each with what a manual write
    # would do there (#42) and the accounts its confirm names.
    cards = []
    for name in names:
        card = ledger_card(
            name,
            ledger_state(message.status, writes.get(name), rule, name),
            writes.get(name),
            rule,
            message.status,
        )
        action = manual_write.outcome(message, parsed, writes.get(name), rule, name)
        card["action"] = {"kind": action.kind, "reason": action.reason}
        card["confirm"] = (
            {
                "amount": _signed_amount(parsed),
                "currency": parsed.currency,
                "accounts": rule.accounts_for(name),
            }
            if action.kind in (manual_write.WRITE, manual_write.RETRY)
            else None
        )
        cards.append(card)

    return {
        "id": message.id,
        "sender": message.sender,
        "body": message.body,
        "status": message.status,
        "by": by,
        "body_html": highlight_body(message.body, rule.regex) if rule else message.body,
        "legend": regex_legend(rule.regex, message.body) if rule else [],
        "regex_html": highlight_regex(rule.regex) if rule else None,
        "rule_position": rule.position if rule else None,
        "shared": shared_fields(message, parsed, rule, by.get("llm")),
        "has_parse": parsed is not None,
        "per_ledger": fields,
        "sources": sources,
        "cards": cards,
    }


def page_url(params: dict, **changes) -> str:
    """The /sms URL for the current filters with some of them changed; an
    empty or None value drops the parameter, and a list repeats it."""
    merged = {**params, **changes}
    query = urlencode(
        {k: v for k, v in merged.items() if v not in (None, "", [])}, doseq=True
    )
    return "/sms?%s" % query if query else "/sms"


def _ids(values: list[str]) -> list[int]:
    """The numeric values of a repeated id field, in order, once each; any
    other value is dropped."""
    # Keep each number once, in the order given.
    found = []
    for value in values:
        if value.isascii() and value.isdigit() and int(value) not in found:
            found.append(int(value))
    return found


def preview(session: Session, rows: dict[int, dict], ids: list[int], target: str) -> dict:
    """The Preview write drawer: what writing the ticked SMS to ``target``
    would do, counted per outcome and grouped by reason (#42)."""
    outcomes = manual_write.plan(session, ids, target)

    # One group per outcome and reason, in preview order; each lists the
    # first SMS by date, sender and amount, and counts the rest.
    grouped: dict[tuple[str, str], list[int]] = {}
    for item in sorted(outcomes, key=lambda o: manual_write.KINDS.index(o.kind)):
        grouped.setdefault((item.kind, item.reason), []).append(item.message_id)
    groups = [
        {
            "kind": kind,
            "reason": reason,
            "count": len(found),
            "rows": [rows[i] for i in found[:GROUP_LIMIT] if i in rows],
        }
        for (kind, reason), found in grouped.items()
    ]

    return {
        "ledger": target,
        "label": LEDGER_LABELS[target],
        "ids": [o.message_id for o in outcomes],
        "counts": manual_write.counts(outcomes),
        "groups": groups,
    }


def delete_preview(rows: dict[int, dict], outcomes: list[manual_delete.Outcome], origin: str) -> dict:
    """The delete confirm drawer (#57): what deleting the SMS would do,
    counted per outcome and per pipeline stage, grouped by reason.
    ``origin`` names where it opened: a row's detail ("card") or the tick
    bar ("bulk").

    Each group lists its first SMS with the plan's per-row detail (the
    Sure ids a ticked box deletes, original or not, warnings).
    """
    # One group per outcome and reason, in preview order.
    grouped: dict[tuple[str, str], list[manual_delete.Outcome]] = {}
    for item in sorted(outcomes, key=lambda o: manual_delete.KINDS.index(o.kind)):
        grouped.setdefault((item.kind, item.reason), []).append(item)
    groups = [
        {
            "kind": kind,
            "reason": reason,
            "count": len(found),
            "rows": [(rows[o.message_id], o) for o in found[:GROUP_LIMIT] if o.message_id in rows],
            "warnings": sorted({w for o in found for w in o.warnings}),
        }
        for (kind, reason), found in grouped.items()
    ]

    # The confirm's checkboxes and banners come from the whole set.
    counts = manual_delete.counts(outcomes)
    return {
        "origin": origin,
        "ids": [o.message_id for o in outcomes],
        "counts": counts,
        "statuses": manual_delete.status_counts(outcomes),
        "groups": groups,
        "originals": sum(1 for o in outcomes if o.original),
        "securo_written": sum(1 for o in outcomes if o.securo_written),
    }


def _render_page(
    request: Request,
    params: dict,
    selected: Optional[int],
    pick: Optional[dict] = None,
    result: Optional[dict] = None,
):
    """The SMS list page. ``pick`` holds the ticks, the target ledger and
    the open step (preview or a card's confirm); ``result`` is a confirmed
    write's outcome to show."""
    pick = pick or {}
    with db_session() as session:
        # The columns, the active ledger and the Sender filter's options.
        names = shown_ledgers(session)
        active = ledger.active_ledger(session)
        senders = sorted({s for (s,) in session.query(Message.sender).distinct()})

        # Each ledger column filter keeps only the states it names.
        filters = {name: params[name] for name in names if params.get(name) in LEDGER_STATES}

        # The date range narrows the full match set before the display cap,
        # so the counts and Tick all honour it; a refused range is ignored.
        dates = date_range(params)

        # Today is read once, so the presets, the calendar's today marker and
        # the current-preset mark cannot disagree across midnight.
        now = today()

        # The SMS the sender, Parse and date filters keep, filtered in SQL.
        stage = params.get("status")
        sender = params.get("sender")
        rows = ledger_rows(session, names, sender, stage, dates=dates)

        # The Parse select's duplicate count honours every other filter but
        # its own, so it equals what Tick all takes under that filter (#61).
        # With no stage or the duplicate stage picked, the rows above hold
        # every duplicate. Another stage loads the duplicates on their own,
        # so a stage-filtered page reads that stage and the duplicates only.
        if not stage or stage == "duplicate":
            duplicate_rows = rows
        else:
            duplicate_rows = ledger_rows(session, names, sender, "duplicate", dates=dates)
        duplicates = sum(1 for row in duplicate_rows if row["status"] == "duplicate" and _keeps(row, filters))

        # Then the ledger columns' own filters.
        counts = state_counts(rows, names, filters)
        kept = [row for row in rows if _keeps(row, filters)]

        # The ticks hold only listed SMS; "Tick all" takes every matching
        # SMS, also those past the display cap.
        tick_all = pick.get("all") == "1" and bool(kept)
        listed = {row["id"] for row in kept}
        ticked = [row["id"] for row in kept] if tick_all else [
            i for i in pick.get("ids", []) if i in listed
        ]

        # The bar's target ledger: the one picked, else the active one.
        target = pick.get("to") if pick.get("to") in names else active
        if target not in names:
            target = names[0]

        # The Preview write drawer, when asked for with SMS ticked.
        bulk = None
        if pick.get("step") == "preview" and ticked:
            bulk = preview(session, {row["id"]: row for row in kept}, ticked, target)

        # The delete drawer (#57): the ticked SMS from the bar's Preview
        # delete, or one SMS from its row detail, which may sit outside
        # the filtered list. An id that is not a stored SMS opens nothing.
        deleting = None
        single_delete = pick.get("delete")
        if single_delete is not None:
            found = ledger_rows(session, names, None, None, only=[single_delete])
            outcomes = manual_delete.plan(session, [single_delete])
            if outcomes:
                deleting = delete_preview({row["id"]: row for row in found}, outcomes, "card")
        elif pick.get("step") == "delete" and ticked:
            outcomes = manual_delete.plan(session, ticked)
            deleting = delete_preview({row["id"]: row for row in kept}, outcomes, "bulk")

        # The open row's detail; an id that is not a stored SMS is a 404.
        detail = row_detail(session, selected, names) if selected else None
        if selected and detail is None:
            raise HTTPException(status_code=404)

    # Names come from the ledgers' lists, fetched after the session closes.
    if detail is not None:
        detail["per_ledger"] = name_fields(detail["per_ledger"], names)
        _name_confirms(detail["cards"], names)

    # Listed rows with a queued write keep their status cells refreshing,
    # and so do the open row's cards whose write is queued or retrying.
    shown = kept[:LIST_LIMIT]
    live = [row["id"] for row in shown if "pending" in row["states"].values()]
    cards_live = _pending_cards(detail)

    return templates.TemplateResponse(
        request,
        "sms/index.html",
        {
            "messages": shown,
            "total": len(kept),
            "senders": senders,
            "stages": STAGES,
            "duplicates": duplicates,
            "params": params,
            "filters": filters,
            "dates": dates,
            "date_fields": DATE_FIELDS,
            "presets": presets(params, dates, now),
            "date_picker": date_filter(params, dates, now),
            "ledgers": [(name, LEDGER_LABELS[name]) for name in names],
            "active": active,
            "active_label": LEDGER_LABELS.get(active, active),
            "counts": counts,
            "states": LEDGER_STATES,
            "detail": detail,
            "selected": selected,
            "ticked": set(ticked),
            "tick_all": tick_all,
            "target": target,
            "confirm_ledger": pick.get("write") if pick.get("write") in names else None,
            "bulk": bulk,
            "deleting": deleting,
            "delete_outcomes": DELETE_OUTCOMES,
            "result": result,
            "outcomes": OUTCOMES,
            "live_url": live_url(live, params, cards_live),
            "live_seconds": LIVE_SECONDS,
            "url": lambda **changes: page_url(params, **changes),
            "nav_active": "sms",
        },
    )


def _pending_cards(detail: Optional[dict]) -> list[str]:
    """The ledgers whose card in the open row detail has a write queued or
    retrying; empty with no open row."""
    if detail is None:
        return []
    return [card["name"] for card in detail["cards"] if card["state"] == "pending"]


def live_url(live: list[int], params: dict, cards: list[str]) -> Optional[str]:
    """The live refresh address, or None once nothing is queued.

    ``live`` names the listed SMS whose status cells refresh. ``cards``
    names the ledgers whose card in the open row refreshes (#45); then the
    filters and the open row ride along, so the swapped cards link to the
    same list.
    """
    if not live and not cards:
        return None

    # The status cells alone need only their ids.
    query: dict = {"ids": live}
    if cards:
        query.update({key: value for key, value in params.items() if value})
        query["led"] = cards
    return "/sms/live?%s" % urlencode(query, doseq=True)


def _name_confirms(cards: list[dict], names: list[str]) -> None:
    """Swap the account ids each card's inline confirm names for the
    ledger's own names; an id that left the list stays as it is."""
    # Only the ledgers with an open confirm need their lists.
    lookup = list_names([card["name"] for card in cards if card.get("confirm")])
    for card in cards:
        confirm = card.get("confirm")
        if confirm:
            confirm["accounts"] = [
                lookup[card["name"]].get(i, i) for i in confirm["accounts"] if i
            ]


def _message_id(value: Optional[str]) -> Optional[int]:
    """The ?sms= value as an id; anything but a number is a 404."""
    if value in (None, ""):
        return None

    # A non-numeric id names no SMS.
    try:
        return int(value)
    except ValueError:
        raise HTTPException(status_code=404)


def _filters(source) -> dict:
    """The filter and open-row parameters from a query string or a form."""
    # The plain filters, then the date filter in its URL form.
    keys = ("sender", "status", ledger.SECURO, ledger.SURE, "sms")
    params = {key: source.get(key) or None for key in keys}
    params.update(_date_params(source.get("date_from"), source.get("date_to"), source.get("date_field")))
    return params


def _date_params(date_from: Optional[str], date_to: Optional[str], date_field: Optional[str]) -> dict:
    """The date filter params as they ride in URLs. Received is the
    default field, so it rides as no param and never counts as a filter."""
    return {
        "date_from": date_from or None,
        "date_to": date_to or None,
        "date_field": date_field if date_field in DATE_FIELDS and date_field != DEFAULT_DATE_FIELD else None,
    }


@router.get("/sms")
def sms_page(
    request: Request,
    sender: str | None = None,
    status: str | None = None,
    securo: str | None = None,
    sure: str | None = None,
    sms: str | None = None,
    ids: list[str] = Query(default=[]),
    tick_all: str | None = Query(default=None, alias="all"),
    to: str | None = None,
    step: str | None = None,
    write: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_field: str | None = None,
    delete: str | None = None,
):
    # The filters ride in the query string; ?sms= opens one row's detail.
    params = {"sender": sender, "status": status, ledger.SECURO: securo, ledger.SURE: sure, "sms": sms}
    params.update(_date_params(date_from, date_to, date_field))

    # The ticks, the bar's ledger and the open step ride along with them;
    # ?delete= opens the delete drawer for one SMS.
    single_delete = _ids([delete or ""])
    pick = {
        "ids": _ids(ids), "all": tick_all, "to": to, "step": step, "write": write,
        "delete": single_delete[0] if single_delete else None,
    }
    return _render_page(request, params, _message_id(sms), pick)


@router.post("/sms/write")
async def sms_write(request: Request):
    """Confirm a manual or bulk write (#42): queue ordinary write jobs and
    show what happened. The form carries the SMS ids, the ledger, where the
    confirm came from (the drawer or a row's card) and the list filters."""
    # The ledger must be a known one; the ids are the SMS to write.
    form = await request.form()
    target = form.get("to")
    if target not in ledger.LEDGERS:
        raise HTTPException(status_code=400)
    ids = _ids(form.getlist("write_ids"))

    # Prepare every row the plan writes or retries, in one transaction.
    with db_session() as session:
        outcomes, queued = manual_write.request(session, ids, target)

    # The jobs go on the queue only after the rows committed.
    manual_write.enqueue(queued, target)

    # The page again, with the counts: queued, skipped, refused (#27).
    tally = manual_write.counts(outcomes)
    result = {
        "origin": "card" if form.get("origin") == "card" else "bulk",
        "ledger": target,
        "label": LEDGER_LABELS[target],
        "others": [label for name, label in LEDGER_LABELS.items() if name != target],
        "queued": len(queued),
        "skipped": tally[manual_write.SKIP],
        "refused": tally[manual_write.REFUSE],
    }
    params = _filters(form)
    response = _render_page(request, params, _message_id(params["sms"]), {"to": target}, result)

    # The address bar drops the open preview or confirm, so a reload shows
    # the list rather than asking again.
    response.headers["HX-Push-Url"] = page_url(params)
    return response


@router.post("/sms/delete")
async def sms_delete(request: Request):
    """Confirm a delete (#59, design #52): delete each SMS now, Sure first
    when the drawer's Sure box is ticked, and show one result per SMS. The
    form carries the SMS ids, the box, where the confirm came from and the
    list filters."""
    # The ids are the SMS to delete; the box is its own field, apart from
    # the Sure column filter that rides along as ``sure``.
    form = await request.form()
    ids = _ids(form.getlist("delete_ids"))
    results = manual_delete.execute(ids, delete_sure=form.get("delete_sure") == "1")

    # A deleted SMS cannot stay open in the row detail.
    params = _filters(form)
    opened = _ids([params["sms"] or ""])
    if opened and any(r.message_id == opened[0] and (r.deleted or r.gone) for r in results):
        params["sms"] = None

    # The page again, with the per-row result drawer.
    result = delete_result(results, "card" if form.get("origin") == "card" else "bulk")
    response = _render_page(request, params, _message_id(params["sms"]), {}, result)

    # The address bar drops the confirm, so a reload shows the list.
    response.headers["HX-Push-Url"] = page_url(params)
    return response


def delete_result(results: list[manual_delete.Result], origin: str) -> dict:
    """The delete result drawer (#59): counts, then the rows that stayed
    (each listed) before the rows that went (grouped by reason)."""
    # Every SMS a Sure failure kept is listed on its own: the owner acts on
    # each. The rest group by reason, like the preview.
    kept = [r for r in results if not r.deleted and not r.gone]
    groups: dict[str, list[manual_delete.Result]] = {}
    for r in results:
        if r.deleted or r.gone:
            groups.setdefault(r.reason, []).append(r)

    # The warnings of the whole set show once each under the groups.
    return {
        "kind": "delete",
        "origin": origin,
        "total": len(results),
        "deleted": sum(1 for r in results if r.deleted),
        "gone": sum(1 for r in results if r.gone),
        "kept": kept,
        "groups": [
            {"reason": reason, "count": len(rows), "rows": rows[:GROUP_LIMIT]}
            for reason, rows in groups.items()
        ],
        "warnings": sorted({w for r in results for w in r.warnings}),
    }


@router.get("/sms/live", response_class=HTMLResponse)
def sms_live(
    request: Request,
    ids: list[str] = Query(default=[]),
    led: list[str] = Query(default=[]),
    sender: str | None = None,
    status: str | None = None,
    securo: str | None = None,
    sure: str | None = None,
    sms: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    date_field: str | None = None,
):
    """The status cells of listed SMS whose writes were queued, and the open
    row's ledger cards named in ``led`` (#45), swapped in place as their
    jobs finish, plus the next refresh while any is still queued. The
    ticks, the open row and the scroll position stay as they are."""
    # The filters and the open row ride along only for a card refresh.
    params = {"sender": sender, "status": status, ledger.SECURO: securo, ledger.SURE: sure, "sms": sms}
    params.update(_date_params(date_from, date_to, date_field))
    wanted = _ids(ids)
    opened = _ids([sms or ""])

    # The asked-for rows' states in every shown ledger column, and the open
    # row's detail when one of its cards was queued at the last refresh.
    with db_session() as session:
        names = shown_ledgers(session)
        rows = ledger_rows(session, names, None, None, only=wanted) if wanted else []
        detail = row_detail(session, opened[0], names) if opened and led else None

    # Swap every card asked for, so a write that just finished shows its
    # final state once; only cards still queued keep refreshing.
    cards = [card for card in detail["cards"] if card["name"] in led] if detail else []

    # Only rows still queued keep refreshing their status cells.
    live = [row["id"] for row in rows if "pending" in row["states"].values()]
    return templates.TemplateResponse(
        request,
        "sms/_live.html",
        {
            "rows": rows,
            "names": names,
            "states": LEDGER_STATES,
            "detail": detail,
            "cards": cards,
            "outcomes": OUTCOMES,
            "live_url": live_url(live, params, _pending_cards(detail)),
            "live_seconds": LIVE_SECONDS,
            "url": lambda **changes: page_url(params, **changes),
        },
    )


@router.get("/sms/{message_id}")
def sms_detail_page(request: Request, message_id: int):
    # A deep link opens the unfiltered list with that row open.
    return _render_page(request, {"sms": str(message_id)}, message_id)
