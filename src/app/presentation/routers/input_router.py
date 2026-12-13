"""Ответ на вопрос кнопки: текст, которого кнопка собрать не может.

Роутер стоит между командами и text_router. Логика простая: если для этого чата
чего-то ждут — забираем реплику себе, иначе пропускаем дальше, в сессию.

Пропуск сделан через SkipHandler, а не через возврат из обработчика: в aiogram
обработчик, который вошёл в фильтр, считается сработавшим, и обычное сообщение
молча пропало бы, не дойдя до Claude. Это ровно тот случай, когда «ничего не
делать» надо делать явно.

Команды сюда не попадают намеренно: если человек, вместо ответа на вопрос,
набрал /status, значит он передумал. Ожидание снимается, команда работает как
обычно.

Само действие живёт в actions.py и общее с командами: здесь только маршрут
«какое ожидание → какое действие».
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import Message
from dishka.integrations.aiogram import FromDishka

from ...domain.ports import DiaryRepository
from ...infrastructure.apple.caldav import AppleReminders
from ...infrastructure.telegram.sender import MessageSender
from ...services.conversation import ConversationService
from ...services.emotion_advice import EmotionAdvisor
from ...services.emotion_diary import save_feeling, save_note
from ...services.journal import JournalService
from ...services.pending import PendingInput
from ...infrastructure.userbot.login import LoginFlow
from ...services.terms import TermsService
from ...services.userbot import UserbotService
from ...services.when import WhenParser
from ...settings import Settings
from . import actions, userbot_router

log = logging.getLogger(__name__)

router = Router(name="input")


@router.message(F.text)
async def on_answer(message: Message, pending: FromDishka[PendingInput],
                    journal: FromDishka[JournalService],
                    apple: FromDishka[AppleReminders],
                    parser: FromDishka[WhenParser],
                    terms: FromDishka[TermsService],
                    conversation: FromDishka[ConversationService],
                    login: FromDishka[LoginFlow],
                    userbot: FromDishka[UserbotService],
                    diary: FromDishka[DiaryRepository],
                    advisor: FromDishka[EmotionAdvisor],
                    settings: FromDishka[Settings],
                    sender: FromDishka[MessageSender]) -> None:
    text = (message.text or "").strip()
    chat_id = message.chat.id

    # Причина к оценке дневника — это ОТВЕТ (reply) на сам пинг. Проверяем раньше
    # всего: обычная реплика ассистенту (не reply) сюда не попадёт, а ответ на
    # пинг не уйдёт в сессию. Так лечится прежний перехват «следующей репликой».
    if message.reply_to_message is not None:
        entry = await diary.awaiting_note(chat_id, message.reply_to_message.message_id)
        if entry is not None and entry.id is not None:
            await save_note(diary, sender, chat_id, entry.id, text, advisor)
            return
        item = await advisor.pending(chat_id, message.reply_to_message.message_id)
        if item is not None:
            await save_feeling(diary, sender, advisor, chat_id,
                               message.reply_to_message.message_id, item, text)
            return

    if text.startswith("/"):
        # Передумал: снимаем ожидание и отдаём команду её обработчику.
        if pending.cancel(chat_id):
            log.debug("input: pending cancelled by command %s", text.split()[0])
        raise SkipHandler

    action = pending.take(chat_id)
    if action is None:
        raise SkipHandler

    if action == "recall":
        screen = await actions.recall(text, journal)
    elif action == "note":
        screen = await actions.note(text, journal)
    elif action == "term":
        screen = await actions.term(text, terms)
    elif action == "remind":
        screen = await actions.remind(text, apple, parser, settings)
    elif action == "cd":
        screen = await actions.cd(text, conversation)
    elif action == userbot_router.PENDING_ACTION:
        # Шаг входа в аккаунт Telegram. Сообщение с секретом там же и стирается.
        screen = await userbot_router.handle_input(message, text, login, pending, userbot)
    else:
        # Ожидание пережило выкатку, в которой действие переименовали. Реплика
        # ценнее ожидания — отдаём её в сессию, а не теряем.
        log.warning("input: unknown pending action %r, passing text to session", action)
        raise SkipHandler
    await actions.show(sender, chat_id, screen)
