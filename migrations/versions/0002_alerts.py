"""Phase 1: alerts are about fares (deals or price limits); clearer baseline column name.

Revision ID: 0002_alerts
Revises: 0001_initial
Create Date: 2026-12-16
"""

from pathlib import Path

from alembic import op

revision = "0002_alerts"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


def _run(filename: str) -> None:
    # Executed through the raw psycopg connection with no parameters, so the file can contain
    # several statements, $$-quoted function bodies and literal % characters.
    op.get_bind().connection.driver_connection.execute((SQL_DIR / filename).read_text())


def upgrade() -> None:
    _run("0002_alerts_up.sql")


def downgrade() -> None:
    _run("0002_alerts_down.sql")
