from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import make_expense, make_plan, post, report
from sqlalchemy import func, select

from flat_expense import service as s
from flat_expense.models import Audit, Category, Expense, Plan
from flat_expense.schemas import ExpenseIn


def test_expenses_and_plans_are_independent(client, headers, category):
    make_plan(client, headers, category, agreed="280000")
    advance = make_expense(client, headers, category)
    may, june = report(client, headers)["months"]
    assert (may["actual"], may["planned_remaining"]) == ("100000.00", "0.00")
    assert (june["actual"], june["planned_remaining"]) == ("0.00", "280000.00")
    make_expense(client, headers, category, "balance", amount="180000", paid_on="2027-06-20")
    june = report(client, headers)["months"][1]
    assert (june["actual"], june["planned_remaining"], june["known_total"]) == (
        "180000.00",
        "280000.00",
        "460000.00",
    )
    removed = post(
        client, headers, f"/v1/expenses/{advance['id']}/delete", "delete", {"version": 1}
    ).json()
    may, june = report(client, headers)["months"]
    assert may["actual"] == "0.00" and june["planned_remaining"] == "280000.00"
    post(
        client,
        headers,
        f"/v1/expenses/{advance['id']}/restore",
        "restore",
        {"version": removed["version"]},
    )
    may, june = report(client, headers)["months"]
    assert may["actual"] == "100000.00" and june["planned_remaining"] == "280000.00"


def test_optional_plan_category_and_payment_default(client, headers, category):
    plan = post(client, headers, "/v1/plans", "uncategorized", {"title": "Стены"}).json()
    assert plan["category_id"] is None
    path = "/v1/plans/" + plan["id"]
    payment = {"amount": "120", "version": 1, "paid_on": "2027-05-01"}
    assert post(client, headers, path + "/payment", "missing", payment).status_code == 400
    assert not client.get(path + "/expenses", headers=headers).json()
    payment["category_id"] = category["id"]
    result = post(client, headers, path + "/payment", "explicit", payment).json()
    assert result["category_id"] is None
    assert (
        client.get(path + "/expenses", headers=headers).json()[0]["category_id"] == category["id"]
    )

    path = "/v1/plans/" + make_plan(client, headers, category)["id"]
    for key, selected in [("default", {}), ("override", {"category_id": category["parent_id"]})]:
        data = {
            "version": 1 if key == "default" else 2,
            "paid_on": "2027-06-02",
            "amount": "200",
            **selected,
        }
        saved = post(client, headers, path + "/payment", key, data).json()
        assert saved["category_id"] == category["id"]
    original = client.get(path + "/expenses", headers=headers).json()
    assert {e["category_id"] for e in original} == {category["id"], category["parent_id"]}
    changed = client.put(
        path,
        headers={**headers, "Idempotency-Key": "clear"},
        json={"title": "Двери", "category_id": None, "version": saved["version"]},
    )
    assert changed.status_code == 200 and changed.json()["category_id"] is None
    assert client.get(path + "/expenses", headers=headers).json() == original


def test_moving_and_editing_preserve_independent_categories(client, headers, category):
    payment = make_expense(client, headers, category)
    path = "/v1/expenses/" + payment["id"]
    for index, key in enumerate([category["parent_id"], None], 1):
        plan = make_plan(client, headers, category, key=f"plan-{index}", category_id=key)
        moved = post(
            client,
            headers,
            path + "/apply-to-plan",
            f"move-{index}",
            {"plan_id": plan["id"], "expense_version": index, "plan_version": 1},
        )
        assert moved.status_code == 200 and moved.json()["category_id"] == key
        assert (
            client.get("/v1/expenses", headers=headers).json()[0]["category_id"] == category["id"]
        )
    edited = client.put(
        path,
        headers={**headers, "Idempotency-Key": "edit"},
        json={
            "category_id": category["parent_id"],
            "version": 3,
            "description": "Доставка",
            "amount": payment["amount"],
            "paid_on": payment["paid_on"],
        },
    )
    assert edited.json()["category_id"] == category["parent_id"]
    assert client.get("/v1/plans/" + plan["id"], headers=headers).json()["category_id"] is None


