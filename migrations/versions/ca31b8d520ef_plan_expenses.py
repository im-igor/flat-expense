"""Preserve individual payments and replace mutable plan totals."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "ca31b8d520ef"
down_revision = "b4e8c1d6a730"
branch_labels = None
depends_on = None


def cents(value):
    return int(Decimal(str(value or 0)) * 100)


def recover(plan, events, consumed):
    payments = []
    for event in events:
        before, after = event.before, event.after
        old, new = cents(before["paid_amount"]), cents(after["paid_amount"])
        if old != sum(p["amount_minor"] for p in payments):
            raise RuntimeError("Неполная история оплат плана " + plan.id)
        if event.action == "set_paid_amount":
            if new == old and before["paid_on"] == after["paid_on"]:
                continue
            if new and len(payments) > 1:
                raise RuntimeError("Нужна сверка ручной корректировки плана " + plan.id)
            payments.clear()
            if not new:
                continue
            old = 0
        amount = new - old
        if amount <= 0 or not after["paid_on"]:
            raise RuntimeError("Некорректная запись оплаты плана " + plan.id)
        original = {}
        if event.action == "apply_expense":
            matches = [
                row
                for row in consumed
                if abs(row.created_at - event.created_at) < timedelta(seconds=1)
                and cents(row.before["amount"]) == amount
            ]
            if len(matches) != 1:
                raise RuntimeError("Нужна сверка перенесённой оплаты плана " + plan.id)
            original = matches[0].before
            consumed.remove(matches[0])
        payments.append(
            dict(
                id=str(uuid4()),
                plan_id=plan.id,
                category_id=plan.category_id,
                paid_on=date.fromisoformat(original.get("paid_on") or after["paid_on"]),
                amount_minor=amount,
                planned_amount_minor=cents(original.get("planned_amount")) or amount,
                description=original.get("description") or before["title"],
                note=original.get("note", ""),
                deleted=False,
                version=1,
                created_at=event.created_at,
            )
        )
    if sum(p["amount_minor"] for p in payments) != plan.paid_amount_minor:
        raise RuntimeError("Сумма платежей не совпадает с итогом плана " + plan.id)
    return payments


def upgrade():
    db = op.get_bind()
    meta = sa.MetaData()
    meta.reflect(db, only=["plans", "expenses", "audit", "documents"])
    plans, expenses, audit, docs = (
        meta.tables[t] for t in ("plans", "expenses", "audit", "documents")
    )
    events = defaultdict(list)
    consumed = []
    for row in db.execute(
        sa.select(audit)
        .where(
            audit.c.action.in_(["record_payment", "set_paid_amount", "apply_expense", "consume"])
        )
        .order_by(audit.c.created_at, audit.c.id)
    ):
        if row.entity == "plan":
            events[row.entity_id].append(row)
        elif row.entity == "expense" and row.action == "consume":
            consumed.append(row)
    recovered = []
    for plan in db.execute(sa.select(plans).where(plans.c.paid_amount_minor != 0)):
        recovered.extend(recover(plan, events[plan.id], consumed))

    def actual():
        return (
            db.scalar(
                sa.select(sa.func.sum(expenses.c.amount_minor)).where(expenses.c.deleted.is_(False))
            )
            or 0
        )

    expected = actual() + (db.scalar(sa.select(sa.func.sum(plans.c.paid_amount_minor))) or 0)
    documents = db.scalar(sa.select(sa.func.count()).select_from(docs))
    if db.dialect.name == "postgresql":
        op.alter_column("drafts", "id", type_=sa.BigInteger(), existing_type=sa.Integer())
    op.add_column(
        "plans", sa.Column("finalized", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    db.execute(sa.text("UPDATE plans SET finalized = true WHERE payment_status = 'finalized'"))
    # Native SQLite ALTER keeps document foreign keys and checks intact.
    if db.dialect.name == "sqlite":
        db.exec_driver_sql(
            "ALTER TABLE expenses ADD COLUMN plan_id VARCHAR(36) REFERENCES plans(id)"
        )
    else:
        op.add_column("expenses", sa.Column("plan_id", sa.String(36), sa.ForeignKey("plans.id")))
    op.create_index("ix_expenses_plan_id", "expenses", ["plan_id"])
    op.drop_column("expenses", "needs_review")
    target = sa.Table("expenses", sa.MetaData(), autoload_with=db)
    if recovered:
        # SQLite never applied the older PostgreSQL-only owner removal.
        if "owner_id" in target.c:
            owners = dict(db.execute(sa.select(plans.c.id, plans.c.owner_id)).all())
            for payment in recovered:
                payment["owner_id"] = owners[payment["plan_id"]]
        db.execute(target.insert(), recovered)
    if actual() != expected or db.scalar(sa.select(sa.func.count()).select_from(docs)) != documents:
        raise RuntimeError("Не совпадают итоги переноса оплат или документов")
    for field in ("payment_status", "paid_on", "paid_amount_minor"):
        op.drop_column("plans", field)


def downgrade():
    raise RuntimeError("Для возврата к сводным суммам восстановите резервную копию до миграции.")
