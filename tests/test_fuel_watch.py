"""Мониторинг АИ-100: разбор сообщений чата и решение «писать или нет».

Тексты взяты из живого чата t.me/ai100moscow (без авторов) — ровно на них
правила и подбирались. Если чат начнёт писать иначе, первыми упадут эти тесты,
и это хорошо: лучше узнать здесь, чем по тишине в уведомлениях.
"""
from __future__ import annotations

import contextlib
import random
from types import SimpleNamespace

import pytest

from app.infrastructure.userbot import sassy
from app.infrastructure.userbot.geo import Point, distance_km
from app.services.fuel_watch import (FuelWatch, address_lines, classify, nearest,
                                     parse_anchors, place_candidates)
from app.settings import Settings

ANCHORS = "Рязанский проспект:55.7174,37.7934;Новые Черёмушки:55.6688,37.5527"


# --- классификация ------------------------------------------------------- #
@pytest.mark.parametrize("text", [
    "Газпромнефть\nСевастопольский просп., 89\nhttps://yandex.ru/maps/org/gazpromneft/1023343000"
    "?si=a0zd5z7y5hyu0d90pe1kt8y6eg \n\nОграничение 60л можно в два чека заправляться, "
    "канистры ок\nОчередь на 5 минут",
    "Жулебино, очереди нет, 100 в наличии \n\nhttps://yandex.ru/maps/-/CXQTI-LL",
    "Очередей нет, 100 есть",
    "100 без очереди. За мной заехал бензовоз. Возможно будут сливать.",
    "На Бутырке есть сотый, очередь средняя",
    "Роснефть сущевский вал 100 есть",
    "Подтверждаю 100",
    "Сейчас еще в наличии 92,95,100\nОчередь больша",
])
def test_availability_is_positive(text):
    assert classify(text) == "positive"


@pytest.mark.parametrize("text", [
    "Кончился", "14:27 нет сотого , только дизель", "Нет там 100", "Да, закончился",
])
def test_ran_out_is_negative(text):
    assert classify(text) == "negative"


@pytest.mark.parametrize("text", [
    "ЮВАО где есть 100 бензин?",
    "Кто-нибудь знает, есть ли Еще сотый на лобачевского?",
    "https://yandex.ru/maps/-/CXQvAM~a\n\nМожет кто в курсе есть ли тут?",
    "Очередь большая?",
])
def test_questions_never_alert(text):
    assert classify(text) == "question"


def test_question_mark_inside_link_is_not_a_question():
    """В ссылках Яндекса есть «?si=…» — по нему нельзя решать, что это вопрос."""
    assert classify("Газпромнефть\nул. Лобачевского, 21\n"
                    "https://yandex.ru/maps/org/gazpromneft/1?si=abc") == "positive"


def test_other_octane_only_is_not_about_hundred():
    text = ("Татнефть\nЩёлковское ш., вл93А\nhttps://yandex.ru/maps/org/tatneft/1098111471"
            "?si=3f1bb \n\nЕсть 98-й")
    assert classify(text) == "none"


def test_chatter_is_ignored():
    for text in ("Спасибищееее!", "Машин по 7 на колонку", "М11", ""):
        assert classify(text) != "positive"


# --- где это ------------------------------------------------------------- #
def test_address_line_is_cleaned_for_geocoder():
    assert address_lines("Газпромнефть\nСевастопольский просп., 89\nhttps://y.ru/x") == \
        ["Севастопольский просп., 89"]
    assert address_lines("Роснефть сущевский вал 100 есть") == ["сущевский вал"]
    assert address_lines("Лукойл\nКрасногвардейский бул., 1А, стр. 1") == \
        ["Красногвардейский бул., 1А, стр. 1"]


def test_place_names_with_declension():
    assert "Бутырка" in place_candidates("На Бутырке есть сотый, очередь средняя")
    assert "Жулебино" in place_candidates("Жулебино, очереди нет, 100 в наличии")
    # Строчное название после бренда — тоже место.
    assert "ховрино" in place_candidates("Газпром ховрино 100-й в наличии очередь 1-2 машины")


def test_random_lowercase_words_are_not_places():
    """Иначе геокодер найдёт в Москве что-нибудь по любому слову — ложная тревога."""
    assert place_candidates("очередей нет, колонки свободные") == []


def test_distance_and_nearest_anchor():
    anchors = parse_anchors(ANCHORS)
    sevastopolsky_89 = Point(55.644659, 37.560946)
    anchor, km = nearest(sevastopolsky_89, anchors)
    assert anchor.name == "Новые Черёмушки" and 2.5 < km < 3.0
    assert 11 < distance_km(Point(55.7712, 37.4929), anchors[1].point) < 13   # Мнёвники — далеко