def test_plan_payment_keeps_one_plan_row_and_counts_only_remaining(client, headers, category):
    plan = make_plan(
        client, headers, category, key="flat-plan", expected="250000", due_month="2027-06-01"
    )
    payment = client.post(
        f"/v1/plans/{plan['id']}/payment",
        headers={**headers, "Idempotency-Key": "flat-payment"},
        json={"amount": "100000", "paid_on": "2027-05-15", "version": plan["version"]},
    )
    assert payment.status_code == 200, payment.text
    saved = payment.json()
    assert saved["paid_amount"] == "100000.00"
    assert saved["remaining_amount"] == "150000.00"
    assert saved["payment_status"] == "partial"
    assert client.get("/v1/expenses", headers=headers).json()[0]["plan_id"] == plan["id"]
    may, june = report(client, headers)["months"]
    assert (may["actual"], may["planned_remaining"]) == ("100000.00", "0.00")
    assert (june["actual"], june["planned_remaining"]) == ("0.00", "150000.00")
    closed = client.post(
        f"/v1/plans/{plan['id']}/payment",
        headers={**headers, "Idempotency-Key": "flat-finalize"},
        json={
            "amount": "20000",
            "paid_on": "2027-06-01",
            "version": saved["version"],
            "finalize": True,
        },
    )
    assert closed.status_code == 200
    assert closed.json()["payment_status"] == "finalized"
    assert closed.json()["remaining_amount"] == "0.00"


def test_edit_and_void_individual_payment_preserves_other_month(client, headers, category):
    plan = make_plan(client, headers, category, expected="3000")
    path = "/v1/plans/" + plan["id"]
    for index, month in enumerate(["05", "06"]):
        plan = post(
            client,
            headers,
            path + "/payment",
            month,
            {
                "amount": "2000",
                "version": plan["version"],
                "paid_on": f"2027-{month}-04",
            },
        ).json()
    assert plan["payment_status"] == "overpaid"
    assert [m["actual"] for m in report(client, headers)["months"]] == ["2000.00", "2000.00"]
    payments = client.get(path + "/expenses", headers=headers).json()
    assert len(payments) == 2
    june = payments[0]
    entry = "/v1/expenses/" + june["id"]
    edited = client.put(
        entry,
        headers={**headers, "Idempotency-Key": "correct"},
        json={
            "description": "Доплата",
            "amount": "1000",
            "paid_on": "2027-06-02",
            "version": june["version"],
            "category_id": category["id"],
        },
    ).json()
    assert client.get(path, headers=headers).json()["payment_status"] == "paid"
    post(client, headers, entry + "/delete", "void", {"version": edited["version"]})
    saved = client.get(path, headers=headers).json()
    assert saved["payment_status"] == "partial" and saved["paid_on"] == "2027-05-04"
    assert [m["actual"] for m in report(client, headers)["months"]] == ["2000.00", "0.00"]


def test_plan_can_be_finalized_without_another_payment(client, headers, category):
    plan = make_plan(client, headers, category, expected="250000")
    result = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/finalize",
        "finalize-plan",
        {"version": plan["version"]},
    )
    assert result.status_code == 200, result.text
    assert result.json()["payment_status"] == "finalized"
    assert result.json()["paid_amount"] == "0.00"
    assert result.json()["remaining_amount"] == "0.00"


