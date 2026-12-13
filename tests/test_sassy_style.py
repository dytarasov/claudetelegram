"""Банк манеры: выключенный молчит, незнакомцу отдаёт только обезличенные
образцы, семье — любые, в сухом настроении не тащит подчёркнуто ржачное, а сбой
эмбеддера не роняет ход (возвращается пустая подсказка)."""
from __future__ import annotations

from app.infrastructure.repositories.style import StyleSample
from app.services.sassy.style import HEADER, StyleBank


class FakeEmbedder:
    def __init__(self, ok=True, boom=False):
        self._ok, self._boom = ok, boom

    def available(self):
        return self._ok

    def model_name(self):
        return "bge-m3"

    async def embed(self, texts):
        if self._boom:
            raise RuntimeError("provider down")
        return [[0.1, 0.2, 0.3] for _ in texts]


class FakeRepo:
    """Повторяет контракт поиска: при include_private=False прячет safe=false."""

    def __init__(self, rows):
        self._rows = rows                      # list[(StyleSample, safe: bool)]
        self.last_private = None

    async def search(self, vector, model, *, include_private, limit):
        self.last_private = include_private
        visible = [s for s, safe in self._rows if safe or include_private]
        return visible[:limit]

    async def stats(self, model):
        return {"total": len(self._rows), "indexed": len(self._rows),
                "safe": sum(1 for _s, safe in self._rows if safe)}


class FakeKV:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def set(self, k, v):
        self.d[k] = v


class Settings:
    sassy_style_bank = True


def _sample(sid, reply, tone=None):
    return StyleSample(id=sid, ctx="", reply=reply, tone=tone or {})


def _bank(rows, kv=None, embedder=None, settings=None):
    return StyleBank(FakeRepo(rows), embedder or FakeEmbedder(),
                     kv or FakeKV(), settings or Settings())


async def test_disabled_returns_nothing():
    kv = FakeKV()
    kv.d["sassy_chat:style_bank"] = "0"           # кнопка выключена
    bank = _bank([(_sample(1, "ок"), True)], kv=kv)
    assert await bank.refs("когда едем", include_private=False) == ""


async def test_default_from_settings_when_no_kv():
    s = Settings()
    s.sassy_style_bank = False                     # дефолт — выключено
    bank = _bank([(_sample(1, "ок"), True)], settings=s)
    assert await bank.refs("привет", include_private=False) == ""


async def test_stranger_gets_only_safe_samples():
    rows = [(_sample(1, "обезличенный ответ"), True),
            (_sample(2, "личное про Мари"), False)]
    bank = _bank(rows)
    out = await bank.refs("как дела", include_private=False)
    assert HEADER in out
    assert "обезличенный ответ" in out
    assert "личное про Мари" not in out            # safe=false незнакомцу не идёт
    assert bank._repo.last_private is False


async def test_family_gets_private_samples():
    rows = [(_sample(1, "обезличенный ответ"), True),
            (_sample(2, "личное про Мари"), False)]
    bank = _bank(rows)
    out = await bank.refs("как дела", include_private=True)
    assert "личное про Мари" in out
    assert bank._repo.last_private is True


async def test_low_energy_drops_loud_samples():
    rows = [(_sample(1, "ахахах ору", {"laugh": True}), True),
            (_sample(2, "ну да согласен", {}), True),
            (_sample(3, "давай!", {"excl": True}), True)]
    bank = _bank(rows)
    out = await bank.refs("погнали", include_private=True, energy=0.2)
    assert "ну да согласен" in out
    assert "ахахах ору" not in out and "давай!" not in out


async def test_embedder_failure_is_swallowed():
    bank = _bank([(_sample(1, "ок"), True)], embedder=FakeEmbedder(boom=True))
    assert await bank.refs("привет", include_private=True) == ""


async def test_no_embedder_returns_nothing():
    bank = _bank([(_sample(1, "ок"), True)], embedder=FakeEmbedder(ok=False))
    assert await bank.refs("привет", include_private=True) == ""


async def test_newlines_collapse_into_list_line():
    bank = _bank([(_sample(1, "первое\nвторое"), True)])
    out = await bank.refs("что там", include_private=True)
    assert "- первое / второе" in out


async def test_toggle_flips_kv():
    kv = FakeKV()
    bank = _bank([(_sample(1, "ок"), True)], kv=kv)
    assert await bank.enabled() is True            # из настройки
    assert await bank.toggle() is False
    assert kv.d["sassy_chat:style_bank"] == "0"
    assert await bank.toggle() is True
