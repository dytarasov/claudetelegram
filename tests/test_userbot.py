"""Юзербот без сети: разбор ввода, хранилище, журнал действий, инструменты.

Самое важное здесь — не парсеры, а граница «читаю сам / пишу по кнопке».
Тесты ниже проверяют, что предложение отправки ничего не отправляет, что
одобрение исполняет действие ровно один раз даже при двойном нажатии, и что
у MCP-инструментов нет пути к отправке в обход подтверждения.
"""
from __future__ import annotations

import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.domain.models import UserbotAction
from app.infrastructure.userbot import (Credentials, SessionStore, UserbotNotReady,
                                        parse_api, parse_code, parse_phone, parse_ref)
from app.services.userbot import UserbotService, confirmation_text, decided_text
from app.settings import Settings
from app.userbot_mcp import TOOLS, UserbotTools, _fit


# --- разбор ввода -------------------------------------------------------- #
@pytest.mark.parametrize("raw, code", [
    ("1 2 3 4 5", "12345"), ("12-345", "12345"), ("12345", "12345"),
    ("1.2.3.4.5.6", "123456"), ("abc", None), ("1 2 3", None), ("1234567", None),
])
def test_code_is_read_with_any_separators(raw, code):
    assert parse_code(raw) == code


def test_api_pair():
    assert parse_api("12345678 0123456789ABCDEF0123456789abcdef") == \
        (12345678, "0123456789abcdef0123456789abcdef")
    assert parse_api("12345678, 0123456789abcdef0123456789abcdef")[0] == 12345678
    # Перепутанный порядок и неполный hash не проходят: ошибка тут дешевле,
    # чем невнятный отказ Telegram на подключении.
    assert parse_api("0123456789abcdef0123456789abcdef 12345678") is None
    assert parse_api("12345678 0123456789abcdef") is None


@pytest.mark.parametrize("raw, phone", [
    ("+66 81 234-5678", "+66812345678"), ("+7 (916) 123-45-67", "+79161234567"),
    ("79161234567", "+79161234567"), ("081 234 5678", None), ("12345", None),
])
def test_phone_needs_country_code(raw, phone):
    assert parse_phone(raw) == phone


def test_refs_of_every_kind():
    assert parse_ref("@phuket_ru").username == "phuket_ru"
    assert parse_ref("https://t.me/phuket_ru").username == "phuket_ru"
    post = parse_ref("t.me/phuket_ru/12345")
    assert (post.username, post.message_id) == ("phuket_ru", 12345)
    assert parse_ref("https://t.me/+AbCdEf123").invite == "AbCdEf123"
    assert parse_ref("https://t.me/joinchat/AbCdEf123").invite == "AbCdEf123"
    private = parse_ref("https://t.me/c/1234567890/77")
    assert (private.peer_id, private.message_id) == (-1001234567890, 77)
    assert parse_ref("-1001234567890").peer_id == -1001234567890
    assert parse_ref("me").me and parse_ref("Избранное").me


def test_bare_word_is_a_title_not_a_username():
    """«Пхукет» без @ — это название чата, а не ник: иначе поиск ушёл бы не туда."""
    ref = parse_ref("Russians Phuket")
    assert ref.kind == "title" and ref.title == "Russians Phuket"
    assert parse_ref("phuketchat").kind == "title"


def test_empty_ref_is_an_error():
    with pytest.raises(ValueError):
        parse_ref("   ")


# --- хранилище ----------------------------------------------------------- #
def test_store_roundtrip_and_permissions(tmp_path: Path):
    store = SessionStore(tmp_path / "secrets" / "userbot.json")
    assert store.load() is None
    store.save(Credentials(api_id=1, api_hash="h" * 32, session="S", user_id=5,
                           username="assistant_account", name="Sassy"))
    creds = store.load()
    assert creds.ready and creds.label == "@assistant_account"
    # Файл — 600, каталог — 700: доступ к аккаунту никому, кроме владельца.
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert store.clear() and store.load() is None
    assert not store.clear()


def test_credentials_without_session_are_not_ready():
    assert not Credentials(api_id=1, api_hash="x" * 32).ready


def test_broken_file_reads_as_absent(tmp_path: Path):
    path = tmp_path / "userbot.json"
    path.write_text("{not json")
    assert SessionStore(path).load() is None


