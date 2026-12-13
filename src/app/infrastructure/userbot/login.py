"""Вход в аккаунт через бота: api_id → телефон → код → облачный пароль.

Почему через бота, а не скриптом в консоли. Человек сидит с телефона, SSH под
рукой не всегда, а код входа приходит в тот же Telegram, где живёт бот. Четыре
реплики в чате вместо «зайди на сервер и запусти».

Почему клиент держится между шагами. Код входа привязан к тому соединению и
тому ключу авторизации, с которыми его запросили: если на шаге «код» создать
новый клиент, Telegram ответит, что код неверный, хотя цифры правильные.
Поэтому клиент живёт в попытке входа до её конца и закрывается при любом
исходе — успехе, отмене, протухании.

Попытка живёт десять минут. Этого хватает, чтобы найти код и вспомнить пароль,
и не хватает, чтобы забытое на полпути соединение висело до перезапуска бота.

Что НЕ делается здесь намеренно: удаление сообщений человека с кодом и паролем.
Это забота роутера, у которого есть бот и id сообщения; поток входа про
Telegram-сообщения ничего не знает.
"""
from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass
from enum import StrEnum

from telethon import TelegramClient, errors, utils

from .client import make_client
from .refs import parse_api, parse_code, parse_phone
from .store import Credentials, SessionStore

log = logging.getLogger(__name__)

ATTEMPT_TTL_S = 600


class Step(StrEnum):
    API = "api"
    PHONE = "phone"
    CODE = "code"
    PASSWORD = "password"
    DONE = "done"
    ABORTED = "aborted"


@dataclass(slots=True)
class Reply:
    """Что сказать человеку и чего ждать дальше.

    retry — ввод не принят, ждём тот же шаг ещё раз. Отдельный флаг нужен,
    чтобы роутер отличал «следующий шаг» от «повтори» и писал разное.
    """

    step: Step
    text: str
    retry: bool = False
    creds: Credentials | None = None


@dataclass(slots=True)
class _Attempt:
    step: Step
    started: float
    api_id: int = 0
    api_hash: str = ""
    phone: str = ""
    code_hash: str = ""
    client: TelegramClient | None = None


# Куда Telegram отправил код — чтобы человек не искал его в SMS, когда он в приложении.
_CODE_WHERE = {
    "SentCodeTypeApp": "в приложение Telegram — в чат «Telegram» на этом аккаунте",
    "SentCodeTypeSms": "по SMS",
    "SentCodeTypeCall": "звонком",
    "SentCodeTypeFlashCall": "коротким звонком",
    "SentCodeTypeFragmentSms": "через Fragment",
    "SentCodeTypeEmailCode": "на почту аккаунта",
}


