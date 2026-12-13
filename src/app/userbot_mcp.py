"""MCP-сервер аккаунта Telegram — мои глаза в чатах человека.

Инструменты появляются у меня как mcp__tg__<имя>. Чтение — сразу: диалоги,
история, поиск по своим чатам и по публичным, карточка чата, скачивание
вложения. Всё, что увидят другие люди, — только предложением: send и join не
делают ничего, кроме строки в журнале и сообщения человеку с кнопками. Путь от
этого процесса к настоящей отправке в коде просто отсутствует, см.
services/userbot.py.

Отдельный сервер, а не ещё несколько инструментов в сервере памяти, по двум
причинам. Имена: mcp__memory__read читалось бы как чтение памяти. И отказы:
Telethon — сеть, MTProto и переподключения, и если он однажды повиснет или
упадёт, память должна остаться при мне.

Протокол общий с сервером памяти — класс Server из mcp_server.py.
Правило то же: в stdout только ответы протокола, всё прочее — в stderr.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.di import build_container                    # noqa: E402
from app.infrastructure.userbot import UserbotNotReady  # noqa: E402
from app.mcp_server import Server, run_stdio          # noqa: E402
from app.services.userbot import UserbotService       # noqa: E402

SERVER_INFO = {"name": "tg", "version": "1.0.0"}
# Потолок ответа инструмента в знаках. Больше я не прочитаю толком, а контекст
# съест. Если история не влезла, старые сообщения отрезаются, и об этом
# говорится прямо — чтобы я дочитал отдельным запросом, а не решил, что это всё.
MAX_RESPONSE = 60_000


def log(message: str) -> None:
    print(f"[tg-mcp] {message}", file=sys.stderr, flush=True)


_CHAT = {"type": "string",
         "description": "чат: @ник, ссылка t.me (в том числе на пост или приглашение), "
                        "числовой id или название из своих диалогов; «me» — Избранное"}

TOOLS = [
    {
        "name": "status",
        "description": (
            "Вошли ли в аккаунт Telegram и в какой. Звать первым, если другие инструменты "
            "отвечают ошибкой, и перед тем, как обещать человеку что-то прочитать."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "dialogs",
        "description": (
            "Список чатов аккаунта: личные, группы, каналы, с непрочитанными и последним "
            "сообщением. Звать, когда человек спрашивает «что мне пишут», «что нового», "
            "или чтобы найти чат, названный своими словами."
        ),
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "фильтр по названию"},
            "limit": {"type": "integer", "description": "сколько вернуть, по умолчанию 30"},
            "unread_only": {"type": "boolean", "description": "только с непрочитанным"},
        }},
    },
    {
        "name": "read",
        "description": (
            "Сообщения чата от старых к новым. Публичные каналы и группы читаются без "
            "вступления. Ссылка на пост сразу даёт сообщения вокруг него. Звать, чтобы "
            "пересказать чат, найти источник пересланного, прочитать тред."
        ),
        "inputSchema": {"type": "object", "required": ["chat"], "properties": {
            "chat": _CHAT,
            "limit": {"type": "integer", "description": "сколько сообщений, по умолчанию 30, "
                                                       "потолок 200"},
            "before_id": {"type": "integer", "description": "старше этого id — листать назад"},
            "after_id": {"type": "integer", "description": "новее этого id — листать вперёд"},
            "around_id": {"type": "integer", "description": "вокруг этого сообщения"},
            "since_days": {"type": "number", "description": "только за последние N дней"},
        }},
    },
    {
        "name": "search",
        "description": (
            "Поиск сообщений по словам: в одном чате или, без chat, по всем диалогам "
            "аккаунта сразу. Звать, когда человек помнит, что где-то это обсуждали, но "
            "не помнит где."
        ),
        "inputSchema": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string"},
            "chat": _CHAT,
            "limit": {"type": "integer", "description": "по умолчанию 30, потолок 100"},
        }},
    },
    {
        "name": "find",
        "description": (
            "Глобальный поиск Telegram по названию: публичные группы, каналы, люди, в "
            "которых аккаунт не состоит. Звать, чтобы найти сообщества по теме — «чаты "
            "русских на Пхукете», «барахолка Раваи»."
        ),
        "inputSchema": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "description": "по умолчанию 15"},
        }},
    },
    {
        "name": "info",
        "description": "Карточка чата или человека: описание, число участников, состоит ли аккаунт.",
        "inputSchema": {"type": "object", "required": ["chat"], "properties": {"chat": _CHAT}},
    },
    {
        "name": "download",
        "description": (
            "Скачать вложение сообщения (фото, видео, файл, голосовое) на сервер и вернуть "
            "путь. Фото после этого можно посмотреть чтением файла."
        ),
        "inputSchema": {"type": "object", "required": ["chat", "message_id"], "properties": {
            "chat": _CHAT,
            "message_id": {"type": "integer"},
        }},
    },
    {
        "name": "send",
        "description": (
            "ПРЕДЛОЖИТЬ сообщение от имени аккаунта. Ничего не отправляет: человеку "
            "приходит точный текст и кнопки, отправка — только по его нажатию. Звать, "
            "когда человек попросил написать кому-то. Текст — ровно тот, что уйдёт, "
            "без пояснений внутри: пояснение — в why. Одно предложение на одну просьбу; "
            "рассылок не делать."
        ),
        "inputSchema": {"type": "object", "required": ["chat", "text", "why"], "properties": {
            "chat": _CHAT,
            "text": {"type": "string", "description": "текст сообщения дословно"},
            "reply_to": {"type": "integer", "description": "ответить на сообщение с этим id"},
            "why": {"type": "string", "description": "зачем — одна строка для человека"},
        }},
    },
    {
        "name": "join",
        "description": (
            "ПРЕДЛОЖИТЬ вступить в группу или канал. Как и send, только по кнопке человека. "
            "Публичное читается и без вступления — вступать стоит, только если без этого "
            "не прочитать (закрытый чат по приглашению) или человек сам попросил."
        ),
        "inputSchema": {"type": "object", "required": ["chat", "why"], "properties": {
            "chat": _CHAT,
            "why": {"type": "string", "description": "зачем — одна строка для человека"},
        }},
    },
    {
        "name": "actions",
        "description": (
            "Последние предложенные действия и чем кончились: ждёт, отправлено, отменено, "
            "ошибка. Звать, чтобы узнать, одобрил ли человек отправку."
        ),
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "по умолчанию 10"},
        }},
    },
]


def _fit(payload: object) -> object:
    """Ужать ответ до MAX_RESPONSE, отрезая самые старые сообщения."""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) <= MAX_RESPONSE or not isinstance(payload, dict):
        return payload
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload
    dropped = 0
    while messages and len(json.dumps(payload, ensure_ascii=False, default=str)) > MAX_RESPONSE:
        messages.pop(0)
        dropped += 1
    payload["truncated"] = (f"{dropped} самых старых сообщений не влезли в ответ — "
                            f"дочитай запросом с before_id")
    return payload


class UserbotTools:
    def __init__(self, service: UserbotService) -> None:
        self._service = service
        self._client = service.client

    async def call(self, name: str, args: dict) -> object:
        handler = getattr(self, f"_{name}", None)
        if handler is None:
            raise ValueError(f"неизвестный инструмент: {name}")
        try:
            return _fit(await handler(args))
        except UserbotNotReady as exc:
            # Не ошибка вызова, а состояние: отвечаем так, чтобы я понял, что
            # делать, — попросить человека войти, а не повторять запрос.
            raise RuntimeError(f"аккаунт недоступен: {exc}") from exc

    @staticmethod
    def _int(args: dict, key: str, default: int | None = None) -> int | None:
        value = args.get(key)
        return default if value in (None, "") else int(value)

    async def _status(self, _args: dict) -> object:
        return await self._service.status()

    async def _dialogs(self, args: dict) -> object:
        return await self._client.dialogs(args.get("query"), self._int(args, "limit", 30),
                                          bool(args.get("unread_only")))

    async def _read(self, args: dict) -> object:
        since = args.get("since_days")
        return await self._client.read(
            str(args["chat"]), self._int(args, "limit", 30),
            before_id=self._int(args, "before_id"), after_id=self._int(args, "after_id"),
            around_id=self._int(args, "around_id"),
            since_days=float(since) if since not in (None, "") else None)

    async def _search(self, args: dict) -> object:
        return await self._client.search(str(args["query"]), args.get("chat") or None,
                                         self._int(args, "limit", 30))

    async def _find(self, args: dict) -> object:
        return await self._client.find(str(args["query"]), self._int(args, "limit", 15))

    async def _info(self, args: dict) -> object:
        return await self._client.info(str(args["chat"]))

    async def _download(self, args: dict) -> object:
        return await self._client.download(str(args["chat"]), int(args["message_id"]))

    async def _send(self, args: dict) -> object:
        action = await self._service.propose(
            "send", str(args["chat"]), body=str(args.get("text") or ""),
            reply_to=self._int(args, "reply_to"), reason=args.get("why"))
        return {"proposed": action.id, "to": action.target_title,
                "status": "ждёт подтверждения человеком — сообщение НЕ отправлено, "
                          "пока он не нажмёт кнопку"}

    async def _join(self, args: dict) -> object:
        action = await self._service.propose("join", str(args["chat"]),
                                             reason=args.get("why"))
        return {"proposed": action.id, "to": action.target_title,
                "status": "ждёт подтверждения человеком"}

    async def _actions(self, args: dict) -> object:
        items = await self._service.recent(self._int(args, "limit", 10) or 10)
        return [{"id": a.id, "kind": a.kind, "to": a.target_title or a.target,
                 "status": a.status, "result": a.result,
                 "text": (a.body or "")[:200] or None,
                 "created": a.created_at.isoformat(timespec="minutes") if a.created_at else None}
                for a in items]


async def serve() -> None:
    container = build_container()
    try:
        service = await container.get(UserbotService)
        server = Server(UserbotTools(service), spec=TOOLS, info=SERVER_INFO)
        log("готов")
        await run_stdio(server)
    finally:
        await container.close()
        log("закончил")


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
