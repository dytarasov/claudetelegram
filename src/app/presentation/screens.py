"""Экраны: текст плюс клавиатура, собранные в одном месте.

Зачем отдельно от роутеров. Один и тот же экран рисуется дважды — когда его
вызвали командой и когда нажали «Обновить» под уже отправленным сообщением.
Если верстать в обоих местах, они разъезжаются в первый же день. Здесь экран
описан один раз и возвращает пару «текст, клавиатура»; роутер решает только,
отправить это новым сообщением или заменить существующее.

Общие правила вёрстки:
  • ни одного эмодзи — состояние передаётся словом, важность кнопки стилем;
  • длинные простыни (логи, список версий) прячутся в сворачиваемую цитату;
  • необратимое (откат, сброс сессии) всегда через подтверждение;
  • у каждого экрана есть «Обновить» — это дешевле, чем набирать команду снова.
"""
from __future__ import annotations

import re
from datetime import datetime

from aiogram.types import InlineKeyboardMarkup

from ..domain.enums import DeployPhase
from ..infrastructure.claude.process import same_model
from ..infrastructure.telegram import ui
from ..infrastructure.telegram.formatting import esc
from ..infrastructure.telegram.render import fmt_duration, fmt_tokens
from ..services.conversation import ConversationService
from ..services.health import HealthService
from ..services.logs import LogService
from ..services.selfupdate import SelfUpdateService
from ..settings import Settings

Screen = tuple[str, InlineKeyboardMarkup]

# Исход выкатки словом: короткое, однозначное, не требует легенды.
PHASE_WORD = {
    DeployPhase.OK: "принята",
    DeployPhase.ROLLED_BACK: "откачена",
    DeployPhase.FAILED: "провалена",
    DeployPhase.APPLYING: "едет",
    DeployPhase.SOAKING: "на выдержке",
    DeployPhase.PENDING: "ждёт",
    DeployPhase.ROLLING_BACK: "откатывается",
}


def _footer(refresh: str, *rows: list) -> InlineKeyboardMarkup:
    """Клавиатура экрана: свои ряды сверху, снизу — «Обновить».

    Корневого меню больше нет: интерфейс — чистый диалог, а функциональные
    экраны (Сасси, юзербот, подтверждения) открываются командами. Поэтому в
    подвале осталась только «Обновить» — перечитать тот же экран; навигационной
    кнопки «Меню» нет, возвращаться некуда.
    """
    return ui.keyboard(*rows, [ui.button("Обновить", refresh, ui.PRIMARY)])


def _stop_button(conversation: ConversationService):
    return ui.button("Прервать ход", "ui:stop", ui.DANGER,
                     disabled=not conversation.busy, why="ход не идёт")


async def diagnostics(health: HealthService, selfupdate: SelfUpdateService) -> Screen:
    s = health.snapshot()
    marker = selfupdate.read_marker() or {}
    beat = s.last_beat_age_s or 999

    lines = [
        ui.title("Диагностика"),
        "",
        ui.field("процесс claude", ui.state(s.claude_alive)),
        ui.field("telegram", ui.state(s.telegram_ok)),
        ui.field("postgres", ui.state(s.db_ok)),
        ui.field("пульс", f"{ui.state(beat < 15)}, {beat:.0f} с назад"),
        ui.field("аптайм", fmt_duration(s.uptime_s)),
        ui.field("версия", (s.commit or "?")[:7], mono=True),
    ]
    if marker:
        lines += ["", ui.title("Последняя выкатка"),
                  ui.field("исход", str(marker.get("phase") or "?")),
                  ui.field("что", str(marker.get("note") or "—"))]
        if marker.get("reason"):
            lines.append(ui.field("причина", str(marker["reason"])))
        if marker.get("revived_in_s"):
            lines.append(ui.field("поднялся за", f"{marker['revived_in_s']:.0f} с"))

    return "\n".join(lines), _footer("ui:diag", [ui.button("Логи", "ui:logs:30"),
                                                 ui.button("Код", "ui:code")])


async def versions(selfupdate: SelfUpdateService, limit: int = 8) -> Screen:
    items = await selfupdate.versions(limit)
    rows = []
    for v in items:
        marks = []
        if v.is_current:
            marks.append("сейчас")
        if v.is_stable:
            marks.append("stable")
        if v.phase:
            marks.append(PHASE_WORD.get(v.phase, str(v.phase)))
        tail = f"  [{', '.join(marks)}]" if marks else ""
        rows.append(f"{v.short}  {v.subject[:60]}{tail}")
        rows.append(f"        {v.when}")

    current = next((v for v in items if v.is_current), None)
    stable = next((v for v in items if v.is_stable), None)

    text = "\n".join([ui.title("Версии"), "", ui.mono_block("\n".join(rows))])
    actions = []
    if stable and not stable.is_current:
        actions.append(ui.button(f"Откатить на {stable.short}",
                                 f"ui:rollback_ask:{stable.short}", ui.DANGER))
    if current:
        actions.append(ui.copy_button(f"Копировать {current.short}", current.sha))
    return text, _footer("ui:versions", actions, [ui.button("Код", "ui:code")])


