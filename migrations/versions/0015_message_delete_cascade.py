"""Deleting an SMS deletes its children (#55, design #52).

Every child of ``messages`` gets ``ON DELETE CASCADE``: its ledger writes,
parsed transaction and LLM parse, and through the LLM parse its
suggestions. A hard delete of one ``Message`` row then needs no manual
child deletes. Postgres always enforces foreign keys, so nothing else has
to be switched on.

Each foreign key is dropped and recreated under its existing name. Alembic
runs the whole upgrade in one Postgres transaction, so a failure leaves
0014 untouched. The downgrade puts the plain foreign keys back.
"""
from typing import Optional, Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0015"
down_revision: Union[str, None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (constraint, child table, child column, parent table): the Postgres
# default names the earlier migrations created.
FOREIGN_KEYS = (
    ("writes_message_id_fkey", "writes", "message_id", "messages"),
    ("parsed_transactions_message_id_fkey", "parsed_transactions", "message_id", "messages"),
    ("llm_parses_message_id_fkey", "llm_parses", "message_id", "messages"),
    ("suggestions_parse_id_fkey", "suggestions", "parse_id", "llm_parses"),
)


def _rebuild(ondelete: Optional[str]) -> None:
    # Swap each foreign key for one with the given delete rule, same name.
    for name, table, column, parent in FOREIGN_KEYS:
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(name, table, parent, [column], ["id"], ondelete=ondelete)


def upgrade() -> None:
    _rebuild("CASCADE")


def downgrade() -> None:
    _rebuild(None)
