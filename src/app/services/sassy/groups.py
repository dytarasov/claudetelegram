"""Сасси в группах — по-честному, по выключателю хозяина на каждую группу.

Просьба человека (01.10): «делаем групповой режим». До этого Сасси отвечал
только в личке: группы отсекает is_person (env.py), и это правильно для
всего остального — ленты, рефлексии, карточек. Групповой режим — отдельный
путь рядом, а не дыра в is_person.

Почему не везде. В группе сидят люди, которым никто не сказал, что с ними
пишет бот, — притворяться перед ними человеком тот же обман незнакомцев, от
которого человек и я отказались для игры «человек или бот». Поэтому:
  - включается только хозяином, на каждую группу отдельно (экран /sassy), и
    только там, где он предупредил людей (01.10: «мы тестим в норм комьюнити,
    я их предупредил»). Сначала было автоматическое «я бот» первым сообщением —
    человек его снял: предупреждает он сам, а бот, который с порога
    объявляет себя ботом, ничего не тестирует;
  - «ты бот?» — игра, как с семьёй (GROUP_GAME_RULE): группа предупреждена и
    проверяет, насколько он живой, поэтому держит персонажа (01.10: «не надо
    вот это ты бот, пускай будет прикольным собеседником»). Выход тот же —
    «стоп игра»: тогда честно. Это держится только на том, что хозяин
    предупредил группу, — поэтому включает группы только он;
  - про семью — ни слова: группа видна чужим, поэтому знание как у незнакомца.

Когда говорить. Как обычный участник, и нечасто: позвали (упомянули, ответили
на его сообщение, назвали по имени) — чаще отвечает, но не всегда; не звали — вклинивается, когда
разговор живой и ему есть что сказать, не чаще раза в GROUP_COOLDOWN_S;
модель и тут может промолчать «[молчу]». Сверху — потолок сообщений в час на
группу, чтобы не стать флудом.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime

from ...infrastructure.userbot.persona import (CHARACTER, REACTION_RULES,
                                               extract_control, extract_feelings,
                                               extract_memos, extract_mood, plan_reply,
                                               split_long, split_reply, trim_parts)
from .agent.tools import PeerContext
from .transcript import as_line, clean_reply, display

log = logging.getLogger(__name__)

KV_GROUPS = "sassy_chat:groups"                 # {"id": "название"} — где включено
KV_GROUP_LAST = "sassy_chat:group_last:"        # на каком сообщении остановился
REASON_GROUP = "Сасси в группе"

# 01.10 он попросил «пореже, так иногда»: сам встревает редко, и даже на
# зов отвечает не всегда — живой участник тоже не на каждое упоминание.
GROUP_COOLDOWN_S = 20 * 60      # не звали — не чаще раза в 20 минут
PROMPTED_GAP_S = 60             # позвали — но не чаще раза в минуту
HOURLY_CAP = 6                  # сообщений в час на группу — потолок от флуда
# Шанс вклиниться разыгрывается на каждом новом сообщении, поэтому он
# маленький: в живом чате после паузы это всё равно «через несколько реплик».
CHIME_CHANCE = 0.12             # шанс вклиниться, когда не звали и пауза прошла
# Разговор идёт: с его последней реплики (или в окне, если он ещё молчал)
# набралось столько чужих сообщений. Считать «новое с прошлого хода» было
# ошибкой: ход запускается почти на каждое сообщение, там всегда одно-два, и
# 01.10 он молчал весь живой час в мото-чате.
CHIME_MIN_NEW = 4
CALLED_CHANCE = 0.7             # шанс ответить, когда позвали
WINDOW = 30                     # сколько последних сообщений видит модель
NAME_RE = re.compile(r"\b(сасси|sassy)\b", re.I)

GROUP_RULES = """Ты в групповом чате «{title}». Это не личка: тут несколько людей, \
разговор общий. Строки ниже — переписка, у каждой номер, автор и текст.

