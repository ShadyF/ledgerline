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

plan() decides; execute() (#59) runs the confirmed delete from the same
plan, one SMS after another: a ``sure`` row with the box ticked deletes
``sure_ids`` in Sure first, and only a Sure success lets the local hard
delete follow. Every other row deletes locally. Each SMS gets one Result.
"""

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Optional

from sqlalchemy import delete as sql_delete
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import ledger
from app.db import db_session
from app.models import Message, Write
from app.pipeline import auth_episode
from app.pipeline.jobs import LEG_NOTE_MARK, RETAKE_ON_REQUEST_KINDS
from app.pipeline.manual_write import STAGE_REASONS

SURE = "sure"
LOCAL = "local"
BLOCKED = "blocked"

# The outcomes in the order the preview lists them.
KINDS = (SURE, LOCAL, BLOCKED)

# The warning a partial transfer write carries (#52).
LEG_WARNING = "The first transfer leg may remain in Sure"

# The warning a failed Sure write carries when its attempt may have
# reached Sure anyway.
MAYBE_WARNING = "A failed Sure write may have reached Sure: check Sure for it"

# The reason a queued or retrying Sure write blocks the Sure delete.
PENDING_REASON = "A Sure write is in progress"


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
    # A queued or retrying Sure write: it may still land in Sure.
    write_pending: bool = False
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
        item.write_pending = sure.status == "pending"
        return item

    # A queued or retrying write may still land in Sure: no Sure delete yet.
    if sure is not None and sure.status == "pending":
        item.kind = BLOCKED
        item.reason = PENDING_REASON
        item.write_pending = True
        return item

    # Without a succeeded Sure write there is nothing to delete there.
    if sure is None or sure.status != "succeeded" or not sure.ledger_transaction_id:
        if message.status != "parsed":
            item.reason = STAGE_REASONS.get(message.status, "Not parsed")
        elif sure is not None and sure.status in ("dead", "discarded") and _may_have_landed(sure):
            # A timeout, 5xx or auth failure may still have reached Sure,
            # with no id stored to delete it by (jobs.request_write).
            item.reason = "The Sure write failed: it may exist in Sure"
            item.warnings.append(MAYBE_WARNING)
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


def _may_have_landed(write: Write) -> bool:
    """True when a failed write's attempts may have created it in the
    ledger: the same rule the retry path uses to keep its snapshot."""
    return write.attempts > 0 and write.error_kind not in RETAKE_ON_REQUEST_KINDS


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


SURE_DELETED = "deleted"
SURE_KEPT = "kept"
SURE_FAILED = "failed"
SURE_NONE = "none"
# Sure refused the key (auth episode): a failure that also stops the batch.
SURE_REFUSED = "refused"

# The result warnings (#52): what may still sit in a ledger after a delete.
SECURO_WARNING = "Its Securo row stays: Securo has no delete tool"
PENDING_WARNING = "A Sure write was in progress: it may still land in Sure"


@dataclass
class Result:
    """What a confirmed delete did for one SMS."""

    message_id: int
    # True once the Ledgerline row and its children are gone.
    deleted: bool
    # What happened in Sure: deleted, kept (box unticked), failed, refused
    # (the key; the rest of the batch skips Sure), none.
    sure: str
    reason: str
    status: str = ""
    sender: str = ""
    received_at: Optional[object] = None
    # The SMS was already gone when its turn came (another tab, a reload).
    gone: bool = False
    warnings: list[str] = field(default_factory=list)


def execute(message_ids: Iterable[int], delete_sure: bool) -> list[Result]:
    """Run a confirmed delete (#59, design #52): one Result per SMS, in id
    order.

    Synchronous, sequential, no cap. For each SMS the plan is taken again,
    so a write that finished since the preview counts. With ``delete_sure``
    a row with a succeeded Sure write is deleted in Sure first (both legs
    of a transfer); any Sure failure (404 and 422 included) keeps the local
    row. Without it, or with nothing in Sure, only the local row goes. The
    local delete is a hard delete; the cascade (#55) takes the children.
    """
    results = []
    for message_id in sorted(set(message_ids)):
        # After Sure refused the key, the rest of the batch skips Sure: each
        # call would be refused the same way. Their local rows stay too.
        refused = any(r.sure == SURE_REFUSED for r in results)
        results.append(_execute_one(message_id, delete_sure, sure_refused=refused))
    return results


def _execute_one(message_id: int, delete_sure: bool, sure_refused: bool = False) -> Result:
    """Delete one SMS: Sure first when asked and possible, then locally."""
    # The plan for this SMS now; no plan means it is already gone.
    with db_session() as session:
        found = plan(session, [message_id])
        message = session.get(Message, message_id) if found else None
        if message is None:
            return Result(message_id, False, SURE_NONE, "Already deleted", gone=True)
        item = found[0]
        result = Result(
            message_id, False, SURE_NONE, "Deleted from Ledgerline",
            status=message.status, sender=message.sender, received_at=message.received_at,
            warnings=list(item.warnings),
        )

    # What may stay behind in a ledger, whatever happens to the local row.
    if item.securo_written:
        result.warnings.append(SECURO_WARNING)
    if item.write_pending:
        result.warnings.append(PENDING_WARNING)

    # A row with a Sure copy and the box unticked keeps its Sure copy.
    if item.kind == SURE and not delete_sure:
        result.sure = SURE_KEPT
        result.reason = "Deleted from Ledgerline; kept in Sure"

    # With the box ticked Sure goes first; any failure stops here so the
    # local row stays (#52).
    elif item.kind == SURE and sure_refused:
        result.sure = SURE_FAILED
        result.reason = "Sure refused the key earlier in this delete: kept everywhere"
        return result

    elif item.kind == SURE:
        failure = _delete_in_sure(message_id, item.sure_ids)
        if failure is not None:
            result.sure = SURE_REFUSED if failure.refused else SURE_FAILED
            result.reason = failure.reason
            result.warnings.extend(failure.warnings)
            return result
        result.sure = SURE_DELETED
        result.reason = "Deleted from Ledgerline and Sure"

    # The local hard delete; the database cascade removes the children. A
    # row deleted meanwhile (another tab) deletes nothing and says so. A
    # database failure keeps the row and is reported, never a 500 that
    # hides the rows already done.
    try:
        # Sure no longer holds the ids: forget them first, in their own
        # commit, so a local delete that fails next retries as local-only,
        # not as a Sure delete that meets a 404 forever.
        if result.sure == SURE_DELETED:
            _forget_sure_ids(message_id)

        with db_session() as session:
            gone = session.execute(sql_delete(Message).where(Message.id == message_id)).rowcount
    except SQLAlchemyError as exc:
        result.reason = f"The Ledgerline delete failed: kept in Ledgerline ({type(exc).__name__})"
        return result
    result.deleted = bool(gone)
    if not gone:
        result.gone = True
        result.reason = "Already deleted"
    return result


@dataclass
class _SureFailure:
    """Why a Sure delete failed, and what it may have left in Sure."""

    reason: str
    warnings: list[str] = field(default_factory=list)
    # Sure refused the key: the rest of the batch skips Sure.
    refused: bool = False


def _delete_in_sure(message_id: int, sure_ids: tuple[str, ...]) -> Optional[_SureFailure]:
    """Delete the SMS's Sure transactions; None on success, else why not."""
    # One call per stored id, account leg first (SureLedger.delete).
    try:
        ledger.get(ledger.SURE).delete(*sure_ids)
        return None
    except ledger.LedgerAuthError as exc:
        # The client already marked Sure's auth episode; the first refusal
        # in the episode also sends its one notification.
        auth_episode.notify_start(exc, ledger.SURE)
        error, cause = exc, "Sure refused the key"
    except ledger.LedgerRejectedError as exc:
        # 404 (not in Sure) and 422 (a split part) are failures too (#52).
        error, cause = exc, f"Sure refused the delete (HTTP {getattr(exc, 'status', None)})"
    except ledger.LedgerError as exc:
        error, cause = exc, f"Sure delete failed ({exc})"

    # Nothing went in Sure: the SMS stays in both places.
    refused = isinstance(error, ledger.LedgerAuthError)
    if not error.deleted_leg:
        return _SureFailure(f"{cause}: kept everywhere", refused=refused)

    # One transfer leg went before the failure: store only the remaining
    # leg, so a retry deletes it rather than meeting a 404 on the gone one.
    # A database failure here only loses that shortcut; the result still
    # reports the Sure failure.
    try:
        _keep_remaining_leg(message_id, error.deleted_leg)
    except SQLAlchemyError:
        pass

    # "May remain": Sure's effect on a confirmed pair is unverified (#50),
    # so the other leg may already be gone with the first.
    return _SureFailure(
        f"{cause}: the other transfer leg may remain in Sure",
        [f"Transfer leg {error.deleted_leg} was deleted from Sure; the other leg may remain"],
        refused=refused,
    )


def _forget_sure_ids(message_id: int) -> None:
    """Clear the Sure write's ledger ids once Sure deleted them."""
    with db_session() as session:
        session.query(Write).filter_by(message_id=message_id, ledger=ledger.SURE).update(
            {"ledger_transaction_id": None, "ledger_transfer_leg_id": None}
        )


def _keep_remaining_leg(message_id: int, deleted_leg: str) -> None:
    """After a half-deleted transfer, point the Sure write at the leg that
    is still in Sure.

    ADR 0001 fixes a write's ledger ids when the write is requested; this
    delete-path exception keeps them true to what Sure still holds, on a
    row that the next successful delete removes anyway.
    """
    with db_session() as session:
        # Only a write that still names both legs needs the change.
        write = session.query(Write).filter_by(message_id=message_id, ledger=ledger.SURE).one_or_none()
        if write is None or not write.ledger_transfer_leg_id:
            return

        # The leg Sure did not delete becomes the write's only id.
        remaining = (
            write.ledger_transfer_leg_id
            if write.ledger_transaction_id == deleted_leg
            else write.ledger_transaction_id
        )
        write.ledger_transaction_id = remaining
        write.ledger_transfer_leg_id = None


def _in_chunks(session: Session, model, column, ids: list[int], size: int = 500):
    """Rows of ``model`` whose ``column`` is in ``ids``, a chunk per query."""
    # One query per chunk keeps each under the database's parameter limit.
    for start in range(0, len(ids), size):
        yield from session.query(model).filter(column.in_(ids[start:start + size]))
