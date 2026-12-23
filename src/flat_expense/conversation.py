"""Durable bot conversations. No Telegram network calls in this module."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
from hashlib import blake2b
from time import time
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import select

from flat_expense import service as s
from flat_expense.expense_ai import AIUnavailable
from flat_expense.expense_text import extract_leading_payment
from flat_expense.models import Category, Draft, Expense, Plan
from flat_expense.schemas import ExpenseIn, PlanIn

APP_SCOPE = 1
PENDING_RECEIPT_TTL_SECONDS = 10 * 60
PENDING_RECEIPTS_KEY = "_pending_receipts"
PENDING_RECEIPTS_AT_KEY = "_pending_receipts_at"
PENDING_RECEIPT_NOTE_KEY = "_pending_receipt_note"


def button(text, callback):
    return {"text": text[:60], "callback_data": callback}


def message(text, rows=None):
    result = {"text": text}
    if rows:
        result["reply_markup"] = {"inline_keyboard": rows}
    return result


def rub(value):
    if value is None:
        return "неизвестно"
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def expense_card(item):
    return (
        f"{'Удалённый расход' if item['deleted'] else 'Расход'}\n{item['description']}\n"
        f"{item.get('plan_title') or 'Ожидает распределения'}\nОплачено: {rub(item['amount'])} · {item['paid_on']}\n"
        f"{item['category']}\n"
        f"{item['note']}"
    )


CLOSED_LABELS = {"paid": "Оплачено", "finalized": "Финализировано", "overpaid": "Перерасход"}


def plan_card(item):
    status = {**CLOSED_LABELS, "partial": "Частично оплачено"}.get(
        item.get("payment_status"), "План"
    )
    return (
        f"{'Архив' if item['archived'] else 'План'}: {item['title']}\n{item['category']}\n"
        f"Плановая сумма: {rub(item['planned_amount'])}\nОплачено: {rub(item['paid_amount'])}"
        f" · Осталось: {rub(item['remaining_amount'])}\nСтатус: {status}\n"
        f"Месяц расхода: {(item['due_month'] or 'без даты')[:7]}\n{item['note']}"
    )


def plan_choice_label(item):
    month = (item["due_month"] or "без даты")[:7]
    label = CLOSED_LABELS.get(item["payment_status"]) or rub(item["remaining_amount"])
    return f"{item['title']} · {month} · {item['category']} · {label}"


class Conversation:
    def __init__(self, db, owner, ai=None, *, chat_id):
        self.db, self.owner = db, owner
        self.ai = ai
        # Shared ledger, private drafts. Never attach a receipt from another chat.
        digest = blake2b(str(chat_id).encode(), digest_size=8, person=b"expense-draft").digest()
        draft_id = int.from_bytes(digest, signed=True)
        self.draft = db.scalar(select(Draft).where(Draft.id == draft_id).with_for_update())
        if self.draft is None:
            self.draft = Draft(id=draft_id, data={})
            db.add(self.draft)
            db.flush()
        # Keep nested lists and values separate so SQLAlchemy sees each JSON change.
        self.data = deepcopy(self.draft.data)
        self.pending_receipts = self.data.pop(PENDING_RECEIPTS_KEY, [])
        pending_at = self.data.pop(PENDING_RECEIPTS_AT_KEY, None)
        self.pending_receipt_note = self.data.pop(PENDING_RECEIPT_NOTE_KEY, "")
        if (
            not isinstance(self.pending_receipts, list)
            or (not self.pending_receipts and not self.pending_receipt_note)
            or not isinstance(pending_at, (int, float))
            or time() - pending_at > (PENDING_RECEIPT_TTL_SECONDS if self.pending_receipts else 60)
        ):
            self.pending_receipts = []
            pending_at = None
            self.pending_receipt_note = ""
        elif not isinstance(self.pending_receipt_note, str):
            self.pending_receipt_note = ""
        self.pending_receipts_at = pending_at

    def persist(self):
        data = dict(self.data)
        if self.pending_receipts or self.pending_receipt_note:
            data[PENDING_RECEIPTS_KEY] = list(self.pending_receipts)
            data[PENDING_RECEIPTS_AT_KEY] = self.pending_receipts_at
            if self.pending_receipt_note:
                data[PENDING_RECEIPT_NOTE_KEY] = self.pending_receipt_note
        self.draft.data = deepcopy(data)

    def save(self):
        if self.data:
            self.data["nonce"] = uuid4().hex[:8]
        self.persist()

    def clear(self):
        self.data = {}
        self.pending_receipts = []
        self.pending_receipts_at = None
        self.pending_receipt_note = ""
        self.persist()

    def collect_receipt(self, identifier=None, note=""):
        if not self.pending_receipts and (identifier or not self.pending_receipt_note):
            self.pending_receipts_at = time()
        if identifier and identifier not in self.pending_receipts:
            self.pending_receipts.append(identifier)
        # One extra character lets the review card warn about the note limit.
        self.pending_receipt_note = self.combine_notes(self.pending_receipt_note, note)[:4001]
        self.persist()

    @staticmethod
    def combine_notes(existing, addition):
        existing = (existing or "").strip()
        addition = (addition or "").strip()
        if not addition or f"\n\n{addition}\n\n" in f"\n\n{existing}\n\n":
            return existing
        return "\n\n".join(filter(None, (existing, addition)))

    def attach_pending_receipts(self):
        if self.data.get("mode") not in ("expense", "pay_plan"):
            return 0
        if not self.pending_receipts and not (
            self.pending_receipt_note and self.data.get("receipts")
        ):
            return 0
        receipts = self.data.setdefault("receipts", [])
        before = len(receipts)
        for identifier in self.pending_receipts:
            if identifier not in receipts:
                receipts.append(identifier)
        values = self.data["values"]
        note = self.combine_notes(values.get("note"), self.pending_receipt_note)
        values["note"] = note[:4000]
        if len(note) > 4000:
            self.data["note_truncated"] = True
        self.pending_receipts = []
        self.pending_receipts_at = None
        self.pending_receipt_note = ""
        self.persist()
        return len(receipts) - before

    def receipt_summary(self):
        count = len(self.data.get("receipts", []))
        if not count:
            return ""
        summary = f"\nФайлов к оплате: {count}"
        if self.data.get("note_truncated"):
            summary += "\nВ примечание поместились только первые 4000 символов."
        return summary

    def ensure_categories(self):
        if self.db.scalar(select(Category.id).limit(1)) is None:
            s.seed_categories(self.db, self.owner)

    def cb(self, label, value):
        return button(label, f"d:{self.data['nonce']}:{value}")

    def home(self):
        return message(
            "Быстрый ввод: сначала сумма, затем описание. Например: «3 731,15 штукатурка и 3 мешка клея». "
            "Бот предложит подходящие планы; перед записью проверьте карточку.\n\n"
            + "Учёт расходов на квартиру\n\nКаждая оплата хранится отдельно. План и фактическая цена покупки не считаются оплатой.\n\n/expense — расход\n/edit_last — изменить последний расход\n/plan — будущая покупка\n/expenses — последние расходы\n/plans — будущие планы\n/month — текущий месяц (или /month 2027-06)\n/forecast — прогноз\n/undated — планы без даты\n/deleted — удалённые расходы\n/archive — архив планов\n/categories — категории\n/cancel — отменить ввод",
            [
                [button("Записать расход", "new:expense"), button("Добавить план", "new:plan")],
                [button("Изменить последний расход", "edit_last")],
                [button("Расходы", "list:expenses:0"), button("Планы", "list:plans:0")],
                [button("Этот месяц", "month"), button("Прогноз", "forecast")],
            ],
        )

    def start(self, mode):
        self.data = {
            "mode": mode,
            "step": "amount" if mode == "expense" else "title",
            "values": {"note": ""},
        }
        self.save()
        return self.prompt()

    def quick_expense(self, text):
        if not text.strip() or len(text) > 4000:
            return message("Введите сумму и описание одним сообщением до 4000 символов.")
        result = extract_leading_payment(text, s.today())
        if not result["is_expense"]:
            return message(
                "Быстрый ввод: сначала сумма, затем описание. Например: «50 440 штукатурка и 3 алмазные чашки». "
                "Для будущей покупки используйте /plan."
            )
        self.ensure_categories()
        values = result["values"]
        plans = s.suggest_plans(
            self.db,
            self.owner,
            values["description"],
            s.minor(values["amount"]),
            date.fromisoformat(values["paid_on"]),
        )
        category_suggestions = s.suggest_payment_categories(
            self.db, self.owner, values["description"], plans
        )
        self.data = {
            "mode": "expense",
            "quick": True,
            "step": "category",
            "values": result["values"],
            "category_suggestions": category_suggestions,
        }
        return self.next_missing()

    def payment_choices(self):
        v = self.data["values"]
        plans = s.suggest_plans(
            self.db,
            self.owner,
            v["description"],
            s.minor(v["amount"]),
            date.fromisoformat(v["paid_on"]),
            v.get("category_id"),
        )
        return [[self.cb(plan_choice_label(p), "suggest:" + p["id"])] for p in plans]

    @staticmethod
    def _plan_matches_query(plan, query):
        """Keep the bot's text matching aligned with the web ledger search."""
        if not query:
            return True
        document = " ".join(str(plan.get(field) or "") for field in ("title", "note", "category"))
        return query.lower() in document.lower()

    def matching_plans(self, query="", category_id=None):
        """Return active plans filtered just like the ledger's word/category controls."""
        plans = s.list_plans(self.db, self.owner, limit=None)
        if category_id:
            category = s.owned(self.db, Category, self.owner, category_id)
            plans = [
                plan
                for plan in plans
                if plan["category_id"] == category.id
                or (
                    plan["category_id"]
                    and self.db.get(Category, plan["category_id"]).parent_id == category.id
                )
            ]
        return [plan for plan in plans if self._plan_matches_query(plan, query)]

    def start_plan_search(self):
        self.data.pop("plan_search_query", None)
        self.data.pop("plan_search_category_id", None)
        self.data.pop("plan_search_ids", None)
        self.data.pop("plan_search_parent_id", None)
        return self.advance("plan_search")

    def show_plan_search_results(self, query="", category_id=None):
        query = query.strip()
        if not query and not category_id:
            raise s.DomainError("Введите слово для поиска или выберите категорию.")
        if len(query) > 500:
            raise s.DomainError("Поисковый запрос не должен быть длиннее 500 символов.")
        plans = self.matching_plans(query, category_id)
        self.data["plan_search_query"] = query
        self.data["plan_search_category_id"] = category_id
        self.data["plan_search_ids"] = [plan["id"] for plan in plans]
        return self.advance("plan_results")

    def start_searched_plan_payment(self, identifier):
        plans = self.matching_plans(
            self.data.get("plan_search_query", ""), self.data.get("plan_search_category_id")
        )
        plan = next((item for item in plans if item["id"] == identifier), None)
        if plan is None:
            raise s.DomainError("Этот план больше не найден. Выполните поиск ещё раз.")
        return self.select_payment_plan(identifier)

    def select_payment_plan(self, identifier):
        plan = s.locked_plan(self.db, self.owner, identifier, allow_finalized=True)
        self.data.update(
            mode="pay_plan", id=plan.id, version=plan.version, keep_closed=plan.finalized
        )
        if not self.data["values"].get("category_id"):
            self.data["values"]["category_id"] = plan.category_id
        return self.payment_review()

    def payment_review(self):
        return self.advance("confirm" if self.data["values"].get("category_id") else "category")

    def next_missing(self):
        values = self.data["values"]
        for field in ("amount", "paid_on", "description", "category_id"):
            if not values.get(field):
                return self.advance("category" if field == "category_id" else field)
        return self.advance("confirm")

    def suggest_category(self):
        """Wizard fallback stays usable even when inference is down."""
        if self.ai:
            v = self.data["values"]
            try:
                result = self.ai.suggest(
                    f"Оплачено {v['amount']} рублей {v['paid_on']} за {v['description']}. {v.get('note', '')}",
                    s.categories(self.db, self.owner),
                    s.today(),
                )
                category_id = result["values"].get("category_id")
                if result["is_expense"] and category_id:
                    s.owned(self.db, Category, self.owner, category_id)
                    self.data["values"]["category_id"] = category_id
                    self.data["ai_suggested"] = True
                    return self.advance("confirm")
            except AIUnavailable:
                pass
        reply = self.advance("category")
        if self.ai:
            reply["text"] = "ИИ не предложил категорию. Выберите её вручную.\n" + reply["text"]
        return reply

    def prompt(self):
        step, v = self.data["step"], self.data["values"]
        prompts = {
            "amount": "Сколько оплатили? Например: 3 731,15",
            "planned_amount": "Сколько планировали потратить на эту позицию?",
            "paid_on": "Дата оплаты: ДД.ММ.ГГГГ или «сегодня».",
            "description": "Описание расхода. Например: «Аванс за двери».",
            "title": "Как называется будущая покупка или работа?",
            "expected": "Плановая полная стоимость? Число, 0 или «-», если пока неизвестна.",
            "agreed": "Фактическая полная цена по счёту или договорённости? «-» — вернуться к плановой оценке. Это не сумма оплаты.",
            "due_month": "На какой месяц запланирован расход? ММ.ГГГГ или «-», если даты пока нет.",
            "note": "Примечание? Можно пропустить кнопкой или отправить «-».",
            "category": "Выберите категорию 1.",
            "subcategory": "Выберите категорию 2.",
        }
        rows = []
        if step == "plan_search":
            description = v.get("description", "")
            rows = [
                [self.cb("Искать: " + description, "searchtext")],
                [self.cb("Вернуться к расходу", "standalone")],
            ]
            categories = list(
                self.db.scalars(
                    select(Category).where(Category.parent_id.is_(None)).order_by(Category.name)
                )
            )
            rows.extend(
                [[self.cb(category.name, "searchcat:" + category.id)] for category in categories]
            )
            return message(
                "Найдите план. Отправьте слово из названия, примечания или категории, "
                "либо выберите категорию.",
                rows,
            )
        if step == "plan_category":
            parent = s.owned(self.db, Category, self.owner, self.data["plan_search_parent_id"])
            children = list(
                self.db.scalars(
                    select(Category).where(Category.parent_id == parent.id).order_by(Category.name)
                )
            )
            rows = [
                [self.cb("Вся категория: " + parent.name, "searchall:" + parent.id)],
                *[[self.cb(category.name, "searchcat:" + category.id)] for category in children],
                [self.cb("К списку категорий", "searchagain")],
                [self.cb("Вернуться к расходу", "standalone")],
            ]
            return message("Уточните категорию плана.", rows)
        if step == "plan_results":
            plans = self.matching_plans(
                self.data.get("plan_search_query", ""), self.data.get("plan_search_category_id")
            )
            self.data["plan_search_ids"] = [plan["id"] for plan in plans]
            rows = [
                [
                    self.cb(
                        plan_choice_label(plan),
                        "plan:" + plan["id"],
                    )
                ]
                for plan in plans[:8]
            ]
            rows += [
                [self.cb("Искать другое", "searchagain")],
                [self.cb("Вернуться к расходу", "standalone")],
            ]
            return message(
                "Выберите план для зачисления оплаты:"
                if plans
                else "Планов по этому запросу не найдено.",
                rows,
            )
        if step == "paid_on":
            rows.append([self.cb("Сегодня", "today")])
        if step in ("expected", "agreed", "due_month", "note"):
            rows.append([self.cb("Пока неизвестно" if step != "note" else "Пропустить", "skip")])
        if step == "description" and v.get("description"):
            rows.append([self.cb("Оставить название покупки", "keep")])
        if step in ("category", "subcategory"):
            if step == "category" and self.data["mode"] in ("plan", "edit_plan"):
                prompts["category"] = (
                    "Категория плана необязательна. Она будет подсказкой для новых оплат."
                )
                rows.append([self.cb("Без категории", "nocategory")])
            if step == "category" and self.data["mode"] == "pay_plan":
                prompts["category"] = "Выберите категорию оплаты. Категория плана не изменится."
            if step == "category" and self.data["mode"] == "expense" and v.get("description"):
                rows.extend(self.payment_choices())
                if rows:
                    prompts["category"] = "Выберите план или категорию для нового расхода."
                rows.append([self.cb("Найти план", "findplan")])
            if step == "category" and self.data.get("category_suggestions"):
                suggested = []
                for identifier in self.data["category_suggestions"]:
                    category = self.db.get(Category, identifier)
                    if category:
                        suggested.append(category)
                if suggested:
                    rows.extend(
                        [
                            [
                                self.cb(
                                    "Подходит: " + s.category_view(self.db, category)["path"],
                                    "quickcat:" + category.id,
                                )
                            ]
                            for category in suggested
                        ]
                    )
            parent = self.data.get("parent") if step == "subcategory" else None
            items = list(
                self.db.scalars(
                    select(Category).where(Category.parent_id == parent).order_by(Category.name)
                )
            )
            page = self.data.get("page", 0)
            rows.extend([[self.cb(c.name, "cat:" + c.id)] for c in items[page : page + 12]])
            if page + 12 < len(items):
                rows.append([self.cb("Далее →", f"catpage:{page + 12}")])
            if page:
                rows.append([self.cb("← Назад", f"catpage:{max(0, page - 12)}")])
            if parent:
                rows.append([self.cb("Без подкатегории", "root:" + parent)])
        if step == "confirm":
            cat = (
                s.category_view(self.db, s.owned(self.db, Category, self.owner, v["category_id"]))[
                    "path"
                ]
                if v.get("category_id")
                else "Без категории"
            )
            if self.data["mode"] == "pay_plan":
                plan = s.owned(self.db, Plan, self.owner, self.data["id"])
                if not v.get("category_id"):
                    v["category_id"] = plan.category_id
                    return self.payment_review()
                total = s.plan_amount_minor(plan)
                payment = s.minor(v["amount"])
                after = s.payment_totals(self.db, [plan.id]).get(plan.id, (0,))[0] + payment
                remaining = None if total is None else max(0, total - after)
                text = (
                    f"Записать оплату в план?\n{plan.title}\n{v.get('description', '')}\n"
                    f"План: {rub(s.money(total))}\n"
                    f"Новая оплата: {rub(v['amount'])} · {v['paid_on']}\n"
                    f"Категория оплаты: {cat}\n"
                    f"Будет оплачено: {rub(s.money(after))}"
                )
                text += self.receipt_summary()
                if v.get("note"):
                    text += "\nПримечание: " + v["note"]
                if self.data.get("keep_closed"):
                    return message(
                        text + "\nПлан останется финализированным. Остаток в прогнозе — 0 ₽.",
                        [
                            [self.cb("Зачесть в закрытый план", "planpay:closed")],
                            [self.cb("Изменить категорию", "paycategory")],
                            [self.cb("Отменить ввод", "cancel")],
                        ],
                    )
                text += f"\nОсталось: {rub(s.money(remaining))}"
                rows = [
                    [self.cb("Сохранить оплату", "planpay:open")],
                    [self.cb("Сохранить и финализировать", "planpay:finalize")],
                    [self.cb("Изменить категорию", "paycategory")],
                    [self.cb("Отменить ввод", "cancel")],
                ]
                return message(text, rows)
            if self.data["mode"].endswith("expense"):
                heading = (
                    "Сохранить изменения?"
                    if self.data["mode"] == "edit_expense"
                    else "Сохранить расход?"
                )
                text = f"{heading}\n{v['description']}\nОплачено: {rub(v['amount'])} · {v['paid_on']}\n{cat}\n{v.get('note', '')}"
                text += self.receipt_summary()
                if self.data.get("ai_suggested"):
                    text += "\n\nЧерновик подготовлен с ИИ. Проверьте сумму, дату и категорию."
                if self.data["mode"] == "expense":
                    text += "\n\nВыберите план, создайте новый или распределите расход при входе в журнал."
            else:
                text = f"Сохранить план?\n{v['title']}\n{cat}\nПлан: {rub(v.get('expected'))}\nФактическая цена: {rub(v.get('agreed'))}\nМесяц: {(v.get('due_month') or 'без даты')[:7]}\n{v.get('note', '')}"
            rows = [[self.cb("Подтвердить", "confirm"), self.cb("Отменить", "cancel")]]
            if self.data.get("closed_plan_version"):
                text += "\nПлан финализирован. Для правки я открою его и сразу закрою снова."
                rows = [
                    [self.cb("Исправить и снова закрыть план", "confirm")],
                    [self.cb("Отменить", "cancel")],
                ]
            if self.data["mode"] == "expense":
                rows = self.payment_choices() + [
                    [self.cb("Найти план", "findplan"), self.cb("Создать новый план", "makeplan")],
                    [self.cb("Распределить позже", "confirm"), self.cb("Отменить", "cancel")],
                    [
                        self.cb("Изменить сумму", "change:amount"),
                        self.cb("Изменить дату", "change:paid_on"),
                    ],
                    [
                        self.cb("Изменить описание", "change:description"),
                        self.cb("Изменить категорию", "change:category"),
                    ],
                    [self.cb("Изменить примечание", "change:note")],
                ]
            return message(text, rows)
        rows.append([self.cb("Отменить ввод", "cancel")])
        return message(prompts[step], rows)

    def advance(self, step):
        self.data["step"] = step
        self.data.pop("page", None)
        self.save()
        return self.prompt()

    def category_selected(self, identifier):
        c = s.owned(self.db, Category, self.owner, identifier)
        if self.data["step"] == "category" and c.parent_id is not None:
            raise s.DomainError("Выберите категорию первого уровня.")
        if (
            self.data["step"] == "subcategory"
            and c.id != self.data["parent"]
            and c.parent_id != self.data["parent"]
        ):
            raise s.DomainError("Подкатегория не относится к выбранной категории.")
        if self.data["step"] == "category" and self.db.scalar(
            select(Category.id).where(Category.parent_id == c.id).limit(1)
        ):
            self.data["parent"] = c.id
            return self.advance("subcategory")
        self.data["values"]["category_id"] = c.id
        if self.data["mode"] == "pay_plan":
            return self.advance("confirm")
        if self.data.pop("review_field", False) or self.data.get("quick"):
            return self.next_missing()
        if self.data["mode"].startswith("edit"):
            return self.advance("confirm")
        return self.advance("confirm" if self.data["mode"] == "expense" else "note")

    def input(self, text):
        if not self.data:
            return self.quick_expense(text)
        text = text.strip()
        step, v = self.data["step"], dict(self.data["values"])
        if step == "plan_search":
            return self.show_plan_search_results(text)
        if step in ("amount", "planned_amount", "expected", "agreed"):
            value = None if text in ("-", "неизвестно") and step != "amount" else s.minor(text)
            if step in ("amount", "planned_amount") and not value:
                raise s.DomainError("Сумма должна быть больше нуля.")
            v[step] = s.money(value)
        elif step in ("paid_on", "due_month"):
            v[step] = (
                None
                if step == "due_month" and text in ("-", "без даты")
                else s.parse_date(text, month=step == "due_month").isoformat()
            )
        elif step in ("description", "title", "note"):
            value = "" if step == "note" and text == "-" else text
            if step == "note" and self.data.get("receipts"):
                if self.data.get("review_field"):
                    self.data.pop("note_truncated", None)
                else:
                    value = self.combine_notes(v.get("note"), value)
            if (not value and step != "note") or len(value) > (4000 if step == "note" else 500):
                raise s.DomainError("Слишком длинный или пустой текст.")
            v[step] = value
        else:
            return self.prompt()
        self.data["values"] = v
        if self.data["mode"] == "pay_plan":
            return self.advance("paid_on") if step == "amount" else self.payment_review()
        if self.data.pop("review_field", False) or self.data.get("quick"):
            return self.next_missing()
        if self.data["mode"].startswith("edit"):
            return self.advance("confirm")
        if step == "note" and self.data["mode"] == "expense":
            return self.suggest_category()
        next_step = {
            "amount": "paid_on",
            "paid_on": "description",
            "description": "note",
            "title": "expected",
            "expected": "due_month",
            "due_month": "category",
            "note": "category" if self.data["mode"] == "expense" else "confirm",
        }[step]
        return self.advance(next_step)

    def confirm(self):
        # process_update turns domain errors into replies. Roll back partial writes first.
        with self.db.begin_nested():
            return self.save_confirmed()

    def save_confirmed(self):
        v, mode = self.data["values"], self.data["mode"]
        if mode == "pay_plan":
            item = s.record_plan_payment(
                self.db,
                self.owner,
                self.data["id"],
                s.minor(v["amount"]),
                date.fromisoformat(v["paid_on"]),
                self.data["version"],
                self.data.get("finalize", False),
                v.get("description"),
                v.get("note", ""),
                allow_finalized=self.data.get("keep_closed", False),
                category_id=v.get("category_id"),
            )
            return self.expense_saved(item["expense_id"], item)
        if mode.endswith("expense"):
            data = ExpenseIn.model_validate(v)
            item = (
                self.save_edit(data)
                if mode == "edit_expense"
                else s.add_expense(self.db, self.owner, data)
            )
            plan = None
            if self.data.get("create_plan"):
                plan = s.plan_from_expense(self.db, self.owner, item["id"], item["version"])
            return self.expense_saved(item["id"], plan)
        data = PlanIn.model_validate(v)
        item = (
            s.update_plan(self.db, self.owner, self.data["id"], data, self.data["version"])
            if mode.startswith("edit")
            else s.add_plan(self.db, self.owner, data)
        )
        self.clear()
        return self.show_plan(item["id"])

    def save_edit(self, data):
        identifier, version = self.data["id"], self.data["version"]
        closed_version = self.data.get("closed_plan_version")
        # All three operations share confirm()'s savepoint and the same row locks.
        if closed_version:
            expense = s.locked_expense(self.db, self.owner, identifier, version)
            s.reopen_plan(self.db, self.owner, expense.plan_id, closed_version)
        item = s.update_expense(self.db, self.owner, identifier, data, version)
        if closed_version:
            plan = self.db.get(Plan, item["plan_id"])
            s.finalize_plan(self.db, self.owner, plan.id, plan.version)
        return item

    def expense_saved(self, expense_id, plan):
        for doc in self.data.get("receipts", []):
            s.attach_document(self.db, self.owner, doc, "expense", expense_id)
        expense = s.owned(self.db, Expense, self.owner, expense_id)
        if plan is None and expense.plan_id:
            plan = s.plan_view(self.db, self.db.get(Plan, expense.plan_id))
        heading = "Расход изменён" if self.data["mode"] == "edit_expense" else "Расход записан"
        text = (
            f"{heading}: {rub(s.money(expense.amount_minor))}\n"
            f"{expense.description} · {expense.paid_on:%d.%m.%Y}"
        )
        if self.data.get("receipts"):
            text += f"\nПрикреплено файлов: {len(self.data['receipts'])}"
        rows = [[button("Изменить расход", "ve:" + expense_id)]]
        if plan:
            text += f"\nПлан: {plan['title']}"
            actions = [button("Открыть план", "vp:" + plan["id"])]
            if plan["payment_status"] == "finalized":
                text += "\nПлан финализирован."
            else:
                text += f"\nОсталось: {rub(plan['remaining_amount'])}"
                actions.append(button("Внести сумму", "payp:" + plan["id"]))
            rows.append(actions)
        else:
            text += "\nОжидает распределения."
        self.clear()
        return message(text, rows)

    def edit_last(self):
        identifier = self.db.scalar(
            select(Expense.id)
            .where(Expense.deleted.is_(False))
            .order_by(Expense.created_at.desc(), Expense.id.desc())
            .limit(1)
        )
        if identifier is None:
            return message("Расходов пока нет. /expense — записать расход.")
        return self.show_expense(identifier)

    def show_expense(self, identifier):
        item = s.expense_view(self.db, s.owned(self.db, Expense, self.owner, identifier))
        plan = self.db.get(Plan, item["plan_id"]) if item["plan_id"] else None
        if plan:
            item["plan_title"] = plan.title
        if item["deleted"]:
            rows = [[button("Восстановить", f"restoree:{identifier}:{item['version']}")]]
        elif plan and plan.archived:
            return message(
                expense_card(item) + "\nДля правки сначала восстановите план из архива.",
                [[button("Открыть план", "vp:" + plan.id)]],
            )
        else:
            amounts = [button("Оплачено", "ed:amount:" + identifier)]
            if not plan:
                amounts.insert(0, button("План", "ed:planned_amount:" + identifier))
            rows = [
                amounts,
                [
                    button("Дата", "ed:paid_on:" + identifier),
                    button("Описание", "ed:description:" + identifier),
                ],
                [
                    button("Примечание", "ed:note:" + identifier),
                    button("Категория", "ed:category:" + identifier),
                ],
            ]
            if not plan or not plan.finalized:
                rows.append([button("Удалить", f"askdele:{identifier}:{item['version']}")])
        return message(expense_card(item), rows)

    def show_plan(self, identifier):
        item = s.plan_view(self.db, s.owned(self.db, Plan, self.owner, identifier))
        if item["archived"]:
            rows = [[button("Восстановить", f"restorep:{identifier}:{item['version']}")]]
        else:
            payment_actions = []
            if item["payment_status"] != "finalized":
                payment_actions = [
                    button("Внести сумму", "payp:" + identifier),
                ]
            rows = [
                [
                    button("Плановая сумма", "ep:expected:" + identifier),
                    button("Фактическая цена", "ep:agreed:" + identifier),
                ],
                [
                    button("Месяц расхода", "ep:due_month:" + identifier),
                    button("Название", "ep:title:" + identifier),
                ],
                [
                    button("Примечание", "ep:note:" + identifier),
                    button("Категория плана", "ep:category:" + identifier),
                ],
                [
                    button("В архив", f"askarch:{identifier}:{item['version']}"),
                ],
            ]
            if payment_actions:
                rows.insert(0, payment_actions)
        payments = s.list_expenses(self.db, self.owner, plan_id=identifier, limit=None)
        history = "".join(
            f"\n{e['paid_on']} · {rub(e['amount'])} · {e['category']} · {e['description']} · файлов {e['document_count']}"
            for e in payments
        )
        return message(plan_card(item) + history, rows)

    def start_plan_payment(self, identifier):
        plan = s.owned(self.db, Plan, self.owner, identifier)
        if plan.archived or plan.finalized:
            raise s.DomainError("Этот план уже закрыт.")
        self.data = {
            "mode": "pay_plan",
            "step": "amount",
            "values": {"category_id": plan.category_id},
            "id": identifier,
            "version": plan.version,
        }
        self.save()
        return self.prompt()

    def edit(self, kind, field, identifier):
        closed_version = None
        if kind == "ed":
            allowed = {"amount", "planned_amount", "paid_on", "description", "note", "category"}
            item = s.expense_view(self.db, s.owned(self.db, Expense, self.owner, identifier))
            if item["deleted"]:
                return self.show_expense(identifier)
            if item["plan_id"]:
                plan = self.db.get(Plan, item["plan_id"])
                if plan.archived:
                    return self.show_expense(identifier)
                if plan.finalized:
                    closed_version = plan.version
            values = {
                k: item[k]
                for k in (
                    "amount",
                    "planned_amount",
                    "paid_on",
                    "description",
                    "note",
                    "category_id",
                )
            }
            mode = "edit_expense"
        else:
            allowed = {"expected", "agreed", "due_month", "title", "note", "category"}
            item = s.plan_view(self.db, s.owned(self.db, Plan, self.owner, identifier))
            values = {
                k: item[k]
                for k in ("expected", "agreed", "due_month", "title", "note", "category_id")
            }
            mode = "edit_plan"
        if field not in allowed:
            raise s.DomainError("Неизвестное поле.")
        self.data = {
            "mode": mode,
            "step": field,
            "values": values,
            "id": identifier,
            "version": item["version"],
        }
        if closed_version:
            self.data["closed_plan_version"] = closed_version
        self.save()
        return self.prompt()

    def listing(self, kind, offset=0):
        is_expense = kind in ("expenses", "deleted")
        items = (
            s.list_expenses(self.db, self.owner, offset, 9, kind == "deleted")
            if is_expense
            else s.list_plans(self.db, self.owner, offset, 9, kind == "archive")
        )
        rows = [
            [
                button(
                    (
                        i["description"][:35] + " · " + rub(i["amount"])
                        if is_expense
                        else plan_choice_label(i)
                    ),
                    ("ve:" if is_expense else "vp:") + i["id"],
                )
            ]
            for i in items[:8]
        ]
        if len(items) > 8:
            rows.append([button("Далее →", f"list:{kind}:{offset + 8}")])
        if offset:
            rows.append([button("← Назад", f"list:{kind}:{max(0, offset - 8)}")])
        return message("Выберите запись:" if items else "Здесь пока нет записей.", rows)

    def report(self, start, end):
        result = s.summary(self.db, self.owner, start, end)
        lines = ["Расходы по месяцам · ₽"]
        for m in result["months"]:
            lines.append(
                f"\n{m['month'][:7]}\nФакт: {rub(m['actual'])}\nБудущий план: {rub(m['planned_remaining'])}\nИзвестный итог: {rub(m['known_total'])}"
                + (f"\nБез оценки: {m['unpriced']}" if m["unpriced"] else "")
                + ("\n⚠ Плановая дата уже прошла" if m["overdue_plan"] else "")
            )
        lines.append(
            f"\nБез даты: {rub(result['undated_remaining'])}; без даты и оценки: {result['undated_unpriced']}.\nПокупки без оценки не включены в итог."
        )
        return message("\n".join(lines))

    def command(self, text):
        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1] if len(parts) == 2 else ""
        if cmd in ("/start", "/help"):
            self.ensure_categories()
            if self.data:
                return self.prompt()
            return self.home()
        if cmd == "/cancel":
            self.clear()
            return message("Ввод отменён. /start — меню.")
        if cmd in ("/edit_last", "/edit"):
            return self.edit_last()
        if cmd in ("/expense", "/plan"):
            self.ensure_categories()
            if cmd == "/expense" and arg:
                return self.quick_expense(arg)
            return self.start(cmd[1:])
        if cmd in ("/expenses", "/plans", "/deleted", "/archive"):
            return self.listing(cmd[1:])
        if cmd in ("/month", "/forecast"):
            start = s.parse_date(arg, month=True) if arg else s.today().replace(day=1)
            end = max(start, date(2027, 8, 1)) if cmd == "/forecast" else start
            return self.report(start, end)
        if cmd == "/undated":
            plans = s.list_plans(self.db, self.owner, limit=10000)
            names = [
                p["title"] + " · " + rub(p["agreed"] or p["expected"])
                for p in plans
                if not p["due_month"] and p["payment_status"] in ("partial", "planned")
            ]
            return message(
                "Без даты:\n" + "\n".join(names) if names else "Все открытые планы имеют дату."
            )
        if cmd == "/categories":
            return message(
                "Категории:\n" + "\n".join(c["path"] for c in s.categories(self.db, self.owner))
            )
        return self.home()

    def callback(self, payload):
        parts = payload.split(":")
        if parts[0] == "d":
            if not self.data or len(parts) < 3 or parts[1] != self.data.get("nonce"):
                return message(
                    "Эта кнопка уже неактуальна. Продолжите текущий ввод или откройте /start."
                )
            action, step = parts[2], self.data["step"]
            if action == "cancel":
                self.clear()
                return message("Ввод отменён.")
            if action == "confirm" and step == "confirm":
                return self.confirm()
            if action == "paycategory" and step == "confirm" and self.data["mode"] == "pay_plan":
                return self.advance("category")
            if (
                action == "nocategory"
                and step == "category"
                and self.data["mode"] in ("plan", "edit_plan")
            ):
                self.data["values"]["category_id"] = None
                return self.advance("note" if self.data["mode"] == "plan" else "confirm")
            if action == "planpay" and step == "confirm" and self.data["mode"] == "pay_plan":
                self.data["finalize"] = parts[3] == "finalize"
                return self.confirm()
            if self.data["mode"] == "expense" and step in ("category", "confirm"):
                if action == "suggest":
                    return self.select_payment_plan(parts[3])
                if action == "makeplan" and step == "confirm":
                    self.data["create_plan"] = True
                    return self.confirm()
                if action == "findplan":
                    return self.start_plan_search()
            if action == "searchtext" and step == "plan_search":
                return self.show_plan_search_results(self.data["values"].get("description", ""))
            if action == "searchcat" and step in ("plan_search", "plan_category"):
                category = s.owned(self.db, Category, self.owner, parts[3])
                has_children = self.db.scalar(
                    select(Category.id).where(Category.parent_id == category.id).limit(1)
                )
                if has_children:
                    self.data["plan_search_parent_id"] = category.id
                    return self.advance("plan_category")
                return self.show_plan_search_results(category_id=category.id)
            if action == "searchall" and step == "plan_category":
                return self.show_plan_search_results(category_id=parts[3])
            if action == "searchagain" and step in ("plan_category", "plan_results"):
                return self.start_plan_search()
            if action == "standalone" and step in ("plan_search", "plan_category", "plan_results"):
                return self.next_missing()
            if action == "change" and step == "confirm" and self.data["mode"].endswith("expense"):
                field = parts[3]
                if field in ("amount", "paid_on", "description", "category", "note"):
                    self.data["review_field"] = True
                    self.data.pop("parent", None)
                    return self.advance(field)
            if action == "plan" and step == "plan_results":
                return self.start_searched_plan_payment(parts[3])
            if action == "today" and step == "paid_on":
                return self.input("сегодня")
            if action == "skip" and step in ("expected", "agreed", "due_month", "note"):
                return self.input("-")
            if action == "keep" and step == "description":
                return self.input(self.data["values"]["description"])
            if action in ("cat", "root") and step in ("category", "subcategory"):
                return self.category_selected(parts[3])
            if action == "quickcat" and step == "category":
                category = s.owned(self.db, Category, self.owner, parts[3])
                self.data["values"]["category_id"] = category.id
                if self.data["mode"] == "pay_plan":
                    return self.advance("confirm")
                return self.next_missing()
            if action == "catpage" and step in ("category", "subcategory"):
                self.data["page"] = max(0, int(parts[3]))
                self.save()
                return self.prompt()
            return self.prompt()
        if parts[0] == "new" and parts[1] in ("expense", "plan"):
            self.ensure_categories()
            return self.start(parts[1])
        if parts[0] == "edit_last":
            return self.edit_last()
        if parts[0] == "ve":
            return self.show_expense(parts[1])
        if parts[0] == "vp":
            return self.show_plan(parts[1])
        if parts[0] == "payp":
            return self.start_plan_payment(parts[1])
        if parts[0] in ("ed", "ep"):
            return self.edit(*parts)
        if parts[0] == "list" and parts[1] in ("expenses", "plans", "deleted", "archive"):
            return self.listing(parts[1], max(0, int(parts[2])))
        if parts[0] in ("month", "forecast"):
            return self.command("/" + parts[0])
        if parts[0] in ("askdele", "askarch"):
            action = "dele" if parts[0] == "askdele" else "arch"
            text = (
                "Удалить расход? Его можно восстановить."
                if action == "dele"
                else "Убрать план из прогноза?"
            )
            return message(
                text,
                [
                    [
                        button("Подтвердить", f"{action}:{parts[1]}:{parts[2]}"),
                        button("Назад", ("ve:" if action == "dele" else "vp:") + parts[1]),
                    ]
                ],
            )
        if parts[0] in ("dele", "restoree"):
            item = s.toggle_expense(
                self.db, self.owner, parts[1], int(parts[2]), parts[0] == "dele"
            )
            return self.show_expense(item["id"])
        if parts[0] in ("arch", "restorep"):
            item = s.toggle_plan(self.db, self.owner, parts[1], int(parts[2]), parts[0] == "arch")
            return self.show_plan(item["id"])
        return self.home()


