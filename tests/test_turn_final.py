"""Финал хода и живое сообщение после ревью обёртки.

Что проверяется:
  • серия инструментов в финале сворачивается в раскрываемую цитату, а одна-две
    строки остаются как есть — ответ не тонет за стеной «→ bash …»;
  • порядок «текст, действия, текст» сохраняется;
  • живое сообщение не правится ради одного таймера в статусе;
  • в футере нет цены — работа по подписке, цифра под каждым ответом лишняя;
  • подсветка модели не зависит от суффикса окна «[1m]», а смена модели через
    set_model видна в status() сразу, без перезапуска процесса.
"""
from __future__ import annotations

from app.infrastructure.telegram.render import (COLLAPSE_TOOLS_FROM, TOOLS_PER_QUOTE,
                                                ToolRow, tool_detail, tool_line, tools_block)
from app.infrastructure.telegram.views import Segment, TurnView
from app.presentation.screens import _same_model, models
from app.settings import Settings

from test_streaming import FakeBot, FakeSender


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="1",
                    database_dsn="d", **kw)


def _view(sender, **skw) -> TurnView:
    # По умолчанию живой ход и перечень инструментов включены — эти тесты их и
    # проверяют. Новый дефолт (выключено) проверяется отдельным тестом ниже.
    skw.setdefault("turn_show_activity", True)
    return TurnView(chat_id=1, sender=sender, settings=_settings(**skw),
                    context_usage=lambda: (50_000, 200_000), reply_to=None)


# --- сворачивание инструментов ------------------------------------------------ #
def _rows(n: int, **kw) -> list[ToolRow]:
    return [ToolRow("Bash", {"command": f"cmd{i}"}, **kw) for i in range(n)]


def test_few_tools_stay_as_plain_lines():
    out = tools_block(_rows(COLLAPSE_TOOLS_FROM - 1))
    assert len(out) == COLLAPSE_TOOLS_FROM - 1
    assert all(line.startswith("▸ <b>bash</b>") for line in out)


def test_many_tools_collapse_into_expandable_quote_with_summary():
    rows = _rows(7, elapsed=2.0)
    rows[3] = ToolRow("Read", {"file_path": "/a/b/c.py"}, elapsed=0.2)
    out = tools_block(rows)
    assert len(out) == 1
    assert out[0].startswith("<blockquote expandable>")
    assert "7 действий · 12с" in out[0]          # сводка: число и суммарное время
    assert "bash 6, read 1" in out[0]            # по видам, чаще — первее
    assert "<pre>" in out[0] and "…/b/c.py" in out[0]


def test_errors_are_flagged_in_header_and_table():
    rows = _rows(4, elapsed=1.0)
    rows[1].error = True
    out = tools_block(rows)[0]
    assert "1 ошибка" in out
    assert "\n! bash" in out                     # флаг в первой колонке таблицы


def test_long_series_is_split_into_several_quotes():
    out = tools_block(_rows(TOOLS_PER_QUOTE * 2 + 1))
    assert len(out) == 3
    assert "продолжение" in out[1]


def test_live_line_shows_running_and_error_state():
    assert tool_line("Bash", {"command": "ls"}, 12.0, running=True).endswith("<i>12с…</i>")
    assert "ошибка" in tool_line("Bash", {"command": "ls"}, 3.0, error=True)
    assert "<i>" not in tool_line("Bash", {"command": "ls"}, 0.3)   # быстрое — без таймера


def test_tool_detail_shows_edit_delta_and_read_range():
    assert tool_detail("Edit", {"file_path": "/r/x/y.py", "old_string": "a\nb", "new_string": "a"}) \
        == "…/x/y.py  +1 −2"
    assert tool_detail("Read", {"file_path": "/r/x/y.py", "offset": 10, "limit": 5}) == "…/x/y.py:10–14"


def test_final_keeps_text_tools_text_order():
    view = _view(FakeSender(FakeBot()))
    view.segments += [Segment("text", text="сначала посмотрю")]
    view.segments += [Segment("tool", name="Bash", inp={"command": f"ls {i}"})
                      for i in range(5)]
    view.segments += [Segment("text", text="готово")]
    pieces = view._final_pieces()
    assert "сначала посмотрю" in pieces[0]
    assert pieces[1].startswith("<blockquote expandable>") and "5 действий" in pieces[1]
    assert "готово" in pieces[2]


