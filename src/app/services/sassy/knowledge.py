"""Что Сасси знает помимо текущего разговора — и кому он это может сказать.

Сасси «семейный»: хозяин и Мари видят через него всё — кто ему писал, что было
в других чатах за сутки, его память. Незнакомцу — только его собственная
переписка и память о нём. Секреты («не говори Саше») видны лишь тому, кто
рассказал. Эти правила видимости живут только здесь, в world(), и их нельзя
ослаблять: писать аккаунту может кто угодно.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from ...domain.models import SassyNote
from ...infrastructure.userbot.persona.bonds import describe
from .env import Env, People, is_person
from .transcript import as_line

log = logging.getLogger(__name__)

MONITOR_REASON = "мониторинг АИ-100"


class Knowledge:
    def __init__(self, env: Env, people: People) -> None:
        self._env = env
        self._people = people

    async def world(self, entity, with_card: bool = True) -> str:
        """Карточка собеседника, память и — семье — чужие чаты за сутки.

        Семье — всё, кроме чужих секретов. Незнакомцу — только память о нём
        самом и то, что он сам рассказал: про других людей ни слова. Карточка —
        только в разговор с тем, о ком она: это его портрет глазами Сасси.
        """
        env, family = self._env, self._people.is_family(entity)
        blocks: list[str] = []
        card = await env.cards.get(entity.id) if env.cards and with_card else None
        if card is not None and card.card:
            blocks.append("Твоя карточка на этого человека — что ты о нём знаешь и что "
                          f"между вами осталось открытым:\n{card.card}")
        if env.cards is not None and with_card:
            blocks.append(describe(await env.cards.bond(entity.id, self._people.base_bond(entity))))
        notes: list[SassyNote] = []
        if env.memory is not None:
            try:
                notes = await (env.memory.recent(60) if family else env.memory.about(entity.id, 30))
            except Exception:                                      # noqa: BLE001
                log.warning("sassy.knowledge: memory read failed", exc_info=True)
        visible = [n for n in notes if not n.private or n.source_id == entity.id]
        if not family:
            visible = [n for n in visible if n.source_id == entity.id or n.about_id == entity.id]
        if visible:
            lines = []
            for n in reversed(visible[:40]):
                when = n.created_at.astimezone(env.tz).strftime("%d.%m") if n.created_at else ""
                secret = " (секрет, только для этого разговора)" if n.private else ""
                lines.append(f"- {when} про {n.about_name}: {n.fact}{secret}")
            blocks.append("Что ты помнишь:\n" + "\n".join(lines))
        if family:
            roster, feed = await self._feed(entity.id)
            if roster:
                blocks.append("Кто тебе пишет:\n" + "\n".join(roster))
            if feed:
                blocks.append("Что было в других твоих чатах за последние сутки "
                              "(это знаешь только ты и семья):\n" + "\n".join(feed))
        return "\n\n".join(blocks)

    async def _feed(self, exclude_id: int) -> tuple[list[str], list[str]]:
        """Кто писал и что — по другим личкам аккаунта, за сутки.

        Список диалогов берём из последнего прохода цикла (он и так читается
        раз в 10 секунд), а историю — короткими запросами по 12 сообщений на
        чат и не больше чем по шести чатам: этого хватает, чтобы быть в курсе,
        и не раздувает промпт.
        """
        env = self._env
        border = datetime.now(timezone.utc).timestamp() - 24 * 3600
        roster, feed = [], []
        async with env.client.connected() as client:
            for d in env.dialogs:
                entity = d.entity
                last = getattr(getattr(d, "message", None), "date", None)
                if (not is_person(d) or entity.id == exclude_id
                        or last is None or last.timestamp() < border):
                    continue
                label = self._people.label(entity)
                roster.append(f"- {label}, последнее сообщение {last.astimezone(env.tz):%d.%m %H:%M}")
                if len(feed) >= 6:
                    continue
                msgs = [m for m in reversed(list(await client.get_messages(entity, limit=12)))
                        if m.date and m.date.timestamp() >= border]
                if msgs:
                    title = self._people.title(entity)
                    feed.append(f"== {label} ==\n" + "\n".join(
                        f"{m.date.astimezone(env.tz):%H:%M} {as_line(m, title)}" for m in msgs))
        return roster, feed

    async def broadcasts(self, hours: float = 6.0) -> str:
        """Что мониторинг разослал сам и кому — из журнала userbot_actions.

        Журнал, а не память процесса: он переживает перезапуски и пишется в
        момент отправки, то есть это то, что ушло на самом деле. Одно
        уведомление уходит нескольким адресатам — склеиваем по тексту.
        """
        try:
            items = await self._env.actions.recent(40)
        except Exception:                                          # noqa: BLE001
            return ""
        border = datetime.now(timezone.utc).timestamp() - hours * 3600
        grouped: dict[str, tuple[datetime, list[str]]] = {}
        for a in items:
            if (a.kind != "send" or a.status != "done" or not a.created_at
                    or not (a.reason or "").startswith(MONITOR_REASON)):
                continue
            created = a.created_at if a.created_at.tzinfo else a.created_at.replace(tzinfo=timezone.utc)
            if created.timestamp() < border:
                continue
            first = (a.body or "").split("\n", 1)[0][:140]
            when, names = grouped.get(first, (created, []))
            grouped[first] = (min(when, created), names + [self._people.name_of_ref(a.target)])
        return "\n".join(
            f"- {when.astimezone(self._env.tz):%H:%M}: «{text}» — отправлено: "
            f"{', '.join(dict.fromkeys(names))}"
            for text, (when, names) in sorted(grouped.items(), key=lambda kv: kv[1][0]))

    async def remember(self, entity, memos) -> None:
        """Пометки «[запомнить …]» из ответа — в память, с тем, кто рассказал."""
        if not memos or self._env.memory is None:
            return
        own_name = self._people.name(entity)
        for memo in memos:
            about_name = memo.about or own_name
            about_id = entity.id if memo.about is None else \
                self._people.family_ids.get(about_name.casefold().split()[0])
            try:
                await self._env.memory.add(SassyNote(about_name=about_name, fact=memo.fact,
                                                     source_id=entity.id, about_id=about_id,
                                                     private=memo.private))
                log.info("sassy.knowledge: remembered about=%s private=%s", about_name, memo.private)
            except Exception:                                      # noqa: BLE001
                log.warning("sassy.knowledge: memory write failed", exc_info=True)
