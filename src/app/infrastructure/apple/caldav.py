"""Напоминания в айфон через iCloud CalDAV.

Зачем. Напоминания в Telegram человек не хочет: бот молчит ночью, сообщение
тонет в ленте, а закрыть его надо кнопкой в чате. У айфона для этого есть
штатные «Напоминания» с сигналом, значком на иконке и виджетом на экране —
туда и вешаем. Всё, что раньше делалось разовыми скриптами из сессии, теперь
живёт здесь одним классом.

Как. Отдельной библиотеки не нужно — три HTTP-запроса на httpx:
  1. PROPFIND https://caldav.icloud.com/ → current-user-principal;
  2. PROPFIND principal → calendar-home-set (у iCloud это другой хост,
     pNN-caldav.icloud.com);
  3. PROPFIND Depth:1 по дому → список коллекций; нужна та, что принимает
     VTODO (supported-calendar-component-set) и называется как в настройках.
  Дальше PUT одного VTODO в своём VCALENDAR на <список>/<uid>.ics.

Обнаружение стоит трёх запросов и результат не меняется, поэтому кешируется на
время жизни процесса. Пароль — app-specific, лежит в .env; в БД и память его
класть нельзя (уходит в бэкап).

Расшаренные списки («Семья») сюда не подходят: туда видят другие люди. Поэтому
список ищется по имени, а не берётся первым попавшимся — первый в ответе iCloud
как раз общий.
"""
from __future__ import annotations

import logging
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

log = logging.getLogger(__name__)

DISCOVERY_URL = "https://caldav.icloud.com/"
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}

_PROPFIND_PRINCIPAL = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>"""
_PROPFIND_HOME = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:prop><c:calendar-home-set/></d:prop></d:propfind>"""
_PROPFIND_LISTS = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:prop><d:displayname/><d:resourcetype/><c:supported-calendar-component-set/></d:prop>
</d:propfind>"""


class CalDAVError(RuntimeError):
    """Что-то пошло не так на стороне iCloud: сеть, пароль, нет такого списка."""


@dataclass(slots=True)
class Reminder:
    uid: str
    url: str
    text: str
    due: datetime


def vtodo(uid: str, text: str, due: datetime, tz: str, alarm: bool = True,
          rrule: str | None = None) -> str:
    """Один VTODO в своём VCALENDAR — ровно то, что iOS показывает как
    напоминание с датой. VALARM с TRIGGER:PT0S даёт сигнал в момент DUE;
    без него напоминание висит молча, что для «позвонить в 10» бесполезно.
    rrule — повтор в терминах iCalendar («FREQ=DAILY»); iOS его понимает."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    local = due.strftime("%Y%m%dT%H%M%S")
    summary = text.replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//tgassistant//RU", "CALSCALE:GREGORIAN",
        "BEGIN:VTODO", f"UID:{uid}", f"DTSTAMP:{stamp}", f"CREATED:{stamp}",
        f"SUMMARY:{summary}", f"DUE;TZID={tz}:{local}", "STATUS:NEEDS-ACTION",
    ]
    if rrule:
        lines.append(f"RRULE:{rrule}")
    if alarm:
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Reminder",
                  "TRIGGER:PT0S", "END:VALARM"]
    lines += ["END:VTODO", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


class AppleReminders:
    def __init__(self, apple_id: str, password: str, list_name: str, tz: str) -> None:
        self._auth = (apple_id, password)
        self._list_name = list_name
        self._tz = tz
        self._list_url: str | None = None   # кеш обнаружения

    @property
    def usable(self) -> bool:
        return bool(self._auth[0] and self._auth[1])

    # ---- обнаружение ------------------------------------------------------ #
    async def _propfind(self, client: httpx.AsyncClient, url: str, body: str,
                        depth: str = "0") -> ET.Element:
        r = await client.request("PROPFIND", url, content=body,
                                 headers={"Depth": depth, "Content-Type": "application/xml"})
        if r.status_code == 401:
            raise CalDAVError("iCloud не принял логин/пароль приложения")
        if r.status_code >= 400:
            raise CalDAVError(f"iCloud PROPFIND {url}: HTTP {r.status_code}")
        return ET.fromstring(r.text)

    @staticmethod
    def _href(node: ET.Element, path: str) -> str | None:
        found = node.find(path, NS)
        return found.text.strip() if found is not None and found.text else None

    async def _discover(self, client: httpx.AsyncClient) -> str:
        if self._list_url:
            return self._list_url
        root = await self._propfind(client, DISCOVERY_URL, _PROPFIND_PRINCIPAL)
        principal = self._href(root, ".//d:current-user-principal/d:href")
        if not principal:
            raise CalDAVError("iCloud не вернул principal")
        root = await self._propfind(client, httpx.URL(DISCOVERY_URL).join(principal),
                                    _PROPFIND_HOME)
        home = self._href(root, ".//c:calendar-home-set/d:href")
        if not home:
            raise CalDAVError("iCloud не вернул calendar-home-set")
        root = await self._propfind(client, home, _PROPFIND_LISTS, depth="1")
        for resp in root.findall("d:response", NS):
            name = self._href(resp, ".//d:displayname")
            comps = {c.get("name") for c in resp.findall(".//c:comp", NS)}
            href = self._href(resp, "d:href")
            if name == self._list_name and "VTODO" in comps and href:
                self._list_url = str(httpx.URL(home).join(href))
                log.info("apple: reminders list resolved name=%r url=%s", name, self._list_url)
                return self._list_url
        raise CalDAVError(f"в iCloud нет списка напоминаний «{self._list_name}» с VTODO")

    # ---- действия ---------------------------------------------------------- #
    async def create(self, text: str, due: datetime, alarm: bool = True,
                     rrule: str | None = None) -> Reminder:
        """Повесить напоминание. due — aware datetime; в VTODO уходит в поясе
        пользователя, чтобы на телефоне оно стояло в «его» часах."""
        if not self.usable:
            raise CalDAVError("iCloud не настроен: нужны APPLE_ID и APPLE_CALDAV_PASSWORD в .env")
        from zoneinfo import ZoneInfo
        local = due.astimezone(ZoneInfo(self._tz))
        uid = str(uuid.uuid4()).upper()
        async with httpx.AsyncClient(auth=self._auth, timeout=30) as client:
            base = await self._discover(client)
            url = f"{base.rstrip('/')}/{uid}.ics"
            r = await client.put(url, content=vtodo(uid, text, local, self._tz, alarm, rrule),
                                 headers={"Content-Type": "text/calendar; charset=utf-8",
                                          "If-None-Match": "*"})
            if r.status_code not in (200, 201, 204):
                raise CalDAVError(f"iCloud не принял напоминание: HTTP {r.status_code}")
        log.info("apple: reminder created due=%s text=%r", local.isoformat(), text[:60])
        return Reminder(uid=uid, url=url, text=text, due=local)

    async def delete(self, url: str) -> None:
        async with httpx.AsyncClient(auth=self._auth, timeout=30) as client:
            r = await client.delete(url)
            if r.status_code not in (200, 204, 404):
                raise CalDAVError(f"iCloud не удалил напоминание: HTTP {r.status_code}")
