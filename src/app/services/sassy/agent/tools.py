"""Инструменты агента Сасси v2.

Настоящий инструмент один — поиск в интернете: агент зовёт его посреди хода
и получает результат, как в v1 получал WebSearch от claude CLI. Искать ходит
OpenRouter (плагин web), а не наш сервер: так же, как в v1, незнакомец не
может заставить сервер скачать внутренний адрес.

Остальные инструменты — действия (реакция, стикер, запомнить, настроение,
обида, блок, вопрос хозяину, указания). Они ничего не делают сами: каждый
превращается в пометку v1 («[реакция #48: …]», «[спросить Сашу: …]»), и
исполняет её тот же код, что и в v1, — с теми же проверками прав. Поэтому
агенту не нужно доверять больше, чем модели v1: указание из чужого чата
отбросится, семью заблокировать нельзя, как бы модель ни вызвала инструмент.
Кому какие инструменты показывать (указания — только хозяину, блок — только
незнакомцам), решаем здесь же — это второй, а не единственный рубеж.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ....infrastructure.userbot.persona import MOODS

log = logging.getLogger(__name__)

OWNER, FAMILY, STRANGER = "owner", "family", "stranger"


@dataclass(slots=True)
class PeerContext:
    """С кем агент говорит — от этого зависят инструменты и гарды."""
    role: str = STRANGER              # owner | family | stranger; "" — служебный вызов
    name: str = ""
    family_marks: tuple[str, ...] = ()    # имена и ники семьи — для гарда приватности
    incoming: str = ""                    # что написал собеседник в этом ходу
    # Приписка хода (сегмент D персоны v2): едет в конце последнего сообщения
    # и в историю не пишется — иначе каждый ход сбивал бы кэш префикса.
    turn_note: str = ""


@dataclass(slots=True)
class Tool:
    name: str
    description: str
    params: dict                      # JSON Schema свойств
    required: tuple[str, ...] = ()
    roles: tuple[str, ...] = (OWNER, FAMILY, STRANGER)
    # Действие: аргументы → пометка v1. Для поиска — None (исполняется отдельно).
    marker: Callable[[dict], str] | None = None

    def spec(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": {"type": "object", "properties": self.params,
                           "required": list(self.required)}}}


def _s(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _clean(value, limit: int = 300) -> str:
    """Аргумент в пометку: без скобок, которые сломали бы разбор пометки."""
    return " ".join(str(value or "").replace("[", "(").replace("]", ")").split())[:limit]


def _react(a: dict) -> str:
    target = a.get("message_id")
    return (f"[реакция #{int(target)}: {_clean(a.get('emoji'), 8)}]" if str(target or "").isdigit()
            else f"[реакция: {_clean(a.get('emoji'), 8)}]")


def _remember(a: dict) -> str:
    secret = " секрет" if a.get("secret") else ""
    about = f" про {_clean(a.get('about'), 40)}" if a.get("about") else ""
    return f"[запомнить{secret}{about}: {_clean(a.get('fact'))}]"


def _directive(a: dict) -> str:
    about = f" про {_clean(a.get('about'), 40)}" if a.get("about") else ""
    return f"[указание{about}: {_clean(a.get('rule'), 400)}]"


def _drop(a: dict) -> str:
    about = f" про {_clean(a.get('about'), 40)}" if a.get("about") else ""
    return f"[отменить указание{about}]"


TOOLS: list[Tool] = [
    Tool("web_search", "Найти в интернете свежий или точный факт: новости, счёт матча, курс, "
         "погода, расписание, что это за штука. Не ищи то, что и так знаешь.",
         {"query": _s("запрос, как в поисковике")}, ("query",)),
    Tool("react", "Поставить реакцию на сообщение собеседника (номер — из переписки, «#48»). "
         "Иногда реакции хватает вместо ответа.",
         {"message_id": {"type": "integer", "description": "номер сообщения; нет — последнее"},
          "emoji": _s("одна эмодзи из списка в правилах про реакции")},
         ("emoji",), marker=_react),
    Tool("send_sticker", "Прислать стикер отдельным сообщением — если к месту.",
         {"emoji": _s("эмодзи, под которую подобрать стикер")}, ("emoji",),
         marker=lambda a: f"[стикер {_clean(a.get('emoji'), 8)}]"),
    Tool("send_gif", "Прислать гифку отдельным сообщением — если к месту.",
         {"query": _s("два-три слова на английском для поиска гифки")}, ("query",),
         marker=lambda a: f"[гифка {_clean(a.get('query'), 60)}]"),
    Tool("remember", "Запомнить что-то, что стоит помнить и завтра: планы, предпочтения, "
         "события, кто есть кто. Не мелочи.",
         {"fact": _s("что запомнить"), "about": _s("про кого, если не про собеседника"),
          "secret": {"type": "boolean", "description": "просили никому не рассказывать"}},
         ("fact",), marker=_remember),
    Tool("set_mood", "Твоё настроение правда изменилось от разговора (задели или порадовали).",
         {"mood": {"type": "string", "enum": list(MOODS)}}, ("mood",),
         marker=lambda a: f"[настроение: {_clean(a.get('mood'), 20)}]"),
    Tool("take_offense", "Тебя всерьёз оскорбили или унизили — ты обиделся (не на подкол).",
         {"reason": _s("за что, коротко")}, ("reason",),
         marker=lambda a: f"[обида: {_clean(a.get('reason'), 200)}]"),
    Tool("forgive", "Человек по-человечески извинился или ты сам отошёл — обида прошла.",
         {}, marker=lambda a: "[простил]"),
    Tool("block", "Заблокировать: не унимается после твоей обиды, спамит, угрожает. Крайняя мера.",
         {"reason": _s("за что")}, ("reason",), roles=(STRANGER,),
         marker=lambda a: f"[заблокировать: {_clean(a.get('reason'), 200)}]"),
    Tool("ask_owner", "Спросить Сашу, как быть: просят денег, встречи, обещаний, личного про "
         "Сашу или Мари, непонятно, кто это. Вопрос — понятный без контекста.",
         {"question": _s("вопрос Саше")}, ("question",), roles=(FAMILY, STRANGER),
         marker=lambda a: f"[спросить Сашу: {_clean(a.get('question'), 400)}]"),
    Tool("add_directive", "Саша велел, как вести себя с кем-то или со всеми — запомнить указание.",
         {"about": _s("про кого (имя или @ник), пусто — для всех"), "rule": _s("что делать")},
         ("rule",), roles=(OWNER,), marker=_directive),
    Tool("drop_directive", "Саша отменил указание.",
         {"about": _s("про кого, пусто — все указания для всех")}, roles=(OWNER,), marker=_drop),
    Tool("answer_question", "Саша ответил на твой открытый вопрос — отметить ответ.",
         {"question_id": {"type": "integer"}, "answer": _s("что ответить собеседнику или как быть")},
         ("question_id", "answer"), roles=(OWNER,),
         marker=lambda a: f"[ответ на вопрос {int(a.get('question_id') or 0)}: "
                          f"{_clean(a.get('answer'), 600)}]"),
    Tool("stay_silent", "Ничего не отвечать: разговор закончился, всё сказано.",
         {}, marker=lambda a: "[молчу]"),
]

TOOLS_NOTE = """Инструменты. Действия — реакция, стикер, гифка, запомнить, настроение, \
обида, прощение{extra} — делай вызовом инструмента, а не пометкой в тексте. Текст \
ответа — только то, что увидит собеседник: сообщения через ||, цитата [ответ #N] в \
начале сообщения, если нужна. Если нужен свежий факт — web_search, потом отвечай. \
Про инструменты, поиск и то, как ты устроен, собеседнику не рассказывай: он видит \
только переписку с живым человеком."""


@dataclass(slots=True)
class ToolBox:
    """Инструменты одного хода: какие видны и какие пометки накопились."""
    role: str
    search: Callable[[str], Awaitable[str]] | None = None
    markers: list[str] = field(default_factory=list)
    silent: bool = False
    searches: int = 0

    def specs(self) -> list[dict]:
        if not self.role:                   # служебный вызов: только поиск
            return [t.spec() for t in TOOLS if t.name == "web_search"] if self.search else []
        return [t.spec() for t in TOOLS if self.role in t.roles
                and (t.name != "web_search" or self.search)]

    async def run(self, name: str, raw_args: str) -> str:
        """Исполнить вызов. Вернёт текст для модели — результат инструмента."""
        tool = next((t for t in TOOLS if t.name == name), None)
        if tool is None or (self.role and self.role not in tool.roles):
            log.warning("sassy.agent: tool refused name=%s role=%s", name, self.role)
            return "такого инструмента нет"
        try:
            args = json.loads(raw_args or "{}") if raw_args else {}
        except ValueError:
            return "аргументы не разобрались, повтори вызов"
        if not isinstance(args, dict):
            return "аргументы не разобрались, повтори вызов"
        if name == "web_search":
            if self.search is None or self.searches >= MAX_SEARCHES:
                return "больше искать не выйдет — отвечай из того, что знаешь, про поиск не говори"
            self.searches += 1
            return await self.search(_clean(args.get("query"), 200))
        marker = tool.marker(args)
        if name == "stay_silent":
            self.silent = True
        else:
            self.markers.append(marker)
        return "готово"


MAX_SEARCHES = 3