# --- заглушки ------------------------------------------------------------ #
class FakeClient:
    """Userbot без сети. Считает, сколько раз реально отправлял."""

    def __init__(self, ready: bool = True, joined: bool = False) -> None:
        self.sent: list[tuple[str, str, int | None]] = []
        self.joined_chats: list[str] = []
        self.closed = 0
        self._ready = ready
        self._joined = joined

    def credentials(self):
        return Credentials(api_id=1, api_hash="h" * 32, session="S" if self._ready else "",
                           username="assistant_account")

    async def preview(self, chat):
        if chat == "@nobody":
            raise ValueError("такого ника в Telegram нет")
        return {"title": "Phuket RU", "username": "@phuket_ru", "joined": self._joined}

    async def send(self, chat, text, reply_to=None):
        self.sent.append((chat, text, reply_to))
        return {"id": 99, "link": "https://t.me/phuket_ru/99"}

    async def join(self, chat):
        self.joined_chats.append(chat)
        return {"joined": True}

    async def me(self):
        if not self._ready:
            raise UserbotNotReady("в аккаунт ещё не вошли")
        return {"id": 5, "username": "@assistant_account", "name": "Sassy"}

    async def close(self):
        self.closed += 1

    async def read(self, chat, limit=30, **kw):
        return {"chat": {"title": chat}, "messages": [{"id": i, "text": "x"} for i in range(limit)]}


class FakeActions:
    """Журнал в памяти с той же семантикой claim/finish/cancel, что и SQL."""

    def __init__(self) -> None:
        self.rows: dict[int, UserbotAction] = {}
        self.confirm: dict[int, tuple[int, int]] = {}

    async def add(self, action):
        action.id = len(self.rows) + 1
        action.created_at = datetime.now(timezone.utc)
        self.rows[action.id] = action
        return action

    async def get(self, action_id):
        return self.rows.get(action_id)

    async def claim(self, action_id):
        a = self.rows.get(action_id)
        if a is None or a.status != "pending":
            return None
        a.status = "running"
        return a

    async def finish(self, action_id, status, result=None):
        a = self.rows.get(action_id)
        if a is None or a.status != "running":
            return None
        a.status, a.result = status, result
        return a

    async def cancel(self, action_id):
        a = self.rows.get(action_id)
        if a is None or a.status != "pending":
            return None
        a.status = "cancelled"
        return a

    async def set_confirm_message(self, action_id, chat_id, message_id):
        self.confirm[action_id] = (chat_id, message_id)

    async def recent(self, limit=10):
        return sorted(self.rows.values(), key=lambda a: -a.id)[:limit]

    async def pending_count(self):
        return sum(a.status == "pending" for a in self.rows.values())


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, list]] = []

    async def send_actions(self, chat_id, html, actions):
        self.messages.append((chat_id, html, actions))

        class _Msg:
            message_id = 700 + len(self.messages)
        return _Msg()


def _service(client=None, notifier=None, actions=None):
    settings = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="494317179",
                        database_dsn="d")
    return UserbotService(client or FakeClient(), actions or FakeActions(),
                          notifier or FakeNotifier(), settings)


# --- граница «пишу только по кнопке» ------------------------------------- #
async def test_proposal_sends_nothing_and_asks_the_owner():
    client, notifier = FakeClient(), FakeNotifier()
    service = _service(client, notifier)
    action = await service.propose("send", "@phuket_ru", body="Привет", reason="спросить про байк")
    assert client.sent == []                       # ничего не ушло
    assert action.status == "pending"
    chat_id, html, buttons = notifier.messages[0]
    assert chat_id == 494317179
    assert "Привет" in html and "@assistant_account" in html and "спросить про байк" in html
    assert [b[1] for b in buttons] == [f"ub:ok:{action.id}", f"ub:no:{action.id}"]


async def test_double_tap_sends_exactly_once():
    client = FakeClient()
    service = _service(client)
    action = await service.propose("send", "@phuket_ru", body="Привет")
    first = await service.approve(action.id)
    second = await service.approve(action.id)
    assert len(client.sent) == 1
    assert first.status == "done" and "t.me/phuket_ru/99" in first.result
    assert second.status == "done"                 # второй тап видит итог, а не шлёт снова
    assert client.closed >= 1                      # бот не держит соединение после действия


