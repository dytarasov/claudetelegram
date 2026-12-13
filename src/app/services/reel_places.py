"""Места из рилса Instagram (или любого видео) — сырьё, из которого я сам
собираю точки на карте (просьба хозяина 24.11: «научись забирать точки на
Google Maps из видео в Инстаграм»).

Что видео рассказывает о местах, лежит в трёх слоях, и ни один не полон:
описание и геометка поста, речь за кадром и надписи на кадрах. Сервис
раскладывает всё это в папку: info.txt (описание, геометка, автор),
transcript.txt и кадры frame_NN.jpg — кадры я потом смотрю глазами, названия
нахожу через google_places.search.

Ссылку качает yt-dlp. Instagram с серверных адресов отдаёт видео через раз
(429, «нужен вход») — тогда запасной путь: человек жмёт «Сохранить видео» и
присылает файл, а сюда приходит путь к нему.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..domain.ports import SpeechToText

log = logging.getLogger(__name__)

MAX_FRAMES = 16
SCENE = 0.3          # порог смены сцены для ffmpeg: ниже — больше кадров


class ReelError(RuntimeError):
    pass


@dataclass
class ReelDump:
    folder: Path
    caption: str = ""
    location: str = ""
    author: str = ""
    transcript: str = ""
    frames: list[Path] = field(default_factory=list)


async def _run(*cmd: str, timeout: float = 180) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise ReelError(f"{cmd[0]}: не уложился в {timeout:.0f} с") from None
    return proc.returncode or 0, out.decode(errors="ignore")


def _ytdlp() -> str:
    here = Path(__file__).resolve().parents[3] / "venv" / "bin" / "yt-dlp"
    return str(here) if here.exists() else (shutil.which("yt-dlp") or "yt-dlp")


async def download(url: str, folder: Path) -> tuple[Path, dict]:
    """Видео и метаданные поста по ссылке."""
    code, out = await _run(
        _ytdlp(), "--no-playlist", "--write-info-json", "-f", "mp4/best",
        "-o", str(folder / "video.%(ext)s"), url, timeout=240)
    videos = sorted(p for p in folder.glob("video.*") if p.suffix not in (".json", ".part"))
    if code or not videos:
        tail = out.strip().splitlines()[-1:] or [""]
        raise ReelError(f"не скачалось: {tail[0][:200]}")
    info: dict = {}
    for p in folder.glob("*.info.json"):
        try:
            info = json.loads(p.read_text())
        except ValueError:
            pass
    return videos[0], info


async def frames(video: Path, folder: Path) -> list[Path]:
    """Кадры на сменах сцены (там обычно новое место и новая надпись);
    мало смен — равномерно раз в 2 с."""
    for f in folder.glob("frame_*.jpg"):
        f.unlink()
    await _run("ffmpeg", "-loglevel", "error", "-i", str(video), "-vf",
               f"select='gt(scene,{SCENE})',scale=720:-2", "-vsync", "vfr",
               "-frames:v", str(MAX_FRAMES), str(folder / "frame_%02d.jpg"))
    got = sorted(folder.glob("frame_*.jpg"))
    if len(got) < 4:
        for f in got:
            f.unlink()
        await _run("ffmpeg", "-loglevel", "error", "-i", str(video), "-vf",
                   "fps=1/2,scale=720:-2", "-frames:v", str(MAX_FRAMES),
                   str(folder / "frame_%02d.jpg"))
        got = sorted(folder.glob("frame_*.jpg"))
    return got


async def audio(video: Path, folder: Path) -> Path | None:
    out = folder / "audio.ogg"
    code, _ = await _run("ffmpeg", "-loglevel", "error", "-y", "-i", str(video),
                         "-vn", "-ac", "1", "-c:a", "libopus", "-b:a", "48k", str(out))
    return out if code == 0 and out.exists() and out.stat().st_size > 2000 else None


class ReelPlaces:
    def __init__(self, stt: SpeechToText) -> None:
        self._stt = stt

    async def dump(self, source: str, folder: Path) -> ReelDump:
        folder.mkdir(parents=True, exist_ok=True)
        info: dict = {}
        if source.startswith(("http://", "https://")):
            video, info = await download(source, folder)
        else:
            video = Path(source)
            if not video.exists():
                raise ReelError(f"нет файла {source}")
        res = ReelDump(folder=folder)
        res.caption = (info.get("description") or info.get("title") or "").strip()
        res.location = str(info.get("location") or "")
        res.author = str(info.get("uploader") or info.get("channel") or "")
        res.frames = await frames(video, folder)
        sound = await audio(video, folder)
        if sound is not None:
            try:
                res.transcript = (await self._stt.transcribe(sound)).strip()
            except Exception as exc:  # noqa: BLE001 — без речи тоже работаем
                log.warning("reel: transcript failed: %s", exc)
        (folder / "info.txt").write_text(
            f"author: {res.author}\nlocation: {res.location}\n\n{res.caption}\n")
        (folder / "transcript.txt").write_text(res.transcript + "\n")
        return res