async def logs(log_service: LogService, stream: str = "events", limit: int = 30) -> Screen:
    lines = log_service.tail(stream, limit)
    body = "\n".join(lines) if lines else "пусто"
    text = "\n".join([
        ui.title(f"Лог: {stream}"),
        f"<i>последние {len(lines)}</i>",
        "",
        ui.mono_block(body),
    ])
    return text, _footer(
        f"ui:logs:{limit}",
        [ui.button("Ещё 30", f"ui:logs:{min(limit + 30, 200)}"),
         ui.button("Тревожное", "ui:errors"), ui.button("Файлом", "ui:logfile")],
        [ui.button("Диагностика", "ui:diag")],
    )


async def errors(log_service: LogService, limit: int = 30) -> Screen:
    lines = log_service.problems(limit)
    text = "\n".join([ui.title("Тревожное в логе"), f"<i>последние {len(lines)}</i>", "",
                      ui.mono_block("\n".join(lines) if lines else "чисто")])
    return text, _footer("ui:errors", [ui.button("Весь лог", "ui:logs:30"),
                                       ui.button("Диагностика", "ui:diag")])


# --------------------------------------------------------------------------- #
#  Экраны-разделы
# --------------------------------------------------------------------------- #
# Корневого меню больше нет: интерфейс — чистый диалог. Эти экраны открываются
# командами (/status, /sassy, /userbot и т.п.) и нужны там, где без кнопок не
# обойтись — подтверждения и тумблеры.
def _model_label(name: str) -> str:
    """Человеческое имя модели по id; незнакомый id показываем как есть."""
    for label, known in MODELS:
        if _same_model(known, name):
            return label
    return name


def _same_model(a: str, b: str) -> bool:
    """Сравнение id моделей без учёта суффикса окна контекста.

    Само правило живёт в infrastructure/claude/process.py — там же, где
    строится аргумент запуска. Здесь только псевдоним, чтобы подсветка
    «сейчас» и расчёт окна контекста не разъехались в разных представлениях
    об одном и том же id.
    """
    return same_model(a, b)


def _context_line(used: int, window: int) -> str:
    """«▰▰▱▱▱▱▱▱▱▱ 25% · 250k / 1.0M» — полоса первой, цифры за ней."""
    if not window:
        return "—"
    share = used / window
    return f"{ui.bar(share)} {share * 100:.0f}%  ·  {fmt_tokens(used)} / {fmt_tokens(window)}"


async def session(conversation: ConversationService, health: HealthService,
                  stt, settings: Settings) -> Screen:
    """Всё про текущую сессию и её здоровье — один экран вместо двух.

    Раньше были «Состояние» и «Сессия» с одинаковыми полями (модель, аптайм,
    контекст, директория) и разными кнопками. Различие держать в голове было
    нечем, поэтому экран один: сверху — что важно каждый день (модель, контекст),
    ниже — техническое, внизу — действия.
    """
    st = conversation.process.status()
    used, window = st["ctx_used"], st["ctx_window"]
    snapshot = health.snapshot()

    lines = [
        ui.title("Сессия"),
        "",
        ui.field("модель", _model_label(st["model"])),
        ui.field("контекст", _context_line(used, window)),
        ui.field("директория", st["cwd"], mono=True),
        ui.field("ходов", f"{st['turns']}  ·  ${st['cost']:.2f}"),
        ui.rule(),
        ui.field("процесс", ("живой, " + fmt_duration(st["uptime"])) if st["alive"]
                            else "не запущен"),
        ui.field("версия", (snapshot.commit or "?")[:7], mono=True),
        ui.field("голос", stt.backend_name(), mono=True),
        ui.field("журнал", ui.state(snapshot.db_ok)),
    ]
    if conversation.busy:
        lines.append(ui.field("сейчас", f"ход идёт {fmt_duration(conversation.elapsed)}"))
    if conversation.queued:
        lines.append(ui.field("в очереди", str(conversation.queued)))

    keys = ui.keyboard(
        [ui.button("Свернуть контекст", "ui:compact"),
         ui.button("Расход контекста", "ui:ctx")],
        [ui.button("Сменить модель", "ui:models"),
         ui.button("Сменить папку", "ask:cd")],
        [ui.button("Перезапустить", "ui:restart_ask"),
         ui.button("Новая сессия", "ui:new_ask", ui.DANGER)],
        [_stop_button(conversation)],
        [ui.button("Обновить", "ui:session", ui.PRIMARY)],
    )
    return "\n".join(lines), keys