# --- текст уведомления --------------------------------------------------------- #
def test_alert_has_facts_and_voice():
    text = sassy.alert("Севастопольский просп., 89", 2.66, "Новые Черёмушки",
                       "Очередь на 5 минут", "https://t.me/ai100moscow/7906",
                       "Газпромнефть", rng=random.Random(1))
    assert "Севастопольский просп., 89" in text and "2,7 км" in text
    assert "Новые Черёмушки" in text and "t.me/ai100moscow/7906" in text
    assert "мейт" not in text.lower()          # персонаж Сасси убран по просьбе человека
    assert "<" not in text                      # без разметки: уходит от пользователя


def test_every_template_formats():
    for i, template in enumerate(sassy.ALERTS):
        out = template.format(where="W", dist="1 км", anchor="A", station="", excerpt="E", link="L")
        assert "W" in out and "L" in out, i


# --- проход по чату ------------------------------------------------------ #
class FakeKV:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value


class FakeActions:
    def __init__(self):
        self.rows = {}

    async def add(self, action):
        action.id = len(self.rows) + 1
        self.rows[action.id] = action
        return action

    async def claim(self, action_id):
        self.rows[action_id].status = "running"
        return self.rows[action_id]

    async def finish(self, action_id, status, result=None):
        self.rows[action_id].status, self.rows[action_id].result = status, result
        return self.rows[action_id]


class FakeTelegram:
    def __init__(self, messages):
        self.messages = messages

    async def get_messages(self, chat, limit=None, min_id=0, reverse=False, ids=None):
        if ids is not None:
            return next((m for m in self.messages if m.id == ids), None)
        if limit == 1 and not min_id:
            return [max(self.messages, key=lambda m: m.id)]
        return [m for m in sorted(self.messages, key=lambda m: m.id) if m.id > min_id][:limit]


class FakeUserbot:
    def __init__(self, messages):
        self.tg = FakeTelegram(messages)
        self.sent = []

    @contextlib.asynccontextmanager
    async def connected(self):
        yield self.tg

    async def resolve(self, client, chat):
        return SimpleNamespace(username="ai100moscow", id=1)

    async def send(self, chat, text, reply_to=None):
        self.sent.append((chat, text))
        return {"id": len(self.sent), "link": f"https://t.me/{chat.lstrip('@')}/{len(self.sent)}"}


class FakeGeo:
    """Геокодер без сети: известные адреса → точки."""
    PLACES = {"Севастопольский просп., 89": Point(55.644659, 37.560946),
              "Мнёвники": Point(55.7712, 37.4929)}

    async def from_yandex(self, url):
        return None

    async def from_text(self, query):
        return self.PLACES.get(query)


def _msg(mid, text, reply_to=None):
    return SimpleNamespace(id=mid, message=text, reply_to_msg_id=reply_to)


def _watch(messages, kv=None):
    settings = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                        database_dsn="d", fuel_watch_anchors=ANCHORS,
                        fuel_watch_chat="@fuelchat",
                        fuel_watch_recipients="@owner_username @partner_username")
    client = FakeUserbot(messages)
    watch = FuelWatch(client, FakeGeo(), kv or FakeKV({"fuel_watch:last_id": "100"}),
                      FakeActions(), settings)
    return watch, client


async def test_first_run_does_not_replay_history():
    watch, client = _watch([_msg(150, "Газпромнефть\nСевастопольский просп., 89")], kv=FakeKV())
    assert await watch.tick() == 0
    assert client.sent == [] and watch.state.last_id == 150


async def test_nearby_report_alerts_both_recipients_once():
    near = "Газпромнефть\nСевастопольский просп., 89\nОчередь на 5 минут"
    watch, client = _watch([
        _msg(101, near),
        _msg(102, "100 есть. Очереди нет", reply_to=101),       # та же точка — кулдаун
        _msg(103, "ЮВАО где есть 100 бензин?"),
        _msg(104, "Лукойл\nМнёвники\n100 есть"),                 # далеко
    ])
    await watch.tick()
    assert [c for c, _ in client.sent] == ["@owner_username", "@partner_username"]
    assert "Севастопольский просп., 89" in client.sent[0][1]
    assert watch.state.last_id == 104 and watch.state.sent_today == 1


async def test_reply_takes_location_from_parent():
    watch, client = _watch([
        _msg(101, "Газпромнефть\nСевастопольский просп., 89"),
        _msg(102, "Подтверждаю 100", reply_to=101),
    ], kv=FakeKV({"fuel_watch:last_id": "101"}))
    await watch.tick()
    assert len(client.sent) == 2


async def test_disabled_watch_is_toggled_via_kv():
    watch, _ = _watch([])
    assert await watch.enabled()
    assert await watch.toggle() is False and not await watch.enabled()