@pytest.mark.parametrize("amount", ["0", "100000", "250000"])
def test_reopen_finalized_plan_restores_payment_and_forecast(client, headers, category, amount):
    plan = make_plan(client, headers, category)
    if amount != "0":
        plan = post(
            client,
            headers,
            f"/v1/plans/{plan['id']}/payment",
            "initial-payment",
            {
                "amount": amount,
                "paid_on": "2027-05-15",
                "version": plan["version"],
                "finalize": True,
            },
        ).json()
    else:
        plan = post(
            client,
            headers,
            f"/v1/plans/{plan['id']}/finalize",
            "close",
            {
                "version": plan["version"],
            },
        ).json()
    stale = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/reopen",
        "stale",
        {
            "version": plan["version"] - 1,
        },
    )
    assert stale.status_code == 409
    reopened = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/reopen",
        "reopen",
        {
            "version": plan["version"],
        },
    )
    assert reopened.status_code == 200, reopened.text
    reopened = reopened.json()
    assert (
        reopened["payment_status"]
        == {"0": "planned", "100000": "partial", "250000": "paid"}[amount]
    )
    assert reopened["paid_amount"] == f"{int(amount):.2f}"
    assert reopened["paid_on"] == plan["paid_on"]
    assert reopened["remaining_amount"] == f"{250000 - int(amount):.2f}"
    assert report(client, headers)["months"][1]["planned_remaining"] == reopened["remaining_amount"]
    payment = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/payment",
        "extra-payment",
        {
            "amount": "1000",
            "paid_on": "2027-06-01",
            "version": reopened["version"],
        },
    )
    assert payment.status_code == 200, payment.text
    assert payment.json()["paid_amount"] == f"{int(amount) + 1000:.2f}"


@pytest.mark.parametrize(
    "amount,finalize,status",
    [("100", True, "finalized"), ("250000", False, "paid"), ("260000", False, "overpaid")],
)
def test_assign_to_closed_suggestion_preserves_actual_and_forecast(
    client, headers, category, amount, finalize, status
):
    plan = make_plan(client, headers, category)
    path = "/v1/plans/" + plan["id"]
    closed = post(
        client,
        headers,
        path + "/payment",
        "pay",
        {"version": 1, "paid_on": "2027-06-02", "amount": amount, "finalize": finalize},
    ).json()
    archived = make_plan(client, headers, category, key="archived")
    post(client, headers, "/v1/plans/" + archived["id"] + "/archive", "archive", {"version": 1})
    expense = make_expense(client, headers, category)
    entry = "/v1/expenses/" + expense["id"]
    (option,) = client.get(entry + "/suggestions", headers=headers).json()
    assert (option["id"], option["payment_status"]) == (plan["id"], status)
    before = report(client, headers)["months"]
    request = {"expense_version": 1, "plan_version": 1, "plan_id": plan["id"]}
    assert post(client, headers, entry + "/apply-to-plan", "stale", request).status_code == 409
    request["plan_version"] = closed["version"]
    result = post(client, headers, entry + "/apply-to-plan", "assign", request).json()
    assert result["payment_status"] == ("finalized" if finalize else "overpaid")
    assert result["remaining_amount"] == "0.00" and result["payment_count"] == 2
    assert result["paid_amount"] == f"{int(amount) + 100000}.00"
    assert report(client, headers)["months"] == before