# Модели для выбора кнопкой. Полные id, а не алиасы (opus/sonnet/fable): claude в
# init отдаёт именно полное имя, и по нему подсвечивается «сейчас».
#
# Суффикса [1m] здесь больше нет. Он был у Fable 5.1, пока стоял CLI 2.1.252:
# тот не знал модель в своей таблице, принимал окно за 200k и жал авто-компакт
# впятеро раньше, чем надо. После обновления до 2.1.283 CLI отдаёт для Fable 5.1
# и Opus 5.5 настоящий миллион сам — проверено по contextWindow в modelUsage.
# Если когда-нибудь появится модель новее установленного CLI, приём вернётся:
# «id[1m]» — документированный способ задать окно руками, а same_model()
# в infrastructure/claude/process.py умеет сравнивать id с суффиксом и без.
#
# Opus 5.5 требует CLI не ниже 2.1.280: более старый получает от API отказ
# «does not support this model», а не молчаливый откат на предыдущую модель.
MODELS = [("Opus 5.5", "claude-opus-5-5"), ("Opus 5", "claude-opus-5"),
          ("Sonnet 5", "claude-sonnet-5"),
          ("Fable 5.1", "claude-fable-5-1"),
          ("Haiku 4.5", "claude-haiku-4-5-20251001")]


def models(current: str) -> Screen:
    """Выбор модели кнопками: набор известен, значит набирать нечего."""
    rows = []
    for label, name in MODELS:
        active = _same_model(name, current)
        rows.append([ui.button(label + (" — сейчас" if active else ""),
                               f"ui:model:{name}",
                               ui.SUCCESS if active else ui.DEFAULT,
                               disabled=active, why="уже выбрана")])
    text = "\n".join([ui.title("Модель"), "",
                      ui.field("сейчас", current, mono=True),
                      "", "<i>смена модели не теряет контекст сессии</i>"])
    return text, ui.keyboard(*rows, [ui.button("Сессия", "ui:session")])


async def code(health: HealthService, selfupdate: SelfUpdateService) -> Screen:
    """Раздел самодопила: где мы, что стабильно, чем кончилась выкатка."""
    snapshot = health.snapshot()
    marker = selfupdate.read_marker() or {}
    items = await selfupdate.versions(6)
    stable = next((v for v in items if v.is_stable), None)
    current = next((v for v in items if v.is_current), None)

    lines = [
        ui.title("Код"),
        "",
        ui.field("сейчас", f"{(snapshot.commit or '?')[:7]}"
                           f"  {current.subject[:50] if current else ''}"),
        ui.field("stable", stable.short if stable else "не задан", mono=True),
    ]
    if marker:
        lines += [ui.field("выкатка", str(marker.get("phase") or "?")),
                  ui.field("что", str(marker.get("note") or "—"))]

    actions = []
    if stable and not stable.is_current:
        actions.append(ui.button(f"Откатить на {stable.short}",
                                 f"ui:rollback_ask:{stable.short}", ui.DANGER))
    actions.append(ui.button("Закрепить текущую", "ui:stable_ask", ui.SUCCESS,
                             disabled=bool(current and current.is_stable),
                             why="уже стабильная"))
    return "\n".join(lines), _footer(
        "ui:code", actions,
        [ui.button("Версии", "ui:versions"), ui.button("Диагностика", "ui:diag"),
         ui.button("Логи", "ui:logs:30")],
    )


async def memory(service, journal) -> Screen:
    """Раздел памяти: сколько чего лежит и что с этим можно сделать."""
    stats = await service.stats()
    semantic = stats["semantic"]
    turns = stats["turns"]
    notes = await journal.find_notes("", 100)

    journal_line = f"{turns.get('turns', 0)} ходов"
    if turns.get("tokens"):
        journal_line += f"  ·  {fmt_tokens(int(turns['tokens']))} токенов"
    if turns.get("cost"):
        journal_line += f"  ·  ${float(turns['cost']):.0f}"
    if turns.get("since"):
        journal_line += f"  ·  с {turns['since']:%d.%m.%Y}"

    lines = [
        ui.title("Память"),
        "",
        ui.field("факты", f"{stats['facts_active']} действующих"
                          f"  ·  {stats['pinned']} в профиле"),
        ui.field("события", str(stats["events"])),
        ui.field("заметки", str(len(notes))),
        ui.field("журнал", journal_line),
    ]
    if semantic.get("available"):
        lines.append(ui.field("поиск", f"{semantic['indexed']} из {semantic['total']} кусков"
                                       f"  ·  {semantic['model']}"))
    else:
        lines.append(ui.field("поиск", "только полнотекстовый — эмбеддер не настроен"))

    return "\n".join(lines), _footer(
        "ui:memory",
        [ui.button("Найти", "ask:recall"), ui.button("Профиль", "ui:profile")],
        [ui.button("Записать заметку", "ask:note"), ui.button("Заметки", "ui:notes")],
        [ui.button("Что предстоит", "ui:timeline"), ui.button("Словарь голоса", "ui:terms")],
    )