async def test_activity_off_stays_silent_and_final_has_no_tools():
    """turn_show_activity=False (дефолт): по ходу в чат ничего не уходит, а в
    финале — только текст ответа, без перечня инструментов и «действий N»."""
    bot = FakeBot(); sender = FakeSender(bot)
    view = _view(sender, turn_show_activity=False)
    await view.start()                              # не должно ничего слать
    view.segments += [Segment("text", text="сначала посмотрю")]
    view.segments += [Segment("tool", name="Bash", inp={"command": "ls"})]
    view.tool_count = 1
    await view.refresh(force=True)                  # no-op при выключенном ходе
    assert bot.sent == [] and sender.edits == []    # по ходу молчим
    assert view._final_pieces() == ["сначала посмотрю"]   # текст без блока инструментов
    assert "действий" not in view.footer({})
    await view.finish({})
    assert any("сначала посмотрю" in m for m in bot.sent)  # финал ушёл сообщением


def test_footer_has_no_price_but_has_context_share():
    view = _view(FakeSender(FakeBot()))
    line = view.footer({"total_cost_usd": 1.23})
    assert "$" not in line
    assert "▰▰▱▱▱▱▱▱ 25%" in line   # полоса вместо слова «контекст»


# --- живое сообщение и таймер ------------------------------------------------- #
async def test_status_only_change_does_not_trigger_edit():
    """Содержимое то же, изменился лишь таймер — правки быть не должно."""
    bot = FakeBot(); sender = FakeSender(bot)
    view = _view(sender, stream_mode="edit", edit_interval=0.0)
    view.live_text = "текст"
    await view.refresh(force=True)          # создаёт живое сообщение
    edits_before = len(sender.edits)
    view.started -= 100                     # таймер «ушёл» на 100 секунд
    await view.refresh()                    # но содержимое не менялось
    assert len(sender.edits) == edits_before


async def test_content_change_triggers_edit():
    bot = FakeBot(); sender = FakeSender(bot)
    view = _view(sender, stream_mode="edit", edit_interval=0.0)
    view.live_text = "текст"
    await view.refresh(force=True)
    view.live_text = "текст стал длиннее"
    await view.refresh()
    assert sender.edits and "длиннее" in sender.edits[-1]


# --- модель --------------------------------------------------------------------- #
def test_model_comparison_ignores_context_window_suffix():
    assert _same_model("claude-fable-5-1[1m]", "claude-fable-5-1")
    assert not _same_model("claude-fable-5-1", "claude-opus-5")


def test_models_screen_highlights_current_even_without_suffix():
    _, keys = models("claude-fable-5-1")
    labels = [b.text for row in keys.inline_keyboard for b in row]
    assert any("Fable 5.1 — сейчас" in t for t in labels)


def test_set_model_is_visible_in_status_without_restart():
    from app.infrastructure.claude.process import ClaudeProcess
    import inspect
    # Конструктор процесса требует настроек; нам нужны только два поля.
    proc = ClaudeProcess.__new__(ClaudeProcess)
    proc.init_info = {"model": "claude-opus-5"}
    proc.model = "claude-opus-5"
    proc.set_model("claude-sonnet-5")
    assert proc.init_info["model"] == "claude-sonnet-5"
    assert "init_info" in inspect.getsource(ClaudeProcess.set_model)


async def test_thinking_flip_is_reflected_without_waiting_for_timer():
    bot = FakeBot(); sender = FakeSender(bot)
    view = _view(sender, stream_mode="edit", edit_interval=0.0)
    view.live_text = "текст"
    await view.refresh(force=True)
    view.thinking = True
    await view.refresh()
    assert sender.edits and "думает" in sender.edits[-1]


