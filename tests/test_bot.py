from conftest import make_expense, make_plan, post
from fastapi.testclient import TestClient

from flat_expense.api import create_app


class Chat:
    def __init__(self, client, headers):
        self.client, self.headers, self.sequence = client, headers, 1000

    def send(self, text=None, callback=None, actor=111, group=False):
        self.sequence += 1
        msg = {
            "message_id": self.sequence,
            "date": 1,
            "from": {"id": actor},
            "chat": {"id": -1 if group else actor, "type": "group" if group else "private"},
        }
        update = {"update_id": self.sequence}
        if callback:
            update["callback_query"] = {
                "id": str(self.sequence),
                "from": {"id": actor},
                "message": msg,
                "data": callback,
            }
        else:
            update["message"] = {**msg, "text": text}
        response = self.client.post("/internal/telegram/update", headers=self.headers, json=update)
        assert response.status_code == 200, response.text
        self.last_update, self.last = update, response.json()
        return self.last

    def click(self, label):
        buttons = [
            b
            for m in self.last["messages"]
            for row in m.get("reply_markup", {}).get("inline_keyboard", [])
            for b in row
        ]
        target = next(b for b in buttons if b["text"] == label)
        return self.send(callback=target["callback_data"])


def test_full_expense_wizard_restarts_and_replay(client, headers, sessions, config):
    chat = Chat(client, headers)
    chat.send("/expense")
    chat.send("3 731,15")
    chat.send("31.05.2027")
    chat.send("Шпаклёвка")
    chat.click("Пропустить")
    chat.click("Ремонт")
    chat.click("Черновые материалы")
    # A new API instance reads the existing draft from the database.
    with TestClient(create_app(config, sessions)) as restarted:
        chat.client = restarted
        confirm = chat.last["messages"][0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        saved = chat.click("Распределить позже")
        assert "Расход записан: 3 731,15 ₽" in saved["messages"][0]["text"]
        assert "Ожидает распределения" in saved["messages"][0]["text"]
        duplicate = restarted.post(
            "/internal/telegram/update", headers=headers, json=chat.last_update
        )
        assert duplicate.json() == saved
        chat.send(callback=confirm)
        assert "неактуальна" in chat.last["messages"][0]["text"]
        expenses = restarted.get("/v1/expenses", headers=headers).json()
        assert len(expenses) == 1
        assert expenses[0]["amount"] == "3731.15" and expenses[0]["paid_on"] == "2027-05-31"
        assert expenses[0]["planned_amount"] == "3731.15"
        assert expenses[0]["needs_review"] is True


def test_edit_last_uses_creation_order_and_keeps_the_selected_expense(client, headers, category):
    chat = Chat(client, headers)
    assert "Расходов пока нет" in chat.send("/edit_last")["messages"][0]["text"]
    make_expense(client, headers, category, paid_on="2027-06-01")
    target = make_expense(
        client, headers, category, "older", paid_on="2026-03-01", description="Краска"
    )
    assert "Краска" in chat.send("/edit_last")["messages"][0]["text"]
    other = make_expense(client, headers, category, "other", description="Кисти")
    chat.click("Оплачено")
    preview = chat.send("421,50")
    assert "Сохранить изменения?" in preview["messages"][0]["text"]
    saved = chat.click("Подтвердить")
    assert "Расход изменён: 421,50 ₽" in saved["messages"][0]["text"]
    assert "Краска" in chat.click("Изменить расход")["messages"][0]["text"]
    expenses = client.get("/v1/expenses", headers=headers).json()
    assert len(expenses) == 3
    assert [e["id"] for e in expenses if e["amount"] == "421.50"] == [target["id"]]
    post(client, headers, f"/v1/expenses/{other['id']}/delete", "remove", {"version": 1})
    assert "Краска" in chat.send("/edit_last")["messages"][0]["text"]


def test_plan_and_expense_creation_are_independent(client, headers, category):
    chat = Chat(client, headers)
    chat.send("/plan")
    chat.send("Двери")
    chat.send("280000")
    chat.send("06.2027")
    chat.click("Ремонт")
    chat.click("Работы")
    chat.click("Пропустить")
    chat.click("Подтвердить")
    chat.send("/expense")
    chat.send("100000")
    chat.send("15.05.2027")
    chat.send("Аванс за двери")
    chat.click("Пропустить")
    chat.click("Ремонт")
    chat.click("Работы")
    chat.click("Распределить позже")
    plans = client.get("/v1/plans", headers=headers).json()
    expenses = client.get("/v1/expenses", headers=headers).json()
    assert plans[0]["expected"] == "280000.00"
    assert expenses[0]["amount"] == "100000.00"
    assert expenses[0]["needs_review"] is True


def test_bot_plan_without_category_requires_payment_choice(client, headers, category):
    chat = Chat(client, headers)
    for text in ["/plan", "Двери", "1500", "06.2027"]:
        chat.send(text)
    chat.click("Без категории")
    chat.click("Пропустить")
    chat.click("Подтвердить")
    chat.send("500 аванс за двери")
    reply = chat.click("Двери · 2027-06 · Без категории · 1 500,00 ₽")
    assert "Выберите категорию оплаты" in reply["messages"][0]["text"]
    chat.click("Ремонт")
    chat.click("Работы")
    chat.click("Сохранить оплату")
    assert client.get("/v1/plans", headers=headers).json()[0]["category_id"] is None
    assert client.get("/v1/expenses", headers=headers).json()[0]["category_id"] == category["id"]


def test_bot_keeps_or_revises_payment_category_independently(client, headers, category):
    delivery = client.post("/v1/categories", headers=headers, json={"name": "Доставка"}).json()
    plan = make_plan(client, headers, category, expected="2500")
    chat = Chat(client, headers)
    choices = chat.send("300 доставка за двери")
    assert "Подходит: Доставка" in str(choices)
    chat.click("Подходит: Доставка")
    preview = chat.click("Двери · 2027-06 · Ремонт → Работы · 2 500,00 ₽")
    assert "Категория оплаты: Доставка" in preview["messages"][0]["text"]
    chat.click("Сохранить оплату")
    chat.click("Внести сумму")
    chat.send("100")
    preview = chat.click("Сегодня")
    assert "Категория оплаты: Ремонт → Работы" in preview["messages"][0]["text"]
    chat.click("Изменить категорию")
    chat.click("Доставка")
    chat.click("Сохранить оплату")
    path = "/v1/plans/" + plan["id"]
    assert client.get(path, headers=headers).json()["category_id"] == category["id"]
    assert [e["category_id"] for e in client.get(path + "/expenses", headers=headers).json()] == [
        delivery["id"]
    ] * 2


def test_expense_can_find_plan_by_word_and_record_payment(client, headers, category):
    plan = make_plan(client, headers, category, expected="2500")
    chat = Chat(client, headers)
    chat.send("/expense")
    chat.send("1000")
    chat.click("Сегодня")
    chat.send("Аванс за двери")
    chat.click("Пропустить")
    chat.click("Ремонт")
    chat.click("Работы")
    chat.click("Найти план")
    chat.send("двери")
    chat.click("Двери · 2027-06 · Ремонт → Работы · 2 500,00 ₽")
    assert "Записать оплату в план?" in chat.last["messages"][0]["text"]
    chat.click("Сохранить оплату")
    saved = client.get("/v1/plans/" + plan["id"], headers=headers).json()
    assert saved["paid_amount"] == "1000.00"
    assert client.get("/v1/expenses", headers=headers).json()[0]["plan_id"] == plan["id"]


def test_expense_can_find_plan_by_category(client, headers, category):
    plan = make_plan(client, headers, category, title="Малярные работы", expected="5000")
    chat = Chat(client, headers)
    chat.send("/expense")
    chat.send("800")
    chat.click("Сегодня")
    chat.send("Оплата мастеру")
    chat.click("Пропустить")
    chat.click("Ремонт")
    chat.click("Работы")
    chat.click("Найти план")
    chat.click("Ремонт")
    chat.click("Вся категория: Ремонт")
    chat.click("Малярные работы · 2027-06 · Ремонт → Работы · 5 000,00 ₽")
    chat.click("Сохранить оплату")
    saved = client.get("/v1/plans/" + plan["id"], headers=headers).json()
    assert saved["paid_amount"] == "800.00"


def test_bot_rejects_other_users_groups_and_stale_category(client, headers):
    chat = Chat(client, headers)
    assert chat.send("/start", actor=333)["messages"] == []
    assert chat.send("/start", group=True)["messages"] == []
    chat.send("/expense")
    chat.send("1.001")
    assert "двух знаков" in chat.last["messages"][0]["text"]
    chat.send("100")
    chat.click("Сегодня")
    chat.send("Расход")
    chat.click("Пропустить")
    stale = chat.last["messages"][0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    chat.click("Ремонт")
    chat.send(callback=stale)
    assert "неактуальна" in chat.last["messages"][0]["text"]


def test_unknown_plan_can_be_priced_and_moved(client, headers, category):
    p = make_plan(client, headers, category, expected=None, due_month=None)
    chat = Chat(client, headers)
    chat.send(callback="vp:" + p["id"])
    chat.click("Фактическая цена")
    chat.send("1000")
    chat.click("Подтвердить")
    chat.click("Месяц расхода")
    chat.send("07.2027")
    chat.click("Подтвердить")
    saved = client.get("/v1/plans/" + p["id"], headers=headers).json()
    assert saved["agreed"] == "1000.00" and saved["due_month"] == "2027-07-01"


def test_telegram_relay_uses_https_for_methods_and_files():
    import pytest
    from aiogram.client.telegram import TelegramAPIServer
    from pydantic import ValidationError

    from flat_expense.config import Settings

    fields = {
        "api_token": "test-only-api-token-with-more-than-32-characters",
        "allowed_telegram_user_ids": "111",
    }
    config = Settings(**fields, telegram_api_root="https://relay.example.org:9443/")
    server = TelegramAPIServer.from_base(config.telegram_api_root)
    assert (
        server.api_url("fake-token", "getMe")
        == "https://relay.example.org:9443/botfake-token/getMe"
    )
    assert (
        server.file_url("fake-token", "documents/file.pdf")
        == "https://relay.example.org:9443/file/botfake-token/documents/file.pdf"
    )
    for value in (
        "http://relay.example.org",
        "https://user:password@relay.example.org",
        "https://relay.example.org/extra",
        "https://relay.example.org?token=value",
        "https://relay.example.org#fragment",
        "https://relay.example.org:0",
        "https://relay.example.org:99999",
        "",
    ):
        with pytest.raises(ValidationError):
            Settings(**fields, telegram_api_root=value)


def test_receipt_plan_suggestion_and_replay_stay_in_same_chat(client, headers, category):
    plan = make_plan(client, headers, category, expected="3000")
    doc = client.post(
        "/internal/telegram/documents",
        params={"filename": "receipt.pdf"},
        headers={**headers, "Content-Type": "application/pdf", "Idempotency-Key": "receipt"},
        content=b"%PDF-1.4 receipt",
    ).json()
    chat = Chat(client, headers)
    update = {
        "update_id": 999,
        "message": {
            "from": {"id": 111},
            "chat": {"id": 111, "type": "private"},
            "document": {"file_id": "receipt"},
            "stored_document_id": doc["id"],
            "caption": "1000 Аванс за двери",
        },
    }
    first = client.post("/internal/telegram/update", headers=headers, json=update).json()
    assert "Чек прикрепится" in first["messages"][0]["text"]
    assert client.post("/internal/telegram/update", headers=headers, json=update).json() == first
    chat.send("500 плитка", actor=222)
    chat.send("/start")
    chat.click("Двери · 2027-06 · Ремонт → Работы · 3 000,00 ₽")
    saved = chat.click("Сохранить оплату")
    assert "Расход записан: 1 000,00 ₽" in saved["messages"][0]["text"]
    assert "Прикреплено файлов: 1" in saved["messages"][0]["text"]
    assert "План: Двери" in saved["messages"][0]["text"]
    assert (
        client.post("/internal/telegram/update", headers=headers, json=chat.last_update).json()
        == saved
    )
    payments = client.get("/v1/plans/" + plan["id"] + "/expenses", headers=headers).json()
    assert len(payments) == 1 and payments[0]["description"] == "Аванс за двери"
    assert payments[0]["amount"] == "1000.00" and payments[0]["document_count"] == 1
    assert client.get("/v1/documents/inbox", headers=headers).json() == []


def test_bot_assigns_to_finalized_suggestion_without_reopening(client, headers, category):
    plan = make_plan(client, headers, category)
    path = "/v1/plans/" + plan["id"]
    post(client, headers, path + "/finalize", "finish", {"version": 1})
    chat = Chat(client, headers)
    chat.send("500 аванс за двери")
    preview = chat.click("Двери · 2027-06 · Ремонт → Работы · Финализировано")
    assert "останется финализированным" in preview["messages"][0]["text"]
    assert not client.get(path + "/expenses", headers=headers).json()
    reply = chat.click("Зачесть в закрытый план")
    assert "Расход записан: 500,00 ₽" in reply["messages"][0]["text"]
    saved = client.get(path, headers=headers).json()
    assert saved["payment_status"] == "finalized"
    assert saved["paid_amount"] == "500.00" and saved["remaining_amount"] == "0.00"
    chat.click("Изменить расход")
    chat.click("Оплачено")
    chat.send("600")
    chat.click("Отменить")
    assert client.get(path, headers=headers).json() == saved
    chat.send("/edit_last")
    chat.click("Оплачено")
    chat.send("550")
    result = chat.click("Исправить и снова закрыть план")
    assert "Расход изменён: 550,00 ₽" in result["messages"][0]["text"]
    updated = client.get(path, headers=headers).json()
    assert updated["payment_status"] == "finalized"
    assert updated["paid_amount"] == "550.00" and updated["remaining_amount"] == "0.00"
    assert updated["payment_count"] == 1


def test_stale_edit_does_not_close_a_reopened_plan(client, headers, category):
    plan = make_plan(client, headers, category)
    path = "/v1/plans/" + plan["id"]
    closed = post(
        client,
        headers,
        path + "/payment",
        "pay",
        {"version": 1, "paid_on": "2026-04-01", "amount": "500", "finalize": True},
    ).json()
    chat = Chat(client, headers)
    chat.send("/edit_last")
    chat.click("Оплачено")
    chat.send("600")
    reopened = post(
        client, headers, path + "/reopen", "reopen", {"version": closed["version"]}
    ).json()
    reply = chat.click("Исправить и снова закрыть план")
    assert "уже изменён" in reply["messages"][0]["text"]
    assert client.get(path, headers=headers).json() == reopened


def test_new_plan_from_bot_is_linked_and_paid(client, headers, category):
    chat = Chat(client, headers)
    chat.send("1500 вывоз мусора")
    chat.click("Ремонт")
    chat.click("Работы")
    reply = chat.click("Создать новый план")
    assert "Расход записан: 1 500,00 ₽" in reply["messages"][0]["text"]
    assert "План: вывоз мусора" in reply["messages"][0]["text"]
    (plan,) = client.get("/v1/plans", headers=headers).json()
    (payment,) = client.get("/v1/expenses", headers=headers).json()
    assert payment["plan_id"] == plan["id"]
    assert plan["payment_status"] == "paid" and plan["paid_amount"] == "1500.00"
