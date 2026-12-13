"""Где это: координаты по ссылке Яндекс.Карт или по адресу, и расстояние.

Зачем без нейросети. Мониторинг чата крутится круглые сутки, сообщений там
десяток-другой в час. Гонять каждое через модель — это платить токенами за то,
что решается правилами: адреса в чате пишут либо ссылкой Яндекса, либо текстом,
и оба случая разбираются бесплатно.

Два источника, по убыванию точности.

  1. **Ссылка Яндекс.Карт.** Короткая (yandex.ru/maps/-/…) редиректит на
     страницу организации, а в её HTML лежат точные координаты заправки —
     первое вхождение «"coordinates":[lon,lat]» относится к самой организации,
     дальше идут соседи. Проверено на живых ссылках из чата.
  2. **Адрес или название места текстом** — геокодер OpenStreetMap
     (Nominatim). Бесплатный, без ключа, но с правилами: не чаще запроса в
     секунду и с внятным User-Agent. Поиск ограничен рамкой вокруг Москвы,
     иначе «Юдино» нашлось бы в Татарстане.

Всё кэшируется в памяти процесса: в чате одни и те же заправки упоминаются
десятки раз за день, и второй раз спрашивать геокодер незачем.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass

import aiohttp

log = logging.getLogger(__name__)

# User-Agent для Nominatim: правила требуют узнаваемое имя приложения. Почту
# человека сюда не кладём — она не для сторонних сервисов.
UA_NOMINATIM = "tgassistant/1.0 (personal fuel watcher)"
UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# Рамка «Москва с ближним Подмосковьем»: lon_min, lat_max, lon_max, lat_min.
MOSCOW_VIEWBOX = "36.8,56.1,38.3,55.3"
NOMINATIM_GAP_S = 1.1

_YANDEX_LINK = re.compile(r"https?://yandex\.(?:ru|com|eu|by|kz)/(?:maps|navi)/[^\s)]+", re.I)
_COORDS = re.compile(r'"coordinates":\[(-?\d+\.\d+),(-?\d+\.\d+)\]')
_LL = re.compile(r"[?&]ll=(-?\d+\.\d+)(?:%2C|,)(-?\d+\.\d+)", re.I)


@dataclass(frozen=True, slots=True)
class Point:
    lat: float
    lon: float


def distance_km(a: Point, b: Point) -> float:
    """Расстояние по дуге большого круга. На масштабе города ошибка — метры."""
    r = 6371.0
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp, dl = p2 - p1, math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def yandex_links(text: str) -> list[str]:
    return _YANDEX_LINK.findall(text or "")


class Geocoder:
    """Координаты из ссылок и адресов. Один на процесс — ради кэша и паузы."""

    def __init__(self, timeout_s: float = 15.0) -> None:
        self._timeout = aiohttp.ClientTimeout(total=timeout_s)
        self._session: aiohttp.ClientSession | None = None
        self._cache: dict[str, Point | None] = {}
        self._gate = asyncio.Lock()
        self._last_call = 0.0

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def from_yandex(self, url: str) -> Point | None:
        """Точка заправки по ссылке Яндекса. None — если Яндекс не отдал."""
        key = "ya:" + url
        if key in self._cache:
            return self._cache[key]
        point = None
        try:
            if m := _LL.search(url):
                point = Point(lat=float(m.group(2)), lon=float(m.group(1)))
            else:
                http = await self._http()
                async with http.get(url, headers={"User-Agent": UA_BROWSER},
                                    allow_redirects=True) as resp:
                    final = str(resp.url)
                    body = await resp.text(errors="replace")
                if m := _LL.search(final):
                    point = Point(lat=float(m.group(2)), lon=float(m.group(1)))
                elif m := _COORDS.search(body):
                    point = Point(lat=float(m.group(2)), lon=float(m.group(1)))
        except Exception as exc:                                  # noqa: BLE001
            log.warning("fuel.geo: yandex lookup failed url=%s err=%s", url[:80], exc)
        # Отказ Яндекса (капча, таймаут) не кэшируем: в следующий раз может пройти.
        if point is not None:
            self._cache[key] = point
        return point

    async def from_text(self, query: str) -> Point | None:
        """Адрес или место в Москве через Nominatim. Кэшируются и промахи."""
        q = re.sub(r"\s+", " ", query or "").strip(" ,.")
        if len(q) < 3:
            return None
        key = "osm:" + q.casefold()
        if key in self._cache:
            return self._cache[key]
        async with self._gate:
            wait = NOMINATIM_GAP_S - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()
            point = None
            try:
                http = await self._http()
                params = {"q": f"{q}, Москва", "format": "jsonv2", "limit": "1",
                          "countrycodes": "ru", "accept-language": "ru",
                          "viewbox": MOSCOW_VIEWBOX, "bounded": "1"}
                async with http.get("https://nominatim.openstreetmap.org/search",
                                    params=params,
                                    headers={"User-Agent": UA_NOMINATIM}) as resp:
                    if resp.status != 200:
                        log.warning("fuel.geo: nominatim status=%s q=%s", resp.status, q)
                        return None
                    data = await resp.json(content_type=None)
                if data:
                    point = Point(lat=float(data[0]["lat"]), lon=float(data[0]["lon"]))
            except Exception as exc:                              # noqa: BLE001
                log.warning("fuel.geo: nominatim failed q=%s err=%s", q, exc)
                return None
        self._cache[key] = point
        return point