async def test_tool_result_marks_segment_finished_and_error():
    """user-событие с tool_result закрывает вызов по id и ставит флаг ошибки."""
    view = _view(FakeSender(FakeBot()), stream_mode="edit", edit_interval=0.0)
    await view.on_event({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "false"}}]}})
    seg = view.segments[-1]
    assert seg.running and seg.tool_id == "t1"
    await view.on_event({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "boom"}]}})
    assert not seg.running and seg.error
    assert "ошибка" in view._live_content()


async def test_running_tool_timer_does_not_defeat_dedup():
    """Тикающий таймер бегущего действия — не «новое содержимое»."""
    bot = FakeBot(); sender = FakeSender(bot)
    view = _view(sender, stream_mode="edit", edit_interval=0.0)
    await view.on_event({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "sleep"}}]}})
    n = len(sender.edits)
    view.segments[-1].started -= 30       # прошло 30 секунд
    await view.refresh()
    assert len(sender.edits) == n


# --- rich-финал ------------------------------------------------------------- #
from app.infrastructure.telegram.formatting import to_rich_markdown  # noqa: E402

ANSWER = "## Итог\n\n| a | b |\n|---|---|\n| 1 | 2 |"


async def test_final_goes_as_rich_markdown_when_activity_off():
    bot = FakeBot(); sender = FakeSender(bot); sender.rich_ok = True
    view = _view(sender, turn_show_activity=False)
    view.segments += [Segment("text", text=ANSWER)]
    await view.finish({})
    assert bot.sent == []                         # HTML-путь не трогали
    md = sender.rich[0]
    assert md.startswith(ANSWER)                  # markdown как есть, таблица цела
    assert "\n---\n" in md and "25%" in md          # футер под разделителем


async def test_rich_failure_falls_back_to_html():
    bot = FakeBot(); sender = FakeSender(bot)     # rich_ok=False — метод «не прошёл»
    view = _view(sender, turn_show_activity=False)
    view.segments += [Segment("text", text="ответ")]
    await view.finish({})
    assert sender.rich and any("ответ" in m for m in bot.sent)


async def test_activity_on_keeps_html_final():
    bot = FakeBot(); sender = FakeSender(bot); sender.rich_ok = True
    view = _view(sender)                          # живой ход включён
    view.segments += [Segment("text", text="ответ")]
    await view.finish({})
    assert sender.rich == [] and any("ответ" in m for m in bot.sent)


async def test_too_long_answer_skips_rich():
    bot = FakeBot(); sender = FakeSender(bot); sender.rich_ok = True
    view = _view(sender, turn_show_activity=False, rich_answer_limit=10)
    view.segments += [Segment("text", text="очень длинный ответ")]
    await view.finish({})
    assert sender.rich == [] and bot.sent


def test_rich_markdown_escapes_dollar_amounts_not_formulas():
    out = to_rich_markdown("цена $5 и $10, формула $E=mc^2$, уже \\$7")
    assert out == "цена \\$5 и \\$10, формула $E=mc^2$, уже \\$7"


def test_footer_md_marks_interruption():
    view = _view(FakeSender(FakeBot()), turn_show_activity=False)
    md = view.footer_md({"subtype": "error_during_execution"})
    assert md.startswith("---") and "_ход прерван_" in md



def test_rich_markdown_fills_empty_table_cells():
    # пустая ячейка ломает отрисовку таблицы в iOS-клиенте — ставим «—»
    md = ("| a | b | c |\n|:--|---|--:|\n| 1 | **x** | |\n| | | |\n"
          "```\n| code | |\n```\n| 2 | y \\| z | 3 |")
    out = to_rich_markdown(md)
    assert out == ("| a | b | c |\n|:--|---|--:|\n| 1 | **x** | — |\n| — | — | — |\n"
                   "```\n| code | |\n```\n| 2 | y \\| z | 3 |")


def test_draft_holds_back_unfinished_table():
    from app.infrastructure.telegram.formatting import hold_open_table
    head = "План\n\n| a | b |\n|---|---|\n| 1 | 2 |\n| 3 "
    assert hold_open_table(head) == "План\n\n…"
    done = "План\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nИтого"
    assert hold_open_table(done) == done
    assert hold_open_table("просто текст") == "просто текст"
