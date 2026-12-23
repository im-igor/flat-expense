import hashlib
import json
import re
from calendar import isleap, monthrange
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from flat_expense import cbr
from flat_expense.models import (
    Audit,
    Category,
    Document,
    Expense,
    LoanPeriod,
    Plan,
    RequestLog,
    utcnow,
)
from flat_expense.schemas import ExpenseIn, PlanIn

MOSCOW = ZoneInfo("Europe/Moscow")
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
ALLOWED_DOCUMENT_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "image/heic",
    "image/heif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


class DomainError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def today() -> date:
    return datetime.now(MOSCOW).date()


def money(minor: int | None) -> str | None:
    return f"{Decimal(minor) / 100:.2f}" if minor is not None else None


def minor(value: Decimal | str | int | None) -> int | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value).replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except InvalidOperation:
        raise DomainError("Введите сумму числом, например 3 731,15.") from None
    if not number.is_finite() or number < 0 or number > Decimal("9999999999.99"):
        raise DomainError("Сумма должна быть от 0 до 9 999 999 999,99 ₽.")
    if number != number.quantize(Decimal("0.01")):
        raise DomainError("Укажите не больше двух знаков после запятой.")
    return int(number * 100)


def parse_date(text: str, month: bool = False) -> date:
    text = text.strip().lower()
    if text in ("сегодня", "today") and not month:
        return today()
    formats = ("%m.%Y", "%Y-%m") if month else ("%d.%m.%Y", "%Y-%m-%d")
    for fmt in formats:
        try:
            parsed = datetime.strptime(text, fmt).date()
            if not 2000 <= parsed.year <= 2100:
                break
            return parsed
        except ValueError:
            continue
    raise DomainError(
        "Введите месяц ММ.ГГГГ." if month else "Введите дату ДД.ММ.ГГГГ или «сегодня»."
    )


def month_range(start: date, end: date) -> list[date]:
    start, end = start.replace(day=1), end.replace(day=1)
    if end < start or (end.year - start.year) * 12 + end.month - start.month > 240:
        raise DomainError("Период должен быть от 1 до 241 месяца.")
    result = []
    cursor = start
    while cursor <= end:
        result.append(cursor)
        cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
    return result


def owned(db: Session, model, owner: int, identifier: str, lock: bool = False):
    query = select(model).where(model.id == identifier)
    item = db.scalar(
        query.with_for_update().execution_options(populate_existing=True) if lock else query
    )
    if item is None:
        raise DomainError("Запись не найдена.", 404)
    return item


def category_view(db: Session, category: Category) -> dict:
    parent = db.get(Category, category.parent_id) if category.parent_id else None
    return {
        "id": category.id,
        "name": category.name,
        "parent_id": category.parent_id,
        "path": f"{parent.name} → {category.name}" if parent else category.name,
    }


def ensure_category(db: Session, owner: int, name: str, parent_id: str | None = None):
    name = name.strip()
    if not name or len(name) > 120:
        raise DomainError("Название категории: от 1 до 120 символов.")
    if parent_id:
        parent = owned(db, Category, owner, parent_id)
        if parent.parent_id:
            raise DomainError("Поддерживаются два уровня категорий.")
    query = select(Category).where(Category.parent_key == (parent_id or ""), Category.name == name)
    category = db.scalar(query)
    if category:
        return category
    try:
        with db.begin_nested():
            category = Category(name=name, parent_id=parent_id, parent_key=parent_id or "")
            db.add(category)
            db.flush()
    except IntegrityError:
        category = db.scalar(query)
        if category is None:
            raise
    return category


def seed_categories(db: Session, owner: int):
    groups = {
        "Ремонт": [
            "Работы",
            "Черновые материалы",
            "Дизайн",
            "Климат",
            "Перепланировка",
            "Приемка",
            "Авторский надзор",
        ],
        "Коммуналка": ["Кап ремонт", "Коммуналка от УК"],
        "Сопровождение сделки": ["Приемка", "Страховка"],
        "Покупки": ["Мебель", "Техника", "Прочее"],
    }
    for name, children in groups.items():
        parent = ensure_category(db, owner, name)
        for child in children:
            ensure_category(db, owner, child, parent.id)


def categories(db: Session, owner: int) -> list[dict]:
    items = list(db.scalars(select(Category).order_by(Category.name)))
    expense_counts = dict(
        db.execute(select(Expense.category_id, func.count()).group_by(Expense.category_id)).all()
    )
    plan_counts = dict(
        db.execute(select(Plan.category_id, func.count()).group_by(Plan.category_id)).all()
    )
    child_counts = dict(
        db.execute(
            select(Category.parent_id, func.count())
            .where(Category.parent_id.is_not(None))
            .group_by(Category.parent_id)
        ).all()
    )
    return [
        {
            **category_view(db, item),
            "expense_count": expense_counts.get(item.id, 0),
            "plan_count": plan_counts.get(item.id, 0),
            "child_count": child_counts.get(item.id, 0),
        }
        for item in items
    ]