async def profile(service) -> Screen:
    """Закреплённое: то, что я обязан знать всегда."""
    data = await service.profile()
    lines = [ui.title("Профиль"), "", ui.field("сейчас", data["now"]), ""]

    if data["facts"]:
        for fact in data["facts"]:
            mark = "" if fact["source"] == "user" else "  <i>(вывел сам)</i>"
            lines.append(f"• <b>{esc(fact.get('key') or fact['subject'])}</b> — "
                         f"{esc(fact['value'])}{mark}")
    else:
        lines.append("<i>пусто: ни одного закреплённого факта</i>")

    if data["open_commitments"]:
        lines += ["", ui.title("Висит")]
        for item in data["open_commitments"]:
            overdue = "  <b>просрочено</b>" if item["overdue"] else ""
            lines.append(f"• {esc(item['text'])} — {esc(item['due'])}{overdue}")

    return "\n".join(lines), _footer("ui:profile", [ui.button("Память", "ui:memory")])


async def timeline_screen(service, days_back: int = 7, days_ahead: int = 14) -> Screen:
    """События вокруг сегодня — прошедшие и предстоящие одним списком."""
    from datetime import timedelta
    now = datetime.now()
    data = await service.timeline(now - timedelta(days=days_back),
                                  now + timedelta(days=days_ahead))
    lines = [ui.title("События"), "",
             ui.field("окно", f"{data['from']} — {data['to']}"), ""]
    if data["events"]:
        for event in data["events"]:
            when = "предстоит" if event["future"] else "было"
            lines.append(f"• <b>{esc(event['when'])}</b> — {esc(event['title'])}"
                         f"  <i>({when})</i>")
    else:
        lines.append("<i>в этом окне ничего не записано</i>")

    return "\n".join(lines), _footer("ui:timeline", [ui.button("Шире", "ui:timeline:30:60"),
                                                     ui.button("Память", "ui:memory")])


async def notes_screen(journal, query: str = "", limit: int = 15) -> Screen:
    """Заметки: выводы по работе, которые я записывал себе сам."""
    found = await journal.find_notes(query, limit)
    lines = [ui.title("Заметки"), f"<i>по запросу: {esc(query)}</i>" if query else "", ""]
    if found:
        for note in found:
            tags = f"  <i>{esc(', '.join(note.tags))}</i>" if note.tags else ""
            lines.append(f"<b>#{note.id}</b> {esc(note.text[:220])}{tags}")
    else:
        lines.append("<i>пока ни одной</i>")

    return "\n".join(lines), _footer("ui:notes", [ui.button("Записать", "ask:note"),
                                                  ui.button("Память", "ui:memory")])


async def terms_screen(terms) -> Screen:
    """Словарь расшифровки голосовых: что во что превращается."""
    mapping = await terms.mapping()
    lines = [ui.title("Словарь голоса"), ""]
    if mapping:
        rows = [f"{variant} → {canonical}" for variant, canonical in
                sorted(mapping.items())[:60]]
        lines.append(ui.mono_block("\n".join(rows)))
        lines.append(ui.field("всего", str(len(mapping))))
    else:
        lines.append("<i>выучено пусто — работает только затравка из кода</i>")

    return "\n".join(lines), _footer("ui:terms", [ui.button("Научить слову", "ask:term"),
                                                  ui.button("Память", "ui:memory")])


# --------------------------------------------------------------------------- #
#  Результаты действий: то, что показывают и команда, и ответ на кнопку
# --------------------------------------------------------------------------- #
# Одно действие — одна отрисовка. Раньше /recall командой рисовал голый текст,
# а «Найти» кнопкой — тот же поиск с кнопками и другим форматом. Держать их в
# двух местах нельзя: разъезжаются.
def recall_result(query: str, entries: list) -> Screen:
    if not entries:
        return (f"Ничего не нашёл по «{esc(query)}».",
                ui.keyboard([ui.button("Искать ещё", "ask:recall", ui.PRIMARY),
                             ui.button("Память", "ui:memory")]))
    lines = [ui.title("Нашёл в истории"), f"<i>{esc(query) or 'последнее'}</i>", ""]
    for entry in entries:
        lines.append(f"<i>{entry.when.astimezone():%d.%m %H:%M}</i>  "
                     f"<b>{esc(entry.prompt[:110])}</b>")
        # Показываем совпавший кусок, а не начало ответа: искали ведь место в
        # разговоре, а не факт, что разговор был.
        lines.append(f"{esc(entry.passage or entry.answer_head)}\n")
    return "\n".join(lines), ui.keyboard(
        [ui.button("Искать ещё", "ask:recall", ui.PRIMARY),
         ui.button("Память", "ui:memory")])


