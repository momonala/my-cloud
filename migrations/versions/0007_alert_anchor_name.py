"""add alert anchor name

Lets an alert measured from a saved point carry a name (e.g. "Work") for the
dashboard and Telegram messages. NULL means unnamed.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10

"""

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE alerts ADD COLUMN anchor_name TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE alerts DROP COLUMN anchor_name")