def rename_category(db: Session, owner: int, identifier: str, name: str) -> dict:
    item = owned(db, Category, owner, identifier, lock=True)
    name = name.strip()
    if not name or len(name) > 120:
        raise DomainError("Название категории: от 1 до 120 символов.")
    before = category_view(db, item)
    if item.name == name:
        return before
    duplicate = db.scalar(
        select(Category.id).where(
            Category.parent_key == item.parent_key,
            Category.name == name,
            Category.id != item.id,
        )
    )
    if duplicate:
        raise DomainError("В этой группе уже есть категория с таким названием.", 409)
    item.name = name
    db.flush()
    result = category_view(db, item)
    audit(db, owner, "category", item.id, "rename", before, result)
    return result


def delete_category(db: Session, owner: int, identifier: str) -> dict:
    item = owned(db, Category, owner, identifier, lock=True)
    before = category_view(db, item)
    children = db.scalar(
        select(func.count()).select_from(Category).where(Category.parent_id == item.id)
    )
    expenses = db.scalar(
        select(func.count()).select_from(Expense).where(Expense.category_id == item.id)
    )
    plans = db.scalar(select(func.count()).select_from(Plan).where(Plan.category_id == item.id))
    if children:
        raise DomainError("Сначала удалите или объедините подкатегории этой группы.", 409)
    if expenses or plans:
        raise DomainError(
            "Категория используется в оплатах или планах. Сначала замените её на другую.", 409
        )
    db.delete(item)
    audit(db, owner, "category", item.id, "delete", before, {"deleted": True})
    return {"id": identifier, "deleted": True}


def replace_category(db: Session, owner: int, identifier: str, target_id: str) -> dict:
    source = owned(db, Category, owner, identifier, lock=True)
    target = owned(db, Category, owner, target_id, lock=True)
    if source.id == target.id:
        raise DomainError("Выберите другую категорию для замены.")
    children = db.scalar(
        select(func.count()).select_from(Category).where(Category.parent_id == source.id)
    )
    if children:
        raise DomainError("Сначала замените или удалите подкатегории этой группы.", 409)
    before = category_view(db, source)
    expense_count = db.execute(
        update(Expense)
        .where(Expense.category_id == source.id)
        .values(category_id=target.id, version=Expense.version + 1)
    ).rowcount
    plan_count = db.execute(
        update(Plan)
        .where(Plan.category_id == source.id)
        .values(category_id=target.id, version=Plan.version + 1)
    ).rowcount
    result = {
        "source": before,
        "target": category_view(db, target),
        "expenses": expense_count,
        "plans": plan_count,
    }
    db.delete(source)
    audit(db, owner, "category", source.id, "replace", before, result)
    return result


def document_counts(db: Session, field: str, identifiers: list[str]) -> dict[str, int]:
    if not identifiers:
        return {}
    column = getattr(Document, field)
    return dict(
        db.execute(
            select(column, func.count()).where(column.in_(identifiers)).group_by(column)
        ).all()
    )


def expense_view(db: Session, item: Expense, document_count: int | None = None) -> dict:
    category = owned(db, Category, 0, item.category_id)
    return {
        "id": item.id,
        "paid_on": item.paid_on.isoformat(),
        "amount": money(item.amount_minor),
        "planned_amount": money(item.planned_amount_minor),
        "category_id": item.category_id,
        "category": category_view(db, category)["path"],
        "description": item.description,
        "note": item.note,
        "plan_id": item.plan_id,
        "needs_review": not item.deleted and item.plan_id is None,
        "deleted": item.deleted,
        "document_count": (
            document_count
            if document_count is not None
            else document_counts(db, "expense_id", [item.id]).get(item.id, 0)
        ),
        "version": item.version,
    }


def document_view(item: Document) -> dict:
    return {
        "id": item.id,
        "filename": item.filename,
        "content_type": item.content_type,
        "size_bytes": item.size_bytes,
        "sha256": item.sha256,
        "source": item.source,
        "note": item.note,
        "expense_id": item.expense_id,
        "plan_id": item.plan_id,
        "created_at": item.created_at.isoformat(),
        "previewable": item.content_type
        in {"application/pdf", "image/jpeg", "image/png", "image/webp"},
    }


def document_target(db: Session, owner: int, target_type: str, target_id: str):
    if target_type == "expense":
        return owned(db, Expense, owner, target_id)
    if target_type == "plan":
        return owned(db, Plan, owner, target_id)
    raise DomainError("Документ можно прикрепить только к оплате или плану.")