def note_saved(note) -> Screen:
    return (f"{ui.title(f'Заметка #{note.id}')}\n\n{esc(note.text)}",
            ui.keyboard([ui.button("Заметки", "ui:notes"),
                         ui.button("Память", "ui:memory")]))


def term_learned(canonical: str, variants: list[str], total: int) -> Screen:
    text = "\n".join([ui.title("Выучил"), "",
                      f"<i>{esc(', '.join(variants))}</i> → <b>{esc(canonical)}</b>",
                      ui.field("всего в словаре", str(total)),
                      "<i>действует со следующего голосового</i>"])
    return text, ui.keyboard([ui.button("Ещё слово", "ask:term", ui.PRIMARY),
                              ui.button("Словарь", "ui:terms")])


def reminder_created(reminder, daily: bool, settings: Settings) -> Screen:
    """Подтверждение: напоминание уехало в айфон. Списка «что висит» здесь
    больше нет — он на телефоне, в штатных «Напоминаниях»."""
    when = reminder.due.astimezone(settings.tz).strftime("%d.%m в %H:%M")
    if daily:
        when += " · каждый день"
    text = "\n".join([ui.title("Повесил на айфон"), "",
                      ui.field("что", reminder.text), ui.field("когда", when),
                      "", "<i>в «Напоминаниях», с сигналом</i>"])
    return text, ui.keyboard([ui.button("Ещё одно", "ask:remind", ui.PRIMARY)])


def cwd_changed(target) -> Screen:
    text = "\n".join([ui.title("Директория сменилась"), "",
                      f"<code>{esc(str(target))}</code>",
                      "<i>сессия перезапущена, контекст сохранён</i>"])
    return text, ui.keyboard([ui.button("Сессия", "ui:session", ui.PRIMARY)])


# --------------------------------------------------------------------------- #
#  Юзербот
# --------------------------------------------------------------------------- #
_ACTION_KIND = {"send": "сообщение", "join": "вступление", "block": "блок",
                "unblock": "разблок"}
_ACTION_STATE = {"pending": "ждёт", "running": "выполняется", "done": "сделано",
                 "cancelled": "отменено", "failed": "ошибка"}


def userbot(status: dict, recent: list, login_step: str | None = None,
            watch: dict | None = None, chat: dict | None = None) -> Screen:
    """Аккаунт, через который я читаю чаты: вошли ли, что ждёт решения.

    Кнопки меняются по состоянию, а не прячутся: «Войти» у вошедшего аккаунта
    выключена с пояснением, а не исчезает — так раскладка не прыгает под
    пальцем между нажатиями «Обновить».
    """
    logged = bool(status.get("logged_in"))
    lines = [ui.title("Юзербот"), ""]
    if logged:
        lines.append(ui.field("аккаунт", esc(str(status.get("account") or "—"))))
        if status.get("since"):
            lines.append(ui.field("вход", esc(str(status["since"]).replace("T", " ")[:16])))
    else:
        lines.append(ui.field("аккаунт", "не подключён"))
        if status.get("problem"):
            lines.append(f"<i>{esc(str(status['problem']))}</i>")
    if login_step:
        lines.append(ui.field("вход", f"идёт, шаг «{esc(login_step)}»"))
    pending = status.get("pending_actions")
    if pending:
        lines.append(ui.field("ждут решения", str(pending)))

    if watch is not None:
        lines += ["", "<b>Мониторинг АИ-100</b>"]
        lines.append(ui.field("сейчас", "включён" if watch["enabled"] else "выключен"))
        lines.append(ui.field("где", esc(f"до {watch['radius']:g} км от " + ", ".join(watch["anchors"]))))
        lines.append(ui.field("кому", esc(", ".join(watch["recipients"]))))
        if watch.get("last_check"):
            lines.append(ui.field("проверка", watch["last_check"]))
        lines.append(ui.field("сегодня", f"уведомлений {watch.get('sent_today', 0)}"))
        if watch.get("last_error"):
            lines.append(f"<i>{esc(str(watch['last_error'])[:200])}</i>")

    if chat is not None:
        lines += ["", "<b>Автоответ в личке</b>"]
        lines.append(ui.field("сейчас", "включено" if chat["enabled"] else "выключено"))
        if chat.get("mood"):
            lines.append(ui.field("настроение", esc(chat["mood"])))
        lines.append(ui.field("кому", esc(chat["scope"])))
        lines.append(ui.field("сегодня", f"ответов {chat['replied_today']}, "
                                         f"собеседников {chat['people_today']}"))
        if chat.get("last_error"):
            lines.append(f"<i>{esc(str(chat['last_error'])[:200])}</i>")

    if recent:
        rows = []
        for a in recent[:5]:
            what = _ACTION_KIND.get(a.kind, a.kind)
            where = (a.target_title or a.target)[:40]
            rows.append(f"#{a.id} {what} → {where}: {_ACTION_STATE.get(a.status, a.status)}")
        lines += ["", ui.quote(esc("\n".join(rows)), expandable=len(rows) > 3)]

    lines += ["", "<i>Читаю сам. Писать и вступать от имени аккаунта — только "
                  "после твоей кнопки под каждым сообщением.</i>"]
    actions = [
        ui.button("Войти", "ub:login", ui.SUCCESS, disabled=logged, why="уже вошли"),
        ui.button("Выйти", "ub:logout_ask", ui.DANGER, disabled=not logged,
                  why="не вошли — выходить не из чего"),
    ]
    if login_step:
        actions.append(ui.button("Прервать вход", "ub:login_cancel"))
    rows = [actions]
    toggles = []
    if watch is not None:
        toggles.append(ui.button("Мониторинг: выкл" if watch["enabled"] else "Мониторинг: вкл",
                                 "ub:watch", ui.DEFAULT if watch["enabled"] else ui.SUCCESS))
    if chat is not None:
        toggles.append(ui.button("Автоответ: выкл" if chat["enabled"] else "Автоответ: вкл",
                                 "ub:chat", ui.DEFAULT if chat["enabled"] else ui.SUCCESS))
    if toggles:
        rows.append(toggles)
    return "\n".join(lines), _footer("ub:screen", *rows)


