from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config


def test_migration_backfills_existing_expense_plan(tmp_path, monkeypatch):
    root = Path(__file__).parents[1]
    database = tmp_path / "migration.db"
    url = f"sqlite:///{database}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))

    command.upgrade(config, "b2e7c4a8d915")
    engine = sa.create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO expenses "
            "(id, owner_id, paid_on, amount_minor, category_id, description, note, "
            "deleted, version, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "expense",
                1,
                "2026-10-21",
                11_856_500,
                "category",
                "Материалы",
                "",
                False,
                1,
                datetime.now(UTC),
            ),
        )
    engine.dispose()

    command.upgrade(config, "head")
    engine = sa.create_engine(url)
    with engine.begin() as connection:
        row = connection.exec_driver_sql(
            "SELECT amount_minor, planned_amount_minor FROM expenses WHERE id = 'expense'"
        ).one()
        assert row == (11_856_500, 11_856_500)
        columns = {
            column[1]: column
            for column in connection.exec_driver_sql("PRAGMA table_info(expenses)")
        }
        assert columns["planned_amount_minor"][3] == 1
        plan_columns = {
            column[1]: column for column in connection.exec_driver_sql("PRAGMA table_info(plans)")
        }
        assert not {"paid_amount_minor", "paid_on", "payment_status"} & set(plan_columns)
        assert plan_columns["finalized"][3] == 1
        assert plan_columns["category_id"][3] == 0
        assert columns["category_id"][3] == 1
        assert len(sa.inspect(connection).get_check_constraints("plans")) == 2
        assert "plan_id" in columns and "needs_review" not in columns
    engine.dispose()


def test_payment_migration_replays_correction_and_earlier_receipt(tmp_path, monkeypatch):
    from datetime import date, timedelta

    root = Path(__file__).parents[1]
    url = f"sqlite:///{tmp_path / 'history.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(config, "b4e8c1d6a730")
    engine = sa.create_engine(url)
    meta = sa.MetaData()
    meta.reflect(engine)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            meta.tables["plans"].insert(),
            dict(
                id="p",
                owner_id=1,
                title="Этап",
                category_id="c",
                paid_amount_minor=50000,
                paid_on=date(2026, 12, 1),
                note="",
                payment_status="finalized",
                version=4,
                archived=False,
                created_at=now,
            ),
        )

        def snapshot(amount):
            return {
                "title": "Этап",
                "paid_amount": amount,
                "paid_on": "2026-12-01" if amount else None,
            }

        events = [
            ("record_payment", snapshot(0), snapshot("450")),
            ("set_paid_amount", snapshot("450"), snapshot("400")),
            ("apply_expense", snapshot("400"), snapshot("500")),
            (
                "consume",
                {
                    "amount": "100",
                    "paid_on": "2026-11-29",
                    "description": "Доставка",
                    "note": "счёт",
                },
                {},
            ),
        ]
        for number, (action, before, after) in enumerate(events):
            receipt = action == "consume"
            conn.execute(
                meta.tables["audit"].insert(),
                dict(
                    id=str(number),
                    entity="expense" if receipt else "plan",
                    entity_id="e" if receipt else "p",
                    owner_id=1,
                    action=action,
                    before=before,
                    after=after,
                    created_at=now + timedelta(milliseconds=number),
                ),
            )
    command.upgrade(config, "head")
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT finalized FROM plans").scalar()
        assert conn.exec_driver_sql(
            "SELECT plan_id,amount_minor,paid_on,description,note FROM expenses ORDER BY paid_on"
        ).all() == [
            ("p", 10000, "2026-11-29", "Доставка", "счёт"),
            ("p", 40000, "2026-12-01", "Этап", ""),
        ]
    engine.dispose()