def add_document(
    db: Session,
    owner: int,
    *,
    filename: str,
    content_type: str,
    content: bytes,
    source: str,
    note: str = "",
    target_type: str | None = None,
    target_id: str | None = None,
) -> dict:
    if not filename or len(filename) > 255:
        raise DomainError("Укажите имя файла длиной до 255 символов.")
    if any(ord(char) < 32 for char in filename):
        raise DomainError("Имя файла содержит недопустимые символы.")
    if content_type not in ALLOWED_DOCUMENT_TYPES:
        raise DomainError(
            "Поддерживаются PDF, изображения JPG/PNG/WebP/HEIC и файлы DOCX/XLSX.", 415
        )
    if not content:
        raise DomainError("Пустой файл нельзя прикрепить.")
    if len(content) > MAX_DOCUMENT_BYTES:
        raise DomainError("Размер одного файла не должен превышать 20 МБ.", 413)
    if source not in {"web", "telegram", "forwarded"}:
        raise DomainError("Неизвестный источник документа.")
    if len(note) > 500:
        raise DomainError("Подпись к документу не должна превышать 500 символов.")
    fields = {"expense_id": None, "plan_id": None}
    if (target_type is None) != (target_id is None):
        raise DomainError("Для привязки документа укажите и тип, и запись.")
    if target_type is not None:
        document_target(db, owner, target_type, target_id)
        fields[target_type + "_id"] = target_id
    item = Document(
        filename=filename,
        content_type=content_type,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        source=source,
        note=note.strip(),
        content=content,
        **fields,
    )
    db.add(item)
    db.flush()
    result = document_view(item)
    audit(db, owner, "document", item.id, "create", None, result)
    return result


def list_documents(
    db: Session,
    owner: int,
    target_type: str | None = None,
    target_id: str | None = None,
    *,
    include_payments: bool = False,
):
    query = select(Document).options(defer(Document.content))
    if target_type is not None:
        document_target(db, owner, target_type, target_id)
        target = getattr(Document, target_type + "_id") == target_id
        if target_type == "plan" and include_payments:
            payments = select(Expense.id).where(
                Expense.plan_id == target_id, Expense.deleted.is_(False)
            )
            target = target | Document.expense_id.in_(payments)
        query = query.where(target)
    else:
        query = query.where(Document.expense_id.is_(None), Document.plan_id.is_(None))
    return [
        document_view(item)
        for item in db.scalars(query.order_by(Document.created_at.desc(), Document.id))
    ]


def list_attached_documents(db: Session, owner: int, limit: int = 100, offset: int = 0):
    query = (
        select(Document)
        .options(defer(Document.content))
        .where((Document.expense_id.is_not(None)) | (Document.plan_id.is_not(None)))
        .order_by(Document.created_at.desc(), Document.id)
        .limit(limit)
        .offset(offset)
    )
    return [document_view(item) for item in db.scalars(query)]


def attach_document(
    db: Session, owner: int, identifier: str, target_type: str, target_id: str
) -> dict:
    item = owned(db, Document, owner, identifier, lock=True)
    if item.expense_id or item.plan_id:
        raise DomainError("Документ уже привязан к записи.", 409)
    document_target(db, owner, target_type, target_id)
    before = document_view(item)
    setattr(item, target_type + "_id", target_id)
    db.flush()
    result = document_view(item)
    audit(db, owner, "document", item.id, "attach", before, result)
    return result


def move_document(
    db: Session, owner: int, identifier: str, target_type: str, target_id: str
) -> dict:
    item = owned(db, Document, owner, identifier, lock=True)
    if not (item.expense_id or item.plan_id):
        raise DomainError("Документ ещё не прикреплён.", 409)
    document_target(db, owner, target_type, target_id)
    before = document_view(item)
    item.expense_id = target_id if target_type == "expense" else None
    item.plan_id = target_id if target_type == "plan" else None
    db.flush()
    result = document_view(item)
    if result != before:
        audit(db, owner, "document", item.id, "move", before, result)
    return result


def delete_document(db: Session, owner: int, identifier: str) -> dict:
    item = owned(db, Document, owner, identifier, lock=True)
    before = document_view(item)
    db.delete(item)
    audit(db, owner, "document", item.id, "delete", before, {"deleted": True})
    return {"id": identifier, "deleted": True}


def audit(db: Session, owner: int, entity: str, identifier: str, action: str, before, after):
    db.add(
        Audit(
            entity=entity,
            entity_id=identifier,
            action=action,
            before=before,
            after=after,
        )
    )


