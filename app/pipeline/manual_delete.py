"""The delete plan for one SMS or many ticked SMS (#57, design #52, #53).

Before the confirm, plan() sorts every SMS into what the delete can offer:

- sure: a succeeded Sure write exists; the confirm can delete it in Sure
  too (both legs of a transfer) when the owner ticks the Sure box;
- local: nothing in Sure to delete (never written, failed, duplicate);
  only the Ledgerline row goes;
- blocked: a Sure delete is not possible now (a write in progress, a
  partial transfer whose first leg id was never stored, or no key). Only
  the Ledgerline row goes.

Nothing blocks the local delete. Securo has no delete tool (#49), so a
succeeded Securo write is only flagged: its row stays in Securo.

This module plans only. The delete itself (#59) takes the same plan: a
``sure`` row with the box ticked deletes ``sure_ids`` first, every other
row deletes locally.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app import ledger
from app.models import Message, Write
from app.pipeline.jobs import LEG_NOTE_MARK
from app.pipeline.manual_write import STAGE_REASONS

SURE = "sure"
LOCAL = "local"
BLOCKED = "blocked"

# The outcomes in the order the preview lists them.
KINDS = (SURE, LOCAL, BLOCKED)

# The warning a partial transfer write carries (#52).
LEG_WARNING = "The first transfer leg may remain in Sure"


@dataclass
class Outcome:
    """What a delete can do for one SMS, and why."""

    message_id: int
    status: str
    kind: str
    reason: str
    # The Sure ids a ticked Sure box deletes: one, or both transfer legs.
    sure_ids: tuple[str, ...] = ()
    # A succeeded Securo write: its row stays in Securo (no delete tool).
    securo_written: bool = False
    # Not a Duplicate: once deleted, the same text forwarded again is
    # processed as new rather than stored as a Duplicate.
    original: bool = False
    warnings: list[str] = field(default_factory=list)


def outcome(message: Message, sure: Optional[Write], securo: Optional[Write]) -> Outcome:
    """What a delete can do for one SMS, from its Sure and Securo writes."""
    # Start from a local-only delete; the Sure write below may change it.
    item = Outcome(
        message_id=message.id,
        status=message.status,
        kind=LOCAL,
        reason="Not in Sure",
        securo_written=securo is not None and securo.status == "succeeded",
        original=message.status != "duplicate",
    )

    # A partial transfer left a leg in Sure whose id was never stored:
    # nothing to delete by id, so warn that it may stay behind.
    if sure is not None and sure.status != "succeeded" and LEG_NOTE_MARK in (sure.last_error or ""):
        item.kind = BLOCKED
        item.reason = "Partial transfer: the first leg id was never stored"
        item.warnings.append(LEG_WARNING)
        return item

    # A queued or retrying write may still land in Sure: no Sure delete yet.
    if sure is not None and sure.status == "pending":
        item.kind = BLOCKED
        item.reason = "A Sure write is in progress"
        return item

    # Without a succeeded Sure write there is nothing to delete there.
    if sure is None or sure.status != "succeeded" or not sure.ledger_transaction_id:
        if message.status != "parsed":
            item.reason = STAGE_REASONS.get(message.status, "Not parsed")
        elif sure is not None and sure.status == "dead":
            item.reason = "The Sure write failed: nothing in Sure"
        return item

    # A Sure delete needs the key.
    if not ledger.configured(ledger.SURE):
        item.kind = BLOCKED
        item.reason = "Sure has no key set"
        return item

    # A succeeded write: one transaction, or both transfer legs.
    item.kind = SURE
    if sure.ledger_transfer_leg_id:
        item.sure_ids = (sure.ledger_transaction_id, sure.ledger_transfer_leg_id)
        item.reason = "In Sure: both legs of the transfer"
    else:
        item.sure_ids = (sure.ledger_transaction_id,)
        item.reason = "In Sure"
    return item


def plan(session: Session, message_ids: Iterable[int]) -> list[Outcome]:
    """What a delete can do for each SMS, in id order.

    Ids that name no stored SMS are dropped.
    """
    # Each SMS once, in id order; nothing ticked plans nothing.
    ids = sorted(set(message_ids))
    if not ids:
        return []

    # One lookup each for the messages and their writes, chunked so a long
    # tick list stays under the parameter limit.
    messages = {m.id: m for m in _in_chunks(session, Message, Message.id, ids)}
    writes = {(w.message_id, w.ledger): w for w in _in_chunks(session, Write, Write.message_id, ids)}

    # One outcome per stored SMS.
    return [
        outcome(messages[i], writes.get((i, ledger.SURE)), writes.get((i, ledger.SECURO)))
        for i in ids
        if i in messages
    ]


def counts(outcomes: list[Outcome]) -> dict[str, int]:
    """How many SMS fall in each outcome."""
    return {kind: sum(1 for o in outcomes if o.kind == kind) for kind in KINDS}


def status_counts(outcomes: list[Outcome]) -> dict[str, int]:
    """How many SMS sit in each pipeline stage, most common first (#53)."""
    return dict(Counter(o.status for o in outcomes).most_common())


def _in_chunks(session: Session, model, column, ids: list[int], size: int = 500):
    """Rows of ``model`` whose ``column`` is in ``ids``, a chunk per query."""
    # One query per chunk keeps each under the database's parameter limit.
    for start in range(0, len(ids), size):
        yield from session.query(model).filter(column.in_(ids[start:start + size]))
