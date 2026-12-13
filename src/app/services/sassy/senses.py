"""Чувства Сасси: послушать голосовое, посмотреть картинку, вспомнить цитату.

Без этого он получал «[голосовое]» и «[фото]» и отвечал вслепую — это выдавало
его сильнее всего. Всё здесь — украшение: сорвалось — остаётся пометка, и
ответ всё равно уходит.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from ...infrastructure.userbot.client import media_kind
from .env import Env
from .transcript import image_mime

log = logging.getLogger(__name__)

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# Стикер не смотрим: Сасси начал их описывать («причёска у дамы на стикере
# огонь»), а стикер — эмоция, её хватает эмодзи из подписи стикера.
VISUAL = ("photo", "video", "gif", "video_note")


@dataclass(slots=True)
class Perceived:
    """Что Сасси понял из вложений и цитат новых сообщений."""
    extra: dict[int, str] = field(default_factory=dict)        # id → «что услышал/увидел»
    images: list[tuple[str, bytes]] = field(default_factory=list)
    quoted: dict[int, str] = field(default_factory=dict)       # id цитаты → её текст


class Senses:
    def __init__(self, env: Env, stt=None) -> None:
        self._env = env
        # Распознавание голосовых — тот же движок, что слушает человека в боте.
        self.stt = stt
        self._heard: dict[tuple[int, int], str] = {}

    async def perceive(self, client, entity, new: list, name: str) -> Perceived:
        """Послушать, посмотреть и понять, на что отвечают, — как человек.

        • Голосовое и кружочек — через распознавание речи бота; расшифровка
          кешируется, чтобы повторный проход не слушал заново.
        • Фото — байтами прямо в ход модели. Видео, гифка, кружочек, стикер —
          превью-кадром, который Telegram хранит при файле: качать само видео
          ради «посмотреть» незачем.
        • Цитаты: если человек ответил на сообщение, которого нет среди новых,
          достаём его текст, чтобы было понятно, про что реплика.
        Картинок не больше четырёх за ход, свежие важнее.
        """
        out = Perceived()
        visual = [m for m in new if not getattr(m, "out", False)
                  and media_kind(m) in VISUAL][-MAX_IMAGES:]
        for m in new:
            if getattr(m, "out", False):
                continue
            kind = media_kind(m)
            notes = []
            if kind in ("voice", "video_note"):
                heard = await self._listen(client, entity, m)
                if heard:
                    notes.append(heard)
            if m in visual:
                picture = await self._picture(client, m, kind)
                if picture is not None:
                    out.images.append(picture)
                    what = "картинка" if kind == "photo" else "кадр"
                    notes.append(f"{what} {len(out.images)} из приложенных, смотри")
            if notes:
                out.extra[m.id] = "; ".join(notes)
        out.quoted = await self._quotes(client, entity, new, name)
        return out

    async def _quotes(self, client, entity, new: list, name: str) -> dict[int, str]:
        seen = {m.id for m in new}
        wanted = sorted({t for m in new
                         if (t := getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None))
                         and t not in seen})[:10]
        if not wanted:
            return {}
        quoted = {}
        try:
            for q in await client.get_messages(entity, ids=wanted):
                if q is None:
                    continue
                who = "твоё" if getattr(q, "out", False) else name
                body = (getattr(q, "message", "") or "").strip()[:100] or \
                    f"[{media_kind(q) or 'вложение'}]"
                quoted[q.id] = f"— {who}: «{body}»"
        except Exception:                                          # noqa: BLE001
            log.warning("sassy.senses: quoted fetch failed", exc_info=True)
        return quoted

    async def _picture(self, client, msg, kind: str | None) -> tuple[str, bytes] | None:
        """Картинка для модели: фото целиком, остальное — превью-кадр."""
        try:
            data = (await client.download_media(msg, file=bytes) if kind == "photo"
                    else await client.download_media(msg, file=bytes, thumb=-1))
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.senses: picture download failed msg=%s: %s", msg.id, exc)
            return None
        mime = image_mime(data or b"")
        if mime is None or len(data) > MAX_IMAGE_BYTES:
            return None
        return mime, data

    async def _listen(self, client, entity, msg) -> str:
        key = (entity.id, msg.id)
        if key in self._heard:
            return self._heard[key]
        duration = getattr(getattr(msg, "file", None), "duration", None) or 0
        if duration > self._env.s.sassy_voice_max_s:
            heard = f"на {round(duration / 60)} мин, слушать не стал"
        elif self.stt is None:
            heard = ""
        else:
            heard = await self._transcribe(client, entity, msg)
        if len(self._heard) > 500:
            self._heard.clear()
        self._heard[key] = heard
        return heard

    async def _transcribe(self, client, entity, msg) -> str:
        folder = Path(self._env.s.sassy_home) / "inbox"
        folder.mkdir(parents=True, exist_ok=True)
        path = None
        try:
            path = await client.download_media(msg, file=str(folder / f"{entity.id}-{msg.id}"))
            text = (await self.stt.transcribe(Path(path))).strip()
            log.info("sassy.senses: voice transcribed user=%s msg=%s chars=%d",
                     entity.id, msg.id, len(text))
            return f"«{text}»" if text else "ничего не разобрать"
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.senses: voice transcription failed msg=%s: %s", msg.id, exc)
            return "не расслышал, плохо слышно"
        finally:
            # Чужие голосовые на диске не храним: расшифровка уже есть.
            if path:
                Path(path).unlink(missing_ok=True)
