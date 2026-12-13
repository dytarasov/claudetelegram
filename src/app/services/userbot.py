"""Действия от имени аккаунта: я предлагаю, человек решает кнопкой.

Граница проведена по одному признаку — увидит ли это кто-то кроме нас.
Чтение (диалоги, история, поиск, скачивание вложений) никого не касается, и
MCP-инструменты ходят за ним в клиент напрямую. Всё, что видят другие люди, —
сообщение, вступление в чат — идёт через этот сервис и без нажатия человека не
случается. Не «я постараюсь спросить», а так устроен код: у MCP-сервера нет
пути к Userbot.send, только к propose().

Почему не проще — «спроси в разговоре, потом отправь». Потому что разговор —
это текст, и «да, отправь» легко прочитать шире, чем имелось в виду: одно
«ок» на одно сообщение превращается в разрешение на серию. Кнопка привязана к
конкретному тексту и конкретному чату, и одобрить можно ровно то, что показано.

Исполнение происходит в процессе бота (там приходит нажатие), а предложение —
в процессе MCP-сервера. Связь между ними — только строка в базе, поэтому
подтверждение переживает и перезапуск бота, и новую сессию Claude.
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone

from ..domain.models import UserbotAction
from ..domain.ports import Notifier, UserbotActionRepository
from ..infrastructure.userbot import Userbot, UserbotNotReady
from ..settings import Settings

log = logging.getLogger(__name__)

KINDS = ("send", "join")
# Лимит Telegram на длину одного сообщения.
MAX_TEXT = 4096
# Подтверждение, пришедшее через сутки, скорее всего относится к разговору,
# который уже ушёл дальше: текст мог устареть, чат — стать неуместным.
ACTION_TTL = timedelta(hours=24)

_VERB = {"send": "Отправить", "join": "Вступить"}
_DONE = {"done": "Сделано", "cancelled": "Отменено", "failed": "Не вышло",
         "running": "Выполняется", "pending": "Ждёт решения"}


def _e(text: object) -> str:
    return html.escape(str(text), quote=False)


def confirmation_text(action: UserbotAction, account: str) -> str:
    """Что показать человеку перед решением. Всё, что уйдёт от его имени, — дословно."""
    lines = [f"<b>{_VERB.get(action.kind, action.kind)} от {_e(account)}?</b>", ""]
    where = action.target_title or action.target
    lines.append(f"{'кому' if action.kind == 'send' else 'куда'}: {_e(where)}")
    if action.reply_to:
        lines.append(f"в ответ на сообщение: {action.reply_to}")
    if action.reason:
        lines.append(f"зачем: {_e(action.reason)}")
    if action.kind == "send" and action.body:
        lines += ["", f"<blockquote>{_e(action.body)}</blockquote>"]
    return "\n".join(lines)


def decided_text(action: UserbotAction, account: str) -> str:
    """То же сообщение после решения: кнопки снимаются, дописывается итог."""
    head = confirmation_text(action, account)
    verdict = _DONE.get(action.status, action.status)
    tail = f"<b>{verdict}</b>"
    if action.result:
        tail += f": {_e(action.result)}"
    return f"{head}\n\n{tail}"


class UserbotService:
    def __init__(self, client: Userbot, actions: UserbotActionRepository,
                 notifier: Notifier, settings: Settings) -> None:
        self._client = client
        self._actions = actions
        self._notifier = notifier
        self._settings = settings

    @property
    def client(self) -> Userbot:
        return self._client

    @property
    def confirm_chat(self) -> int | None:
        """Куда слать подтверждения: владелец бота, первый из белого списка."""
        ids = sorted(self._settings.allowed_user_ids)
        return ids[0] if ids else None

    def account_label(self) -> str:
        creds = self._client.credentials()
        return creds.label if creds and creds.ready else "аккаунта"

    # ---- состояние ------------------------------------------------------- #
    async def status(self) -> dict:
        creds = self._client.credentials()
        out: dict = {"logged_in": False}
        try:
            out["pending_actions"] = await self._actions.pending_count()
        except Exception:                                   # noqa: BLE001
            out["pending_actions"] = None                   # база молчит — не повод падать
        if creds is None or not creds.ready:
            out["problem"] = "в аккаунт не вошли — вход кнопкой в боте: /userbot"
            return out
        try:
            me = await self._client.me()
        except UserbotNotReady as exc:
            out["problem"] = str(exc)
            return out
        except Exception as exc:                            # noqa: BLE001
            out["problem"] = f"Telegram не ответил: {exc}"
            out["account"] = creds.label
            return out
        out.update(logged_in=True, account=me.get("username") or me.get("name"),
                   user_id=me.get("id"), since=creds.saved_at)
        return out

    # ---- предложить ------------------------------------------------------ #
    async def propose(self, kind: str, target: str, body: str | None = None,
                      reply_to: int | None = None, reason: str | None = None) -> UserbotAction:
        """Записать действие и прислать человеку кнопки. Само действие не выполняется."""
        if kind not in KINDS:
            raise ValueError(f"неизвестное действие {kind!r}; бывает: {', '.join(KINDS)}")
        if kind == "send":
            body = (body or "").strip()
            if not body:
                raise ValueError("пустое сообщение отправлять нечего")
            if len(body) > MAX_TEXT:
                raise ValueError(f"сообщение длиннее {MAX_TEXT} знаков — Telegram не примет")
        chat = self.confirm_chat
        if chat is None:
            raise RuntimeError("некому подтверждать: ALLOWED_USER_IDS пуст")

        # Цель проверяем до записи: предложение отправить в несуществующий чат
        # человеку показывать незачем, а мне полезно узнать об ошибке сразу.
        preview = await self._client.preview(target)
        title = preview.get("title") or target
        if preview.get("username"):
            title += f" ({preview['username']})"
        if kind == "join" and preview.get("joined"):
            raise ValueError(f"аккаунт уже состоит в «{title}»")

        action = await self._actions.add(UserbotAction(
            kind=kind, target=target, target_title=title, body=body,
            reply_to=reply_to, reason=(reason or "").strip() or None))
        msg = await self._notifier.send_actions(
            chat, confirmation_text(action, self.account_label()),
            [(_VERB[kind], f"ub:ok:{action.id}", "success"),
             ("Отменить", f"ub:no:{action.id}", "danger")])
        message_id = getattr(msg, "message_id", None)
        if message_id:
            await self._actions.set_confirm_message(action.id, chat, message_id)
        log.info("userbot.service: proposed action=%s kind=%s target=%s",
                 action.id, kind, target)
        return action

    # ---- решить ---------------------------------------------------------- #
    async def approve(self, action_id: int) -> UserbotAction | None:
        """Выполнить одобренное. Не больше одного раза — см. claim в репозитории."""
        action = await self._actions.claim(action_id)
        if action is None:
            return await self._actions.get(action_id)     # уже решено — вернём как есть
        created = action.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - created > ACTION_TTL:
                return await self._actions.finish(
                    action_id, "failed", "предложение старше суток — попроси меня заново")
        try:
            if action.kind == "send":
                res = await self._client.send(action.target, action.body or "",
                                              reply_to=action.reply_to)
                result = res.get("link") or f"сообщение {res.get('id')}"
            elif action.kind == "join":
                res = await self._client.join(action.target)
                result = ("заявка отправлена, ждёт одобрения админов"
                          if res.get("request_sent") else
                          "уже состоял" if res.get("already") else "вступил")
            else:
                raise ValueError(f"неизвестное действие {action.kind!r}")
        except Exception as exc:                               # noqa: BLE001
            log.warning("userbot.service: action failed id=%s: %s", action_id, exc)
            return await self._actions.finish(action_id, "failed", str(exc))
        finally:
            # В процессе бота соединение нужно только на время действия.
            await self._client.close()
        log.info("userbot.service: action done id=%s kind=%s", action_id, action.kind)
        return await self._actions.finish(action_id, "done", result)

    async def cancel(self, action_id: int) -> UserbotAction | None:
        action = await self._actions.cancel(action_id)
        return action if action is not None else await self._actions.get(action_id)

    async def recent(self, limit: int = 10) -> list[UserbotAction]:
        return await self._actions.recent(limit)