async def test_cancelled_action_cannot_be_approved():
    client = FakeClient()
    service = _service(client)
    action = await service.propose("send", "@phuket_ru", body="Привет")
    assert (await service.cancel(action.id)).status == "cancelled"
    assert (await service.approve(action.id)).status == "cancelled"
    assert client.sent == []


async def test_stale_proposal_is_refused():
    client, actions = FakeClient(), FakeActions()
    service = _service(client, actions=actions)
    action = await service.propose("send", "@phuket_ru", body="Привет")
    actions.rows[action.id].created_at = datetime.now(timezone.utc) - timedelta(hours=30)
    result = await service.approve(action.id)
    assert result.status == "failed" and "суток" in result.result
    assert client.sent == []


async def test_failed_send_is_recorded_not_raised():
    class Broken(FakeClient):
        async def send(self, chat, text, reply_to=None):
            raise ValueError("писать в этот чат аккаунту нельзя")
    service = _service(Broken())
    action = await service.propose("send", "@phuket_ru", body="Привет")
    result = await service.approve(action.id)
    assert result.status == "failed" and "нельзя" in result.result


async def test_bad_proposals_are_rejected_before_asking():
    notifier = FakeNotifier()
    service = _service(notifier=notifier)
    with pytest.raises(ValueError):
        await service.propose("send", "@phuket_ru", body="   ")
    with pytest.raises(ValueError):
        await service.propose("send", "@phuket_ru", body="x" * 5000)
    with pytest.raises(ValueError):
        await service.propose("delete", "@phuket_ru")
    with pytest.raises(ValueError):
        await service.propose("send", "@nobody", body="Привет")
    assert notifier.messages == []                 # человека не дёргали


async def test_join_when_already_member_is_not_proposed():
    service = _service(FakeClient(joined=True))
    with pytest.raises(ValueError, match="уже состоит"):
        await service.propose("join", "@phuket_ru")


async def test_status_without_login_explains_what_to_do():
    status = await _service(FakeClient(ready=False)).status()
    assert status["logged_in"] is False and "/userbot" in status["problem"]


def test_texts_show_the_exact_message_and_the_verdict():
    action = UserbotAction(kind="send", target="@x", target_title="Phuket RU (@x)",
                           body="<b>не разметка</b>", reason="тест", id=3)
    text = confirmation_text(action, "@assistant_account")
    assert "&lt;b&gt;не разметка&lt;/b&gt;" in text     # текст экранирован, уйдёт дословно
    action.status, action.result = "done", "https://t.me/x/1"
    assert "Сделано" in decided_text(action, "@assistant_account")


# --- инструменты MCP ----------------------------------------------------- #
def test_no_tool_sends_directly():
    """Среди инструментов нет ничего, что отправляет без предложения."""
    names = {t["name"] for t in TOOLS}
    assert {"send", "join"} <= names
    for tool in TOOLS:
        if tool["name"] in ("send", "join"):
            assert "ПРЕДЛОЖИТЬ" in tool["description"]
    assert not hasattr(UserbotTools, "_send_now")


async def test_send_tool_only_proposes():
    client = FakeClient()
    tools = UserbotTools(_service(client))
    out = await tools.call("send", {"chat": "@phuket_ru", "text": "Привет", "why": "тест"})
    assert out["proposed"] == 1 and "НЕ отправлено" in out["status"]
    assert client.sent == []


async def test_unknown_tool_is_an_error():
    with pytest.raises(ValueError):
        await UserbotTools(_service()).call("delete_everything", {})


def test_long_history_is_trimmed_from_the_oldest():
    payload = {"chat": {}, "messages": [{"id": i, "text": "я" * 2000} for i in range(100)]}
    out = _fit(payload)
    assert out["messages"][-1]["id"] == 99          # новые остались
    assert out["messages"][0]["id"] > 0             # старые отрезаны
    assert "before_id" in out["truncated"]


async def test_read_tool_passes_through():
    tools = UserbotTools(_service())
    out = await tools.call("read", {"chat": "@phuket_ru", "limit": 3})
    assert len(out["messages"]) == 3