def payment_totals(db, identifiers):
    if not identifiers:
        return {}
    rows = db.execute(
        select(
            Expense.plan_id, func.sum(Expense.amount_minor), func.max(Expense.paid_on), func.count()
        )
        .where(Expense.plan_id.in_(identifiers), Expense.deleted.is_(False))
        .group_by(Expense.plan_id)
    )
    return {key: (int(total), last, count) for key, total, last, count in rows}


def payment_status(item, paid):
    if item.finalized:
        return "finalized"
    if not paid:
        return "planned"
    budget = plan_amount_minor(item)
    if budget is None or paid < budget:
        return "partial"
    return "paid" if paid == budget else "overpaid"


def plan_view(db: Session, item: Plan, document_count: int | None = None, totals=None) -> dict:
    if totals is None:
        totals = payment_totals(db, [item.id])
    paid, last, count = totals.get(item.id, (0, None, 0))
    category = owned(db, Category, 0, item.category_id) if item.category_id else None
    planned_minor = plan_amount_minor(item)
    return {
        "id": item.id,
        "title": item.title,
        "category_id": item.category_id,
        "category": category_view(db, category)["path"] if category else "Без категории",
        "expected": money(item.expected_minor),
        "agreed": money(item.agreed_minor),
        "due_month": item.due_month.isoformat() if item.due_month else None,
        "planned_amount": money(planned_minor),
        "paid_amount": money(paid),
        "paid_on": last.isoformat() if last else None,
        "payment_count": count,
        "remaining_amount": money(plan_remaining_minor(item, paid)),
        "payment_status": payment_status(item, paid),
        "note": item.note,
        "archived": item.archived,
        "document_count": (
            document_count
            if document_count is not None
            else document_counts(db, "plan_id", [item.id]).get(item.id, 0)
        ),
        "version": item.version,
    }


def plan_amount_minor(item: Plan) -> int | None:
    return item.agreed_minor if item.agreed_minor is not None else item.expected_minor


def plan_remaining_minor(item: Plan, paid: int) -> int | None:
    if item.finalized:
        return 0
    planned = plan_amount_minor(item)
    return max(0, planned - paid) if planned is not None else None


def validate_expense(db: Session, owner: int, data: ExpenseIn):
    owned(db, Category, owner, data.category_id)


def add_expense(db: Session, owner: int, data: ExpenseIn, *, plan: Plan | None = None) -> dict:
    validate_expense(db, owner, data)
    item = Expense(
        paid_on=data.paid_on,
        amount_minor=minor(data.amount),
        planned_amount_minor=minor(data.planned_amount or data.amount),
        category_id=data.category_id,
        description=data.description,
        note=data.note,
        plan_id=plan.id if plan else None,
    )
    db.add(item)
    db.flush()
    result = expense_view(db, item)
    audit(db, owner, "expense", item.id, "create", None, result)
    return result


def update_expense(db: Session, owner: int, identifier: str, data: ExpenseIn, version: int):
    item = owned(db, Expense, owner, identifier, lock=True)
    if item.version != version:
        raise DomainError("Запись уже изменена. Откройте её заново.", 409)
    if item.deleted:
        raise DomainError("Сначала восстановите удалённую запись.", 409)
    validate_expense(db, owner, data)
    if item.plan_id:
        plan = locked_plan(db, owner, item.plan_id)
        plan.version += 1
    before = expense_view(db, item)
    for name in ("paid_on", "category_id", "description", "note"):
        setattr(item, name, getattr(data, name))
    item.amount_minor = minor(data.amount)
    if data.planned_amount is not None:
        item.planned_amount_minor = minor(data.planned_amount)
    item.version += 1
    db.flush()
    result = expense_view(db, item)
    audit(db, owner, "expense", item.id, "update", before, result)
    return result


def toggle_expense(db: Session, owner: int, identifier: str, version: int, deleted: bool):
    item = owned(db, Expense, owner, identifier, lock=True)
    if item.version != version:
        raise DomainError("Запись уже изменена. Откройте её заново.", 409)
    before = expense_view(db, item)
    if item.plan_id:
        locked_plan(db, owner, item.plan_id).version += 1
    item.deleted = deleted
    item.version += 1
    db.flush()
    result = expense_view(db, item)
    audit(db, owner, "expense", item.id, "delete" if deleted else "restore", before, result)
    return result


def add_plan(db: Session, owner: int, data: PlanIn) -> dict:
    if data.category_id is not None:
        owned(db, Category, owner, data.category_id)
    item = Plan(
        title=data.title,
        category_id=data.category_id,
        expected_minor=minor(data.expected),
        agreed_minor=minor(data.agreed),
        due_month=data.due_month,
        note=data.note,
    )
    db.add(item)
    db.flush()
    result = plan_view(db, item)
    audit(db, owner, "plan", item.id, "create", None, result)
    return result


