"""Разбор того, что вводит человек и что пишу я сам: ссылки на чаты, код, телефон.

Всё здесь — чистые функции без сети, поэтому покрыты тестами целиком.

Отдельно про код входа. Telegram следит за исходящими сообщениями: если код
входа уходит кому-то сообщением — в том числе боту, — он считается утёкшим и
аннулируется, а войти не получается без объяснения причин. Поэтому человека
просят прислать код с пробелами или дефисами, а здесь из него вынимаются
цифры. Сам по себе код без разделителей тоже принимаем: вдруг Telegram на этот
раз не заметит, а переспрашивать дешевле, чем отказывать.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# api_hash — всегда 32 шестнадцатеричных знака. Проверяем строго: перепутанные
# местами id и hash дают ошибку только на подключении, и она невнятная.
_API = re.compile(r"^\s*(\d{4,12})\s*[,;:\s]\s*([0-9a-fA-F]{32})\s*$")

# Ссылки t.me во всех ходовых видах. Порядок проверок в parse_ref важен:
# приглашение по хешу выглядит как ник, если не поймать его раньше.
_INVITE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([\w-]+)", re.I)
_PRIVATE_POST = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/c/(\d+)(?:/(\d+))?", re.I)
_PUBLIC = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z]\w{3,31})(?:/(\d+))?/?$",
                     re.I)
_USERNAME = re.compile(r"^@?([A-Za-z]\w{3,31})$")


@dataclass(frozen=True, slots=True)
class ChatRef:
    """Что имелось в виду под «чатом». Ровно одно из полей задано.

    title — запасной путь: так я ищу чат по названию среди своих диалогов,
    когда ни ника, ни ссылки нет («чат русских на Пхукете»).
    """

    username: str | None = None
    peer_id: int | None = None
    invite: str | None = None
    title: str | None = None
    me: bool = False
    message_id: int | None = None     # если ссылка вела на конкретный пост

    @property
    def kind(self) -> str:
        if self.me:
            return "me"
        if self.invite:
            return "invite"
        if self.username:
            return "username"
        if self.peer_id is not None:
            return "id"
        return "title"


def parse_ref(raw: str) -> ChatRef:
    """Любое упоминание чата — в ChatRef. Не падает: худший случай — поиск по названию."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("чат не указан")
    low = text.lower()
    if low in {"me", "self", "saved", "избранное", "я"}:
        return ChatRef(me=True)

    if m := _INVITE.search(text):
        return ChatRef(invite=m.group(1))
    if m := _PRIVATE_POST.search(text):
        # t.me/c/<id> — внутренний id канала без префикса -100. Telethon ждёт
        # «помеченный» id, иначе примет число за пользователя.
        return ChatRef(peer_id=int(f"-100{m.group(1)}"),
                       message_id=int(m.group(2)) if m.group(2) else None)
    if m := _PUBLIC.search(text):
        return ChatRef(username=m.group(1),
                       message_id=int(m.group(2)) if m.group(2) else None)
    if re.fullmatch(r"-?\d{5,20}", text):
        return ChatRef(peer_id=int(text))
    if m := _USERNAME.match(text):
        # Голое слово без @ может оказаться и ником, и названием. Ник — только
        # если начинается с @: иначе «Пхукет» ушёл бы искаться как юзернейм.
        if text.startswith("@"):
            return ChatRef(username=m.group(1))
    return ChatRef(title=text)


def parse_api(raw: str) -> tuple[int, str] | None:
    """«12345678 0123456789abcdef0123456789abcdef» → (id, hash)."""
    m = _API.match(raw or "")
    if not m:
        return None
    return int(m.group(1)), m.group(2).lower()


def parse_phone(raw: str) -> str | None:
    """Номер в международном виде: «+66 81 234-5678» → «+66812345678».

    Местный формат (начинается с 0) не угадываем: у Таиланда и России он
    устроен по-разному, и ошибка здесь — это код, ушедший на чужой номер.
    """
    text = (raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if not 10 <= len(digits) <= 15 or digits.startswith("0"):
        return None
    return "+" + digits


def parse_code(raw: str) -> str | None:
    """Код входа из «1 2 3 4 5», «12-345» или «12345». Длина 5–6 цифр."""
    digits = re.sub(r"\D", "", raw or "")
    return digits if 5 <= len(digits) <= 6 else None
