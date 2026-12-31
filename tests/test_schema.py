"""Schema contract: the #13 tables exist with the spec's key fields after migrations."""

from sqlalchemy import inspect


def _columns(engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table)}


def test_pipeline_tables_exist_after_migrations(engine):
    tables = set(inspect(engine).get_table_names())

    assert {"messages", "rules", "writes"} <= tables
    # The LLM fallback tables (#15).
    assert {"llm_parses", "suggestions"} <= tables


def test_messages_table_fields(engine):
    assert {
        "id",
        "sender",
        "body",
        "received_at",
        "status",
        "enqueued_at",
    } <= _columns(engine, "messages")


def test_rules_table_fields(engine):
    # fx_fee_percent is gone: amounts are written as captured (#11 decision).
    columns = _columns(engine, "rules")
    assert {
        "id", "sender", "position", "regex", "type", "securo_account_id",
        "securo_to_account_id", "sure_account_id", "sure_to_account_id",
        "is_transfer", "account_currency",
    } <= columns
    # The single account columns became per-ledger columns (#34).
    assert "account_id" not in columns
    assert "to_account_id" not in columns
    # Rules carry no category (#21): the category is picked per SMS.
    assert "category_id" not in columns
    assert "fx_fee_percent" not in columns


def test_writes_table_fields(engine):
    columns = _columns(engine, "writes")
    assert {
        "id",
        "message_id",
        "ledger",
        "account_id",
        "to_account_id",
        "category_id",
        "ledger_transaction_id",
        "ledger_transfer_leg_id",
        "status",
        "attempts",
        "last_error",
        "error_kind",
    } <= columns
    # The parsed fields moved to parsed_transactions; ids are ledger-neutral.
    assert not {c for c in columns if c.startswith(("txn_", "securo_"))}
    assert "rule_id" not in columns


def test_parsed_transactions_table_fields(engine):
    assert {
        "id",
        "message_id",
        "rule_id",
        "type",
        "date",
        "amount",
        "currency",
        "description",
        "payee",
    } <= _columns(engine, "parsed_transactions")


def test_payee_categories_table_fields(engine):
    assert {"ledger", "payee_key", "category_id"} <= _columns(engine, "payee_categories")


def test_llm_parses_table_fields(engine):
    assert {
        "id",
        "message_id",
        "provider",
        "parsed",
        "verdict",
        "created_at",
    } <= _columns(engine, "llm_parses")


def test_suggestions_table_fields(engine):
    assert {
        "id",
        "parse_id",
        "proposed_regex",
        "suggested_account_id",
        "suggested_type",
        "suggested_category",
        "verdict",
        "status",
        "decided_at",
    } <= _columns(engine, "suggestions")

def test_app_settings_table_fields(engine):
    assert {"key", "value"} <= _columns(engine, "app_settings")


def test_deleting_a_message_through_the_orm_removes_its_children(db_session):
    # #55: a hard delete of the Message alone clears every child row.
    from decimal import Decimal

    from app.models import LlmParse, Message, ParsedTransaction, Suggestion, Write

    # One synthetic SMS with a row in every child table.
    message = Message(sender="BANK-A", body="synthetic cascade body", status="suggestion")
    db_session.add(message)
    db_session.flush()
    parse = LlmParse(message_id=message.id, attempts=1)
    db_session.add_all([
        parse,
        Write(message_id=message.id, ledger="securo", status="succeeded", attempts=1),
        ParsedTransaction(
            message_id=message.id, type="outflow", date="2026-01-02",
            amount=Decimal("9.99"), description="synthetic shop",
        ),
    ])
    db_session.flush()
    db_session.add(Suggestion(
        parse_id=parse.id, proposed_regex="synthetic", suggested_type="outflow",
        status="pending",
    ))
    db_session.commit()

    # Delete only the Message; the database cascade does the rest.
    db_session.delete(message)
    db_session.commit()
    db_session.expunge_all()

    # No child row of any kind is left behind.
    for model in (Write, ParsedTransaction, LlmParse, Suggestion):
        assert db_session.query(model).count() == 0
