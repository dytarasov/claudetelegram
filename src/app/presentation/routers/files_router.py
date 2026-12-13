"""Входящие файлы и голосовые, а также выдача файлов с сервера.

Всё присланное складывается в uploads/ под именем со штампом времени: так файлы
не перетирают друг друга, а claude получает обычный путь на диске и дальше
работает с ним как с любым другим файлом.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from datetime import datetime

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from dishka.integrations.aiogram import FromDishka

from ...domain.enums import TurnSource
from ...domain.ports import DiaryRepository, SpeechToText
from ...infrastructure.stt.base import STTError
from ...infrastructure.telegram import ui
from ...infrastructure.telegram.formatting import esc
from ...infrastructure.telegram.render import shorten
from ...infrastructure.telegram.sender import MessageSender
from ...services import events
from ...services.conversation import ConversationService
from ...services.emotion_advice import EmotionAdvisor
from ...services.emotion_diary import save_feeling, save_note
from ...services import video_sense
from ...settings import Settings
from . import batch

log = logging.getLogger(__name__)
router = Router(name="files")

# Telegram не примет документ больше 50 МБ; берём с запасом.
MAX_SEND_BYTES = 45 * 1024 * 1024

# Идущие распознавания голосовых: ключ (id входящего сообщения) → задача.
# Кнопка «Прервать» на статусе «распознаю…» отменяет именно свою задачу, а сам
# on_voice чистит запись в finally. Живёт в модуле, а не в БД: это состояние
# ровно на время одного распознавания, между перезапусками ему смысла нет.
_STT_JOBS: dict[int, asyncio.Task] = {}


async def _download(bot: Bot, file_id: str, path) -> None:
    """Скачать файл из Telegram с повтором: связь с их сервером иногда рвётся
    посреди ответа (12.12: ContentLengthError, «received 32479 of 51086 bytes»,
    Connection reset), и голосовое пропадало с первой же попытки."""
    for attempt in range(3):
        try:
            file = await bot.get_file(file_id)
            await bot.download_file(file.file_path, destination=path)
            return
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                raise
            log.warning("скачивание из Telegram оборвалось (%s), повтор %d", exc, attempt + 1)
            await asyncio.sleep(1 + attempt * 2)


def _cancel_stt_job(key: int) -> bool:
    """Отменить распознавание по ключу. True — было что отменять."""
    task = _STT_JOBS.get(key)
    if task is None or task.done():
        return False
    task.cancel()
    return True


@router.message(F.voice | F.audio)
async def on_voice(message: Message, bot: FromDishka[Bot], stt: FromDishka[SpeechToText],
                   settings: FromDishka[Settings], conversation: FromDishka[ConversationService],
                   diary: FromDishka[DiaryRepository],
                   advisor: FromDishka[EmotionAdvisor],
                   sender: FromDishka[MessageSender]) -> None:
    # Голосовое-ОТВЕТ (reply) на пинг дневника — это причина, а не реплика в
    # сессию: расшифруем и подошьём к записи, а не отдадим Claude. Обычное
    # голосовое (не reply на пинг) идёт дальше как всегда.
    note_entry_id = None
    feeling = None
    if message.reply_to_message is not None:
        entry = await diary.awaiting_note(message.chat.id, message.reply_to_message.message_id)
        if entry is not None:
            note_entry_id = entry.id
        else:
            feeling = await advisor.pending(message.chat.id, message.reply_to_message.message_id)

    media = message.voice or message.audio or message.video_note
    suffix = ".oga" if message.voice else (".mp4" if message.video_note else ".audio")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    path = settings.upload_dir / f"voice-{stamp}-{message.message_id}{suffix}"

    events.voice_received(float(getattr(media, "duration", 0) or 0))
    started = time.monotonic()
    # Статус с кнопкой «Прервать»: распознавание бывает долгим (скачивание +
    # облако до 3 минут), и человек должен уметь его оборвать, не дожидаясь.
    key = message.message_id
    status = await sender.send(
        message.chat.id, "<i>распознаю…</i>",
        reply_to_message_id=message.message_id,
        reply_markup=ui.keyboard([ui.button("Прервать", f"stt:cancel:{key}", ui.DANGER)]),
    )

    async def _recognize() -> str:
        await _download(bot, media.file_id, path)
        return (await stt.transcribe(path)).strip()

    # Отдельной задачей — чтобы кнопка могла её отменить. await на самой задаче,
    # поэтому отмена прилетает сюда как CancelledError, а не роняет ход.
    task = asyncio.create_task(_recognize())
    _STT_JOBS[key] = task
    try:
        # Распознавание занимает десятки секунд; на это время склейка в чате
        # держится открытой — иначе текст, дописанный следом за голосовым,
        # ушёл бы отдельным ходом.
        with batch.downloading(message.chat.id):
            text = await task
    except asyncio.CancelledError:
        await sender.send(message.chat.id, "<i>распознавание прервано</i>")
        return
    except STTError as exc:
        await sender.send(message.chat.id, f"<b>Не расшифровал</b>: {esc(str(exc))}")
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("не смог расшифровать голосовое")
        await sender.send(message.chat.id, f"<b>Не расшифровал</b>: <code>{esc(str(exc))}</code>")
        return
    finally:
        _STT_JOBS.pop(key, None)
        path.unlink(missing_ok=True)
        if status:
            with contextlib.suppress(TelegramBadRequest):
                await bot.delete_message(message.chat.id, status.message_id)

    if not text:
        events.voice_empty()
        await sender.send(message.chat.id, "<i>тишина — ничего не распознал</i>")
        return
    events.voice_recognized(len(text), time.monotonic() - started, 0)
    if message.caption:
        text = f"{text}\n\n{message.caption}"
    if note_entry_id is not None:
        # Это причина к оценке дневника (reply на пинг), а не реплика в сессию.
        await save_note(diary, sender, message.chat.id, note_entry_id, text, advisor)
        return
    if feeling is not None:
        # Ответ голосом на уточняющий вопрос о чувстве — шаг 2 разбора дневника.
        await save_feeling(diary, sender, advisor, message.chat.id,
                           message.reply_to_message.message_id, feeling, text)
        return
    # Расшифровка — в сворачиваемой цитате: короткая видна целиком, длинная
    # диктовка не занимает экран, но раскрывается касанием для проверки.
    await batch.add(message, conversation, sender, text, settings.coalesce_delay_s,
                    source=TurnSource.VOICE,
                    note=ui.quote(f"<i>{esc(shorten(text, 900))}</i>"))


@router.callback_query(F.data.startswith("stt:cancel:"))
async def on_stt_cancel(callback: CallbackQuery) -> None:
    """Кнопка «Прервать» на статусе «распознаю…»: отменить именно это распознавание."""
    try:
        key = int((callback.data or "").rsplit(":", 1)[-1])
    except ValueError:
        await callback.answer("не понял")
        return
    await callback.answer("прерываю…" if _cancel_stt_job(key) else "уже готово")


@router.message(F.video | F.video_note)
async def on_video(message: Message, bot: FromDishka[Bot], stt: FromDishka[SpeechToText],
                   settings: FromDishka[Settings], conversation: FromDishka[ConversationService],
                   diary: FromDishka[DiaryRepository],
                   advisor: FromDishka[EmotionAdvisor],
                   sender: FromDishka[MessageSender]) -> None:
    """Видео и кружок: раскадровка листом + речь, и всё это — в сессию.

    Кружок-ответ на пинг дневника — по-прежнему только речь (это причина к
    оценке, а не реплика): отдаём его голосовому пути целиком.
    """
    if message.video_note and message.reply_to_message is not None:
        reply_id = message.reply_to_message.message_id
        if (await diary.awaiting_note(message.chat.id, reply_id) is not None
                or await advisor.pending(message.chat.id, reply_id) is not None):
            await on_voice(message, bot, stt, settings, conversation, diary, advisor, sender)
            return

    kind = "video_note" if message.video_note else "video"
    media = message.video_note or message.video
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = settings.upload_dir / f"{kind}-{stamp}-{message.message_id}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "video.mp4"

    key = message.message_id
    status = await sender.send(
        message.chat.id, "<i>смотрю видео…</i>", reply_to_message_id=message.message_id,
        reply_markup=ui.keyboard([ui.button("Прервать", f"stt:cancel:{key}", ui.DANGER)]),
    )

    async def _look() -> video_sense.VideoSense:
        await _download(bot, media.file_id, path)
        return await video_sense.sense(path, folder, stt)

    task = asyncio.create_task(_look())
    _STT_JOBS[key] = task
    try:
        with batch.downloading(message.chat.id):
            res = await task
    except asyncio.CancelledError:
        await sender.send(message.chat.id, "<i>просмотр прерван</i>")
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("не смог разобрать видео")
        await sender.send(message.chat.id, f"<b>Не разобрал видео</b>: <code>{esc(str(exc))}</code>")
        return
    finally:
        _STT_JOBS.pop(key, None)
        if status:
            with contextlib.suppress(TelegramBadRequest):
                await bot.delete_message(message.chat.id, status.message_id)

    events.file_received(path.name, path.stat().st_size if path.exists() else 0)
    note = (ui.quote(f"<i>{esc(shorten(res.transcript, 900))}</i>") if res.transcript
            else f"<i>{'кружок' if kind == 'video_note' else 'видео'} без речи</i>")
    await batch.add(message, conversation, sender,
                    video_sense.prompt(res, path, kind, message.caption or ""),
                    settings.coalesce_delay_s,
                    source=TurnSource.FILE, note=note)


@router.message(F.document | F.photo)
async def on_file(message: Message, bot: FromDishka[Bot], settings: FromDishka[Settings],
                  conversation: FromDishka[ConversationService],
                  sender: FromDishka[MessageSender]) -> None:
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    if message.document:
        file_id, name = message.document.file_id, (message.document.file_name or f"file-{stamp}")
    else:
        file_id, name = message.photo[-1].file_id, f"photo-{stamp}.jpg"

    # Имя из Telegram может содержать что угодно, вплоть до слэшей.
    safe_name = re.sub(r"[^\w.\-]+", "_", name)[:120]
    # id сообщения в имени: альбом приходит пачкой в одну секунду, и без него
    # фото перезаписывали друг друга — от 9 оставалось одно (25.11).
    path = settings.upload_dir / f"{stamp}-{message.message_id}-{safe_name}"
    # Пока файл качается, склейка в этом чате не закрывается: подпись или
    # следующее сообщение пересылки иначе уехали бы в свой ход раньше, чем
    # приедет сам файл (видео на десяток мегабайт качается дольше любого
    # разумного окна ожидания).
    try:
        with batch.downloading(message.chat.id):
            await _download(bot, file_id, path)
    except Exception as exc:  # noqa: BLE001
        await sender.send(message.chat.id, f"<b>Не скачал файл</b>: <code>{esc(str(exc))}</code>")
        return

    events.file_received(path.name, path.stat().st_size)
    prompt = f"Я прислал файл: {path}"
    if (message.caption or "").strip():
        prompt += f"\n\n{message.caption.strip()}"
    await batch.add(message, conversation, sender, prompt, settings.coalesce_delay_s,
                    source=TurnSource.FILE, note=f"<code>{esc(str(path))}</code>")