def userbot_logout_ask() -> Screen:
    text = "\n".join([
        ui.title("Выйти из аккаунта?"), "",
        "Сессия будет завершена на стороне Telegram — в «Устройствах» она исчезнет, "
        "а файл с доступом на сервере сотрётся. Чтобы вернуть, придётся войти заново "
        "с кодом.",
    ])
    # Общее подтверждение необратимого, как у отката и сброса сессии.
    return text, ui.confirm("Выйти", "ub:logout")


# --------------------------------------------------------------------------- #
#  Сасси: состояние одним экраном
# --------------------------------------------------------------------------- #
# Текст для экрана частично пишет модель (память, указания, вопросы), и в нём
# бывают эмодзи. Интерфейс бота обязан быть без них — вычищаем при показе.
_EMOJI_RE = re.compile("[%s-%s%s-%s%s%s]" % (chr(0x1F000), chr(0x1FAFF), chr(0x2600),
                                            chr(0x27BF), chr(0xFE0F), chr(0x200D)))


def _plain(text: object, limit: int = 160) -> str:
    out = _EMOJI_RE.sub("", str(text or "")).strip()
    return esc(out[:limit] + ("…" if len(out) > limit else ""))


# Запас до лимита Telegram в 4096 знаков: разметка и кнопки тоже считаются.
SCREEN_BUDGET = 3800


