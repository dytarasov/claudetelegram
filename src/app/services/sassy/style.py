"""Банк манеры: подбирает образцы того, как хозяин сам пишет, и отдаёт их
подсказкой в ход модели, чтобы Сасси держался реального стиля хозяина
(ритм, длина, пунктуация, как шутит), а не описания стиля словами.

Важно про безопасность и легенду. Образцы — это настоящая переписка хозяина,
в ней его реальная жизнь (имена близких, деньги, места), а у Сасси своя
легенда (Пхукет, X5). Поэтому:
  - берётся ТОЛЬКО манера: в подсказке прямо сказано факты из примеров не
    переносить (HEADER);
  - незнакомцам идут только обезличенные образцы (safe=true на уровне SQL,
    PgStyleRepository.search), семье — любые. Банк один, фильтр на выдаче.
Это ровно то разделение, на которое человек согласился: «банк только манеры».

Подбор делает НАШ код (эмбеддинг входящего + поиск по pgvector), а не инструмент
модели — изоляция ядра не трогается: ни v1 (claude CLI), ни агент v2 к банку
сами не ходят, им приходит готовый текст подсказки.
"""
from __future__ import annotations

import logging

from .env import KV_STYLE

log = logging.getLogger(__name__)

# Сколько образцов максимум кладём в подсказку: восемь коротких реплик дают
# модели почувствовать манеру, но не раздувают ход и не превращаются в список,
# из которого хочется цитировать.
MAX_SAMPLES = 8

HEADER = ("Примеры того, как ты сам обычно формулируешь в похожих по смыслу "
          "ситуациях (из твоей переписки). Держись этой манеры: длина фраз, "
          "ритм, пунктуация, как шутишь, как начинаешь и обрываешь мысль. Бери "
          "только манеру — факты, имена, места и числа из примеров не переноси, "
          "они из других разговоров:")


class StyleBank:
    def __init__(self, repo, embedder, kv, settings) -> None:
        self._repo = repo
        self._embedder = embedder
        self._kv = kv
        self._s = settings

    async def enabled(self) -> bool:
        raw = await self._kv.get(KV_STYLE)
        if raw is None:
            return bool(self._s.sassy_style_bank)
        return raw == "1"

    async def toggle(self) -> bool:
        now = not await self.enabled()
        await self._kv.set(KV_STYLE, "1" if now else "0")
        log.info("sassy.style: toggled enabled=%s", now)
        return now

    async def refs(self, query: str, *, include_private: bool, energy: float = 0.5) -> str:
        """Подсказка с образцами манеры под входящее сообщение. Пустая строка,
        если банк выключен, эмбеддер не настроен, запрос пуст или ничего не
        нашлось — вызывающий код просто ничего не добавит в промпт."""
        if not await self.enabled() or not self._embedder.available():
            return ""
        q = (query or "").strip()
        if len(q) < 2:
            return ""
        try:
            vector = (await self._embedder.embed([q]))[0]
        except Exception:                                          # noqa: BLE001
            # Банк — украшение, а не обязательная часть хода: сбой эмбеддера не
            # должен ронять ответ, поэтому глушим и отвечаем без образцов.
            log.warning("sassy.style: embed failed, answering without refs", exc_info=True)
            return ""
        model = self._embedder.model_name()
        # Берём с запасом, чтобы отсеять по настроению и всё равно набрать MAX.
        found = await self._repo.search(vector, model, include_private=include_private,
                                        limit=MAX_SAMPLES * 2)
        if not found:
            return ""
        picked = []
        for s in found:
            # Лёгкий фильтр по настроению: когда Сасси сухой или уставший
            # (мало энергии), подчёркнуто ржачные образцы разошлись бы с тоном
            # хода — пропускаем их, но только пока есть из чего выбирать.
            if energy < 0.4 and (s.tone.get("laugh") or s.tone.get("excl")):
                continue
            picked.append(s)
            if len(picked) >= MAX_SAMPLES:
                break
        picked = picked or found[:MAX_SAMPLES]
        # Переносы строк в образце схлопываем в « / »: иначе одна реплика на
        # несколько строк развалила бы маркированный список.
        body = "\n".join("- " + s.reply.replace("\n", " / ") for s in picked)
        return HEADER + "\n" + body

    async def stats(self) -> dict[str, int]:
        if not self._embedder.available():
            return await self._repo.stats("")
        return await self._repo.stats(self._embedder.model_name())
