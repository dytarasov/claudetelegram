"""GigaAM — первый движок распознавания: отвечает он, облако не трогаем; молчит
или упал — дальше по старой цепочке (облако, потом локальный whisper)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.infrastructure.stt.base import STTError
from app.infrastructure.stt.service import SpeechService


class _Engine:
    def __init__(self, text=None, error=None, usable=True):
        self.text, self.error, self.usable, self.calls = text, error, usable, 0

    async def transcribe(self, path, language=None):
        self.calls += 1
        if self.error:
            raise STTError(self.error)
        return self.text


def _svc(giga, cloud, local):
    s = SimpleNamespace(stt_language="ru", local_stt_fallback=True, stt_model="w", local_stt_model="l")
    return SpeechService(s, cloud, local, giga)


async def test_gigaam_answers_first():
    giga, cloud, local = _Engine("привет"), _Engine("облако"), _Engine("локально")
    assert await _svc(giga, cloud, local).transcribe(Path("a.ogg")) == "привет"
    assert cloud.calls == 0 and local.calls == 0


async def test_gigaam_down_falls_back_to_cloud():
    giga, cloud, local = _Engine(error="недоступен"), _Engine("облако"), _Engine("локально")
    assert await _svc(giga, cloud, local).transcribe(Path("a.ogg")) == "облако"


async def test_gigaam_empty_and_no_cloud_goes_local():
    giga, cloud, local = _Engine(""), _Engine(usable=False), _Engine("локально")
    svc = _svc(giga, cloud, local)
    assert await svc.transcribe(Path("a.ogg")) == "локально"
    assert svc.backend_name() == "gigaam:v4_rnnt"