def sassy(d: dict) -> Screen:
    """Кто такой Сасси прямо сейчас: настроение, настройки, указания, память.

    Экран хозяина, а не отладочная распечатка: сверху то, что меняется
    (настроение и указания), ниже — то, что стоит на месте (характер и
    настройки), и длинное — в свёрнутых цитатах.
    """
    lines = [ui.title("Сасси"), ""]
    lines.append(ui.field("автоответ", "включён" if d["enabled"] else "выключен"))
    engine = d.get("engine", "claude")
    spent = f", потрачено с запуска ${d.get('engine_spent', 0):.2f}" if engine == "agent" else ""
    lines.append(ui.field("ядро", ("агент v2 (OpenRouter)" if engine == "agent"
                                   else "Claude Code") + spent))
    lines.append(ui.field("«ты бот?»", "с тобой и Мари — игра, остальным честно" if d.get("game")
                          else "всем честно"))
    if d.get("asleep_until"):
        lines.append(ui.field("сейчас", f"спит до {d['asleep_until']} — незнакомцам ответит утром"))
    lines.append(ui.field("настроение", f"{d['mood']}, с {d['mood_since']} до {d['mood_until']}"))
    lines.append(ui.field("отчего", _plain(d["mood_cause"])))
    lines.append(f"<i>{_plain(d['mood_hint'], 200)}</i>")
    lines.append(ui.field("сегодня", f"ответов {d['replied_today']}, "
                                     f"собеседников {d['people_today']}"))
    if d.get("last_error"):
        lines.append(f"<i>ошибка: {_plain(d['last_error'], 200)}</i>")

    lines += ["", "<b>Твои указания</b>"]
    if d["directives"]:
        lines += [f"— {'про ' + _plain(a, 40) if a else 'для всех'}: {_plain(b)}"
                  for a, b in d["directives"]]
    else:
        lines.append("<i>нет — пиши Сасси в личку, как с кем общаться</i>")

    if d["questions"]:
        lines += ["", "<b>Ждут твоего ответа</b>"]
        lines += [f"— вопрос {qid}, от {_plain(who, 40)}: {_plain(q)}"
                  for qid, who, q in d["questions"]]

    if d.get("grudges"):
        lines += ["", "<b>Обиды и блоки</b>"]
        lines += [f"— {_plain(name, 40)}: {_plain(what, 200)}" for _, name, what, _ in d["grudges"]]

    if d["people"]:
        lines += ["", "<b>С кем говорил за сутки</b>"]
        lines.append(ui.quote("\n".join(f"{_plain(n, 40)} · {kind} · {t}"
                                        for n, kind, t in d["people"]),
                              expandable=len(d["people"]) > 4))

    arcs = "\n".join(f"— {a}: {s}" for a, s in d.get("arcs") or [])
    events = "\n".join(f"{at} {what}" for at, what in d.get("events") or [])
    life = [x for x in (d.get("doing") and "сейчас: " + d["doing"], d.get("now"),
                        arcs and "что происходит:\n" + arcs,
                        d.get("today") and "сегодня: " + d["today"],
                        events and "случилось сегодня:\n" + events) if x]
    if life:
        lines += ["", "<b>Его жизнь сейчас</b>",
                  ui.quote("\n\n".join(_plain(x, 300) for x in life), expandable=True)]



    actions = [
        ui.button("Автоответ: выкл" if d["enabled"] else "Автоответ: вкл", "sassy:chat",
                  ui.DEFAULT if d["enabled"] else ui.SUCCESS),
        ui.button("Встряхнуть настроение", "sassy:shake"),
    ]
    init = [ui.button("Первым: выкл" if d.get("initiative") else "Первым: вкл", "sassy:init",
                      ui.DEFAULT if d.get("initiative") else ui.SUCCESS),
            ui.button("Ядро: на Claude Code" if d.get("engine") == "agent" else "Ядро: на агент v2",
                      "sassy:engine")]
    game = [ui.button("Игра: выкл" if d.get("game") else "Игра: вкл",
                      "sassy:game", ui.DEFAULT if d.get("game") else ui.SUCCESS),
            ui.button("Банк манеры: выкл" if d.get("style") else "Банк манеры: вкл",
                      "sassy:style", ui.DEFAULT if d.get("style") else ui.SUCCESS)]
    r = d.get("reflection")
    think = [ui.button("О себе и память", "sassy:self"),
             ui.button("Подумать над собой", "sassy:reflect"),
             ui.button("Откатить рефлексию", "sassy:unreflect_ask",
                       disabled=not (r and not r["rolled_back"]), why="откатывать нечего")]
    grudges = [ui.button(f"Разблокировать: {_EMOJI_RE.sub('', name)[:20]}" if blocked
                         else f"Снять обиду: {_EMOJI_RE.sub('', name)[:20]}",
                         f"sassy:{'unblock' if blocked else 'forgive'}:{pid}")
               for pid, name, _, blocked in (d.get("grudges") or [])[:3]]
    extra = [ui.button(f"Группы: {len(d.get('groups_on') or {})}", "sassy:groups"),
             ui.button("Снять все указания", "sassy:drop_ask", ui.DANGER,
                       disabled=not d["directives"], why="указаний нет"),
             ui.button("Юзербот", "ub:screen")]
    while len("\n".join(lines)) > SCREEN_BUDGET and len(lines) > 12:
        lines.pop()                      # последний рубеж — см. sassy_self
    return "\n".join(lines), _footer("sassy:screen", actions, init, game,
                                      *([grudges] if grudges else []),
                                      think, extra)


