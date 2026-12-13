"""Общее для всех частей Сасси: зависимости, ключи в kv и «кто есть кто».

Сасси разложен по механикам (чувства, присутствие, доставка, знание,
управление, фоновые дела), и каждой нужны одни и те же вещи: аккаунт,
настройки, kv, журнал, случайность и ожидание. Они лежат в одном Env, а не
копируются по конструкторам: так случайность и ожидание подменяются в тестах
в одном месте, и все механики видят подмену сразу.
"""
from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ...domain.ports import (KeyValueRepository, SassyControlRepository, SassyMemoryRepository,
                             UserbotActionRepository)
from ...infrastructure.claude.oneshot import OneShotClaude
from ...infrastructure.userbot import Userbot
from ...infrastructure.userbot.persona import FAMILY, STRANGER, Bond
from ...settings import Settings
from .transcript import Peer, display, parse_peers

log = logging.getLogger(__name__)

# ---- ключи в kv ---------------------------------------------------------- #
KV_ENABLED = "sassy_chat:enabled"
KV_LAST = "sassy_chat:last_id:"
# v2: сессии начаты заново после того, как выяснилось, что старые жили на
# снимке системного промпта с первого хода (см. oneshot.py). В их истории
# остались ответы вроде «я не вижу других чатов», за которые модель держалась
# бы из последовательности. Новые сессии получают на первом ходу недавнюю
# переписку из Telegram — нить не теряется.
# v3: 28.09 сменилась легенда (моушн-дизайнер → бэкендер в X5). В старых
# сессиях он рассказывал про Люсю и медовик и держался бы за это.
KV_SESSION = "sassy_chat:session:v3:"
# С этого момента живёт новая легенда: переписка раньше него в выжимку новой
# сессии не попадает (chat.py::_recap) — иначе старая жизнь пролезла бы обратно.
LEGEND_SINCE = datetime(2026, 9, 28, 11, 30, tzinfo=timezone.utc)
KV_MOOD = "sassy_chat:mood"
# До какого сообщения человек проигнорирован. Отдельно от KV_LAST: игнор не
# сдвигает «на чём остановились» — проигнорированное Сасси увидит в следующем
# ответе и сможет это обыграть, — но и не должен будить цикл снова и снова.
KV_IGNORED = "sassy_chat:ignored_up_to:"
# Писать первым: выключатель с экрана /sassy, id последнего такого сообщения
# (чтобы не писать первым второй раз подряд в тишину) и день последней попытки
# (не чаще раза в сутки, даже если модель тогда решила промолчать).
KV_INITIATIVE = "sassy_chat:initiative"
KV_INITIATED = "sassy_chat:initiated:"
KV_INIT_TRIED = "sassy_chat:initiative_tried:"
# Игра «человек или бот» с семьёй — выключатель с экрана /sassy.
KV_GAME = "sassy_chat:game_family"
# Банк манеры: подмешивать ли в ход образцы того, как хозяин сам пишет
# (services/sassy/style.py). Выключатель с экрана /sassy; по умолчанию берётся
# из настройки sassy_style_bank (выключено, пока банк не залит и не проверен).
KV_STYLE = "sassy_chat:style_bank"

# Причины в журнале userbot_actions: по ним считаются ответы за день и поводы
# для рефлексии, поэтому это константы, а не строки по месту.
REASON_REPLY = "автоответ в переписке"
REASON_FIRST = "Сасси пишет первым"

# Служебный чат Telegram: коды входа и уведомления. Отвечать ему — абсурд, а
# пересказывать код входа модели — хуже, чем абсурд.
SERVICE_IDS = {777000, 42777}


def is_person(dialog) -> bool:
    """Личка с живым человеком: не группа, не бот, не сам аккаунт, не удалённый
    и не служебный чат. Одно правило на всё — ответы, ленту, рефлексию, экран."""
    entity = getattr(dialog, "entity", None)
    if not getattr(dialog, "is_user", False) or entity is None:
        return False
    return not (getattr(entity, "bot", False) or getattr(entity, "is_self", False)
                or getattr(entity, "deleted", False) or entity.id in SERVICE_IDS)


