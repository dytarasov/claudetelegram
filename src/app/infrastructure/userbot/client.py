"""Клиент аккаунта Telegram поверх Telethon.

Зачем вообще юзербот, когда есть бот. Бот видит только то, что написали ему.
Аккаунт видит чаты, каналы, пересланное с источником, поиск по всем своим
диалогам и публичным группам. Это разница между «перескажи, что пишут в чате
русских на Пхукете» и «пришли скриншот, я прочитаю».

Почему Telethon, а не Pyrogram. У Telethon строковая сессия без SQLite: её
можно держать одновременно в двух процессах (бот и MCP-сервер) без блокировок
файла базы, которые у SQLite-сессий дают «database is locked» ровно в момент,
когда оба процесса полезли в сеть. И он живее поддерживается.

Два процесса на одной сессии — осознанно. MCP-сервер держит подключение, пока
жива сессия Claude, и через него идёт всё чтение. Бот подключается коротко —
на вход и на исполнение подтверждённого действия — и сразу отключается. Одна
и та же сессия с одного IP в двух соединениях Telegram допускает; ошибка
AUTH_KEY_DUPLICATED бывает, когда соединения идут с разных адресов.

Обновления (новые сообщения в реальном времени) выключены: receive_updates=False.
Они нам не нужны — я читаю по запросу, — а держать их значит тащить состояние
обновлений, которое у двух клиентов одной сессии спорило бы между собой.

Имя устройства видно человеку в Настройки → Устройства. Оно говорящее, чтобы
было понятно, какую сессию завершать, если захочется всё выключить руками.
"""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from telethon import TelegramClient, errors, functions, utils
from telethon.sessions import StringSession
from telethon.tl import types

from .refs import ChatRef, parse_ref
from .store import Credentials, SessionStore

log = logging.getLogger(__name__)

DEVICE = {
    "device_model": "Assistant server",
    "system_version": "Linux",
    "app_version": "tgassistant 1.0",
    "lang_code": "ru",
    "system_lang_code": "ru",
}

# Потолки на один вызов. Не ради Telegram — он и так сам тормозит частые
# запросы, — а ради меня: сотня длинных сообщений не влезет в разумный ответ
# инструмента, и лишнее я всё равно не прочитаю.
MAX_READ = 200
MAX_SEARCH = 100
TEXT_LIMIT = 1500
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
# Сколько диалогов просматривать, когда чат назван по названию. Больше — дольше
# и почти никогда не нужно: нужный чат обычно в первых сотнях.
DIALOG_SCAN = 500


class UserbotNotReady(RuntimeError):
    """Аккаунт недоступен: не вошли, вышли или сессию завершили снаружи.

    Отдельный тип, чтобы наверху отличать «сделай /userbot» от «Telegram
    ответил ошибкой на конкретный запрос».
    """


def make_client(api_id: int, api_hash: str, session: str = "",
                flood_sleep_s: int = 30) -> TelegramClient:
    """Клиент с нашими настройками. Общий для входа и для работы.

    flood_sleep_threshold: паузы FloodWait короче этого Telethon переждёт сам,
    длиннее — отдаст ошибкой. Полминуты — граница между «подожду» и «ход
    повиснет непонятно на что».
    """
    return TelegramClient(StringSession(session), api_id, api_hash,
                          receive_updates=False, catch_up=False,
                          flood_sleep_threshold=flood_sleep_s, **DEVICE)


@contextlib.contextmanager
def telegram_errors():
    """Перевести ошибки Telegram на человеческий.

    Сырое «CHANNEL_PRIVATE» мне почти ничего не говорит о том, что делать
    дальше. Здесь каждая частая ошибка превращается в фразу с подсказкой.
    """
    try:
        yield
    except (errors.AuthKeyUnregisteredError, errors.SessionRevokedError,
            errors.SessionExpiredError, errors.UserDeactivatedError,
            errors.UserDeactivatedBanError) as exc:
        raise UserbotNotReady(
            "сессия аккаунта больше не действует — её завершили в настройках "
            "Telegram или аккаунт заблокирован; нужен повторный вход: /userbot") from exc
    except errors.FloodWaitError as exc:
        raise RuntimeError(f"Telegram просит подождать {exc.seconds} с — "
                           f"слишком частые запросы") from exc
    except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError) as exc:
        raise ValueError("такого ника в Telegram нет") from exc
    except errors.ChannelPrivateError as exc:
        raise ValueError("чат закрытый, и аккаунт в нём не состоит") from exc
    except (errors.InviteHashExpiredError, errors.InviteHashInvalidError) as exc:
        raise ValueError("приглашение недействительно или истекло") from exc
    except errors.ChatWriteForbiddenError as exc:
        raise ValueError("писать в этот чат аккаунту нельзя") from exc
    except errors.UserBannedInChannelError as exc:
        raise ValueError("аккаунт ограничен в этом чате") from exc
    except errors.SlowModeWaitError as exc:
        raise RuntimeError(f"в чате медленный режим, ждать {exc.seconds} с") from exc
    except errors.PeerIdInvalidError as exc:
        raise ValueError("такого чата аккаунт не знает") from exc