def test_reopened_plan_accepts_reviewed_expense_with_document(client, headers, category, sessions):
    plan = make_plan(client, headers, category)
    closed = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/finalize",
        "close",
        {
            "version": plan["version"],
        },
    ).json()
    reopened = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/reopen",
        "reopen",
        {
            "version": closed["version"],
        },
    ).json()
    data = ExpenseIn(
        description="Оплата", category_id=category["id"], amount="1000", paid_on="2027-05-15"
    )
    with sessions() as db, db.begin():
        expense = s.add_expense(db, 111, data)
    document = client.post(
        f"/v1/expenses/{expense['id']}/documents",
        params={"filename": "receipt.pdf"},
        content=b"%PDF-1.4\nreceipt",
        headers={**headers, "Idempotency-Key": "doc", "Content-Type": "application/pdf"},
    )
    assert document.status_code == 200, document.text
    result = post(
        client,
        headers,
        f"/v1/expenses/{expense['id']}/apply-to-plan",
        "apply",
        {
            "plan_id": plan["id"],
            "expense_version": expense["version"],
            "plan_version": reopened["version"],
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["paid_amount"] == "1000.00"
    assert result.json()["title"] == "Двери"
    documents = client.get(f"/v1/expenses/{expense['id']}/documents", headers=headers).json()
    assert [item["id"] for item in documents] == [document.json()["id"]]


def test_reviewed_bot_expense_can_be_assigned_to_plan(client, headers, category, sessions):
    plan = make_plan(client, headers, category, expected="250000", note="Договорённость")
    data = ExpenseIn(
        description="Первый платёж",
        category_id=category["id"],
        amount="100000",
        paid_on="2027-05-15",
        note="Счёт № 15",
    )
    with sessions() as db, db.begin():
        expense = s.add_expense(db, 111, data)

    result = post(
        client,
        headers,
        f"/v1/expenses/{expense['id']}/apply-to-plan",
        "apply-review-expense",
        {
            "plan_id": plan["id"],
            "expense_version": expense["version"],
            "plan_version": plan["version"],
        },
    )
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved["paid_amount"] == "100000.00"
    assert saved["paid_on"] == "2027-05-15"
    assert saved["payment_status"] == "partial"
    assert saved["title"] == "Двери"
    assert saved["note"] == "Договорённость"
    assert client.get("/v1/expenses", headers=headers).json()[0]["plan_id"] == plan["id"]
    assert (
        client.get(f"/v1/expenses/{expense['id']}", headers=headers).json()["note"] == "Счёт № 15"
    )
    assert report(client, headers)["months"][0]["actual"] == "100000.00"


def test_assigning_expense_adds_amount_to_existing_plan_payment(
    client, headers, category, sessions
):
    plan = make_plan(client, headers, category)
    plan = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/payment",
        "existing-payment",
        {"amount": "2000", "paid_on": "2027-05-10", "version": plan["version"]},
    ).json()
    data = ExpenseIn(
        description="Первый платёж",
        category_id=category["id"],
        amount="3500",
        paid_on="2027-05-15",
    )
    with sessions() as db, db.begin():
        expense = s.add_expense(db, 111, data)

    result = post(
        client,
        headers,
        f"/v1/expenses/{expense['id']}/apply-to-plan",
        "add-to-existing-payment",
        {
            "plan_id": plan["id"],
            "expense_version": expense["version"],
            "plan_version": plan["version"],
        },
    )

    assert result.status_code == 200, result.text
    assert result.json()["paid_amount"] == "5500.00"
    assert result.json()["title"] == "Двери"


def test_assigning_expense_preserves_long_title(client, headers, category, sessions):
    plan = make_plan(client, headers, category, title="П" * 495)
    data = ExpenseIn(
        description="Оплата",
        category_id=category["id"],
        amount="1000",
        paid_on="2027-05-15",
    )
    with sessions() as db, db.begin():
        expense = s.add_expense(db, 111, data)

    result = post(
        client,
        headers,
        f"/v1/expenses/{expense['id']}/apply-to-plan",
        "description-too-long",
        {
            "plan_id": plan["id"],
            "expense_version": expense["version"],
            "plan_version": plan["version"],
        },
    )

    assert result.status_code == 200
    assert client.get(f"/v1/plans/{plan['id']}", headers=headers).json()["title"] == "П" * 495
    assert client.get(f"/v1/expenses/{expense['id']}", headers=headers).status_code == 200


def test_create_plan_then_reassign_payment(client, headers, category):
    e = make_expense(client, headers, category, amount="1800", planned_amount="2250")
    path = "/v1/expenses/" + e["id"]
    created = post(client, headers, path + "/new-plan", "new", {"version": e["version"]}).json()
    assert created["remaining_amount"] == "450.00"
    assert created["due_month"] == "2027-05-01"
    assert (
        post(client, headers, path + "/new-plan", "stale", {"version": e["version"]}).status_code
        == 409
    )
    assert len(client.get("/v1/plans", headers=headers).json()) == 1
    other = make_plan(client, headers, category, expected="1000")
    e = client.get(path, headers=headers).json()
    moved = post(
        client,
        headers,
        path + "/apply-to-plan",
        "move",
        {"expense_version": e["version"], "plan_version": other["version"], "plan_id": other["id"]},
    ).json()
    assert moved["payment_status"] == "overpaid"
    assert client.get("/v1/plans/" + created["id"], headers=headers).json()["paid_amount"] == "0.00"
    assert report(client, headers)["months"][0]["actual"] == "1800.00"


def test_assigning_expense_keeps_later_plan_payment_date(client, headers, category, sessions):
    plan = make_plan(client, headers, category)
    recorded = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/payment",
        "later-plan-payment",
        {"amount": "1000", "paid_on": "2027-06-20", "version": plan["version"]},
    ).json()
    data = ExpenseIn(
        description="Более ранний платёж",
        category_id=category["id"],
        amount="100000",
        paid_on="2027-05-15",
    )
    with sessions() as db, db.begin():
        expense = s.add_expense(db, 111, data)

    saved = post(
        client,
        headers,
        f"/v1/expenses/{expense['id']}/apply-to-plan",
        "keep-later-payment-date",
        {
            "plan_id": plan["id"],
            "expense_version": expense["version"],
            "plan_version": recorded["version"],
        },
    ).json()
    assert saved["paid_on"] == "2027-06-20"


