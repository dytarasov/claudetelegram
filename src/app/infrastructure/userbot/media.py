"""Стикеры и гифки для переписки: чтобы Сасси мог ответить картинкой.

Стикеры. У свежего аккаунта нет ни одного установленного набора, а выбор
стикера по эмодзи Telegram делает только среди установленных. Устанавливать
наборы — лишнее видимое действие на аккаунте, поэтому делаем иначе: ищем
публичные наборы по нескольким словам (SearchStickerSets), читаем их содержимое
(GetStickerSet) и сами строим карту «эмодзи → стикеры». Отправляется стикер
как обычный документ — для этого установка не нужна. Карта строится один раз
на процесс, лениво, при первой надобности: десяток запросов, дальше из памяти.

Гифки — через штатного инлайн-бота @gif, как это делает любой человек в
клиенте: запрос по словам, одна из первых выдач. Отдельный ключ к GIF-сервису
не нужен.

Если стикера под эмодзи нет, шлём любой из тех же наборов; если наборы не
загрузились совсем — само эмодзи текстом. Картинка — украшение, и терять из-за
неё ответ нельзя.
"""
from __future__ import annotations

import logging
import random

from telethon import functions, types

log = logging.getLogger(__name__)

# По каким словам искать наборы. Мемы и животные — самый универсальный запас
# реакций; «reaction» добавляет классические «ну и ну» и «ору».
SET_QUERIES = ("meme", "cat", "reaction")
SETS_PER_QUERY = 2


class StickerBox:
    def __init__(self) -> None:
        self._by_emoji: dict[str, list] = {}
        self._all: list = []
        self._loaded = False

    async def _load(self, client) -> None:
        self._loaded = True
        for query in SET_QUERIES:
            try:
                found = await client(functions.messages.SearchStickerSetsRequest(q=query, hash=0))
            except Exception as exc:                               # noqa: BLE001
                log.warning("userbot.media: sticker search failed q=%s: %s", query, exc)
                continue
            for covered in list(getattr(found, "sets", []))[:SETS_PER_QUERY]:
                s = covered.set
                try:
                    full = await client(functions.messages.GetStickerSetRequest(
                        types.InputStickerSetID(s.id, s.access_hash), hash=0))
                except Exception as exc:                           # noqa: BLE001
                    log.warning("userbot.media: sticker set %s failed: %s", s.short_name, exc)
                    continue
                docs = {d.id: d for d in full.documents}
                self._all.extend(full.documents)
                for pack in full.packs:
                    for doc_id in pack.documents:
                        if doc_id in docs:
                            self._by_emoji.setdefault(pack.emoticon, []).append(docs[doc_id])
        log.info("userbot.media: stickers loaded sets_emoji=%d stickers=%d",
                 len(self._by_emoji), len(self._all))

    async def send_sticker(self, client, entity, emoji: str, rng: random.Random) -> str:
        """Отправить стикер под эмодзи. Вернёт, что ушло, — для журнала."""
        if not self._loaded:
            await self._load(client)
        emoji = (emoji or "").strip() or "🙂"
        pool = self._by_emoji.get(emoji) or self._by_emoji.get(emoji.replace("️", ""))
        if not pool and self._all:
            pool = self._all
        if not pool:
            await client.send_message(entity, emoji)
            return f"[эмодзи {emoji}]"
        await client.send_file(entity, rng.choice(pool))
        return f"[стикер {emoji}]"

    @staticmethod
    async def send_gif(client, entity, query: str, rng: random.Random) -> str:
        results = await client.inline_query("gif", query or "reaction")
        if not results:
            return ""
        await rng.choice(list(results)[:8]).click(entity)
        return f"[гифка {query}]"
