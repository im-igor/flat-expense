"""Allow plans without a default category. Payments still require one."""

import sqlalchemy as sa
from alembic import op

revision = "df8245a10c73"
down_revision = "ca31b8d520ef"
branch_labels = None
depends_on = None


def set_nullable(nullable):
    # SQLite table recreation skips unnamed check constraints unless supplied.
    checks = ()
    if op.get_bind().dialect.name == "sqlite":
        checks = tuple(
            sa.CheckConstraint(c["sqltext"])
            for c in sa.inspect(op.get_bind()).get_check_constraints("plans")
            if not c["name"]
        )
    with op.batch_alter_table("plans", table_args=checks) as batch:
        batch.alter_column("category_id", existing_type=sa.String(36), nullable=nullable)


def upgrade():
    set_nullable(True)


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM plans WHERE category_id IS NULL")):
        raise RuntimeError("Перед откатом укажите категории у всех планов.")
    set_nullable(False)
