"""Выбор модели и размер окна контекста.

Тут две вещи, которые уже успели сломаться по отдельности.

Первая — суффикс окна. CLI принимает id вида «claude-fable-5-1[1m]», где
скобка задаёт размер окна руками для модели, которой ещё нет в его таблице.
Суффикс есть в аргументе запуска, но в событиях id может прийти и без него,
поэтому сравнивать в лоб нельзя: подсветка «сейчас» на экране моделей гасла,
а окно контекста считалось не по той модели.

Вторая — запасной путь расчёта окна. В modelUsage попадают и модели субагентов.
Если главной там нет, брать максимум нельзя: завышенное окно показывает запас
там, где его уже не осталось, и бот молча доезжает до авто-компакта.
"""
from __future__ import annotations

from pathlib import Path

from app.infrastructure.claude.process import ClaudeProcess, base_model, same_model
from app.presentation.screens import MODELS


def _proc(model: str = "claude-opus-5-5") -> ClaudeProcess:
    return ClaudeProcess(claude_bin="/bin/true", cwd=Path("/tmp"), model=model,
                         permission_mode="bypassPermissions")


# --- сравнение id -------------------------------------------------------- #
def test_suffix_is_not_part_of_the_identity():
    assert same_model("claude-fable-5-1[1m]", "claude-fable-5-1")
    assert same_model("claude-opus-5-5", "claude-opus-5-5")
    assert base_model("claude-fable-5-1[1m]") == "claude-fable-5-1"


def test_different_models_stay_different():
    # Опасный случай: одно имя — префикс другого.
    assert not same_model("claude-opus-5", "claude-opus-5-5")


# --- окно контекста ------------------------------------------------------ #
def test_window_comes_from_the_main_model():
    p = _proc()
    p.init_info = {"model": "claude-opus-5-5"}
    p.last_result = {
        "usage": {"input_tokens": 1000, "cache_read_input_tokens": 9000},
        "modelUsage": {
            "claude-opus-5-5": {"contextWindow": 1_000_000},
            "claude-haiku-4-5-20251001": {"contextWindow": 200_000},
        },
    }
    assert p.context_usage() == (10_000, 1_000_000)


def test_window_found_even_when_suffix_differs():
    """Главная регрессия: запускались с суффиксом, в отчёте id без него."""
    p = _proc("claude-fable-5-1[1m]")
    p.init_info = {"model": "claude-fable-5-1[1m]"}
    p.last_result = {
        "usage": {"input_tokens": 5},
        "modelUsage": {"claude-fable-5-1": {"contextWindow": 1_000_000}},
    }
    assert p.context_usage()[1] == 1_000_000


def test_fallback_takes_the_smallest_window_not_the_largest():
    """Главной модели в отчёте нет — врать в сторону запаса нельзя."""
    p = _proc()
    p.init_info = {}
    p.model = "claude-opus-5-5"
    p.last_result = {
        "usage": {"input_tokens": 100},
        "modelUsage": {
            "claude-haiku-4-5-20251001": {"contextWindow": 200_000},
            "claude-sonnet-5": {"contextWindow": 1_000_000},
        },
    }
    assert p.context_usage()[1] == 200_000


def test_last_iteration_defines_the_used_size():
    """Сумма по итерациям завысила бы: реальный контекст — последняя."""
    p = _proc()
    p.init_info = {"model": "claude-opus-5-5"}
    p.last_result = {
        "usage": {"iterations": [
            {"input_tokens": 10, "cache_read_input_tokens": 90},
            {"input_tokens": 20, "cache_read_input_tokens": 480},
        ]},
        "modelUsage": {"claude-opus-5-5": {"contextWindow": 1_000_000}},
    }
    assert p.context_usage() == (500, 1_000_000)


def test_no_result_yet_is_zero_not_a_crash():
    p = _proc()
    assert p.context_usage() == (0, 0)


# --- список на экране ---------------------------------------------------- #
def test_opus_55_is_offered_and_goes_first():
    labels = [label for label, _ in MODELS]
    assert labels[0] == "Opus 5.5"
    assert dict(MODELS)["Opus 5.5"] == "claude-opus-5-5"


def test_no_window_suffixes_left_in_the_list():
    """CLI 2.1.283 знает окна сам — ручные подсказки больше не нужны."""
    assert all("[" not in name for _, name in MODELS)


# --- смена модели переживает рестарт ------------------------------------- #
def test_change_model_is_persisted():
    """/model и кнопка писали модель только в живой процесс: выкатка
    рестартовала сервис, и из kv поднималась старая (неделю жили на 4-8)."""
    import asyncio

    from app.services.conversation import ConversationService

    class Kv:
        def __init__(self):
            self.data = {}

        async def set(self, key, value):
            self.data[key] = value

    kv = Kv()
    conv = ConversationService(process=_proc("claude-opus-4-8"), notifier=None,
                               presenters=None, turns=None, kv=kv,
                               terms=None, settings=None)
    asyncio.run(conv.change_model("claude-opus-5-5"))
    assert kv.data["model"] == "claude-opus-5-5"
