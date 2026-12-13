"""Распознавание речи как один порт с двумя движками и понятной политикой.

Политика: задан GigaAM (контейнер рядом) — сначала он; дальше — есть ключ облачного STT — идём в облако (OpenRouter по умолчанию), оно
быстрее и не грузит сервер; сорвалось и разрешён откат — доделываем локально.
Роутеру всё это знать не нужно, он видит только transcribe().
"""
from __future__ import annotations

import logging
from pathlib import Path

from ...settings import Settings
from .base import STTError
from .cloud_engine import CloudTranscriber
from .gigaam_engine import GigaAMTranscriber
from .local_engine import LocalWhisperTranscriber

log = logging.getLogger(__name__)


class SpeechService:
    """Реализация порта SpeechToText."""

    def __init__(self, settings: Settings, cloud: CloudTranscriber,
                 local: LocalWhisperTranscriber, gigaam: GigaAMTranscriber | None = None) -> None:
        self._s = settings
        self._cloud = cloud
        self._local = local
        self._gigaam = gigaam

    async def transcribe(self, path: Path) -> str:
        """Отдаёт ровно то, что услышала модель.

        Термины чинит ConversationService: правило одно и то же для любого
        движка, а решение «как подать реплику модели» — не дело распознавалки.
        """
        language = self._s.stt_language
        if self._gigaam is not None and self._gigaam.usable:
            try:
                text = await self._gigaam.transcribe(path, language)
                if text:
                    return text
                log.warning("GigaAM вернул пустой текст — пробую следующий движок")
            except STTError as exc:
                log.warning("GigaAM не справился (%s) — пробую следующий движок", exc)
        if self._cloud.usable:
            try:
                return await self._cloud.transcribe(path, language)
            except STTError as exc:
                if not self._s.local_stt_fallback:
                    raise
                log.warning("облачный STT не справился (%s) — падаю на локальный движок", exc)
        return await self._local.transcribe(path, language)

    async def transcribe_timed(self, path: Path) -> list[tuple[float, float, str]] | None:
        """Речь фразами со временем — только GigaAM умеет. None — нет такого
        движка или он не справился: тогда время добывают нарезкой по паузам."""
        if self._gigaam is None or not self._gigaam.usable:
            return None
        try:
            return await self._gigaam.transcribe_timed(path)
        except STTError as exc:
            log.warning("GigaAM со временем не справился (%s)", exc)
            return None

    def backend_name(self) -> str:
        if self._gigaam is not None and self._gigaam.usable:
            return "gigaam:v4_rnnt"
        return (f"cloud:{self._s.stt_model}" if self._cloud.usable
                else f"local:{self._s.local_stt_model}")

    async def warm_up(self) -> None:
        if not self._cloud.usable and not (self._gigaam and self._gigaam.usable):
            await self._local.warm_up()
