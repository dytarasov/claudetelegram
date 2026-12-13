"""Действия с текстовым аргументом: поиск, заметка, слово, цель, напоминание, папка.

У каждого два входа — команда (/recall запрос) и кнопка («Найти» → вопрос →
ответ), и раньше у каждого входа была своя отрисовка. Они разъехались в первый
же месяц: команда рисовала голый текст, кнопка — экран с кнопками. Здесь
действие описано один раз: разобрать текст, позвать сервис, показать экран из
screens. Роутеры команд и роутер ответов на вопрос зовут одно и то же.

Ошибка разбора возвращается экраном с кнопкой «Ещё раз» — она снова задаёт
вопрос, так что исправить опечатку можно, не вспоминая синтаксис.
"""
from __future__ import annotations

from pathlib import Path

from ...infrastructure.apple.caldav import AppleReminders, CalDAVError
from ...infrastructure.telegram import ui
from ...infrastructure.telegram.formatting import esc
from ...infrastructure.telegram.sender import MessageSender
from ...services.conversation import ConversationService
from ...services.journal import JournalService
from ...services.terms import TermsService
from ...services.when import WhenParser
from ...settings import Settings
from .. import screens
from ..screens import Screen


def _retry(text: str, action: str) -> Screen:
    return text, ui.keyboard([ui.button("Ещё раз", f"ask:{action}")])


async def recall(text: str, journal: JournalService) -> Screen:
    try:
        entries = await journal.recall(text, 8)
    except Exception as exc:  # noqa: BLE001 — журнал может быть недоступен
        return (f"<b>Журнал недоступен</b>: <code>{esc(str(exc))}</code>",
                ui.keyboard([ui.button("Память", "ui:memory")]))
    return screens.recall_result(text, entries)


async def note(text: str, journal: JournalService) -> Screen:
    saved = await journal.add_note(text, source="user")
    return screens.note_saved(saved)


async def term(text: str, terms: TermsService) -> Screen:
    if "=" not in text:
        return _retry("Нужен знак равенства: "
                      "<code>pgvector = пеговектор, пего вектор</code>", "term")
    canonical, _, raw = text.partition("=")
    variants = [v.strip() for v in raw.split(",") if v.strip()]
    if not canonical.strip() or not variants:
        return _retry("Нужно и слово, и хотя бы один вариант справа от «=».", "term")
    saved = await terms.learn(canonical.strip(), variants, source="user")
    total = len(await terms.mapping())
    return screens.term_learned(canonical.strip(), [t.variant for t in saved], total)


async def remind(text: str, apple: AppleReminders, parser: WhenParser,
                 settings: Settings) -> Screen:
    """Напоминание — в айфон, не в чат. Время вынимаем из фразы тем же
    разбором, что и раньше; повтор «каждый день» переводим в RRULE, который iOS
    понимает. Остальные повторы (несколько раз в день) в VTODO не выразить —
    честно говорим, а не вешаем одноразовое молча."""
    schedule = await parser.parse(text)
    if schedule is None:
        return _retry("Не понял, когда именно. Скажи точнее — «через час», "
                      "«завтра в 10».", "remind")
    rrule = None
    if schedule.repeat == "daily":
        rrule = "FREQ=DAILY"
    elif schedule.repeat:
        return _retry("Такой повтор в айфон не вешается — только «каждый день». "
                      "Скажи одно время.", "remind")
    try:
        reminder = await apple.create(schedule.text or text, schedule.at, rrule=rrule)
    except CalDAVError as exc:
        return (f"<b>Айфон не принял</b>: {esc(str(exc))}",
                ui.keyboard([ui.button("Ещё раз", "ask:remind")]))
    return screens.reminder_created(reminder, bool(rrule), settings)


async def cd(text: str, conversation: ConversationService) -> Screen:
    current = Path(conversation.process.status()["cwd"])
    target = Path(text).expanduser()
    if not target.is_absolute():
        target = current / target
    target = target.resolve()
    if not target.is_dir():
        return _retry(f"Не директория: <code>{esc(str(target))}</code>", "cd")
    await conversation.change_cwd(target)
    return screens.cwd_changed(target)


async def show(sender: MessageSender, chat_id: int, screen: Screen) -> None:
    """Отправить экран новым сообщением."""
    text, keys = screen
    await sender.send(chat_id, text, reply_markup=keys)
