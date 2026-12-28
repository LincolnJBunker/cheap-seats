"""Optional return-by date on watches, so a trip can be made to fit inside a fixed break.

Revision ID: 0003_return_by
Revises: 0002_alerts
Create Date: 2026-12-27
"""

from pathlib import Path

from alembic import op

revision = "0003_return_by"
down_revision = "0002_alerts"
branch_labels = None
depends_on = None

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


def _run(filename: str) -> None:
    # Executed through the raw psycopg connection with no parameters, so the file can contain
    # several statements, $$-quoted function bodies and literal % characters.
    op.get_bind().connection.driver_connection.execute((SQL_DIR / filename).read_text())


def upgrade() -> None:
    _run("0003_return_by_up.sql")


def downgrade() -> None:
    _run("0003_return_by_down.sql")