def test_repeated_delivery_and_conflicting_key(client, headers, category, sessions):
    first = make_expense(client, headers, category)
    second = make_expense(client, headers, category)
    assert first == second
    response = post(
        client,
        headers,
        "/v1/expenses",
        "expense1",
        {
            "category_id": category["id"],
            "amount": "200",
            "paid_on": "2027-05-01",
            "description": "Другой расход",
        },
    )
    assert response.status_code == 409
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(Expense)) == 1
        assert db.scalar(select(func.count()).select_from(Audit)) == 1


def test_price_change_and_move_do_not_change_expense(client, headers, category):
    p = make_plan(client, headers, category)
    e = make_expense(client, headers, category)
    data = {
        "title": "Межкомнатные двери",
        "category_id": category["id"],
        "expected": "250000",
        "agreed": "270000",
        "due_month": "2027-05-20",
        "version": 1,
    }
    response = client.put(
        f"/v1/plans/{p['id']}", headers={**headers, "Idempotency-Key": "edit"}, json=data
    )
    assert response.status_code == 200
    assert response.json()["due_month"] == "2027-05-01"
    assert client.get(f"/v1/expenses/{e['id']}", headers=headers).json()["amount"] == "100000.00"
    assert report(client, headers)["months"][0]["known_total"] == "370000.00"
    assert (
        client.put(
            f"/v1/plans/{p['id']}", headers={**headers, "Idempotency-Key": "stale"}, json=data
        ).status_code
        == 409
    )


def test_blank_zero_and_undated_plans(client, headers, category):
    make_plan(client, headers, category, "unknown", expected=None)
    make_plan(client, headers, category, "zero", expected="0")
    make_plan(client, headers, category, "no-date", expected="500", due_month=None)
    make_plan(client, headers, category, "nothing-known", expected=None, due_month=None)
    result = report(client, headers)
    assert result["months"][1]["unpriced"] == 1
    assert result["months"][1]["planned_remaining"] == "0.00"
    assert result["undated_remaining"] == "500.00" and result["undated_unpriced"] == 1


def test_archive_keeps_actuals_and_restore_returns_forecast(client, headers, category):
    p = make_plan(client, headers, category)
    make_expense(client, headers, category)
    archived = post(
        client, headers, f"/v1/plans/{p['id']}/archive", "archive", {"version": 1}
    ).json()
    assert report(client, headers)["months"][0]["actual"] == "100000.00"
    assert report(client, headers)["months"][1]["planned_remaining"] == "0.00"
    post(
        client, headers, f"/v1/plans/{p['id']}/restore", "restore", {"version": archived["version"]}
    )
    assert report(client, headers)["months"][1]["planned_remaining"] == "250000.00"