def update_plan(db: Session, owner: int, identifier: str, data: PlanIn, version: int):
    item = owned(db, Plan, owner, identifier, lock=True)
    if item.version != version:
        raise DomainError("План уже изменён. Откройте его заново.", 409)
    if data.category_id is not None:
        owned(db, Category, owner, data.category_id)
    before = plan_view(db, item)
    item.title, item.category_id, item.note = data.title, data.category_id, data.note
    item.expected_minor, item.agreed_minor = minor(data.expected), minor(data.agreed)
    item.due_month = data.due_month
    item.version += 1
    db.flush()
    result = plan_view(db, item)
    audit(db, owner, "plan", item.id, "update", before, result)
    return result


def locked_plan(db, owner, identifier, version=None, *, allow_finalized=False):
    item = owned(db, Plan, owner, identifier, lock=True)
    if version is not None and item.version != version:
        raise DomainError("План уже изменён. Обновите список.", 409)
    if item.archived:
        raise DomainError("Сначала восстановите план из архива.", 409)
    if item.finalized and not allow_finalized:
        raise DomainError("Сначала откройте финализированный план.", 409)
    return item


def record_plan_payment(
    db: Session,
    owner: int,
    identifier: str,
    amount_minor: int,
    paid_on: date,
    version: int,
    finalize: bool = False,
    description=None,
    note="",
    *,
    allow_finalized=False,
    category_id: str | None = None,
):
    item = locked_plan(db, owner, identifier, version, allow_finalized=allow_finalized)
    if amount_minor <= 0:
        raise DomainError("Сумма оплаты должна быть больше нуля.")
    if category_id is None:
        category_id = item.category_id
    if category_id is None:
        raise DomainError("Выберите категорию оплаты.")
    before = plan_view(db, item)
    expense = add_expense(
        db,
        owner,
        ExpenseIn(
            description=description or item.title,
            note=note,
            amount=money(amount_minor),
            paid_on=paid_on,
            category_id=category_id,
        ),
        plan=item,
    )
    item.finalized = item.finalized or finalize
    item.version += 1
    db.flush()
    result = plan_view(db, item)
    result["expense_id"] = expense["id"]
    audit(db, owner, "plan", item.id, "record_payment", before, result)
    return result


def finalize_plan(db, owner, identifier, version):
    item = locked_plan(db, owner, identifier, version)
    before = plan_view(db, item)
    item.finalized = True
    item.version += 1
    db.flush()
    result = plan_view(db, item)
    audit(db, owner, "plan", item.id, "finalize", before, result)
    return result


def reopen_plan(db, owner, identifier, version):
    item = locked_plan(db, owner, identifier, version, allow_finalized=True)
    if not item.finalized:
        raise DomainError("Повторно открыть можно только финализированный план.", 409)
    before = plan_view(db, item)
    item.finalized = False
    item.version += 1
    db.flush()
    result = plan_view(db, item)
    audit(db, owner, "plan", item.id, "reopen", before, result)
    return result


def locked_expense(db, owner, identifier, version):
    expense = owned(db, Expense, owner, identifier, lock=True)
    if expense.deleted or expense.version != version:
        raise DomainError("Оплата удалена или уже изменена. Обновите список.", 409)
    return expense


def apply_expense_to_plan(db, owner, expense_id, plan_id, expense_version, plan_version):
    expense = locked_expense(db, owner, expense_id, expense_version)
    if expense.plan_id == plan_id:
        raise DomainError("Оплата уже в этом плане.", 409)
    # Opposite transfers must acquire both plan locks in the same order.
    plans = {
        key: locked_plan(
            db, owner, key, plan_version if key == plan_id else None, allow_finalized=key == plan_id
        )
        for key in sorted(filter(None, (expense.plan_id, plan_id)))
    }
    before = expense_view(db, expense)
    plan = plans[plan_id]
    expense.plan_id = plan.id
    expense.version += 1
    for target in plans.values():
        target.version += 1
    db.flush()
    audit(db, owner, "expense", expense.id, "assign", before, expense_view(db, expense))
    return plan_view(db, plan)


def plan_from_expense(db, owner, identifier, version, data=None):
    expense = locked_expense(db, owner, identifier, version)
    if expense.plan_id:
        locked_plan(db, owner, expense.plan_id)
    plan = add_plan(
        db,
        owner,
        data
        or PlanIn(
            title=expense.description,
            expected=money(expense.planned_amount_minor),
            category_id=expense.category_id,
            due_month=expense.paid_on,
        ),
    )
    return apply_expense_to_plan(db, owner, identifier, plan["id"], version, plan["version"])


