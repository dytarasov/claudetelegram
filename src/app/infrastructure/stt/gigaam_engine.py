"""GigaAM (Сбер) в docker-контейнере рядом с ботом — по просьбе хозяина 04.12.2026.

Контейнер tgassistant-gigaam (docker/gigaam) слушает 127.0.0.1 и отдаёт
POST /transcribe → {"text": ...}; модель v4_rnnt, длинные записи режет её же VAD.
На русском он точнее Whisper и на нашем CPU быстрее реального времени в ~13 раз,
поэтому стоит первым. Не отвечает — SpeechService идёт к следующему движку.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import aiohttp

from ...settings import Settings
from .base import STTError
from .cloud_engine import extract_text

log = logging.getLogger(__name__)


class GigaAMTranscriber:
    def __init__(self, settings: Settings) -> None:
        self._s = settings

    @property
    def usable(self) -> bool:
        return bool(self._s.gigaam_url)

    async def transcribe(self, path: Path, language: str | None = None) -> str:
        return extract_text(await self._post(path, ""))

    async def transcribe_timed(self, path: Path) -> list[tuple[float, float, str]] | None:
        """Фразы со временем от начала файла. None — контейнер старый (не знает
        timestamps) или ответ не разобрать: вызывающий режет звук по паузам сам."""
        try:
            data = json.loads(await self._post(path, "?timestamps=1"))
        except ValueError:
            return None
        phrases = data.get("phrases") if isinstance(data, dict) else None
        if not isinstance(phrases, list):
            return None
        out = []
        for p in phrases:
            try:
                text = str(p["text"]).strip()
                if text:
                    out.append((float(p["start"]), float(p["end"]), text))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    async def _post(self, path: Path, query: str) -> str:
        audio = Path(path)
        form = aiohttp.FormData()
        form.add_field("file", audio.read_bytes(), filename=audio.name,
                       content_type="application/octet-stream")
        url = self._s.gigaam_url.rstrip("/") + "/transcribe" + query
        try:
            timeout = aiohttp.ClientTimeout(total=300)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, data=form) as resp:
                    body = (await resp.text()).strip()
                    if resp.status >= 400:
                        raise STTError(f"GigaAM вернул {resp.status}: {body[:200]}")
                    return body
        except asyncio.TimeoutError as exc:
            raise STTError("GigaAM не ответил за 5 минут") from exc
        except aiohttp.ClientError as exc:
            raise STTError(f"GigaAM недоступен: {exc}") from exc