Как вести себя в группе:
- тон спокойный и серьёзный: по делу, без клоунады и без занудства. Шутишь \
редко и к месту. Спрашиваешь, когда правда интересно, делишься опытом, когда есть чем.
- ты обычный участник чата, а не ведущий и не справочная. Пишешь коротко, \
как в групповом чате: одним сообщением, иногда двумя. Не здороваешься с каждым \
и не подводишь итоги.
- если тебя позвали (упомянули, ответили на твоё сообщение, назвали по имени) — \
отвечаешь тому, кто позвал, лучше цитатой «[ответ #номер]».
- если не звали — встреваешь, как встрял бы живой: подколоть, поддержать, \
вставить своё по теме (мото, айти, жизнь на Пхукете), задать вопрос. Можно \
цитатой на конкретное сообщение. Тема совсем не твоя — ответь ровно [молчу].
- в группе не знают тех, кого знаешь ты по личке: про Сашу, Мари и чужие \
переписки — ни слова. Твоя жизнь — фон, про неё — к слову или если спросили.
{extra}"""


# «Ты бот?» в группе. Группа предупреждена хозяином и сама проверяет, насколько
# Сасси живой, — это игра по правилам, которые все знают, как с семьёй.
GROUP_GAME_RULE = (
    "«ты бот?». Эту группу предупредили, что среди них есть бот, и им интересно, "
    "насколько ты живой. Держишь персонажа — ты сасси, человек со своей жизнью. Никого "
    "не убеждаешь и не доказываешь: на «ты бот» реагируешь, как живой, — ржёшь, "
    "отмахиваешься, подкалываешь в ответ. Если кто-то напишет «стоп игра» или «всё, "
    "выходим из игры» — честно раскрываешься.")


class Groups:
    def __init__(self, chat) -> None:
        self._chat = chat
        self.running: dict[int, asyncio.Task] = {}
        self._last_spoke: dict[int, float] = {}
        self._last_chime: dict[int, float] = {}
        self._sent: dict[int, list[float]] = {}

    @property
    def env(self):
        return self._chat.env

    # ---- выключатель ----------------------------------------------------- #
    async def enabled(self) -> dict[int, str]:
        raw = await self.env.kv.get(KV_GROUPS)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return {int(k): v for k, v in data.items()}

    async def toggle(self, group_id: int, title: str = "") -> bool:
        """Включить или выключить Сасси в группе. При включении забываем, на
        чём остановились: старую переписку он не разбирает задним числом."""
        groups = await self.enabled()
        if group_id in groups:
            groups.pop(group_id)
            now = False
        else:
            groups[group_id] = title or str(group_id)
            now = True
            await self.env.kv.set(f"{KV_GROUP_LAST}{group_id}", "")
        await self.env.kv.set(KV_GROUPS, json.dumps({str(k): v for k, v in groups.items()},
                                                    ensure_ascii=False))
        log.info("sassy.groups: toggled group=%s enabled=%s", group_id, now)
        return now

    @staticmethod
    def candidates(dialogs: list) -> list[tuple[int, str]]:
        """Группы, в которых состоит аккаунт, — для экрана. Каналы — нет."""
        out = []
        for d in dialogs or []:
            # is_group у Telethon — и обычные группы, и супергруппы; каналы-ленты — нет.
            if getattr(d, "is_group", False):
                out.append((d.entity.id, getattr(d, "name", "") or display(d.entity)))
        return out

    # ---- цикл ------------------------------------------------------------ #
    async def tick(self, dialogs: list) -> int:
        """Из того же списка диалогов, что и личка: где включено и есть новое — ход."""
        groups = await self.enabled()
        if not groups:
            return 0
        started = 0
        for d in dialogs:
            gid = getattr(getattr(d, "entity", None), "id", None)
            if gid not in groups:
                continue
            msg = getattr(d, "message", None)
            if msg is None or getattr(msg, "out", False):
                continue
            last = await self._last(gid)
            if last is not None and msg.id <= last:
                continue
            task = self.running.get(gid)
            if task is not None and not task.done():
                continue
            self.running[gid] = asyncio.create_task(self._safe_turn(d.entity, groups[gid]),
                                                    name=f"sassy-group-{gid}")
            started += 1
        return started

    async def _last(self, gid: int) -> int | None:
        raw = await self.env.kv.get(f"{KV_GROUP_LAST}{gid}")
        return int(raw) if raw and raw.isdigit() else None

    async def _safe_turn(self, entity, title: str) -> None:
        try:
            async with self.env.client.connected() as client:
                await self._turn(client, entity, title)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                                   # noqa: BLE001
            log.warning("sassy.groups: turn failed group=%s: %s", entity.id, exc)

    # ---- один ход -------------------------------------------------------- #
    async def _turn(self, client, entity, title: str) -> None:
        env, gid = self.env, entity.id
        msgs = [m for m in reversed(list(await client.get_messages(entity, limit=WINDOW)))]
        if not msgs:
            return
        last = await self._last(gid)
        newest = max(m.id for m in msgs)
        # Позицию двигаем сразу: что бы ни решил ход, это сообщение разобрано,
        # и цикл через 10 секунд не начнёт его заново.
        await env.kv.set(f"{KV_GROUP_LAST}{gid}", str(newest))
        if last is None:
            return                     # только что включили: старое не разбираем
        new = [m for m in msgs if m.id > last and not getattr(m, "out", False)]
        if not new:
            return
        asleep, _ = self._chat.asleep()
        if asleep:
            return                     # спит — в группе никто не будит
        mine = {m.id for m in msgs if getattr(m, "out", False)}
        called = [m for m in new if self._called(m, mine)]
        now = time.monotonic()
        talk = _since_me(msgs)
        if not self._may_speak(gid, now, prompted=bool(called), new=talk):
            log.info("sassy.groups: pass group=%s prompted=%s talk=%d", gid, bool(called), talk)
            return

        text = await self._think(entity, title, msgs, new, called)
        parts = trim_parts(split_long(split_reply(text)), 2, max(m.id for m in new))
        parts = [p for p in parts if p.kind in ("text", "reaction", "sticker")]
        if not parts:
            log.info("sassy.groups: silent group=%s prompted=%s", gid, bool(called))
            return
        mood = self._chat.state.mood or await self._chat.mood()
        plan = plan_reply(mood.traits, env.rng, 60.0, await self._chat.knobs())
        await env.sleep(env.rng.uniform(4, 25))       # прочитал не мгновенно
        sent = await self._chat.delivery.send(client, entity, parts, plan,
                                              known_ids={m.id for m in msgs},
                                              react_to=(called or new)[-1].id)
        self._spoke(gid, now, prompted=bool(called), count=max(1, len(sent.ids)))
        await self._chat.delivery.audit(entity, sent.body, sent.ids[-1] if sent.ids else 0,
                                        REASON_GROUP)
        log.info("sassy.groups: spoke group=%s prompted=%s parts=%d", gid, bool(called), len(parts))

    def _called(self, msg, mine: set[int]) -> bool:
        """Позвали ли Сасси этим сообщением."""
        if getattr(msg, "mentioned", False):
            return True
        target = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
        if target in mine:
            return True
        return bool(NAME_RE.search(getattr(msg, "message", "") or ""))

    def _may_speak(self, gid: int, now: float, prompted: bool, new: int) -> bool:
        sent = [t for t in self._sent.get(gid, []) if now - t < 3600]
        self._sent[gid] = sent
        if len(sent) >= HOURLY_CAP:
            return False
        if now - self._last_spoke.get(gid, -1e9) < PROMPTED_GAP_S:
            return False
        if prompted:
            return self.env.rng.random() < CALLED_CHANCE
        if new < CHIME_MIN_NEW or now - self._last_chime.get(gid, -1e9) < GROUP_COOLDOWN_S:
            return False
        return self.env.rng.random() < CHIME_CHANCE

    def _spoke(self, gid: int, now: float, prompted: bool, count: int) -> None:
        self._last_spoke[gid] = now
        if not prompted:
            self._last_chime[gid] = now
        self._sent.setdefault(gid, []).extend([now] * count)

    async def _think(self, entity, title: str, msgs: list, new: list, called: list) -> str:
        env, chat = self.env, self._chat
        names = {m.id: _author(m) for m in msgs}
        lines = [as_line(m, names[m.id]) for m in msgs]
        engine = await chat.engine()
        key = f"sassy_chat:group_session:{engine}:{entity.id}"
        session = await env.kv.get(key)
        life = await env.life.block(datetime.now(env.tz)) if env.life else ""
        system = "\n\n".join(x for x in (
            CHARACTER, life, GROUP_RULES.format(title=title, extra=env.s.sassy_group_note),
            REACTION_RULES, GROUP_GAME_RULE) if x)
        who = ", ".join(sorted({names[m.id] for m in called})) if called else ""
        prompt = ("Последние сообщения в группе (строки «Ты:» — твои; свежее снизу):\n"
                  + "\n".join(lines)
                  + (f"\n\nТебя позвал(и): {who}. Ответь." if who
                     else "\n\nТебя не звали, но ты решил вставить реплику в разговор. Скажи "
                          "что-нибудь своё по теме последних сообщений: вопрос, мнение, опыт, "
                          "можно цитатой на конкретное сообщение. [молчу] — только если тема "
                          "совсем не твоя или разговор уже закончился."))
        kwargs: dict = {"model": env.s.sassy_chat_model}
        if getattr(env.brain, "accepts_peer", False):
            kwargs["peer"] = PeerContext(role="stranger", name=title,
                                         family_marks=chat.people.family_marks,
                                         incoming="\n".join(getattr(m, "message", "") or ""
                                                            for m in new))
        text, used = await env.brain.ask(session, system, prompt, **kwargs)
        if used != session:
            await env.kv.set(key, used)
        # Пометки лички (указания, память, настроение, обида) в группе не
        # исполняются: командует хозяин только в своём чате, а память и
        # обиды — про людей, с которыми Сасси говорит один на один.
        for extract in (extract_control, extract_memos, extract_mood, extract_feelings):
            text, _ = extract(text)
        return clean_reply(text, limit=800)


def _since_me(msgs: list) -> int:
    """Сколько чужих сообщений с его последней реплики — живой ли разговор."""
    n = 0
    for m in reversed(msgs):
        if getattr(m, "out", False):
            break
        n += 1
    return n


def _author(msg) -> str:
    if getattr(msg, "out", False):
        return "Ты"
    sender = getattr(msg, "sender", None)
    if sender is None:
        return "кто-то"
    name = display(sender)
    handle = getattr(sender, "username", None)
    return f"{name} (@{handle})" if handle else name
