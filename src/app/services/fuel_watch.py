"""Мониторинг чата «АИ 100 Москва»: сотый рядом с нашими точками — Сасси пишет.

Задача от человека: когда в t.me/ai100moscow пишут, что сотый есть в пределах
нескольких километров от Рязанского проспекта или Новых Черёмушек, аккаунт
@assistant_account пишет ему и его девушке. И сделать это экономно — без модели.

Почему без модели. Чат живой, 10–20 сообщений в час круглые сутки. Модель на
каждое — это сотни вызовов в день ради вопроса, на который правила отвечают
бесплатно: в этом чате пишут однотипно. Замер на живой истории:
  • отчёт о заправке — ссылка Яндекс.Карт плюс адрес строкой
    («Газпромнефть / Севастопольский просп., 89 / ссылка»);
  • короткое «Жулебино, очереди нет, 100 в наличии»;
  • ответ на чужой отчёт — «Подтверждаю 100», «Кончился»;
  • вопросы — «ЮВАО где есть 100?», «на лобачевского есть ещё?».
Отсюда конвейер: отсеять вопросы и «кончился», найти признак наличия, найти
место (ссылка → адрес → название района), посчитать расстояние.

Сознательно выбранные ошибки. Лучше пропустить мутное сообщение, чем разбудить
людей ложной тревогой: если место не определилось — молчим. Поэтому же у
каждой точки кулдаун, а у всего мониторинга — потолок уведомлений в час:
обсуждение одной заправки в чате идёт волной, а писать о ней нужно один раз.

Отправка без кнопки — исключение из общего правила юзербота, и оно узкое:
только этот мониторинг, только получателям из настроек, только по сработавшему
правилу. Человек попросил об этом прямо. Каждое уведомление всё равно пишется
в журнал userbot_actions, как и одобренные вручную: что уходило от его имени,
должно быть видно.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

from ..domain.models import UserbotAction
from ..domain.ports import KeyValueRepository, UserbotActionRepository
from ..infrastructure.userbot import Userbot, UserbotNotReady
from ..infrastructure.userbot.client import message_link
from ..infrastructure.userbot.geo import Geocoder, Point, distance_km, yandex_links
from ..infrastructure.userbot import sassy
from ..settings import Settings

log = logging.getLogger(__name__)

KV_LAST_ID = "fuel_watch:last_id"
KV_ENABLED = "fuel_watch:enabled"

# --------------------------------------------------------------------------- #
#  Разбор текста
# --------------------------------------------------------------------------- #
_URL = re.compile(r"https?://\S+")
# «100», «АИ-100», «100й», «сотый», «сотого», «сотка». Цифры рядом с другими
# цифрами не считаем: «1000», «100.5» — это не бензин. Запятая перед числом
# разрешена: «в наличии 92,95,100» — это перечисление, а не дробь.
_HUNDRED = re.compile(
    r"(?<![\d.])(?:аи[-\s]?)?100(?:-?(?:й|ый|ой|ого|го|ка))?(?!\d)(?![.,]\d)|\bсот(?:ый|ого|ому|ым|ом|ка|ки|ку|кой)\b",
    re.I)
_OTHER_OCTANE = re.compile(r"(?<![\d.,])(?:92|95|98)(?![\d.,])")
_POSITIVE = re.compile(
    r"\bесть\b|\bв\s+наличии\b|\bналичи\w*|\bподтвержда\w*|\bзаправил\w*|\bбензовоз\w*|"
    r"\bпривез\w*|\bзавез\w*|\bпоявил\w*|\bбез\s+очеред\w*|\bочеред\w*|\bльют\b|\bдают\b",
    re.I)
_NEGATIVE = re.compile(
    r"\b(?:нет|нету)\s+(?:уже\s+|там\s+|больше\s+|тут\s+)?(?:аи[-\s]?)?(?:100|сот)|"
    r"(?:100|\bсот\w*)\s*(?:уже\s+|там\s+|[-—:]\s*)?(?:нет|нету)\b|"
    r"\b(?:за)?кончил\w*|\bне\s+было\b|\bтолько\s+дизел\w*|\bпусто\b|\bне\s+осталось\b",
    re.I)
_QUESTION_WORDS = re.compile(
    r"\bесть\s+ли\b|\bподскаж\w*|\bкто\s+(?:знает|в\s+курсе|нибудь)|\bкто-нибудь\b|"
    r"\bгде\s+(?:есть|можно|сейчас)\b|\bне\s+знаете\b",
    re.I)
_BRANDS = re.compile(
    r"\b(лукойл|роснефть|газпромнефть|газпром|татнефть|башнефть|тебойл|teboil|shell|шелл|"
    r"bp|нефтьмагистраль|трасса|тнк|сургутнефтегаз|ека|movement)\b", re.I)
_STREET = re.compile(
    r"\b(ул\.|улица|просп\.|проспект|пр-т|пр-кт|ш\.|шоссе|наб\.|набережная|пер\.|переулок|"
    r"бульвар|бул\.|б-р|проезд|пр\.|вал|площадь|пл\.|тупик|мкад|км)(?!\w)", re.I)
# «Точка на карте 55.707565, 37.779113» — такое тоже пишут, и это точнее всего.
_RAW_COORDS = re.compile(r"(?<![\d.])(5[5-6]\.\d{3,})\s*[,;\s]\s*(3[6-8]\.\d{3,})(?![\d.])")
_PREP = re.compile(r"^(?:на|в|во|у|возле|около|рядом\s+с|по|за|под)\s+", re.I)
_STOP = {
    "есть", "сотый", "сотого", "сотка", "сотки", "аи", "бензин", "бензина", "бенз",
    "очередь", "очереди", "очередей", "очередь-то", "нет", "нету", "наличии", "в", "на",
    "у", "и", "а", "но", "только", "дизель", "дизеля", "азс", "заправка", "заправке",
    "заправки", "минут", "минуты", "минут.", "машин", "машины", "большая", "средняя",
    "маленькая", "небольшая", "без", "подтверждаю", "сейчас", "еще", "ещё", "уже", "там",
    "тут", "здесь", "был", "была", "было", "привезли", "бензовоз", "приехал", "литров",
    "ограничение", "колонку", "колонке", "сторону", "москвы", "из", "мск", "спасибо",
    "да", "возможно", "будут", "сливать", "осталось", "мало", "много", "час", "часа",
    "назад", "пишут", "говорят", "заправился", "заправились", "стоит", "стоят", "очень",
    "всё", "все", "норм", "нормально", "можно", "чека", "чеках", "канистры", "ок", "ok",
    "въезде", "выезде", "обе", "стороны", "лук", "безлимит", "лимит", "лимитов",
    "лимита", "точка", "карте", "карта", "ювао", "зао", "юзао", "сао", "свао", "вао",
    "цао", "юао", "сзао",
}
# Окончания косвенных падежей → именительный. Грубо, но геокодеру хватает:
# «на Бутырке» → «Бутырка», «в Кузьминках» → «Кузьминки».
_ENDINGS = [("ках", "ки"), ("ах", "ы"), ("ях", "и"), ("ке", "ка"), ("ге", "га"),
            ("це", "ца"), ("ой", "ая"), ("е", "а"), ("е", "")]


@dataclass(frozen=True, slots=True)
class Anchor:
    name: str
    point: Point


def parse_anchors(raw: str) -> list[Anchor]:
    """«Рязанский проспект:55.7174,37.7934;Новые Черёмушки:55.6688,37.5527»."""
    out = []
    for part in (raw or "").split(";"):
        if ":" not in part:
            continue
        name, coords = part.rsplit(":", 1)
        lat, lon = (float(x) for x in coords.split(","))
        out.append(Anchor(name.strip(), Point(lat, lon)))
    return out


def _clean(text: str) -> str:
    return _URL.sub(" ", text or "")


def is_question(text: str) -> bool:
    body = _clean(text)
    return "?" in body or bool(_QUESTION_WORDS.search(body))


def is_negative(text: str) -> bool:
    return bool(_NEGATIVE.search(_clean(text)))


def is_station_report(text: str) -> bool:
    """Отчёт о заправке: ссылка на организацию в Яндексе или бренд плюс адрес."""
    return bool(yandex_links(text)) or bool(_BRANDS.search(text) and _STREET.search(text))


def classify(text: str) -> str:
    """positive | negative | question | none.

    Отчёт о заправке без слова «100» в этом чате — тоже про сотый: чат ровно
    об этом. Исключение — когда прямо назван другой бензин («есть 98-й»).
    """
    body = _clean(text)
    if not body.strip() and not yandex_links(text):
        return "none"
    if is_question(text):
        return "question"
    if is_negative(text):
        return "negative"
    hundred = bool(_HUNDRED.search(body))
    if hundred and _POSITIVE.search(body):
        return "positive"
    if hundred and len(body.split()) <= 4:
        return "positive"                     # «100 без очереди», «сотый!»
    if is_station_report(text) and not (_OTHER_OCTANE.search(body) and not hundred):
        return "positive"
    return "none"


def station_name(text: str) -> str | None:
    m = _BRANDS.search(text or "")
    return m.group(1).capitalize() if m else None


def address_lines(text: str) -> list[str]:
    """Строки, похожие на адрес: «Севастопольский просп., 89», «МКАД, 65-й километр, 8»."""
    out = []
    for line in _clean(text).splitlines():
        line = line.strip(" ,.")
        if not line or not _STREET.search(line) or _BRANDS.fullmatch(line):
            continue
        # «Роснефть сущевский вал 100 есть» геокодер целиком не найдёт: бренд и
        # слова про наличие ему мешают. Оставляем улицу и номер дома.
        words = [w for w in re.split(r"\s+", line)
                 if w.strip(",.").casefold() not in _STOP and not _BRANDS.fullmatch(w.strip(",."))
                 and not _HUNDRED.fullmatch(w.strip(",."))]
        cleaned = " ".join(words).strip(" ,.")
        if cleaned:
            out.append(cleaned)
    return out


def place_candidates(text: str) -> list[str]:
    """Названия мест из свободного текста: «Жулебино», «на Бутырке» → «Бутырка».

    Кандидат берём, только если он похож на место: с заглавной буквы или после
    предлога («на лобачевского»). Иначе геокодер найдёт в Москве что-нибудь по
    любому слову, и это будет ложная тревога.
    """
    out: list[str] = []
    for chunk in re.split(r"[\n,.;!()]+", _clean(text)):
        chunk = chunk.strip()
        if not chunk:
            continue
        had_prep = bool(_PREP.match(chunk))
        had_brand = bool(_BRANDS.search(chunk))
        chunk = _PREP.sub("", chunk)
        words = [w for w in re.findall(r"[A-Za-zА-Яа-яЁё-]+", chunk)
                 if w.casefold() not in _STOP and not _BRANDS.fullmatch(w) and len(w) >= 3]
        if not words or len(words) > 3:
            continue
        phrase = " ".join(words)
        if not (had_prep or had_brand or phrase[0].isupper()):
            continue
        out.append(phrase)
        last = words[-1]
        for end, repl in _ENDINGS:
            if last.casefold().endswith(end) and len(last) > len(end) + 2:
                out.append(" ".join(words[:-1] + [last[: -len(end)] + repl]))
                break
    seen, unique = set(), []
    for c in out:
        if c.casefold() not in seen:
            seen.add(c.casefold())
            unique.append(c)
    return unique


def nearest(point: Point, anchors: list[Anchor]) -> tuple[Anchor, float]:
    best = min(anchors, key=lambda a: distance_km(point, a.point))
    return best, distance_km(point, best.point)


# --------------------------------------------------------------------------- #
#  Сервис
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Located:
    point: Point
    where: str            # как назвать место в уведомлении
    source: str           # yandex | address | place


@dataclass(slots=True)
class WatchState:
    last_check: datetime | None = None
    last_id: int | None = None
    alerts: list[tuple[float, str]] = field(default_factory=list)   # (monotonic, where)
    sent_today: int = 0
    day: str = ""
    last_error: str | None = None
    # Всё, что нашлось в радиусе, включая подавленное кулдауном: Сасси в
    # переписке отвечает на «где сотый?» из этого списка, а не выдумывает.
    sightings: list[dict] = field(default_factory=list)


class FuelWatch:
    """Фоновый разбор новых сообщений чата раз в тик."""

    # Сколько раз за сообщение звать геокодер по свободному тексту. Больше —
    # медленнее и не точнее: в хорошем сообщении место находится с первых двух.
    MAX_TEXT_LOOKUPS = 3

    def __init__(self, client: Userbot, geocoder: Geocoder, kv: KeyValueRepository,
                 actions: UserbotActionRepository, settings: Settings) -> None:
        self._client = client
        self._geo = geocoder
        self._kv = kv
        self._actions = actions
        self._s = settings
        self._anchors = parse_anchors(settings.fuel_watch_anchors)
        self._recipients = [r for r in re.split(r"[\s,;]+", settings.fuel_watch_recipients) if r]
        self._cooldown: dict[tuple[int, int], float] = {}
        self._backfilled = False
        self.state = WatchState()

    # ---- включение ------------------------------------------------------- #
    async def enabled(self) -> bool:
        return (await self._kv.get(KV_ENABLED) or "1") == "1"

    async def toggle(self) -> bool:
        now = not await self.enabled()
        await self._kv.set(KV_ENABLED, "1" if now else "0")
        log.info("fuel.watch: toggled enabled=%s", now)
        return now

    @property
    def recipients(self) -> list[str]:
        return list(self._recipients)

    @property
    def anchors(self) -> list[Anchor]:
        return list(self._anchors)

    @property
    def client(self) -> Userbot:
        """Клиент аккаунта мониторинга. Им же пользуется переписка Сасси: два
        фоновых цикла одного процесса — одно соединение, а не два."""
        return self._client

    @property
    def radius_km(self) -> float:
        return self._s.fuel_watch_radius_km

    # ---- цикл ------------------------------------------------------------ #
    async def run_loop(self) -> None:
        if not self._s.fuel_watch_chat or not self._anchors or not self._recipients:
            log.info("fuel.watch: not configured, loop not started")
            return
        while True:
            try:
                if await self.enabled():
                    await self.tick()
            except asyncio.CancelledError:
                raise
            except UserbotNotReady as exc:
                # Не вошли или сессию завершили — ждём молча, без шума в логе
                # каждую минуту: состояние видно на экране юзербота.
                self.state.last_error = str(exc)
            except Exception as exc:                               # noqa: BLE001
                self.state.last_error = str(exc)
                log.exception("fuel.watch: tick failed")
            await asyncio.sleep(self._s.fuel_watch_tick_s)

    async def tick(self) -> int:
        """Один проход: новые сообщения → уведомления. Возвращает число отправленных."""
        sent = 0
        async with self._client.connected() as client:
            chat = await self._client.resolve(client, self._s.fuel_watch_chat)
            last = await self._last_id()
            if not self._backfilled:
                await self._backfill(client, chat, last)
            if last is None:
                # Первый запуск: историю не разбираем, иначе утром придёт пачка
                # уведомлений про вчерашний бензин. Запоминаем, где мы сейчас.
                newest = await client.get_messages(chat, limit=1)
                await self._set_last_id(newest[0].id if newest else 0)
                self.state.last_check = datetime.now(self._s.tz)
                log.info("fuel.watch: first run, starting after id=%s", self.state.last_id)
                return 0
            msgs = await client.get_messages(chat, min_id=last, reverse=True, limit=200)
            for msg in msgs:
                try:
                    sent += await self._handle(client, chat, msg)
                except UserbotNotReady:
                    raise
                except Exception:                                  # noqa: BLE001
                    log.exception("fuel.watch: message %s skipped", msg.id)
                last = max(last, msg.id)
            await self._set_last_id(last)
        self.state.last_check = datetime.now(self._s.tz)
        self.state.last_error = None
        return sent

    async def _backfill(self, client, chat, last: int | None) -> None:
        """Восстановить память о находках после перезапуска — молча.

        Находки живут в памяти процесса, и после каждой выкатки Сасси забыл бы,
        что сотый час назад был на Севастопольском. Поэтому первый проход
        процесса перечитывает недавнюю историю чата и только запоминает — ни
        одного уведомления: о тех сообщениях уже писали до перезапуска.
        """
        self._backfilled = True
        try:
            msgs = list(await client.get_messages(chat, limit=150))
        except Exception:                                          # noqa: BLE001
            log.warning("fuel.watch: backfill failed", exc_info=True)
            return
        border = time.time() - 6 * 3600
        seen = 0
        for msg in reversed(msgs):
            if last is not None and msg.id > last:
                continue                   # это обработает обычный проход
            date = getattr(msg, "date", None)
            if date is not None and date.timestamp() < border:
                continue
            try:
                await self._handle(client, chat, msg, silent=True)
                seen += 1
            except Exception:                                      # noqa: BLE001
                continue
        log.info("fuel.watch: backfill done messages=%d sightings=%d",
                 seen, len(self.state.sightings))

    async def _handle(self, client, chat, msg, silent: bool = False) -> int:
        text = getattr(msg, "message", "") or ""
        verdict = classify(text)
        if verdict != "positive":
            return 0
        located = await self.locate(text)
        if located is None and getattr(msg, "reply_to_msg_id", None):
            # «Подтверждаю 100» в ответ на отчёт — место в родителе.
            parent = await client.get_messages(chat, ids=msg.reply_to_msg_id)
            parent_text = getattr(parent, "message", "") or ""
            if parent is not None and classify(parent_text) != "negative":
                located = await self.locate(parent_text)
        if located is None:
            log.debug("fuel.watch: msg=%s positive but no location", msg.id)
            return 0
        anchor, km = nearest(located.point, self._anchors)
        if km > self._s.fuel_watch_radius_km:
            return 0
        self._remember(located, anchor, km, text, message_link(chat, msg.id), msg)
        if silent:
            # После перезапуска кулдаун пуст, и о заправке, про которую писали
            # полчаса назад, пришло бы второе уведомление. Восстанавливаем его
            # по времени сообщения: выкатки идут часто, и каждая иначе давала
            # бы дубль.
            date = getattr(msg, "date", None)
            if date is not None:
                age = max(0.0, time.time() - date.timestamp())
                cell = (round(located.point.lat / 0.005), round(located.point.lon / 0.008))
                self._cooldown[cell] = max(self._cooldown.get(cell, -1e9),
                                           time.monotonic() - age)
            return 0
        if not self._may_alert(located.point):
            log.info("fuel.watch: msg=%s near %s suppressed by cooldown/cap", msg.id, anchor.name)
            return 0
        body = sassy.alert(located.where, km, anchor.name, text, message_link(chat, msg.id),
                           station_name(text))
        return await self._notify(body, located, anchor, km)

    async def locate(self, text: str) -> Located | None:
        """Место по тексту: координаты → ссылка Яндекса → адрес → название района."""
        if m := _RAW_COORDS.search(text or ""):
            where = (address_lines(text) or place_candidates(text) or ["по координатам"])[0]
            return Located(Point(float(m.group(1)), float(m.group(2))), where, "coords")
        for url in yandex_links(text)[:2]:
            point = await self._geo.from_yandex(url)
            if point is not None:
                where = (address_lines(text) or place_candidates(text)
                         or [station_name(text) or "по ссылке"])[0]
                return Located(point, where, "yandex")
        for line in address_lines(text)[:2]:
            point = await self._geo.from_text(line)
            if point is not None:
                return Located(point, line, "address")
        for phrase in place_candidates(text)[: self.MAX_TEXT_LOOKUPS]:
            point = await self._geo.from_text(phrase)
            if point is not None:
                return Located(point, phrase, "place")
        return None

    def _remember(self, located: Located, anchor: Anchor, km: float, text: str,
                  link: str | None, msg) -> None:
        when = getattr(msg, "date", None)
        self.state.sightings.append({
            "when": when.astimezone(self._s.tz).strftime("%d.%m %H:%M") if when else "?",
            "at": when.timestamp() if when else time.time(),
            "where": located.where, "km": round(km, 1), "anchor": anchor.name,
            "station": station_name(text), "said": " ".join(text.split())[:160], "link": link,
        })
        self.state.sightings = self.state.sightings[-30:]

    def recent_sightings(self, hours: float = 6.0) -> list[dict]:
        """Находки за последние часы, от свежих к старым."""
        border = time.time() - hours * 3600
        return [s for s in reversed(self.state.sightings) if s["at"] >= border]

    def _may_alert(self, point: Point) -> bool:
        """Кулдаун на точку (сетка ~500 м) и потолок уведомлений в час.

        Сетка не мельче полукилометра: одну и ту же заправку в чате ставят то
        ссылкой, то адресом, то названием района, и точки расходятся на
        сотни метров. Прогон по суткам истории с сеткой 300 м давал по два
        уведомления на одну заправку.
        """
        now = time.monotonic()
        cell = (round(point.lat / 0.005), round(point.lon / 0.008))
        if now - self._cooldown.get(cell, -1e9) < self._s.fuel_watch_cooldown_min * 60:
            return False
        hour = [t for t, _ in self.state.alerts if now - t < 3600]
        if len(hour) >= self._s.fuel_watch_max_per_hour:
            return False
        self._cooldown[cell] = now
        return True

    async def _notify(self, body: str, located: Located, anchor: Anchor, km: float) -> int:
        sent = 0
        for recipient in self._recipients:
            action = await self._audit_start(recipient, body, anchor, km)
            try:
                res = await self._client.send(recipient, body)
                sent += 1
                await self._audit_finish(action, "done", res.get("link") or f"сообщение {res.get('id')}")
            except UserbotNotReady:
                raise
            except Exception as exc:                               # noqa: BLE001
                log.warning("fuel.watch: send to %s failed: %s", recipient, exc)
                await self._audit_finish(action, "failed", str(exc))
        if sent:
            today = datetime.now(self._s.tz).strftime("%Y-%m-%d")
            if self.state.day != today:
                self.state.day, self.state.sent_today = today, 0
            self.state.sent_today += 1
            self.state.alerts.append((time.monotonic(), located.where))
            self.state.alerts = self.state.alerts[-50:]
            log.info("fuel.watch: alert sent where=%s anchor=%s km=%.1f recipients=%d",
                     located.where, anchor.name, km, sent)
        return sent

    # ---- журнал: каждое автоматическое сообщение видно, как и ручные ----- #
    async def _audit_start(self, recipient: str, body: str, anchor: Anchor,
                           km: float) -> UserbotAction | None:
        try:
            action = await self._actions.add(UserbotAction(
                kind="send", target=recipient, target_title=recipient, body=body,
                reason=f"мониторинг АИ-100: {anchor.name}, {km:.1f} км"))
            return await self._actions.claim(action.id)
        except Exception:                                          # noqa: BLE001
            log.warning("fuel.watch: audit write failed", exc_info=True)
            return None

    async def _audit_finish(self, action: UserbotAction | None, status: str,
                            result: str) -> None:
        if action is None or action.id is None:
            return
        try:
            await self._actions.finish(action.id, status, result)
        except Exception:                                          # noqa: BLE001
            log.warning("fuel.watch: audit finish failed", exc_info=True)

    # ---- позиция в чате -------------------------------------------------- #
    async def _last_id(self) -> int | None:
        raw = await self._kv.get(KV_LAST_ID)
        self.state.last_id = int(raw) if raw and raw.isdigit() else None
        return self.state.last_id

    async def _set_last_id(self, value: int) -> None:
        self.state.last_id = value
        await self._kv.set(KV_LAST_ID, str(value))