def test_delete_plan_does_not_change_actual_payments(client, headers, category, sessions):
    plan = make_plan(client, headers, category)
    expense = make_expense(client, headers, category)
    response = client.request(
        "DELETE",
        f"/v1/plans/{plan['id']}",
        headers={**headers, "Idempotency-Key": "delete-plan"},
        json={"version": plan["version"]},
    )
    assert response.status_code == 200
    assert response.json() == {"id": plan["id"], "deleted": True}
    assert client.get(f"/v1/plans/{plan['id']}", headers=headers).status_code == 404
    saved = client.get(f"/v1/expenses/{expense['id']}", headers=headers).json()
    assert saved["amount"] == "100000.00"
    assert report(client, headers)["months"][0]["actual"] == "100000.00"
    with sessions() as db:
        entry = db.scalar(select(Audit).where(Audit.entity == "plan", Audit.action == "delete"))
        assert entry.after == {"id": plan["id"], "deleted": True}


def test_edit_fact_recalculates_both_months(client, headers, category):
    e = make_expense(client, headers, category, amount="3731.15")
    data = {
        "paid_on": "2027-06-01",
        "amount": "3797.82",
        "category_id": category["id"],
        "description": "Исправлено",
        "version": 1,
    }
    response = client.put(
        f"/v1/expenses/{e['id']}", headers={**headers, "Idempotency-Key": "fix"}, json=data
    )
    assert response.status_code == 200
    may, june = report(client, headers)["months"]
    assert may["actual"] == "0.00" and june["actual"] == "3797.82"


def test_expense_plan_and_paid_amount_are_independent(client, headers, category):
    expense = make_expense(
        client,
        headers,
        category,
        amount="118565.00",
        planned_amount="382231.20",
        description="Материалы по этапу 3 штукатурка стен",
        paid_on="2026-10-21",
    )
    assert expense["planned_amount"] == "382231.20"
    assert expense["amount"] == "118565.00"

    response = client.put(
        f"/v1/expenses/{expense['id']}",
        headers={**headers, "Idempotency-Key": "independent-amounts"},
        json={
            "planned_amount": "382231.20",
            "amount": "120000.00",
            "paid_on": "2026-10-21",
            "category_id": category["id"],
            "description": expense["description"],
            "version": expense["version"],
        },
    )
    assert response.status_code == 200
    assert response.json()["planned_amount"] == "382231.20"
    assert response.json()["amount"] == "120000.00"

    # A legacy client that omits the new field changes only the paid amount.
    updated = response.json()
    legacy = client.put(
        f"/v1/expenses/{expense['id']}",
        headers={**headers, "Idempotency-Key": "legacy-amount-edit"},
        json={
            "amount": "118565.00",
            "paid_on": "2026-10-21",
            "category_id": category["id"],
            "description": expense["description"],
            "version": updated["version"],
        },
    ).json()
    assert legacy["planned_amount"] == "382231.20"
    assert legacy["amount"] == "118565.00"


def test_bulk_move_plan_due_month_updates_selected_active_plans(
    client, headers, category, sessions
):
    first = make_plan(client, headers, category, key="bulk-first", due_month="2027-06-01")
    second = make_plan(client, headers, category, key="bulk-second", due_month="2027-07-01")

    response = post(
        client,
        headers,
        "/v1/plans/bulk-due-month",
        "bulk-move",
        {"ids": [first["id"], second["id"]], "due_month": "2027-09-19"},
    )

    assert response.status_code == 200
    assert response.json() == {"updated": 2, "due_month": "2027-09-01"}
    assert (
        client.get(f"/v1/plans/{first['id']}", headers=headers).json()["due_month"] == "2027-09-01"
    )
    assert (
        client.get(f"/v1/plans/{second['id']}", headers=headers).json()["due_month"] == "2027-09-01"
    )
    with sessions() as db:
        actions = db.scalars(
            select(Audit.action).where(Audit.action == "bulk_move_due_month")
        ).all()
        assert actions == ["bulk_move_due_month", "bulk_move_due_month"]