def bulk_move_plan_due_month(db: Session, owner: int, identifiers: list[str], due_month: date):
    items = [owned(db, Plan, owner, identifier, lock=True) for identifier in sorted(identifiers)]
    archived = next((item for item in items if item.archived), None)
    if archived:
        raise DomainError("Сначала восстановите архивный план, чтобы изменить его срок.", 409)
    for item in items:
        before = plan_view(db, item)
        item.due_month = due_month
        item.version += 1
        db.flush()
        audit(db, owner, "plan", item.id, "bulk_move_due_month", before, plan_view(db, item))
    return {"updated": len(items), "due_month": due_month.isoformat()}


def toggle_plan(db: Session, owner: int, identifier: str, version: int, archived: bool):
    item = owned(db, Plan, owner, identifier, lock=True)
    if item.version != version:
        raise DomainError("План уже изменён. Откройте его заново.", 409)
    before = plan_view(db, item)
    item.archived = archived
    item.version += 1
    db.flush()
    result = plan_view(db, item)
    audit(db, owner, "plan", item.id, "archive" if archived else "restore", before, result)
    return result


def delete_plan(db: Session, owner: int, identifier: str, version: int) -> dict:
    item = owned(db, Plan, owner, identifier, lock=True)
    if item.version != version:
        raise DomainError("План уже изменён. Откройте его заново.", 409)
    if db.scalar(select(func.count()).select_from(Document).where(Document.plan_id == item.id)):
        raise DomainError("Сначала удалите прикреплённые документы.", 409)
    if db.scalar(select(Expense.id).where(Expense.plan_id == item.id).limit(1)):
        raise DomainError("В плане есть платежи. Перенесите их или отправьте план в архив.", 409)
    before = plan_view(db, item)
    result = {"id": item.id, "deleted": True}
    db.delete(item)
    audit(db, owner, "plan", item.id, "delete", before, result)
    db.flush()
    return result


def list_expenses(db: Session, owner: int, offset=0, limit=10, deleted=False, plan_id=None):
    query = (
        select(Expense)
        .where(Expense.deleted == deleted, Expense.plan_id == plan_id if plan_id else True)
        .order_by(Expense.paid_on.desc(), Expense.created_at.desc(), Expense.id)
        .offset(offset)
        .limit(limit)
    )
    items = list(db.scalars(query))
    counts = document_counts(db, "expense_id", [item.id for item in items])
    return [expense_view(db, item, counts.get(item.id, 0)) for item in items]


def list_plans(db: Session, owner: int, offset=0, limit=10, archived=False):
    query = (
        select(Plan)
        .where(Plan.archived == archived)
        .order_by(Plan.due_month.asc().nulls_last(), Plan.created_at, Plan.id)
        .offset(offset)
        .limit(limit)
    )
    items = list(db.scalars(query))
    counts = document_counts(db, "plan_id", [item.id for item in items])
    totals = payment_totals(db, [item.id for item in items])
    return [plan_view(db, item, counts.get(item.id, 0), totals) for item in items]


def _terms(text):
    words = re.findall(r"[а-яa-z0-9]+", text.lower().replace("ё", "е"))
    return {
        word[:5]
        for word in words
        if (len(word) >= 4 or word.isdecimal())
        and word[:5] not in {"оплат", "покуп", "расхо", "аванс", "товар", "плате"}
    }


def suggest_payment_categories(db, owner, description, plans):
    """Prefer payment descriptions and category names to the plan's default."""
    from flat_expense.category_hints import CATEGORY_HINTS

    terms = _terms(description)
    scores = {}
    for category in categories(db, owner):
        path = category["path"]
        scores[category["id"]] = 3 * len(terms & _terms(category["name"])) + len(
            terms & _terms(CATEGORY_HINTS.get(path, ""))
        )
    for key, text in db.execute(
        select(Expense.category_id, Expense.description).where(Expense.deleted.is_(False))
    ):
        scores[key] = max(scores.get(key, 0), 4 * len(terms & _terms(text)))
    for plan in plans:
        if key := plan["category_id"]:
            scores[key] = scores.get(key, 0) + 1
    return [key for key in sorted(scores, key=scores.get, reverse=True) if scores[key]][:3]


