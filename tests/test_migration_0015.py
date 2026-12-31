"""Integration: migration 0015 cascades a deleted SMS to its children (#55).

The test builds its own database at 0014, stores one synthetic SMS with a
ledger write, a parsed transaction, an LLM parse and a suggestion, and runs
the alembic CLI up and down the way the entrypoint does.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

REPO_ROOT = Path(__file__).resolve().parents[1]

CHILD_TABLES = ("writes", "parsed_transactions", "llm_parses", "suggestions")


def _alembic(args: list[str], url: str) -> subprocess.CompletedProcess:
    """Run one alembic CLI command against url; the caller checks the result."""
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def fresh_db(database_url):
    """A throwaway database at revision 0014; dropped after the test."""
    base = make_url(database_url)
    name = f"securo_m0015_{uuid.uuid4().hex[:8]}"
    admin_url = base.set(database="postgres")
    url = base.set(database=name).render_as_string(hide_password=False)

    # CREATE DATABASE cannot run inside a transaction.
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))

    # Bring the schema to the revision just before the one under test.
    result = _alembic(["upgrade", "0014"], url)
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _store_sms_with_children(engine, body: str) -> int:
    """One synthetic SMS with a row in every child table; returns its id."""
    with engine.begin() as conn:
        # The SMS itself.
        message_id = conn.execute(text(
            "INSERT INTO messages (sender, body, body_hash, status, received_at) "
            "VALUES ('BANK-A', :b, :h, 'suggestion', now()) RETURNING id"
        ), {"b": body, "h": f"hash-{body}"}).scalar()

        # Its direct children: a ledger write, the parsed transaction and
        # the LLM parse.
        conn.execute(text(
            "INSERT INTO writes (message_id, ledger, status, attempts) "
            "VALUES (:m, 'securo', 'succeeded', 1)"
        ), {"m": message_id})
        conn.execute(text(
            "INSERT INTO parsed_transactions (message_id, type, date, amount, description) "
            "VALUES (:m, 'outflow', '2026-01-02', 12.50, 'synthetic shop')"
        ), {"m": message_id})
        parse_id = conn.execute(text(
            "INSERT INTO llm_parses (message_id, attempts) VALUES (:m, 1) RETURNING id"
        ), {"m": message_id}).scalar()

        # The grandchild: a suggestion hangs off the LLM parse.
        conn.execute(text(
            "INSERT INTO suggestions (parse_id, proposed_regex, suggested_type, status) "
            "VALUES (:p, 'synthetic (?P<amount>\\d+)', 'outflow', 'pending')"
        ), {"p": parse_id})
    return message_id


def _child_counts(engine) -> dict[str, int]:
    # Row count per child table, read on a fresh connection.
    with engine.connect() as conn:
        return {
            table: conn.execute(text(f"SELECT count(*) FROM {table}")).scalar()
            for table in CHILD_TABLES
        }


def test_upgrade_cascades_message_delete_and_downgrade_restores_refusal(fresh_db):
    url, engine = fresh_db

    # Rows stored before the migration must be covered by the new cascade.
    doomed = _store_sms_with_children(engine, "synthetic body one")
    kept = _store_sms_with_children(engine, "synthetic body two")

    # Upgrade: deleting one SMS removes its children and only its children.
    result = _alembic(["upgrade", "0015"], url)
    assert result.returncode == 0, result.stderr
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM messages WHERE id = :m"), {"m": doomed})
    assert _child_counts(engine) == {table: 1 for table in CHILD_TABLES}

    # Downgrade: the plain foreign keys come back and refuse the delete again.
    result = _alembic(["downgrade", "0014"], url)
    assert result.returncode == 0, result.stderr
    engine.dispose()
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM messages WHERE id = :m"), {"m": kept})
    assert _child_counts(engine) == {table: 1 for table in CHILD_TABLES}