def test_bulk_move_plan_due_month_rejects_archived_plan_without_partial_update(
    client, headers, category
):
    active = make_plan(client, headers, category, key="bulk-active", due_month="2027-06-01")
    archived = make_plan(client, headers, category, key="bulk-archived", due_month="2027-07-01")
    assert (
        post(
            client,
            headers,
            f"/v1/plans/{archived['id']}/archive",
            "archive-before-bulk",
            {"version": archived["version"]},
        ).status_code
        == 200
    )

    response = post(
        client,
        headers,
        "/v1/plans/bulk-due-month",
        "bulk-archived",
        {"ids": [active["id"], archived["id"]], "due_month": "2027-09-01"},
    )

    assert response.status_code == 409
    assert (
        client.get(f"/v1/plans/{active['id']}", headers=headers).json()["due_month"] == "2027-06-01"
    )


def test_new_expense_initializes_plan_once_from_fact(client, headers, category):
    expense = make_expense(client, headers, category, amount="118565.00")
    assert expense["planned_amount"] == "118565.00"

    updated = client.put(
        f"/v1/expenses/{expense['id']}",
        headers={**headers, "Idempotency-Key": "change-fact-only"},
        json={
            "amount": "120000.00",
            "paid_on": expense["paid_on"],
            "category_id": category["id"],
            "description": expense["description"],
            "version": expense["version"],
        },
    ).json()
    assert updated["planned_amount"] == "118565.00"
    assert updated["amount"] == "120000.00"


@pytest.mark.parametrize("amount", ["-1", "0", "1.001", "NaN", "Infinity", "10000000000"])
def test_invalid_money_rejected(client, headers, category, amount):
    response = post(
        client,
        headers,
        "/v1/expenses",
        "bad",
        {
            "amount": amount,
            "paid_on": "2027-05-01",
            "category_id": category["id"],
            "description": "x",
        },
    )
    assert response.status_code == 422


def test_authorization_and_single_account_access(client, headers, category):
    p = make_plan(client, headers, category)
    e = make_expense(client, headers, category)
    assert client.get("/v1/expenses").status_code == 401
    assert (
        client.get("/v1/expenses", headers={**headers, "X-Telegram-User-Id": "333"}).status_code
        == 403
    )
    other = {**headers, "X-Telegram-User-Id": "222"}
    assert [item["id"] for item in client.get("/v1/expenses", headers=other).json()] == [e["id"]]
    assert client.get(f"/v1/expenses/{e['id']}", headers=other).status_code == 200
    assert client.get(f"/v1/plans/{p['id']}", headers=other).status_code == 200
    response = post(
        client,
        other,
        "/v1/expenses",
        "cross",
        {
            "amount": "10",
            "paid_on": "2027-05-01",
            "category_id": category["id"],
            "description": "x",
        },
    )
    assert response.status_code == 200


def test_only_two_category_levels(client, headers, category):
    assert (
        client.post(
            "/v1/categories",
            headers=headers,
            json={"name": "Третий уровень", "parent_id": category["id"]},
        ).status_code
        == 400
    )