def suggest_plans(db, owner, description, amount, paid_on, category_id=None, exclude=None):
    """Rank the same candidates for the web inbox and Telegram without a network call."""
    from flat_expense.category_hints import CATEGORY_HINTS

    terms = _terms(description)
    previous = {}
    previous_categories = set()
    for key, text, payment_category in db.execute(
        select(Expense.plan_id, Expense.description, Expense.category_id).where(
            Expense.deleted.is_(False), Expense.plan_id.is_not(None)
        )
    ):
        previous.setdefault(key, set()).update(_terms(text))
        if payment_category == category_id:
            previous_categories.add(key)
    ranked = []
    for plan in list_plans(db, owner, limit=None):
        if plan["id"] == exclude:
            continue
        category = plan["category"] if plan["category_id"] else ""
        subject = _terms(plan["title"] + " " + plan["note"])
        score = 8 * len(subject & terms)
        score += 4 * len(previous.get(plan["id"], set()) & terms)
        score += 2 * len(_terms(category + " " + CATEGORY_HINTS.get(category, "")) & terms)
        if category_id and (
            category_id == plan["category_id"] or plan["id"] in previous_categories
        ):
            score += 4
        if not score:
            continue
        if plan["due_month"]:
            due = date.fromisoformat(plan["due_month"])
            distance = abs((due.year - paid_on.year) * 12 + due.month - paid_on.month)
            score += max(0, 3 - distance)
        remaining = minor(plan["remaining_amount"])
        if remaining:
            score += 3 if remaining == amount else (1 if amount < remaining else -1)
        ranked.append((score, plan))
    ranked.sort(key=lambda pair: -pair[0])
    return [plan for _, plan in ranked[:3]]


def summary(db: Session, owner: int, start: date, end: date):
    months = month_range(start, end)
    actual_without_loan = {m: 0 for m in months}
    planned_without_loan = {m: 0 for m in months}
    loan_actual_by_month = {m: 0 for m in months}
    loan_planned_by_month = {m: 0 for m in months}
    missing = {m: 0 for m in months}
    for e in db.scalars(
        select(Expense).where(Expense.deleted.is_(False), Expense.paid_on >= months[0])
    ):
        m = e.paid_on.replace(day=1)
        if m in actual_without_loan:
            actual_without_loan[m] += e.amount_minor
    undated, unknown_undated, undated_count = 0, 0, 0
    plans = list(
        db.scalars(select(Plan).where(Plan.archived.is_(False), Plan.finalized.is_(False)))
    )
    totals = payment_totals(db, [p.id for p in plans])
    for p in plans:
        rest = plan_remaining_minor(p, totals.get(p.id, (0,))[0])
        if p.due_month is None:
            if rest is None:
                unknown_undated += 1
            elif rest:
                undated += rest
                undated_count += 1
        elif p.due_month in planned_without_loan:
            if rest is None:
                missing[p.due_month] += 1
            else:
                planned_without_loan[p.due_month] += rest
    loan_actual, loan_planned = 0, 0
    current_day = today()
    for loan in db.scalars(select(LoanPeriod)):
        month = loan.payment_date.replace(day=1)
        if month not in actual_without_loan:
            continue
        amount = loan_calculation(loan)[2]
        if loan.payment_date <= current_day:
            loan_actual_by_month[month] += amount
            loan_actual += amount
        else:
            loan_planned_by_month[month] += amount
            loan_planned += amount
    return {
        "months": [
            {
                "month": m.isoformat(),
                "actual": money(actual_without_loan[m] + loan_actual_by_month[m]),
                "planned_remaining": money(planned_without_loan[m] + loan_planned_by_month[m]),
                "known_total": money(
                    actual_without_loan[m]
                    + planned_without_loan[m]
                    + loan_actual_by_month[m]
                    + loan_planned_by_month[m]
                ),
                "actual_without_loan": money(actual_without_loan[m]),
                "planned_without_loan": money(planned_without_loan[m]),
                "known_total_without_loan": money(actual_without_loan[m] + planned_without_loan[m]),
                "loan_actual": money(loan_actual_by_month[m]),
                "loan_planned": money(loan_planned_by_month[m]),
                "unpriced": missing[m],
                "overdue_plan": m < today().replace(day=1)
                and (planned_without_loan[m] > 0 or missing[m] > 0),
            }
            for m in months
        ],
        "undated_remaining": money(undated),
        "undated_count": undated_count,
        "undated_unpriced": unknown_undated,
        "loan_actual": money(loan_actual),
        "loan_planned": money(loan_planned),
        "basis": "Факт по датам оплат; будущие расходы по месяцу плана; заём по дате платежа. Пустые цены не включены в итог.",
    }


def loan_calculation(item: LoanPeriod) -> tuple[int, int, int]:
    days_in_year = 366 if isleap(item.usage_month.year) else 365
    days_in_month = monthrange(item.usage_month.year, item.usage_month.month)[1]
    rate = Decimal(item.key_rate) if item.key_rate is not None else None
    material = tax = Decimal(0)
    if rate is not None:
        balance = Decimal(item.end_balance_minor) / 100
        material = balance * (
            (Decimal(2) / 3 * rate / 100 - Decimal("0.03")) / days_in_year * days_in_month
        )
        tax = material * Decimal("0.35")
    total = Decimal(item.payment_minor) / 100 + tax

    def to_minor(value: Decimal) -> int:
        return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    return to_minor(material), to_minor(tax), to_minor(total)


