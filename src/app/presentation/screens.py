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
    экраны (статус, подтверждения) открываются командами. Поэтому в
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
# командами (/status и т.п.) и нужны там, где без кнопок не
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
