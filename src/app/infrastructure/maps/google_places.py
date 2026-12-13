"""Поиск мест в Google Maps без ключа API — тем же запросом, что делает сайт.

Нужен для «точки из рилса» и подборок мест (просьба хозяина 24.11): по
названию и району получить настоящую карточку — рейтинг, число отзывов,
координаты и ссылку, которая открывает именно это место, а не поиск.

`search?tbm=map` отдаёт JSON (после строки-префикса `)]}'`) с вложенными
массивами. Карточка места — список, у которого в [14] лежит описание:
[11] название, [4][7] рейтинг, [4][8] отзывы, [9][2:4] координаты,
[13] категории, [2] адрес, [78] place_id. Схема чужая и может поменяться —
тогда search() вернёт пусто, а не упадёт.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
URL = "https://www.google.com/search"


@dataclass(frozen=True)
class Place:
    name: str
    rating: float | None
    reviews: int | None
    lat: float | None
    lng: float | None
    categories: tuple[str, ...]
    address: str
    place_id: str | None

    @property
    def link(self) -> str:
        """Ссылка на карточку: с place_id открывается само место."""
        q = quote(self.name)
        if self.place_id:
            return f"https://www.google.com/maps/search/?api=1&query={q}&query_place_id={self.place_id}"
        if self.lat is not None:
            return f"https://www.google.com/maps/search/?api=1&query={self.lat},{self.lng}"
        return f"https://www.google.com/maps/search/?api=1&query={q}"


def _get(seq, *path):
    for i in path:
        if not isinstance(seq, list) or len(seq) <= i:
            return None
        seq = seq[i]
    return seq


def _place(p: list) -> Place | None:
    name = _get(p, 11)
    if not isinstance(name, str):
        return None
    rating, reviews = _get(p, 4, 7), _get(p, 4, 8)
    cats = _get(p, 13)
    addr = _get(p, 2)
    pid = _get(p, 78)
    return Place(
        name=name,
        rating=float(rating) if isinstance(rating, (int, float)) else None,
        reviews=int(reviews) if isinstance(reviews, int) else None,
        lat=_get(p, 9, 2), lng=_get(p, 9, 3),
        categories=tuple(c for c in cats if isinstance(c, str)) if isinstance(cats, list) else (),
        address=", ".join(a for a in addr if isinstance(a, str)) if isinstance(addr, list) else "",
        place_id=pid if isinstance(pid, str) and pid.startswith("ChIJ") else None,
    )


def parse(raw: str) -> list[Place]:
    """Карточки мест из ответа tbm=map, по порядку выдачи, без повторов."""
    if raw.startswith(")]}'"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else ""
    try:
        data = json.loads(raw.replace('/*""*/', ""))
    except ValueError:
        return []
    out: list[Place] = []
    seen: set[str] = set()

    def walk(x) -> None:
        if not isinstance(x, list):
            return
        p = _get(x, 14)
        if isinstance(p, list) and isinstance(_get(p, 11), str):
            place = _place(p)
            key = place.place_id or place.name if place else ""
            if place and key not in seen:
                seen.add(key)
                out.append(place)
            return
        for y in x:
            walk(y)

    walk(data)
    return out


async def search(query: str, lat: float, lng: float, span_m: int = 30000,
                 timeout: float = 20.0) -> list[Place]:
    """Места по запросу вокруг точки (span_m — ширина видимой карты)."""
    pb = (f"!4m12!1m3!1d{span_m}!2d{lng}!3d{lat}!2m3!1f0!2f0!3f0"
          "!3m2!1i1024!2i768!4f13.1!7i20!10b1")
    params = {"tbm": "map", "hl": "en", "gl": "th", "q": query, "pb": pb}
    try:
        async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": UA}) as client:
            r = await client.get(URL, params=params)
    except httpx.HTTPError as exc:
        log.info("maps: %s: %s", query, exc)
        return []
    return parse(r.text) if r.status_code == 200 else []
