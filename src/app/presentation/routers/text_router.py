"""Обычный текст — самый частый случай: всё, что не команда, уходит в сессию.

Роутер намеренно последний в цепочке: он ловит вообще любой текст, включая
несуществующие команды вроде /фигня — пусть с ними разбирается claude, а не
шаблонный ответ «неизвестная команда».

Склейка входящих переехала в batch.py и стала общей для текста, файлов и
голосовых: раньше она жила здесь и умела склеивать только текст, из-за чего
пересланная пачка «видео + сообщение» превращалась в два отдельных хода.
"""
from __future__ import annotations

from aiogram import F, Router
from aiogram.types import Message
from dishka.integrations.aiogram import FromDishka

from ...infrastructure.telegram.sender import MessageSender
from ...services.conversation import ConversationService
from ...settings import Settings
from . import batch

router = Router(name="text")


@router.message(F.text)
async def on_text(message: Message, conversation: FromDishka[ConversationService],
                  sender: FromDishka[MessageSender],
                  settings: FromDishka[Settings]) -> None:
    await batch.add(message, conversation, sender, message.text or "",
                    settings.coalesce_delay_s)