class LoginFlow:
    """Попытки входа по чатам. Одна попытка на чат, новая отменяет прежнюю."""

    def __init__(self, store: SessionStore, api_id: int = 0, api_hash: str = "",
                 flood_sleep_s: int = 30) -> None:
        self._store = store
        self._default_api = (api_id, api_hash) if api_id and api_hash else None
        self._flood_sleep_s = flood_sleep_s
        self._attempts: dict[int, _Attempt] = {}

    # ---- состояние ------------------------------------------------------- #
    @staticmethod
    def _expired(attempt: _Attempt) -> bool:
        return time.monotonic() - attempt.started > ATTEMPT_TTL_S

    def expecting(self, chat_id: int) -> Step | None:
        attempt = self._attempts.get(chat_id)
        return attempt.step if attempt and not self._expired(attempt) else None

    async def _alive(self, chat_id: int) -> _Attempt | None:
        """Живая попытка или None. Протухшую закрываем тут же, с соединением."""
        attempt = self._attempts.get(chat_id)
        if attempt and self._expired(attempt):
            log.info("userbot.login: attempt expired chat=%s step=%s", chat_id, attempt.step)
            await self.cancel(chat_id)
            return None
        return attempt

    async def cancel(self, chat_id: int) -> None:
        attempt = self._attempts.pop(chat_id, None)
        if attempt and attempt.client is not None:
            with contextlib.suppress(Exception):
                await attempt.client.disconnect()

    # ---- шаги ------------------------------------------------------------ #
    async def begin(self, chat_id: int) -> Reply:
        """Начать вход. api_id берём из настроек или прошлого входа, если есть."""
        await self.cancel(chat_id)
        known = self._default_api
        stored = self._store.load()
        if known is None and stored and stored.api_id and stored.api_hash:
            known = (stored.api_id, stored.api_hash)
        attempt = _Attempt(step=Step.API, started=time.monotonic())
        self._attempts[chat_id] = attempt
        if known:
            attempt.api_id, attempt.api_hash = known
            attempt.step = Step.PHONE
            return Reply(Step.PHONE, "Номер телефона аккаунта в международном виде, "
                                     "например <code>+66812345678</code>.")
        return Reply(Step.API, (
            "Нужны <b>api_id</b> и <b>api_hash</b> приложения: my.telegram.org → "
            "API development tools. Пришли одной строкой через пробел:\n"
            "<code>12345678 0123456789abcdef0123456789abcdef</code>\n\n"
            "<i>Сообщение сотру сразу после чтения.</i>"))

    async def submit(self, chat_id: int, text: str) -> Reply:
        attempt = await self._alive(chat_id)
        if attempt is None:
            return Reply(Step.ABORTED, "Попытка входа протухла — начни заново кнопкой «Войти».")
        handler = {
            Step.API: self._on_api,
            Step.PHONE: self._on_phone,
            Step.CODE: self._on_code,
            Step.PASSWORD: self._on_password,
        }.get(attempt.step)
        if handler is None:
            return Reply(Step.ABORTED, "Вход уже завершён.")
        try:
            return await handler(chat_id, attempt, text)
        except errors.FloodWaitError as exc:
            await self.cancel(chat_id)
            return Reply(Step.ABORTED, f"Telegram просит подождать {exc.seconds} с перед "
                                       f"следующей попыткой входа. Попробуй позже.")
        except Exception as exc:                                   # noqa: BLE001
            log.exception("userbot.login: step failed chat=%s step=%s", chat_id, attempt.step)
            await self.cancel(chat_id)
            return Reply(Step.ABORTED, f"Вход сорвался: {exc}")

    async def _on_api(self, chat_id: int, attempt: _Attempt, text: str) -> Reply:
        parsed = parse_api(text)
        if parsed is None:
            return Reply(Step.API, "Не разобрал. Нужно два значения через пробел: число "
                                   "(api_id) и 32 знака 0-9a-f (api_hash).", retry=True)
        attempt.api_id, attempt.api_hash = parsed
        attempt.step = Step.PHONE
        return Reply(Step.PHONE, "Принял. Теперь номер телефона аккаунта в международном "
                                 "виде, например <code>+66812345678</code>.")

    async def _on_phone(self, chat_id: int, attempt: _Attempt, text: str) -> Reply:
        phone = parse_phone(text)
        if phone is None:
            return Reply(Step.PHONE, "Нужен номер с кодом страны: <code>+7…</code> или "
                                     "<code>+66…</code>.", retry=True)
        client = make_client(attempt.api_id, attempt.api_hash, "", self._flood_sleep_s)
        # Клиент сразу в попытку: если дальше что-то упадёт непредусмотренно,
        # cancel() в submit закроет и его, а не оставит висеть соединение.
        attempt.client = client
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
        except errors.ApiIdInvalidError:
            await client.disconnect()
            attempt.client = None
            attempt.api_id, attempt.api_hash, attempt.step = 0, "", Step.API
            return Reply(Step.API, "Telegram не принял api_id/api_hash. Проверь их на "
                                   "my.telegram.org и пришли ещё раз.", retry=True)
        except errors.PhoneNumberInvalidError:
            await client.disconnect()
            attempt.client = None
            return Reply(Step.PHONE, "Telegram говорит, что номер неверный. Ещё раз?",
                         retry=True)
        except errors.PhoneNumberBannedError:
            await self.cancel(chat_id)
            return Reply(Step.ABORTED, "Этот номер заблокирован в Telegram.")
        attempt.phone, attempt.code_hash = phone, sent.phone_code_hash
        attempt.step = Step.CODE
        where = _CODE_WHERE.get(type(sent.type).__name__, "в Telegram")
        return Reply(Step.CODE, (
            f"Код ушёл {where}.\n\n"
            "<b>Пришли его с пробелами между цифрами</b>: <code>1 2 3 4 5</code>. "
            "Если отправить цифры подряд, Telegram сочтёт код утёкшим и аннулирует — "
            "вход сорвётся без объяснения причин."))

    async def _on_code(self, chat_id: int, attempt: _Attempt, text: str) -> Reply:
        code = parse_code(text)
        if code is None:
            return Reply(Step.CODE, "Код — это 5 цифр. Пришли с пробелами: "
                                    "<code>1 2 3 4 5</code>.", retry=True)
        assert attempt.client is not None
        try:
            await attempt.client.sign_in(phone=attempt.phone, code=code,
                                         phone_code_hash=attempt.code_hash)
        except errors.SessionPasswordNeededError:
            attempt.step = Step.PASSWORD
            return Reply(Step.PASSWORD, "На аккаунте облачный пароль (двухэтапная "
                                        "проверка). Пришли его.\n\n"
                                        "<i>Сообщение сотру сразу после чтения.</i>")
        except errors.PhoneCodeInvalidError:
            return Reply(Step.CODE, "Код не подошёл. Проверь и пришли ещё раз, "
                                    "с пробелами.", retry=True)
        except errors.PhoneCodeExpiredError:
            await self.cancel(chat_id)
            return Reply(Step.ABORTED, "Код истёк — скорее всего, его отправили цифрами "
                                       "подряд и Telegram его аннулировал. Начни заново и "
                                       "пришли новый код с пробелами.")
        except errors.PhoneNumberUnoccupiedError:
            await self.cancel(chat_id)
            return Reply(Step.ABORTED, "На этот номер нет аккаунта Telegram.")
        return await self._finish(chat_id, attempt)

    async def _on_password(self, chat_id: int, attempt: _Attempt, text: str) -> Reply:
        assert attempt.client is not None
        try:
            await attempt.client.sign_in(password=text)
        except errors.PasswordHashInvalidError:
            return Reply(Step.PASSWORD, "Пароль не подошёл. Ещё раз?", retry=True)
        return await self._finish(chat_id, attempt)

    async def _finish(self, chat_id: int, attempt: _Attempt) -> Reply:
        client = attempt.client
        assert client is not None
        me = await client.get_me()
        creds = Credentials(
            api_id=attempt.api_id, api_hash=attempt.api_hash,
            session=client.session.save(),
            user_id=me.id, username=me.username, name=utils.get_display_name(me),
        )
        self._store.save(creds)
        await self.cancel(chat_id)
        log.info("userbot.login: success account=%s", creds.label)
        return Reply(Step.DONE, f"Вошёл как <b>{creds.label}</b>.", creds=creds)
