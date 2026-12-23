"""0003 - Server-assigned ledger sequence and enforced append-only

Adds decisions.sequence and the ledger_head row that serialises appends.
Replaces the rules that silently ignored UPDATE and DELETE with a trigger that
raises, and covers TRUNCATE too.

Fails if decisions already holds records: their hashes do not cover a sequence
number, so they cannot be carried over.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("decisions", sa.Column("sequence", sa.BigInteger, nullable=False))
    op.create_unique_constraint("uq_decisions_sequence", "decisions", ["sequence"])

    head = op.create_table(
        "ledger_head",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("sequence", sa.BigInteger, nullable=False),
        sa.Column("record_hash", sa.String(64), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_ledger_head_single_row"),
    )
    op.bulk_insert(head, [{"id": 1, "sequence": 0, "record_hash": "0" * 64}])

    op.execute("DROP RULE no_update_decisions ON decisions;")
    op.execute("DROP RULE no_delete_decisions ON decisions;")
    op.execute(
        """
        CREATE FUNCTION reject_ledger_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'decisions is append-only: % is not allowed', TG_OP;
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER decisions_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON decisions "
        "FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_change();"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER decisions_append_only ON decisions;")
    op.execute("DROP FUNCTION reject_ledger_change();")
    op.execute("CREATE RULE no_update_decisions AS ON UPDATE TO decisions DO INSTEAD NOTHING;")
    op.execute("CREATE RULE no_delete_decisions AS ON DELETE TO decisions DO INSTEAD NOTHING;")
    op.drop_table("ledger_head")
    op.drop_constraint("uq_decisions_sequence", "decisions")
    op.drop_column("decisions", "sequence")
