"""Память по картинкам: присланные фото и кадры видео/кружков (12.12).

Файлы и так лежат в uploads/ — здесь они получают вектор SigLIP2 и связь с
ходом, в котором пришли. Поиск — словами («фото меню в Бангкоке») или «похожее
на эту картинку». Расшифровки речи уже живут в памяти репликами (голосовое и
речь из видео приходят текстом хода и режутся в chunks), поэтому кадр лишь
несёт рядом свою фразу — подпись, чтобы найденное было понятно без просмотра.

Индексация — фоном вместе с текстовой (main.index_memory): новых файлов мало,
круг почти всегда пустой.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..infrastructure.llm.image_embedder import ImageEmbedder
from ..infrastructure.repositories.media import PgMediaRepository

log = logging.getLogger(__name__)

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp"}
STAMP = re.compile(r"(\d{8}-\d{6})")
FRAME = re.compile(r"frame_(\d+)\.jpg$")
SPEECH = re.compile(r"(\d+):(\d\d)–(\d+):(\d\d)\s+«?(.*?)»?$")
BATCH = 32


def _stamp(name: str) -> datetime | None:
    m = STAMP.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _frame_times(prompt: str) -> dict[str, float]:
    """«0:03 frame_05.jpg» из реплики про видео → {"frame_05.jpg": 3.0}."""
    return {f: int(m) * 60 + int(s)
            for m, s, f in re.findall(r"(\d+):(\d\d)\s+(frame_\d+\.jpg)", prompt)}


def _speech(folder: Path) -> list[tuple[float, float, str]]:
    tr = folder / "transcript.txt"
    if not tr.exists():
        return []
    out = []
    for line in tr.read_text(encoding="utf-8", errors="replace").splitlines():
        m = SPEECH.match(line.strip())
        if m:
            a = int(m.group(1)) * 60 + int(m.group(2))
            b = int(m.group(3)) * 60 + int(m.group(4))
            out.append((a, b, m.group(5)))
    return out


def _near(speech: list[tuple[float, float, str]], t: float | None) -> str:
    if t is None or not speech:
        return ""
    best = min(speech, key=lambda s: 0 if s[0] <= t <= s[1] else min(abs(t - s[0]), abs(t - s[1])))
    return best[2][:300]


def _photo_caption(prompt: str) -> str:
    lines = [ln for ln in prompt.splitlines()
             if ln.strip() and not ln.startswith(("Я прислал", "[сейчас", "["))]
    return " ".join(lines)[:300]


class MediaMemory:
    def __init__(self, repo: PgMediaRepository, embedder: ImageEmbedder, uploads: Path) -> None:
        self._repo = repo
        self._emb = embedder
        self._root = uploads

    @property
    def available(self) -> bool:
        return self._emb.available()

    async def scan(self) -> int:
        """Внести в таблицу новые файлы. Возвращает, сколько добавлено."""
        if not self._root.exists():
            return 0
        known = await self._repo.known_paths()
        added = 0
        for entry in sorted(self._root.iterdir()):
            if entry.is_file() and entry.suffix.lower() in PHOTO_EXT:
                rel = entry.name
                if rel in known:
                    continue
                turn = await self._repo.turn_mentioning(entry.name)
                caption = _photo_caption(await self._repo.turn_prompt(turn)) if turn else ""
                when = _stamp(entry.name) or datetime.fromtimestamp(entry.stat().st_mtime, timezone.utc)
                await self._repo.add(kind="photo", path=rel, created_at=when, turn_id=turn,
                                     t_sec=None, caption=caption)
                added += 1
            elif entry.is_dir():
                frames = sorted(p for p in entry.glob("frame_*.jpg") if FRAME.search(p.name))
                new = [p for p in frames if f"{entry.name}/{p.name}" not in known]
                if not new:
                    continue
                turn = await self._repo.turn_mentioning(entry.name)
                prompt = await self._repo.turn_prompt(turn) if turn else ""
                times = _frame_times(prompt)
                speech = _speech(entry)
                base = _stamp(entry.name) or datetime.fromtimestamp(entry.stat().st_mtime, timezone.utc)
                for p in new:
                    t = times.get(p.name)
                    await self._repo.add(kind="frame", path=f"{entry.name}/{p.name}",
                                         created_at=base + timedelta(seconds=t or 0),
                                         turn_id=turn, t_sec=t, caption=_near(speech, t))
                    added += 1
        return added

    async def index_pending(self) -> int:
        if not self.available:
            return 0
        added = await self.scan()
        done = 0
        while True:
            todo = await self._repo.pending(BATCH)
            if not todo:
                break
            paths = [self._root / p for _, p in todo]
            vecs = await self._emb.images([p if p.exists() else Path("/dev/null") for p in paths])
            for (mid, _), vec in zip(todo, vecs):
                await self._repo.set_embedding(mid, vec, self._emb.model)
            done += len(todo)
        if added or done:
            log.info("media.index: added=%d embedded=%d", added, done)
        return done

    async def search(self, query: str = "", like: str = "", limit: int = 8,
                     kind: str | None = None, since: datetime | None = None,
                     until: datetime | None = None) -> list[dict]:
        """Словами (query) или «похожее на этот файл» (like — путь в uploads/)."""
        if like:
            rel = like.split("/uploads/", 1)[-1]
            vec = await self._repo.vector_of(rel)
            if vec is None:
                raise ValueError(f"нет вектора для {rel}: файл ещё не проиндексирован")
        else:
            vec = await self._emb.query(query)
        rows = await self._repo.search(vec, limit, kind, since, until)
        for r in rows:
            r["path"] = str(self._root / r["path"])
            r["score"] = round(float(r["score"]), 3)
        return rows

    async def stats(self) -> dict:
        return await self._repo.stats()