# --------------------------------------------------------------------------- #
#  Представление объектов Telegram в виде, удобном мне
# --------------------------------------------------------------------------- #
def chat_kind(entity: Any) -> str:
    if isinstance(entity, types.User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, types.Chat):
        return "group"
    if isinstance(entity, types.Channel):
        return "supergroup" if entity.megagroup else "channel"
    return "unknown"


def describe(entity: Any) -> dict:
    """Короткая карточка чата или человека."""
    username = getattr(entity, "username", None)
    out: dict[str, Any] = {
        "id": utils.get_peer_id(entity),
        "type": chat_kind(entity),
        "title": utils.get_display_name(entity) or None,
    }
    if username:
        out["username"] = f"@{username}"
        out["link"] = f"https://t.me/{username}"
    count = getattr(entity, "participants_count", None)
    if count:
        out["members"] = count
    return out


def message_link(entity: Any, message_id: int) -> str | None:
    """Ссылка на сообщение. У личных переписок и обычных групп её нет."""
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    if isinstance(entity, types.Channel):
        return f"https://t.me/c/{entity.id}/{message_id}"
    return None


def media_kind(msg: Any) -> str | None:
    """Что приложено к сообщению, одним словом. Превью ссылки медиа не считаем."""
    if getattr(msg, "photo", None):
        return "photo"
    if getattr(msg, "voice", None):
        return "voice"
    if getattr(msg, "video_note", None):
        return "video_note"
    if getattr(msg, "gif", None):
        return "gif"
    if getattr(msg, "video", None):
        return "video"
    if getattr(msg, "sticker", None):
        return "sticker"
    if getattr(msg, "audio", None):
        return "audio"
    if getattr(msg, "poll", None):
        poll = msg.poll.poll
        question = getattr(poll.question, "text", poll.question)
        return f"poll: {question}"
    if getattr(msg, "geo", None):
        return f"geo: {msg.geo.lat:.5f},{msg.geo.long:.5f}"
    if getattr(msg, "contact", None):
        return "contact"
    if getattr(msg, "document", None):
        name = getattr(getattr(msg, "file", None), "name", None)
        return f"file: {name}" if name else "file"
    return None


def person(entity: Any) -> str | None:
    """Имя отправителя с ником: «Иван Петров @ivanp»."""
    if entity is None:
        return None
    name = utils.get_display_name(entity) or ""
    username = getattr(entity, "username", None)
    return f"{name} @{username}".strip() if username else (name or None)


def message_view(msg: Any, chat: Any, tz: Any, text_limit: int = TEXT_LIMIT) -> dict:
    """Одно сообщение. Время — в поясе человека: он думает своими часами."""
    text = msg.message or ""
    out: dict[str, Any] = {
        "id": msg.id,
        "date": msg.date.astimezone(tz).strftime("%Y-%m-%d %H:%M") if msg.date else None,
    }
    sender = person(getattr(msg, "sender", None))
    post_author = getattr(msg, "post_author", None)
    if sender:
        out["from"] = sender + (f" ({post_author})" if post_author else "")
    if len(text) > text_limit:
        out["text"] = text[:text_limit] + f"… [+{len(text) - text_limit} зн.]"
    elif text:
        out["text"] = text
    if kind := media_kind(msg):
        out["media"] = kind
    if reply := getattr(msg, "reply_to_msg_id", None):
        out["reply_to"] = reply
    fwd = getattr(msg, "forward", None)
    if fwd is not None:
        origin = person(getattr(fwd, "chat", None) or getattr(fwd, "sender", None)) \
            or getattr(fwd, "from_name", None) or "скрыто"
        out["forwarded_from"] = origin
    if views := getattr(msg, "views", None):
        out["views"] = views
    if link := message_link(chat, msg.id):
        out["link"] = link
    return out


