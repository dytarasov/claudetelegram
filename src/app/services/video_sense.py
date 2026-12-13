"""Видео и кружочки глазами и ушами: раскадровка одним листом плюс речь.

Раньше кружочек только расшифровывался (картинку я не видел вовсе), а видео
приходило голым путём к файлу. Теперь из ролика собирается папка:

    sheet.jpg        раскадровка — кадры через равные промежутки сеткой,
                     у каждого метка времени; одного взгляда хватает на весь ролик
    frame_NN.jpg     те же кадры крупнее — если на листе мелко
    transcript.txt   речь по времени: «0:05–0:11 текст» построчно

Синхронность речи и кадров. Основной путь — GigaAM со временем слов
(transcribe_timed): фразы с началом и концом от модели. Если его нет или он
лёг (облако и whisper отдают голый текст), время берём сами: звук режется по паузам (ffmpeg
silencedetect) на фразы, каждая фраза распознаётся отдельно, и её начало и
конец известны точно — мы же и резали. Режем по тишине, а не по часам, чтобы
не рубить слово пополам. Пауз нет — длинная фраза делится по MAX_PHRASE.

Кадры равномерные, а не по сменам сцены: так у каждого известно время, и в
кружочке (одна сцена, человек в кадре) их всё равно получается сколько надо.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..domain.ports import SpeechToText
from .reel_places import ReelError, _run, audio

log = logging.getLogger(__name__)

FRAME_WIDTH = 480
SILENCE_DB = -35        # тише этого — пауза
SILENCE_MIN = 0.4       # пауза короче — не пауза, а вдох внутри фразы
MIN_PHRASE = 2.5        # фразы короче склеиваем с соседней: распознаванию нужен контекст
MAX_PHRASE = 15.0       # длиннее режем: иначе время внутри фразы снова размыто
MAX_PHRASES = 24
STT_PARALLEL = 4
COLUMNS = 3
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


@dataclass
class VideoSense:
    folder: Path
    duration: float = 0.0
    transcript: str = ""
    speech: list[tuple[float, float, str]] = field(default_factory=list)
    sheet: Path | None = None
    frames: list[tuple[float, Path]] = field(default_factory=list)


def frame_count(duration: float) -> int:
    """Сколько кадров: короткому хватит шести, длинному — до двенадцати."""
    if duration <= 15:
        return 6
    if duration <= 60:
        return 9
    return 12


def moments(duration: float, n: int) -> list[float]:
    """Середины n равных отрезков: первый и последний кадр не попадают на
    чёрную склейку в самом начале и конце."""
    if duration <= 0:
        return [0.0]
    return [round(duration * (i + 0.5) / n, 2) for i in range(n)]


def fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


async def probe_duration(video: Path) -> float:
    code, out = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration",
                           "-of", "default=nw=1:nk=1", str(video), timeout=30)
    try:
        return float(out.strip().splitlines()[0]) if code == 0 else 0.0
    except (ValueError, IndexError):
        return 0.0


async def grab(video: Path, at: float, out: Path) -> bool:
    code, _ = await _run("ffmpeg", "-loglevel", "error", "-y", "-ss", f"{at:.2f}",
                         "-i", str(video), "-frames:v", "1",
                         "-vf", f"scale={FRAME_WIDTH}:-2", "-q:v", "4", str(out), timeout=60)
    return code == 0 and out.exists() and out.stat().st_size > 0


def parse_silences(log: str, duration: float) -> list[tuple[float, float]]:
    """Вывод silencedetect → паузы [(начало, конец)]. Незакрытая к концу
    файла пауза тянется до конца."""
    out: list[tuple[float, float]] = []
    start = None
    for line in log.splitlines():
        if "silence_start:" in line:
            try:
                start = float(line.split("silence_start:")[1].split()[0])
            except (ValueError, IndexError):
                start = None
        elif "silence_end:" in line and start is not None:
            try:
                end = float(line.split("silence_end:")[1].split()[0])
            except (ValueError, IndexError):
                continue
            out.append((max(0.0, start), end))
            start = None
    if start is not None:
        out.append((max(0.0, start), duration))
    return out


def phrases(silences: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    """Отрезки речи между паузами: короткие склеены, длинные порезаны.

    Края фразы чуть заходят в паузу (на 0.15 с): иначе первая согласная или
    окончание слова срезались бы на пороге тишины.
    """
    if duration <= 0:
        return []
    spans: list[list[float]] = []
    cur = 0.0
    for s, e in sorted(silences):
        if s - cur > 0.3:
            spans.append([cur, s])
        cur = max(cur, e)
    if duration - cur > 0.3:
        spans.append([cur, duration])
    merged: list[list[float]] = []
    for span in spans:
        if merged and (merged[-1][1] - merged[-1][0] < MIN_PHRASE
                       or span[1] - span[0] < MIN_PHRASE) \
                and span[1] - merged[-1][0] <= MAX_PHRASE:
            merged[-1][1] = span[1]
        else:
            merged.append(span)
    out: list[tuple[float, float]] = []
    for s, e in merged:
        while e - s > MAX_PHRASE:
            out.append((s, s + MAX_PHRASE))
            s += MAX_PHRASE
        out.append((s, e))
    pad = [(max(0.0, s - 0.15), min(duration, e + 0.15)) for s, e in out]
    if len(pad) > MAX_PHRASES:  # очень длинное видео: время грубее, но всё слышно
        step = -(-len(pad) // MAX_PHRASES)
        pad = [(pad[i][0], pad[min(i + step, len(pad)) - 1][1]) for i in range(0, len(pad), step)]
    return pad


async def detect_silences(video: Path, duration: float) -> list[tuple[float, float]]:
    code, out = await _run("ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-vn",
                           "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN}",
                           "-f", "null", "-", timeout=120)
    return parse_silences(out, duration) if code == 0 else []


async def cut_audio(video: Path, start: float, end: float, out: Path) -> bool:
    code, _ = await _run("ffmpeg", "-loglevel", "error", "-y", "-ss", f"{start:.2f}",
                         "-to", f"{end:.2f}", "-i", str(video), "-vn", "-ac", "1",
                         "-c:a", "libopus", "-b:a", "48k", str(out), timeout=60)
    return code == 0 and out.exists() and out.stat().st_size > 500


def contact_sheet(frames: list[tuple[float, Path]], out: Path) -> Path | None:
    """Кадры сеткой по COLUMNS в ряд, метка времени в углу каждого."""
    if not frames:
        return None
    images = [(t, Image.open(p).convert("RGB")) for t, p in frames]
    w = max(im.width for _, im in images)
    h = max(im.height for _, im in images)
    cols = min(COLUMNS, len(images))
    rows = -(-len(images) // cols)
    gap = 6
    sheet = Image.new("RGB", (cols * w + (cols - 1) * gap, rows * h + (rows - 1) * gap), "white")
    try:
        font = ImageFont.truetype(FONT, max(16, w // 18))
    except OSError:
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(sheet)
    for i, (t, im) in enumerate(images):
        x, y = (i % cols) * (w + gap), (i // cols) * (h + gap)
        sheet.paste(im, (x, y))
        label = fmt_time(t)
        box = draw.textbbox((0, 0), label, font=font)
        bw, bh = box[2] - box[0] + 12, box[3] - box[1] + 10
        draw.rectangle((x + 6, y + 6, x + 6 + bw, y + 6 + bh), fill=(0, 0, 0))
        draw.text((x + 12, y + 8 - box[1] + 3), label, fill="white", font=font)
        im.close()
    sheet.save(out, "JPEG", quality=82)
    return out


async def sense(video: Path, folder: Path, stt: SpeechToText | None) -> VideoSense:
    """Разобрать ролик в папку. Без речи и даже без кадров тоже работаем —
    что не вышло, то пусто, а не исключение."""
    folder.mkdir(parents=True, exist_ok=True)
    res = VideoSense(folder=folder, duration=await probe_duration(video))
    n = frame_count(res.duration)

    async def take(i: int, at: float) -> tuple[float, Path] | None:
        out = folder / f"frame_{i + 1:02d}.jpg"
        return (at, out) if await grab(video, at, out) else None

    gate = asyncio.Semaphore(STT_PARALLEL)

    async def phrase(i: int, start: float, end: float) -> tuple[float, float, str] | None:
        out = folder / f"speech_{i:02d}.ogg"
        async with gate:
            try:
                if not await cut_audio(video, start, end, out):
                    return None
                text = (await stt.transcribe(out)).strip()
            except Exception as exc:  # noqa: BLE001 — одна фраза не роняет остальные
                log.warning("video: phrase %.1f–%.1f failed: %s", start, end, exc)
                return None
            finally:
                out.unlink(missing_ok=True)
        return (start, end, text) if text else None

    async def hear() -> list[tuple[float, float, str]]:
        if stt is None:
            return []
        timed = getattr(stt, "transcribe_timed", None)
        if timed is not None:
            sound = await audio(video, folder)
            if sound is not None:
                try:
                    got = await timed(sound)
                finally:
                    sound.unlink(missing_ok=True)
                if got is not None:      # GigaAM дал время слов — точнее нарезки
                    return got
        spans = phrases(await detect_silences(video, res.duration), res.duration)
        if not spans and res.duration > 0:   # тишины не нашли или звука нет — целиком
            spans = phrases([], res.duration)
        got = await asyncio.gather(*(phrase(i, s, e) for i, (s, e) in enumerate(spans)))
        heard = [g for g in got if g]
        if heard or not spans:
            return heard
        # Ни одна фраза не распозналась (короткие куски иногда не даются
        # движку) — последняя попытка целиком, без времени внутри.
        sound = await audio(video, folder)
        if sound is None:
            return []
        try:
            text = (await stt.transcribe(sound)).strip()
        except Exception as exc:  # noqa: BLE001 — немое видео тоже видео
            log.warning("video: transcript failed: %s", exc)
            return []
        finally:
            sound.unlink(missing_ok=True)
        return [(0.0, res.duration, text)] if text else []

    try:
        *shots, res.speech = await asyncio.gather(
            *(take(i, at) for i, at in enumerate(moments(res.duration, n))), hear())
    except ReelError as exc:
        log.warning("video: %s", exc)
        shots = []
    res.frames = [s for s in shots if s]
    res.transcript = " ".join(t for _, _, t in res.speech)
    if res.frames:
        res.sheet = await asyncio.to_thread(contact_sheet, res.frames, folder / "sheet.jpg")
    (folder / "transcript.txt").write_text(speech_lines(res) + "\n")
    return res


def speech_lines(res: VideoSense) -> str:
    return "\n".join(f"{fmt_time(s)}–{fmt_time(e)} «{t}»" for s, e, t in res.speech)


def prompt(res: VideoSense, video: Path, kind: str, caption: str = "") -> str:
    """Реплика в сессию: что прислали, что сказано и где смотреть."""
    what = "кружок" if kind == "video_note" else "видео"
    lines = [f"Я прислал {what} ({fmt_time(res.duration)})."]
    if res.speech:
        lines.append("Речь по времени (распознана автоматически, возможны ошибки):")
        lines.append(speech_lines(res))
    else:
        lines.append("Речи нет или не разобрал.")
    if res.sheet:
        lines.append(f"Раскадровка ({len(res.frames)} кадров сеткой, время в углу): {res.sheet}")
        lines.append(f"Кадры крупнее, время → файл в {res.folder}: " + " · ".join(
            f"{fmt_time(t)} {p.name}" for t, p in res.frames))
    lines.append(f"Само видео: {video}")
    if caption.strip():
        lines.append("")
        lines.append(caption.strip())
    return "\n".join(lines)
