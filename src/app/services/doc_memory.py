"""Документы в памяти (12.12): присланные pdf, docx, тексты и таблицы.

Текст вынимается один раз и режется в общие куски памяти (chunks,
source_kind = 'doc'); векторы им досчитывает тот же фоновый индекс, что и
разговору. Поиск — по смыслу и по словам сразу, с ранговой фузией, как в
JournalService.recall, но только среди документов: иначе разговор о документе
вытеснял бы сам документ.
"""
from __future__ import annotations

import logging
import asyncio
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from ..domain.ports import ChunkRepository, Embedder
from ..infrastructure.db.database import Database
from .chunking import split
from .media_memory import _stamp

log = logging.getLogger(__name__)

TEXT_EXT = {".txt", ".md", ".csv", ".json", ".ics", ".py", ".log", ".yaml", ".yml",
            ".html", ".xml", ".sql", ".tsv"}
DOC_EXT = TEXT_EXT | {".pdf", ".docx"}
MAX_TEXT = 300_000
RRF_K = 60


def extract(path: Path) -> tuple[str, int | None]:
    """Текст документа и число страниц (для pdf). Не вышло — пустая строка."""
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            pages = [(p.extract_text() or "") for p in reader.pages[:300]]
            return "\n\n".join(pages)[:MAX_TEXT], len(reader.pages)
        if ext == ".docx":
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml").decode("utf-8", "replace")
            xml = re.sub(r"</w:p>", "\n", xml)
            text = re.sub(r"<[^>]+>", "", xml)
            return re.sub(r"\n{3,}", "\n\n", text)[:MAX_TEXT], None
        if ext in TEXT_EXT:
            return path.read_text(encoding="utf-8", errors="replace")[:MAX_TEXT], None
    except Exception:  # noqa: BLE001 — битый файл не валит индекс
        log.warning("docs: не вынул текст из %s", path.name, exc_info=True)
    return "", None


def title_of(name: str) -> str:
    """«20261128-051126-3777-Aviasales_ticket.pdf» → «Aviasales_ticket.pdf»."""
    return re.sub(r"^\d{8}-\d{6}-(\d+-)?", "", name)


MAX_PER_SCAN = 20


class DocumentMemory:
    def __init__(self, db: Database, chunks: ChunkRepository, embedder: Embedder,
                 uploads: Path) -> None:
        self._db = db
        self._chunks = chunks
        self._emb = embedder
        self._root = uploads

    async def scan(self) -> int:
        if not self._root.exists():
            return 0
        async with self._db.connection() as conn:
            known = {r["path"] for r in await conn.fetch("SELECT path FROM documents")}
        added = 0
        for f in sorted(self._root.iterdir()):
            if not f.is_file() or f.suffix.lower() not in DOC_EXT or f.name in known:
                continue
            if added >= MAX_PER_SCAN:     # остальное — в следующий проход
                break
            # pypdf на сотнях страниц — секунды: в потоке, иначе встанет весь бот
            # (а пульс решит, что он умер, и откатит выкатку).
            text, pages = await asyncio.to_thread(extract, f)
            when = _stamp(f.name) or datetime.fromtimestamp(f.stat().st_mtime, timezone.utc)
            async with self._db.connection() as conn:
                turn = await conn.fetchval(
                    "SELECT id FROM turns WHERE strpos(prompt, $1) > 0 ORDER BY id LIMIT 1", f.name)
                doc_id = await conn.fetchval(
                    """INSERT INTO documents (path, title, ext, size_bytes, pages, text, turn_id, created_at)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                       ON CONFLICT (path) DO NOTHING RETURNING id""",
                    f.name, title_of(f.name), f.suffix.lower(), f.stat().st_size, pages,
                    text.replace("\x00", ""), turn, when)
            if doc_id and text.strip():
                await self._chunk(doc_id, f.name, text, when)
            added += 1
        await self._rechunk_missing()
        if added:
            log.info("docs.index: added=%d", added)
        return added

    async def _chunk(self, doc_id: int, name: str, text: str, when: datetime) -> None:
        head = f"Документ «{title_of(name)}»"
        pieces = [("user", f"{head}\n{piece}") for piece in split(text)]
        try:
            await self._chunks.rebuild("doc", doc_id, when, pieces)
        except Exception:  # noqa: BLE001 — строка уже есть, дорежем в следующий проход
            log.warning("docs: нарезка %s не удалась", name, exc_info=True)

    async def _rechunk_missing(self) -> None:
        """Документы с текстом, но без кусков: нарезка когда-то упала."""
        async with self._db.connection() as conn:
            rows = await conn.fetch(
                """SELECT d.id, d.path, d.text, d.created_at FROM documents d
                   WHERE d.text <> '' AND NOT EXISTS (
                     SELECT 1 FROM chunks c WHERE c.source_kind = 'doc' AND c.source_id = d.id)
                   ORDER BY d.id LIMIT $1""", MAX_PER_SCAN)
        for r in rows:
            await self._chunk(r["id"], r["path"], r["text"], r["created_at"])

    async def search(self, query: str, limit: int = 6) -> list[dict]:
        depth = limit * 5
        found = [await self._chunks.search_text(query, depth, source_kind="doc")]
        if self._emb.available():
            try:
                vec = (await self._emb.embed([query]))[0]
                found.append(await self._chunks.search_semantic(
                    vec, self._emb.model_name(), depth, source_kind="doc"))
            except Exception:  # noqa: BLE001
                log.warning("docs: семантический поиск не удался", exc_info=True)
        ranked: dict[int, float] = {}
        best: dict[int, tuple[int, str]] = {}
        for hits in found:
            for place, (chunk, _score) in enumerate(hits):
                ranked[chunk.source_id] = ranked.get(chunk.source_id, 0.0) + 1 / (RRF_K + place)
                if place < best.get(chunk.source_id, (10**9, ""))[0]:
                    best[chunk.source_id] = (place, chunk.text)
        top = sorted(ranked.items(), key=lambda kv: -kv[1])[:limit]
        if not top:
            return []
        async with self._db.connection() as conn:
            rows = {r["id"]: r for r in await conn.fetch(
                "SELECT id, path, title, ext, pages, size_bytes, created_at, turn_id "
                "FROM documents WHERE id = ANY($1::bigint[])", [i for i, _ in top])}
        out = []
        for doc_id, score in top:
            r = rows.get(doc_id)
            if r is None:
                continue
            out.append({"path": str(self._root / r["path"]), "title": r["title"],
                        "pages": r["pages"], "size_kb": r["size_bytes"] // 1024,
                        "created_at": r["created_at"], "turn_id": r["turn_id"],
                        "snippet": best[doc_id][1][:500], "score": round(score, 4)})
        return out