def test_category_rename_replace_and_delete_updates_existing_records(
    client, headers, category, sessions
):
    plan = make_plan(client, headers, category)
    expense = make_expense(client, headers, category)
    renamed = client.put(
        f"/v1/categories/{category['id']}",
        headers={**headers, "Idempotency-Key": "rename-category"},
        json={"name": "Монтаж"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["path"] == "Ремонт → Монтаж"
    assert (
        client.get(f"/v1/expenses/{expense['id']}", headers=headers)
        .json()["category"]
        .endswith("Монтаж")
    )

    target = client.post(
        "/v1/categories",
        headers=headers,
        json={"name": "Материалы", "parent_id": category["parent_id"]},
    ).json()
    response = client.post(
        f"/v1/categories/{category['id']}/replace",
        headers={**headers, "Idempotency-Key": "replace-category"},
        json={"target_id": target["id"]},
    )
    assert response.status_code == 200
    assert response.json()["expenses"] == 1 and response.json()["plans"] == 1
    assert (
        client.post(
            f"/v1/categories/{category['id']}/replace",
            headers={**headers, "Idempotency-Key": "replace-category"},
            json={"target_id": target["id"]},
        ).json()
        == response.json()
    )
    with sessions() as db:
        assert db.get(Category, category["id"]) is None
        assert db.get(Expense, expense["id"]).category_id == target["id"]
        assert db.get(Expense, expense["id"]).version == 2
        assert db.get(Plan, plan["id"]).category_id == target["id"]
        assert db.get(Plan, plan["id"]).version == 2

    unused = client.post("/v1/categories", headers=headers, json={"name": "Временная"}).json()
    deleted = client.delete(
        f"/v1/categories/{unused['id']}",
        headers={**headers, "Idempotency-Key": "delete-category"},
    )
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True


def test_category_delete_conflicts_and_shared_account_access(client, headers, category):
    assert (
        client.delete(
            f"/v1/categories/{category['parent_id']}",
            headers={**headers, "Idempotency-Key": "delete-parent"},
        ).status_code
        == 409
    )
    make_expense(client, headers, category)
    assert (
        client.delete(
            f"/v1/categories/{category['id']}",
            headers={**headers, "Idempotency-Key": "delete-used"},
        ).status_code
        == 409
    )
    other = {**headers, "X-Telegram-User-Id": "222", "Idempotency-Key": "cross-category"}
    other_target = client.post("/v1/categories", headers=other, json={"name": "Другая"}).json()
    assert (
        client.post(
            f"/v1/categories/{category['id']}/replace",
            headers=other,
            json={"target_id": other_target["id"]},
        ).status_code
        == 200
    )


def test_concurrent_same_key_is_one_payment(sessions, category):
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL concurrency test requires TEST_DATABASE_URL")
    data = ExpenseIn(
        paid_on="2027-05-01", amount="100", category_id=category["id"], description="Аванс"
    )

    def submit(_):
        with sessions() as db, db.begin():
            return s.once(
                db,
                111,
                "parallel",
                data.model_dump(mode="json"),
                lambda: s.add_expense(db, 111, data),
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(submit, range(4)))
    assert len({r["id"] for r in results}) == 1
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(Expense)) == 1


def test_settings_require_positive_user_allowlist():
    from pydantic import ValidationError

    from flat_expense.config import Settings

    for value in ("", "0", "-111", "111,", "111,word"):
        with pytest.raises(ValidationError):
            Settings(
                api_token="test-token-with-at-least-32-characters", allowed_telegram_user_ids=value
            )
    config = Settings(
        api_token="test-token-with-at-least-32-characters", allowed_telegram_user_ids=" 111, 222 "
    )
    assert config.allowed_ids == {111, 222}


def test_finalization_locks_receipted_payment_until_reopened(client, headers, category):
    plan = make_plan(client, headers, category)
    other = make_plan(client, headers, category, "other")
    payment = post(
        client,
        headers,
        f"/v1/plans/{plan['id']}/payment",
        "record",
        {"amount": "300", "paid_on": "2027-05-01", "version": 1, "finalize": True},
    ).json()
    path = "/v1/expenses/" + payment["expense_id"]
    doc = client.post(
        path + "/documents",
        headers={**headers, "Idempotency-Key": "file", "Content-Type": "application/pdf"},
        params={"filename": "receipt.pdf"},
        content=b"%PDF-1.4 receipt",
    ).json()
    move = {"plan_id": other["id"], "expense_version": 1, "plan_version": 1}
    assert post(client, headers, path + "/apply-to-plan", "locked", move).status_code == 409
    assert (
        post(client, headers, path + "/delete", "delete-locked", {"version": 1}).status_code == 409
    )
    assert (
        post(
            client,
            headers,
            f"/v1/plans/{plan['id']}/reopen",
            "unlock",
            {"version": payment["version"]},
        ).status_code
        == 200
    )
    assert post(client, headers, path + "/apply-to-plan", "move", move).status_code == 200
    assert client.get(path + "/documents", headers=headers).json()[0]["id"] == doc["id"]
    assert (
        client.get(f"/v1/plans/{other['id']}/expenses", headers=headers).json()[0]["document_count"]
        == 1
    )