def loan_period_view(item: LoanPeriod) -> dict:
    days_in_year = 366 if isleap(item.usage_month.year) else 365
    days_in_month = monthrange(item.usage_month.year, item.usage_month.month)[1]
    rate = Decimal(item.key_rate) if item.key_rate is not None else None
    material_minor, tax_minor, total_minor = loan_calculation(item)
    return {
        "id": item.id,
        "usage_month": item.usage_month.isoformat(),
        "days_in_year": days_in_year,
        "days_in_month": days_in_month,
        "period_index": item.period_index,
        "payment_date": item.payment_date.isoformat(),
        "key_rate": f"{rate:.4f}" if rate is not None else None,
        "rate_kind": item.rate_kind,
        "rate_effective_on": (
            item.rate_effective_on.isoformat() if item.rate_effective_on else None
        ),
        "start_balance": money(item.start_balance_minor),
        "interest": money(item.interest_minor),
        "principal": money(item.principal_minor),
        "payment": money(item.payment_minor),
        "end_balance": money(item.end_balance_minor),
        "material_benefit": money(material_minor) if rate is not None else None,
        "material_tax": money(tax_minor) if rate is not None else None,
        "total": money(total_minor),
    }


def list_loan_periods(db: Session, owner: int) -> list[dict]:
    query = select(LoanPeriod).order_by(LoanPeriod.period_index)
    return [loan_period_view(item) for item in db.scalars(query)]


def set_loan_rate(
    db: Session, owner: int, identifier: str, key_rate: Decimal, effective_on: date | None
) -> dict:
    item = owned(db, LoanPeriod, owner, identifier, lock=True)
    rate = Decimal(key_rate).quantize(Decimal("0.0001"))
    if not Decimal("0") <= rate <= Decimal("100"):
        raise DomainError("Ключевая ставка должна быть от 0 до 100%.")
    before = loan_period_view(item)
    item.key_rate = rate
    item.rate_kind = "manual"
    item.rate_effective_on = effective_on or item.payment_date
    item.updated_at = utcnow()
    db.flush()
    result = loan_period_view(item)
    audit(db, owner, "loan_period", item.id, "set_rate", before, result)
    return result


def refresh_loan_rates(db: Session, owner: int, fetcher=None) -> dict:
    periods = list(
        db.scalars(select(LoanPeriod).order_by(LoanPeriod.period_index).with_for_update())
    )
    if not periods:
        raise DomainError("Сначала импортируйте график займа.", 409)
    current_day = today()
    first_day = min(item.payment_date for item in periods) - timedelta(days=14)
    fetcher = fetcher or cbr.fetch_key_rates
    try:
        rates = fetcher(first_day, current_day)
    except cbr.CbrError as exc:
        raise DomainError(str(exc), 502) from exc
    ordered = sorted(rates.items())
    current_options = [(day, rate) for day, rate in ordered if day <= current_day]
    if not current_options:
        raise DomainError("Нет ставки Банка России на текущую дату.", 502)
    latest_day, latest_rate = current_options[-1]
    actual = forecast = 0
    for item in periods:
        if item.payment_date <= current_day:
            options = [(day, rate) for day, rate in ordered if day <= item.payment_date]
            if not options:
                raise DomainError(f"Нет ключевой ставки на {item.payment_date:%d.%m.%Y}.", 502)
            effective_on, rate = options[-1]
            item.rate_kind = "actual"
            actual += 1
        else:
            effective_on, rate = latest_day, latest_rate
            item.rate_kind = "forecast"
            forecast += 1
        item.key_rate = rate.quantize(Decimal("0.0001"))
        item.rate_effective_on = effective_on
        item.updated_at = utcnow()
    result = {
        "updated": len(periods),
        "actual": actual,
        "forecast": forecast,
        "latest_rate": f"{latest_rate:.4f}",
        "latest_rate_date": latest_day.isoformat(),
        "source": cbr.SOURCE_PAGE,
    }
    audit(db, owner, "loan", "schedule", "refresh_rates", None, result)
    return result


def once(db: Session, owner: int, key: str, payload: dict, action):
    if not re.fullmatch(r"[A-Za-z0-9:_.-]{1,180}", key):
        raise DomainError("Неверный ключ повторной доставки.")
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()
    query = select(RequestLog).where(RequestLog.key == key)
    previous = db.scalar(query)
    if previous is None:
        try:
            with db.begin_nested():
                previous = RequestLog(key=key, fingerprint=digest, response={})
                db.add(previous)
                db.flush()
        except IntegrityError:
            previous = db.scalar(query)
            if previous is None:
                raise
        else:
            previous.response = action()
            db.flush()
            return previous.response
    if previous.fingerprint != digest:
        raise DomainError("Этот ключ уже использован для другого запроса.", 409)
    return previous.response
