"""Фича-флаг ядра Сасси: v1 (claude CLI) или v2 (свой агент на OpenRouter).

Переключается кнопкой на /sassy (значение в kv) или настройкой sassy_engine
(значение по умолчанию). Интерфейс у обоих ядер один — ask(), — поэтому
переключатель стоит на месте «мозга» для всех: ответы, возвраты, «написать
первым», рефлексия, карточки, день.

Модели у ядер разные: v1 знает «claude-opus-5-5», OpenRouter — нет. Поэтому
v2 модель от вызывающего не берёт и выбирает сам — по тому, с кем говорит.
Сессии тоже разные: переписка, начатая одним ядром, продолжается им же, а
при переключении другое ядро начинает свою сессию с короткой выжимки
переписки из Telegram (это делает сам Сасси, chat.py::_recap).
"""
from __future__ import annotations

import logging

from .tools import PeerContext

log = logging.getLogger(__name__)

KV_ENGINE = "sassy_chat:engine"
CLAUDE, AGENT = "claude", "agent"
TITLES = {CLAUDE: "Claude Code", AGENT: "агент v2 (OpenRouter)"}


class BrainSwitch:
    # Сасси передаёт контекст собеседника (для инструментов и гардов v2) только
    # тем мозгам, которые его принимают.
    accepts_peer = True

    def __init__(self, v1, v2, kv, default: str = CLAUDE) -> None:
        self.v1 = v1
        self.v2 = v2
        self._kv = kv
        self._default = default if default in TITLES else CLAUDE

    async def engine(self) -> str:
        chosen = await self._kv.get(KV_ENGINE) or self._default
        if chosen == AGENT and (self.v2 is None or not self.v2.available):
            return CLAUDE                   # нет ключа OpenRouter — работает v1
        return chosen if chosen in TITLES else CLAUDE

    async def set_engine(self, name: str) -> str:
        if name not in TITLES:
            raise ValueError(f"неизвестное ядро: {name}")
        await self._kv.set(KV_ENGINE, name)
        log.info("sassy.switch: engine set to %s", name)
        return await self.engine()

    async def ask(self, session_id: str | None, system: str, prompt: str,
                  model: str | None = None, images: list[tuple[str, bytes]] | None = None,
                  peer: PeerContext | None = None) -> tuple[str, str]:
        if await self.engine() == AGENT:
            return await self.v2.ask(session_id, system, prompt, None, images, peer)
        kwargs = {"model": model}
        if images:
            kwargs["images"] = images
        return await self.v1.ask(session_id, system, prompt, **kwargs)
