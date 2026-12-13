"""Векторы картинок и запросов к ним — локальный контейнер tgassistant-embed
(SigLIP2). Картинка и текстовый запрос попадают в одно пространство, поэтому
фото ищется словами."""
from __future__ import annotations

from pathlib import Path

import aiohttp

from ...settings import Settings
from .base import LLMError

BATCH = 16


class ImageEmbedder:
    def __init__(self, settings: Settings) -> None:
        self._url = settings.image_embed_url.rstrip("/")
        self.model = "siglip2-base-patch16-256"

    def available(self) -> bool:
        return bool(self._url)

    async def images(self, paths: list[Path]) -> list[list[float] | None]:
        """Вектор на каждый файл; нечитаемый файл — None, а не падение всей пачки."""
        out: list[list[float] | None] = []
        timeout = aiohttp.ClientTimeout(total=300)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            for i in range(0, len(paths), BATCH):
                chunk = paths[i:i + BATCH]
                form = aiohttp.FormData()
                for p in chunk:
                    form.add_field("files", p.read_bytes(), filename=p.name)
                async with s.post(f"{self._url}/v1/images", data=form) as r:
                    if r.status == 400:   # в пачке битый файл — считаем по одному
                        for p in chunk:
                            out.extend(await self._one(s, p))
                        continue
                    if r.status != 200:
                        raise LLMError(f"эмбеддер картинок: {r.status} {(await r.text())[:200]}")
                    data = await r.json()
                out.extend(d["embedding"] for d in sorted(data["data"], key=lambda d: d["index"]))
        return out

    async def _one(self, s: aiohttp.ClientSession, p: Path) -> list[list[float] | None]:
        form = aiohttp.FormData()
        form.add_field("files", p.read_bytes(), filename=p.name)
        async with s.post(f"{self._url}/v1/images", data=form) as r:
            if r.status != 200:
                return [None]
            return [(await r.json())["data"][0]["embedding"]]

    async def query(self, text: str) -> list[float]:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
            async with s.post(f"{self._url}/v1/images/query", json={"input": [text]}) as r:
                if r.status != 200:
                    raise LLMError(f"эмбеддер картинок: {r.status}")
                return (await r.json())["data"][0]["embedding"]