def sassy_self(d: dict) -> Screen:
    """Второй экран Сасси: что он понял о себе, что помнит, характер и настройки.

    Раньше всё это жило на /sassy, и экран перерос лимит сообщения Telegram
    (MESSAGE_TOO_LONG): уроков бывает до 15, деталей — до 25.
    """
    lines = [ui.title("Сасси о себе"), ""]
    r = d.get("reflection")
    lines += ["", "<b>Что понял о себе</b>"]
    if r:
        state = " — откатано" if r["rolled_back"] else ""
        lines.append(ui.field("последняя рефлексия", f"{r['when']}{state}"))
        if r["summary"]:
            lines.append(f"<i>{_plain(r['summary'], 300)}</i>")
    else:
        lines.append("<i>ещё не думал — начнёт сам, когда наберётся разговоров</i>")
    for title, items in (("уроки", d.get("lessons") or []), ("оброс деталями", d.get("traits") or [])):
        if items:
            # Свежие — последние; всё сразу в сообщение Telegram не влезает.
            more = f"\nи ещё {len(items) - 6}" if len(items) > 6 else ""
            lines.append(ui.quote(f"{title}:\n" + "\n".join(f"— {_plain(x, 160)}" for x in items[-6:])
                                  + more, expandable=True))

    memory = [f"про {_plain(a, 30)}: {_plain(f, 120)}" for a, f in d["memory"]]
    if d["secrets"]:
        memory.append(f"и ещё секретов: {d['secrets']} — их не показываю")
    if memory:
        lines += ["", "<b>Что помнит</b>", ui.quote("\n".join(memory))]

    settings = [
        d["character"],
        "",
        f"отвечает: {d['scope']}",
        f"модели: семье {d['model_family']}, остальным {d['model_other']}",
        f"игнор: {'может, сейчас шанс ' + str(d['ignore_now']) + '%' if d['can_ignore'] else 'выключен'}"
        ", тебя — никогда",
        f"ждёт, пока допишут: {d['quiet']}",
        f"сон: {d.get('sleep', 'выключен')}",
        f"первым пишет семье: {'да, не чаще раза в сутки' if d.get('initiative') else 'нет'}",
        f"потолок: {d['caps']}",
        f"сам подкрутил: дробить мысли {d['knobs'].burst:+.2f}, стикеры {d['knobs'].media:+.2f}, "
        f"скорость ×{d['knobs'].speed:.2f}",
    ]
    lines += ["", "<b>Характер и настройки</b>", ui.quote(esc("\n".join(settings)))]
    text = "\n".join(lines)
    if len(text) > SCREEN_BUDGET:
        # Последний рубеж: лучше без хвоста настроек, чем экран, который не
        # откроется вовсе. Режем по строкам, чтобы не разорвать разметку.
        while lines and len("\n".join(lines)) > SCREEN_BUDGET:
            lines.pop()
        text = "\n".join(lines)
    return text, _footer("sassy:self", [ui.button("Назад", "sassy:screen")])


def sassy_groups(d: dict) -> Screen:
    """Где Сасси говорит в группах. Выключатель на каждую группу отдельно.

    Предупреждение — на экране, потому что код не может проверить главное:
    знают ли люди в группе, что это бот. Предупреждает хозяин, решение — его.
    """
    on: dict = d.get("groups_on") or {}
    every = dict(d.get("groups_all") or [])
    lines = [ui.title("Сасси в группах"), "",
             "Включай там, где ты предупредил людей, что это бот. В группе Сасси — "
             "обычный участник, нечастый: на зов отвечает не всегда, сам встревает редко, "
             "не больше 6 сообщений в час; на «ты бот?» держит персонажа, выход — «стоп игра». Про тебя и Мари в "
             "группах не рассказывает.", ""]
    if on:
        lines.append("<b>Включено</b>")
        lines += [f"— {esc(_EMOJI_RE.sub('', t).strip()[:40])}" for t in on.values()]
    else:
        lines.append("<i>пока ни в одной группе</i>")
    rows = []
    ids = list(on) + [gid for gid in every if gid not in on]
    for gid in ids[:8]:
        title = _EMOJI_RE.sub("", on.get(gid) or every.get(gid, str(gid))).strip()[:28]
        rows.append([ui.button(f"Выкл: {title}" if gid in on else f"Вкл: {title}",
                               f"sassy:group:{gid}", ui.DEFAULT if gid in on else ui.SUCCESS)])
    if not every and not on:
        lines += ["", "<i>аккаунт не состоит ни в одной группе</i>"]
    rows.append([ui.button("Назад", "sassy:screen")])
    return "\n".join(lines), _footer("sassy:groups", *rows)


def sassy_unreflect_ask(summary: str) -> Screen:
    text = "\n".join([ui.title("Откатить последнюю рефлексию?"), "",
                      "Снимутся уроки и черты, которые она добавила, вернётся снятое ею, "
                      "ручки манеры встанут как были.",
                      f"<i>{_plain(summary, 300)}</i>" if summary else ""])
    return text, ui.confirm("Откатить", "sassy:unreflect")


def sassy_drop_ask(n: int) -> Screen:
    text = "\n".join([ui.title("Снять все указания?"), "",
                      f"Действующих: {n}. Сасси вернётся к обычной манере со всеми."])
    return text, ui.confirm("Снять", "sassy:drop")