# --------------------------------------------------------------------------- #
#  Клиент
# --------------------------------------------------------------------------- #
class Userbot:
    """Всё общение с аккаунтом. Подключается лениво, при первом запросе."""

    def __init__(self, store: SessionStore, tz: Any, download_dir: Path,
                 flood_sleep_s: int = 30) -> None:
        self._store = store
        self._tz = tz
        self._download_dir = Path(download_dir)
        self._flood_sleep_s = flood_sleep_s
        self._client: TelegramClient | None = None
        self._lock = asyncio.Lock()

    # ---- подключение ----------------------------------------------------- #
    def credentials(self) -> Credentials | None:
        return self._store.load()

    async def _connect(self) -> TelegramClient:
        async with self._lock:
            if self._client is not None and self._client.is_connected():
                return self._client
            creds = self._store.load()
            if creds is None or not creds.ready:
                raise UserbotNotReady("в аккаунт ещё не вошли — вход через /userbot в боте")
            client = make_client(creds.api_id, creds.api_hash, creds.session,
                                 self._flood_sleep_s)
            with telegram_errors():
                await client.connect()
                authorized = await client.is_user_authorized()
            if not authorized:
                await client.disconnect()
                raise UserbotNotReady(
                    "сессия больше не действует — вышли или завершили её в настройках "
                    "Telegram; нужен повторный вход: /userbot")
            self._client = client
            log.info("userbot.client: connected account=%s", creds.label)
            return client

    async def close(self) -> None:
        async with self._lock:
            if self._client is not None:
                with contextlib.suppress(Exception):
                    await self._client.disconnect()
                self._client = None

    @contextlib.asynccontextmanager
    async def connected(self) -> AsyncIterator[TelegramClient]:
        """Клиент на время операции, с переводом ошибок на человеческий."""
        client = await self._connect()
        with telegram_errors():
            yield client

    # ---- поиск чата ------------------------------------------------------ #
    async def resolve(self, client: TelegramClient, raw: str | ChatRef) -> Any:
        """Найти чат по нику, ссылке, id или названию среди своих диалогов."""
        ref = raw if isinstance(raw, ChatRef) else parse_ref(raw)
        if ref.me:
            return await client.get_me()
        if ref.invite:
            invite = await client(functions.messages.CheckChatInviteRequest(ref.invite))
            if isinstance(invite, (types.ChatInviteAlready, types.ChatInvitePeek)):
                return invite.chat
            raise ValueError(f"это приглашение в закрытый чат «{invite.title}», аккаунт "
                             f"в нём не состоит — сначала join")
        if ref.username:
            return await client.get_entity(ref.username)
        if ref.peer_id is not None:
            try:
                return await client.get_entity(ref.peer_id)
            except ValueError:
                # Строковая сессия не хранит кэш сущностей между запусками, а
                # по голому id Telegram отдаёт только знакомые. Диалоги этот
                # кэш наполняют — после них id находится.
                await client.get_dialogs(limit=DIALOG_SCAN)
                return await client.get_entity(ref.peer_id)
        return await self._by_title(client, ref.title or "")

    async def _by_title(self, client: TelegramClient, title: str) -> Any:
        """Чат по названию: сначала вхождение, потом ближайшее по похожести."""
        wanted = title.casefold().strip()
        best, best_score = None, 0.0
        async for dialog in client.iter_dialogs(limit=DIALOG_SCAN):
            name = (dialog.name or "").casefold()
            if not name:
                continue
            if wanted == name:
                return dialog.entity
            score = 0.9 if wanted in name else difflib.SequenceMatcher(None, wanted, name).ratio()
            if score > best_score:
                best, best_score = dialog.entity, score
        if best is None or best_score < 0.6:
            # Голое латинское слово без @ — скорее всего ник, просто без собаки
            # («ai100moscow»). Среди диалогов его нет, если аккаунт в чат не
            # вступал, поэтому последняя попытка — спросить Telegram как ник.
            if re.fullmatch(r"[A-Za-z]\w{3,31}", title.strip()):
                try:
                    return await client.get_entity(title.strip())
                except (ValueError, errors.UsernameNotOccupiedError,
                        errors.UsernameInvalidError):
                    pass
            raise ValueError(f"среди диалогов аккаунта нет чата «{title}» — если он "
                             f"публичный, найди его через find и дай ник или ссылку")
        return best

    # ---- чтение ---------------------------------------------------------- #
    async def me(self) -> dict:
        async with self.connected() as client:
            me = await client.get_me()
        return {"id": me.id, "username": f"@{me.username}" if me.username else None,
                "name": utils.get_display_name(me), "premium": bool(me.premium)}

    async def dialogs(self, query: str | None = None, limit: int = 30,
                      unread_only: bool = False) -> list[dict]:
        limit = max(1, min(limit, MAX_READ))
        wanted = (query or "").casefold().strip()
        out: list[dict] = []
        async with self.connected() as client:
            async for d in client.iter_dialogs(limit=DIALOG_SCAN if (wanted or unread_only)
                                               else limit):
                if wanted and wanted not in (d.name or "").casefold():
                    continue
                if unread_only and not d.unread_count:
                    continue
                item = describe(d.entity)
                if d.unread_count:
                    item["unread"] = d.unread_count
                if d.message is not None:
                    item["last"] = d.message.date.astimezone(self._tz).strftime("%Y-%m-%d %H:%M")
                    snippet = (d.message.message or media_kind(d.message) or "").replace("\n", " ")
                    if snippet:
                        item["last_text"] = snippet[:120]
                out.append(item)
                if len(out) >= limit:
                    break
        return out

    async def read(self, chat: str, limit: int = 30, before_id: int | None = None,
                   after_id: int | None = None, around_id: int | None = None,
                   since_days: float | None = None) -> dict:
        """Сообщения чата, от старых к новым — так их и читают."""
        limit = max(1, min(limit, MAX_READ))
        ref = parse_ref(chat)
        if around_id is None and ref.message_id and before_id is None and after_id is None:
            around_id = ref.message_id
        async with self.connected() as client:
            entity = await self.resolve(client, ref)
            if around_id is not None:
                half = max(1, limit // 2)
                older = await client.get_messages(entity, limit=half, offset_id=around_id + 1)
                newer = await client.get_messages(entity, limit=half, min_id=around_id,
                                                  reverse=True)
                msgs = list(reversed(list(older))) + list(newer)
            elif after_id is not None:
                msgs = list(await client.get_messages(entity, limit=limit, min_id=after_id,
                                                      reverse=True))
            else:
                msgs = list(await client.get_messages(entity, limit=limit,
                                                      offset_id=before_id or 0))
                msgs.reverse()
        if since_days:
            border = datetime.now(timezone.utc) - timedelta(days=since_days)
            msgs = [m for m in msgs if m.date and m.date >= border]
        return {"chat": describe(entity),
                "messages": [message_view(m, entity, self._tz) for m in msgs
                             if isinstance(m, types.Message)]}

    async def search(self, query: str, chat: str | None = None, limit: int = 30) -> dict:
        """Поиск сообщений: в одном чате или по всем диалогам аккаунта сразу."""
        limit = max(1, min(limit, MAX_SEARCH))
        async with self.connected() as client:
            if chat:
                entity = await self.resolve(client, chat)
                msgs = await client.get_messages(entity, search=query, limit=limit)
                return {"chat": describe(entity),
                        "messages": [message_view(m, entity, self._tz) for m in msgs]}
            # Без чата — глобальный поиск по всем диалогам (messages.searchGlobal).
            msgs = await client.get_messages(None, search=query, limit=limit)
            found = []
            for m in msgs:
                where = m.chat if m.chat is not None else None
                view = message_view(m, where, self._tz)
                if where is not None:
                    view["chat"] = describe(where)
                found.append(view)
            return {"messages": found}

    async def find(self, query: str, limit: int = 15) -> list[dict]:
        """Публичные чаты, каналы и люди по названию — глобальный поиск Telegram."""
        limit = max(1, min(limit, 50))
        async with self.connected() as client:
            res = await client(functions.contacts.SearchRequest(q=query, limit=limit))
        mine = {utils.get_peer_id(p) for p in res.my_results}
        out = []
        for entity in list(res.chats) + list(res.users):
            item = describe(entity)
            # «Состоит» осмыслено только для чатов: в человека не вступают.
            if not isinstance(entity, types.User):
                item["joined"] = item["id"] in mine or not getattr(entity, "left", True)
            out.append(item)
        return out

    async def info(self, chat: str) -> dict:
        async with self.connected() as client:
            entity = await self.resolve(client, chat)
            out = describe(entity)
            if isinstance(entity, types.Channel):
                full = await client(functions.channels.GetFullChannelRequest(entity))
                out["about"] = full.full_chat.about or None
                out["members"] = full.full_chat.participants_count
                out["joined"] = not entity.left
                if full.full_chat.linked_chat_id:
                    out["linked_chat_id"] = int(f"-100{full.full_chat.linked_chat_id}")
            elif isinstance(entity, types.Chat):
                full = await client(functions.messages.GetFullChatRequest(entity.id))
                out["about"] = full.full_chat.about or None
                out["members"] = entity.participants_count
            elif isinstance(entity, types.User):
                full = await client(functions.users.GetFullUserRequest(entity))
                out["about"] = full.full_user.about or None
        return out

    async def download(self, chat: str, message_id: int) -> dict:
        """Скачать вложение сообщения, чтобы я мог его посмотреть."""
        async with self.connected() as client:
            entity = await self.resolve(client, chat)
            msg = await client.get_messages(entity, ids=message_id)
            if msg is None or not msg.media:
                raise ValueError("в этом сообщении нет вложения")
            size = getattr(msg.file, "size", 0) or 0
            if size > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"вложение {size // (1024 * 1024)} МБ — больше потолка "
                                 f"{MAX_DOWNLOAD_BYTES // (1024 * 1024)} МБ")
            self._download_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = self._download_dir / f"{stamp}-{abs(utils.get_peer_id(entity))}-{message_id}"
            path = await client.download_media(msg, file=str(target))
        return {"path": str(path), "media": media_kind(msg), "bytes": size}

    # ---- действия (только после подтверждения человеком) ----------------- #
    async def preview(self, chat: str) -> dict:
        """Во что упрётся действие: карточка цели, ничего не меняя."""
        ref = parse_ref(chat)
        async with self.connected() as client:
            if ref.invite:
                invite = await client(functions.messages.CheckChatInviteRequest(ref.invite))
                if isinstance(invite, (types.ChatInviteAlready, types.ChatInvitePeek)):
                    return describe(invite.chat) | {"joined": True}
                return {"title": invite.title, "type": "invite",
                        "members": invite.participants_count, "joined": False}
            entity = await self.resolve(client, ref)
            out = describe(entity)
            if isinstance(entity, types.Channel):
                out["joined"] = not entity.left
            return out

    async def send(self, chat: str, text: str, reply_to: int | None = None) -> dict:
        async with self.connected() as client:
            entity = await self.resolve(client, chat)
            msg = await client.send_message(entity, text, reply_to=reply_to)
        log.info("userbot.client: sent message chat=%s id=%s", utils.get_peer_id(entity), msg.id)
        return {"id": msg.id, "chat": describe(entity), "link": message_link(entity, msg.id)}

    async def join(self, chat: str) -> dict:
        ref = parse_ref(chat)
        async with self.connected() as client:
            try:
                if ref.invite:
                    result = await client(functions.messages.ImportChatInviteRequest(ref.invite))
                    entity = result.chats[0] if result.chats else None
                else:
                    entity = await self.resolve(client, ref)
                    await client(functions.channels.JoinChannelRequest(entity))
            except errors.UserAlreadyParticipantError:
                return {"joined": True, "already": True}
            except errors.InviteRequestSentError:
                return {"joined": False, "request_sent": True}
        log.info("userbot.client: joined chat=%s",
                 utils.get_peer_id(entity) if entity is not None else "?")
        return {"joined": True, "chat": describe(entity) if entity is not None else None}

    async def logout(self) -> bool:
        """Завершить сессию на стороне Telegram и стереть файл.

        Именно завершить, а не только стереть: стёртый файл не отзывает ключ,
        и если он где-то успел скопироваться, доступ остался бы.
        """
        done = False
        try:
            async with self.connected() as client:
                done = bool(await client.log_out())
        except UserbotNotReady:
            done = True     # сессии уже нет — выходить не из чего
        finally:
            self._client = None
            self._store.clear()
        return done
