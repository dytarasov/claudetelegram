"""Действия с текстом: один код на команду и на ответ кнопке.

Проверяем, что ошибка разбора возвращает экран с кнопкой «Ещё раз» (а не
падает и не молчит), а успешный разбор доходит до сервиса и отдаёт экран с
навигацией. Сервисы — заглушки: здесь важна склейка, а не хранилище.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.presentation.routers import actions


def _buttons(screen) -> list[str]:
    _, keys = screen
    return [b.callback_data for row in keys.inline_keyboard for b in row]


class FakeTerms:
    def __init__(self):
        self.learned = []

    async def learn(self, canonical, variants, source):
        self.learned.append((canonical, variants))
        return [SimpleNamespace(variant=v) for v in variants]

    async def mapping(self):
        return {"pgvector": ["пеговектор"]}


class FakeJournal:
    async def recall(self, query, limit):
        return []

    async def add_note(self, text, source):
        return SimpleNamespace(id=3, text=text)


async def test_term_without_equals_offers_retry():
    screen = await actions.term("pgvector пеговектор", FakeTerms())
    assert "ask:term" in _buttons(screen)


async def test_term_learns_and_shows_dictionary_link():
    terms = FakeTerms()
    screen = await actions.term("pgvector = пеговектор, пего вектор", terms)
    assert terms.learned == [("pgvector", ["пеговектор", "пего вектор"])]
    assert "ui:terms" in _buttons(screen)


async def test_recall_empty_result_still_offers_search_again():
    screen = await actions.recall("чего не было", FakeJournal())
    assert "ask:recall" in _buttons(screen)


async def test_note_saved_links_to_notes():
    screen = await actions.note("грабли", FakeJournal())
    text, _ = screen
    assert "#3" in text and "ui:notes" in _buttons(screen)


async def test_cd_rejects_non_directory(tmp_path):
    conv = SimpleNamespace(process=SimpleNamespace(status=lambda: {"cwd": str(tmp_path)}))
    screen = await actions.cd(str(tmp_path / "нет-такой"), conv)
    assert "ask:cd" in _buttons(screen)