def process_update(db, allowed_ids, update, ai=None):
    callback = update.get("callback_query")
    msg = callback.get("message", {}) if callback else update.get("message", {})
    actor = callback.get("from", {}) if callback else msg.get("from", {})
    telegram_user_id = actor.get("id")
    chat = msg.get("chat", {})
    if (
        telegram_user_id not in allowed_ids
        or chat.get("type") != "private"
        or chat.get("id") != telegram_user_id
    ):
        return {"messages": []}
    if not isinstance(update.get("update_id"), int):
        raise s.DomainError("Отсутствует update_id.")

    def run():
        conversation = Conversation(db, APP_SCOPE, ai=ai, chat_id=telegram_user_id)
        try:
            forwarded = bool(msg.get("forward_origin") or msg.get("forward_from"))
            payment = conversation.data.get("mode") in ("expense", "pay_plan")
            if callback:
                reply = conversation.callback(callback.get("data", ""))
            elif text := msg.get("text", ""):
                if forwarded and (payment or not conversation.data):
                    conversation.collect_receipt(note=text)
                    if conversation.pending_receipts or conversation.data.get("receipts"):
                        reply = message("Добавила комментарий к файлам.")
                    else:
                        reply = message(
                            "Перешлите файлы в течение минуты, чтобы добавить к ним комментарий."
                        )
                elif forwarded:
                    reply = conversation.prompt()
                else:
                    reply = (
                        conversation.command(text)
                        if text.startswith("/")
                        else conversation.input(text)
                    )
            elif msg.get("document") or msg.get("photo"):
                receipt = msg.get("stored_document_id")
                if not receipt or (conversation.data and not payment):
                    return {"chat_id": telegram_user_id, "messages": [], "callback_query_id": None}
                caption = (msg.get("caption") or "").strip()
                # A contractor's caption may start with a quantity or invoice number.
                quick = (
                    not forwarded
                    and not payment
                    and extract_leading_payment(caption, s.today())["is_expense"]
                )
                first = not conversation.pending_receipts and not conversation.data.get("receipts")
                conversation.collect_receipt(receipt, "" if quick else caption)
                if quick:
                    reply = conversation.quick_expense(caption)
                elif not first:
                    conversation.attach_pending_receipts()
                    return {
                        "chat_id": telegram_user_id,
                        "messages": [],
                        "callback_query_id": None,
                        "receipt_handled": True,
                    }
                elif payment:
                    conversation.attach_pending_receipts()
                    reply = conversation.prompt()
                    reply["text"] = "Файл прикрепится при сохранении оплаты.\n" + reply["text"]
                else:
                    reply = message(
                        "Файл сохранён. В течение 10 минут отправьте сумму и описание оплаты. "
                        "Прикреплю все файлы и добавлю подписи в примечание. "
                        "/cancel — оставить файлы во входящих."
                    )
            else:
                reply = message("Поддерживаются текст, PDF, изображения, DOCX и XLSX.")
            attached = conversation.attach_pending_receipts()
            if attached:
                prefix = (
                    "Чек прикрепится при сохранении оплаты."
                    if attached == 1
                    else f"К оплате будет прикреплено файлов: {attached}."
                )
                reply["text"] = prefix + "\n" + reply["text"]
        except (s.DomainError, ValidationError) as error:
            text = (
                str(error)
                if isinstance(error, s.DomainError)
                else "Проверьте сумму, дату и обязательные поля."
            )
            reply = message(text + "\n/cancel — отменить ввод.")
        except (IndexError, ValueError):
            reply = message("Не удалось прочитать команду. /start — меню.")
        # Telegram text limit is 4096; preserve keyboard on the last chunk.
        text = reply["text"]
        messages = [message(text[i : i + 3800]) for i in range(0, len(text), 3800)]
        if reply.get("reply_markup"):
            messages[-1]["reply_markup"] = reply["reply_markup"]
        return {
            "chat_id": telegram_user_id,
            "messages": messages,
            "callback_query_id": callback.get("id") if callback else None,
        }

    return s.once(db, APP_SCOPE, f"tg:{update['update_id']}", update, run)