@dataclass
class Env:
    client: Userbot
    brain: OneShotClaude
    kv: KeyValueRepository
    actions: UserbotActionRepository
    s: Settings
    memory: SassyMemoryRepository | None = None
    control: SassyControlRepository | None = None
    reflector: object | None = None            # services.sassy.reflect.Reflector — уроки и черты
    cards: object | None = None                # services.sassy.cards.Cards — люди и отношение
    life: object | None = None                 # services.sassy.life.Life — «кто я», день, сюжеты
    # Случайность и ожидание подменяемы: в тестах поведение проверяется без
    # реальных пауз в минуты.
    rng: random.Random = field(default_factory=random.Random)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    # Последний список диалогов — его раз в несколько секунд читает цикл, и
    # из него же берут ленту, экран и фоновые дела, не спрашивая Telegram снова.
    dialogs: list = field(default_factory=list)
    background: set = field(default_factory=set)

    @property
    def tz(self):
        # Не пояс человека, а пояс Сасси: сон, расписание дня и «сейчас» — по
        # месту, где он живёт по легенде (sassy_timezone).
        from zoneinfo import ZoneInfo
        return ZoneInfo(self.s.sassy_timezone)

    def spawn(self, coro, name: str) -> asyncio.Task:
        """Фоновая задача, которую не потеряет сборщик мусора."""
        task = asyncio.create_task(coro, name=name)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task


class People:
    """Кто есть кто: семья, хозяин, незнакомцы, и как их называть."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self.known = {p.ref.lstrip("@").casefold(): p for p in parse_peers(settings.sassy_chat_peers)}
        # Семья по id: знакомые из настроек, как только встретились в диалогах.
        # Нужно, чтобы пометку «[запомнить про Мари: …]» привязать к человеку.
        self.family_ids: dict[str, int] = {}

    def peer(self, entity) -> Peer | None:
        username = (getattr(entity, "username", None) or "").casefold()
        return self.known.get(username) if username else None

    def note(self, dialog) -> None:
        """Запомнить id знакомого, встреченного в списке диалогов."""
        if getattr(dialog, "is_user", False) and (peer := self.peer(dialog.entity)) is not None:
            self.family_ids[_first(peer.about).casefold()] = dialog.entity.id

    def is_family(self, entity) -> bool:
        return self.peer(entity) is not None

    def is_owner(self, entity) -> bool:
        owner = self._s.sassy_owner.lstrip("@").casefold()
        return bool(owner) and (getattr(entity, "username", None) or "").casefold() == owner

    def name(self, entity) -> str:
        """Как Сасси зовёт собеседника в переписке: «Мари», «Боб»."""
        peer = self.peer(entity)
        return _first(peer.about) if peer is not None else display(entity)

    def label(self, entity) -> str:
        """Полная подпись для списков: кто это и откуда Сасси его знает."""
        peer = self.peer(entity)
        if peer is not None:
            return f"{_first(peer.about)} (семья: {peer.about})"
        handle = f" @{entity.username}" if getattr(entity, "username", None) else ""
        return f"{display(entity)}{handle} (незнакомый)"

    def title(self, entity) -> str:
        """Подпись без пояснения в скобках: «Мари», «Боб @bob»."""
        return self.label(entity).split(" (")[0]

    def about(self, entity) -> str:
        """Кто это — для системного промпта."""
        peer = self.peer(entity)
        if peer is not None:
            return peer.about
        handle = f" (@{entity.username})" if getattr(entity, "username", None) else ""
        return (f"{display(entity)}{handle} — человек, которого ты не знаешь. Общайся "
                f"нормально, но ничего не рассказывай про Александра и Мари")

    def name_of_ref(self, ref: str) -> str:
        """«@partner_username» из журнала → «Мари»."""
        peer = self.known.get((ref or "").lstrip("@").casefold())
        return _first(peer.about) if peer else ref

    def base_bond(self, entity) -> Bond:
        """С чего начинается отношение: семью Сасси знает и любит."""
        return FAMILY if self.is_family(entity) else STRANGER

    def role(self, entity) -> str:
        """owner | family | stranger — для инструментов и гардов агента v2."""
        if self.is_owner(entity):
            return "owner"
        return "family" if self.is_family(entity) else "stranger"

    @property
    def family_marks(self) -> tuple[str, ...]:
        """Имена и ники семьи во всех формах — чего нельзя говорить незнакомцам."""
        from .agent.guards import family_marks
        peers = [(p.ref, _first(p.about)) for p in self.known.values()]
        # «Саша» — так Сасси зовёт хозяина во всех правилах, хотя в настройках
        # он «Александр».
        return family_marks(peers, extra=("Саша",))

    def model_for(self, entity) -> str:
        # Раньше семье — модель лучше, незнакомцам — полегче; сейчас обе
        # настройки — opus-5-5, но развести их снова можно одной строкой.
        return (self._s.sassy_chat_model_family if self.is_family(entity)
                else self._s.sassy_chat_model)

    @property
    def scope(self) -> str:
        return "всем в личке" if self._s.sassy_chat_reply_all else \
            ", ".join(p.ref for p in self.known.values())


def _first(about: str) -> str:
    return about.split(",")[0].strip()
