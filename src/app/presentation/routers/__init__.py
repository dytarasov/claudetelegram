"""Сборка роутеров в одно дерево.

Интерфейс — чистый диалог: слэш-команд и меню больше нет (просьба хозяина).
Осталось только то, что нужно самому диалогу и кнопкам-подтверждениям:
  • text_router   — любой текст уходит в сессию Claude (всегда последний);
  • files_router  — голос/фото/документы в диалог (плюс отмена STT кнопкой);
  • ui_router     — колбэки экранов, которые шлются по делу (откат, подтверждения);
  • userbot_router — колбэки аккаунта: одобрение отправки, вход, тумблеры Сасси;
  • input_router  — ответ на вопрос кнопки (ask:…), иначе уходит дальше.
"""
from __future__ import annotations

from aiogram import Router

from . import (files_router, input_router, text_router, ui_router, userbot_router)


def build_root_router() -> Router:
    root = Router(name="root")
    root.include_routers(
        userbot_router.router,
        ui_router.router,
        files_router.router,
        input_router.router,  # ответ на вопрос кнопки, иначе пропускает дальше
        text_router.router,   # всегда последний: ловит любой текст
    )
    return root
