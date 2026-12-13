"""Манера: как доставить ответ (тайминги, пачка, небрежность), что сказать
модели про стиль этого хода, ручки, которые Сасси подкручивает сам (RSI),
заезженные привычки и сообщения, на которые люди не отвечают.

Считает код, а не модель: у модели тайминги выходят одинаковыми и «машинными»,
а своих повторов она не замечает.
"""
from __future__ import annotations

import json
import random
import re
from collections import Counter
from dataclasses import asdict, dataclass, field

from .mood import Mood, MoodTraits


# --------------------------------------------------------------------------- #
#  Поведение: как доставить ответ
# --------------------------------------------------------------------------- #
# Средняя длина входящих, знаков: короче — «пишет коротко», длиннее — «развёрнуто».
SHORT_MESSAGE = 30
LONG_MESSAGE = 150


@dataclass(slots=True)
class Plan:
    """Сценарий одного ответа. Все времена — секунды."""

    read_after: float            # через сколько «прочитает»
    think: float                 # пауза между «прочитал» и первым «печатает»
    fake_typing: tuple[float, float] | None = None   # печатает X с, молчит Y с
    per_char: float = 0.12       # скорость набора: секунд на знак
    gap: tuple[float, float] = (0.6, 2.5)             # пауза между сообщениями пачки
    notes: list[str] = field(default_factory=list)


def plan_reply(traits: MoodTraits, rng: random.Random, max_read_after: float = 300.0,
               knobs: "Knobs | None" = None) -> Plan:
    """Тайминги ответа по настроению.

    Базовая задержка до прочтения — от пары секунд до полуминуты; «не сразу
    увидел» — минута-пять. Потолок max_read_after держит поведение в рамках
    переписки: человек пишет не в почту.
    """
    notes = []
    if rng.random() < traits.zone_out:
        read_after = rng.uniform(60, max_read_after)
        notes.append("не сразу увидел")
    else:
        read_after = rng.uniform(2, 30) / (traits.speed * (knobs.speed if knobs else 1.0))
    read_after = min(read_after, max_read_after)
    think = rng.uniform(1.0, 8.0) / traits.speed
    fake = None
    if rng.random() < traits.fake_typing:
        fake = (rng.uniform(3, 9), rng.uniform(5, 25))
        notes.append("начал печатать и бросил")
    # Скорость набора: от 5 до 10 знаков в секунду, медленнее в вялом настроении.
    per_char = 1.0 / (rng.uniform(5, 10) * min(1.2, max(0.6, traits.speed)))
    return Plan(read_after=read_after, think=think, fake_typing=fake,
                per_char=per_char, notes=notes)


def typing_time(text: str, per_char: float) -> float:
    """Сколько «печатать» сообщение: пропорционально длине, но в разумных рамках."""
    return max(1.2, min(14.0, len(text) * per_char))


def style_brief(mood: Mood, rng: random.Random, knobs: "Knobs | None" = None,
                incoming: int = 1, their_len: float = 60.0) -> str:
    """Что сказать модели про манеру этого ответа — из настроения, случая и
    того, что Сасси сам про себя подкрутил рефлексией (knobs).

    Раньше здесь бывало «ответь одним сообщением» — и Мари, приславшая три
    ответа цитатами на три разных его сообщения, получила один абзац на всё и
    назвала это нейрослопом. Теперь одно сообщение — только когда и мысль одна.

    А потом качнулось в другую сторону: на пачку из пяти реплик он отвечал
    пятью цитатами подряд, «[ответ #257] … [ответ #258] …», и на одно «привет»
    незнакомца — пятью сообщениями. Люди так не пишут: отвечают на главное,
    мелочи пропускают, цитируют редко и пишут примерно такой же длины, как им.
    their_len — средняя длина его входящих, по ней и подстраиваемся.
    """
    t = mood.traits
    k = knobs or Knobs()
    burst = min(0.95, max(0.0, t.burst + k.burst))
    media = min(0.6, max(0.0, t.media + k.media))
    lines = [f"Сейчас у тебя настроение: {mood.name} — {t.hint}."]
    lines.append("Одна мысль — одно сообщение, сообщения разделяй строкой ||; одним абзацем "
                 "на всё — никогда. Но и не отвечай на каждую реплику по отдельности: как "
                 "человек в мессенджере, отвечай на главное, мелочи пропускай.")
    if incoming > 1:
        lines.append(f"Тебе прислали {incoming} сообщения подряд — это одна пачка: ответь на "
                     f"главное одним-тремя сообщениями. Цитата [ответ #N] — не больше одной и "
                     f"только если без неё не понять, к чему ответ.")
    if their_len < SHORT_MESSAGE:
        lines.append("Собеседник пишет коротко — и ты коротко: одно-два сообщения в несколько "
                     "слов, без рассказов и без встречного вопроса в каждом.")
    elif their_len > LONG_MESSAGE:
        lines.append("Собеседник пишет развёрнуто — можно ответить подробнее.")
    if incoming == 1 and their_len >= SHORT_MESSAGE and rng.random() < burst:
        lines.append(f"В этот раз, даже если мысль одна, разбей её на {rng.randint(2, 3)} "
                     f"коротких сообщения, как пишут в мессенджере.")
    lines.append({"никогда": "Смайликов сейчас не ставь.",
                  "редко": "Смайлик — максимум один и только если прям просится.",
                  "иногда": "Можно смайлик-другой, если к месту, но не в каждое сообщение."}
                 [t.emoji])
    if rng.random() < media:
        lines.append("Если к месту, вместо одного из сообщений пришли стикер или гифку: "
                     "отдельным сообщением напиши [стикер 😂] с подходящим эмодзи или "
                     "[гифка два-три слова на английском для поиска]. Не к месту — не надо.")
    return "\n".join(lines)


def humanize(text: str, rng: random.Random) -> str:
    """Лёгкая небрежность, которую модель часто забывает: маленькая буква в
    начале, без точки в конце. Опечатки не делаем кодом — выходят нарочитыми;
    их модель ставит сама по просьбе в характере."""
    # Длинное и среднее тире в мессенджере никто не набирает — это почерк
    # модели. Человек пишет дефис или вообще ничего.
    out = text.strip().replace("—", "-").replace("–", "-")
    if out and out[0].isupper() and rng.random() < 0.7 and not out[:2].isupper():
        out = out[0].lower() + out[1:]
    if out.endswith(".") and not out.endswith("..") and rng.random() < 0.85:
        out = out[:-1]
    return out


# --------------------------------------------------------------------------- #
#  Ручки манеры, которые Сасси подкручивает сам (рефлексия, RSI)
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Knobs:
    """Поправки к поведению поверх настроения. Меняет их только рефлексия, и
    только в жёстких рамках BOUNDS: самосовершенствование должно двигать
    манеру, а не уводить её в крайности."""

    burst: float = 0.0     # добавка к шансу разбить мысль на несколько сообщений
    media: float = 0.0     # добавка к шансу стикера или гифки
    speed: float = 1.0     # множитель скорости ответа

    def dump(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def load(raw: str | None) -> "Knobs":
        try:
            data = json.loads(raw or "{}")
            return Knobs(**{k: float(v) for k, v in data.items() if k in KNOB_BOUNDS}).clamped()
        except (ValueError, TypeError):
            return Knobs()

    def clamped(self) -> "Knobs":
        for name, (lo, hi) in KNOB_BOUNDS.items():
            setattr(self, name, round(min(hi, max(lo, getattr(self, name))), 3))
        return self

    def nudged(self, changes: dict) -> "Knobs":
        """Сдвинуть ручки. Не больше чем на шаг за раз — эволюция, а не прыжки."""
        out = Knobs(self.burst, self.media, self.speed)
        for name, delta in (changes or {}).items():
            if name in KNOB_BOUNDS:
                step = KNOB_STEP[name]
                d = max(-step, min(step, float(delta)))
                setattr(out, name, getattr(out, name) + d)
        return out.clamped()


KNOB_BOUNDS = {"burst": (-0.2, 0.35), "media": (-0.1, 0.2), "speed": (0.6, 1.5)}
KNOB_STEP = {"burst": 0.1, "media": 0.05, "speed": 0.15}


# --------------------------------------------------------------------------- #
#  Тики: что Сасси повторяет по кругу
# --------------------------------------------------------------------------- #
# Живой человек не заканчивает каждое сообщение одним и тем же смайликом и не
# отвечает трижды за час «милый так милый», «нейрослоп так нейрослоп»,
# «мартышка так мартышка» — а модель, у которой удачный оборот один раз
# сработал, держится за него. Промптом «не повторяйся» это не лечится: модель
# не замечает своих повторов. Поэтому считаем их кодом по последним его
# сообщениям и называем прямо: «😄 в конце — уже 5 раз, в этот раз без».
TIC_WORDS = ("ору", "ахах", "короч", "збс", "кстати", "ну такое", "в целом", "жестко",
             "жёстко", "по ходу", "чисто", "прикол")
_MIRROR = re.compile(r"\b([а-яёa-z]{3,})\s+так\s+\1\b", re.I)


def is_emoji(ch: str) -> bool:
    """Эмодзи по диапазону кода. Литералами не перечисляем: их слишком много."""
    code = ord(ch)
    return code >= 0x1F000 or 0x2600 <= code <= 0x27BF


def _tail_emoji(text: str) -> str | None:
    body = text.rstrip().rstrip(")").rstrip()
    body = body.rstrip(chr(0xFE0F))
    return body[-1] if body and is_emoji(body[-1]) else None


def tics_note(recent: list[str]) -> str:
    """Что из своих привычек Сасси в последнее время заездил. recent — его
    последние сообщения, от старых к новым. Пусто — если всё живо."""
    texts = [t.strip() for t in recent if t and t.strip()][-15:]
    if len(texts) < 3:
        return ""
    notes = []
    last8 = texts[-8:]
    tails = Counter(e for e in (_tail_emoji(t) for t in last8) if e)
    if tails and sum(tails.values()) >= 3:
        top, n = tails.most_common(1)[0]
        notes.append(f"смайлик в конце сообщения ставил уже {sum(tails.values())} раз из "
                     f"{len(last8)} ({top} — {n}) — в этот раз без смайлика в конце")
    if sum(1 for t in last8 if t.rstrip().endswith(")")) >= 3:
        notes.append("скобочку «)» в конце ставил почти везде — сейчас без неё")
    mirrors = [m.group(0).lower() for t in texts for m in _MIRROR.finditer(t)]
    if mirrors:
        notes.append(f"оборот «X так X» («{mirrors[-1]}») уже был — не повторяй его")
    low = " ".join(texts).lower()
    worn = [w for w in TIC_WORDS if len(re.findall(rf"(?<!\w){w}(?!\w)", low)) >= 3]
    if worn:
        notes.append("заездил словечки: " + ", ".join(f"«{w}»" for w in worn) + " — пока без них")
    starts = Counter((t.split() or [""])[0].lower().strip(",.!?") for t in texts[-10:])
    word, n = starts.most_common(1)[0]
    if word and n >= 4:
        notes.append(f"много сообщений подряд начинал с «{word}» — начни иначе")
    if sum(1 for t in texts[-4:] if t.rstrip().rstrip(")").rstrip().endswith("?")) >= 2:
        notes.append("последние сообщения у тебя кончались вопросом, как на собеседовании — "
                     "в этот раз без вопроса: отреагируй, расскажи своё или просто согласись")
    if not notes:
        return ""
    return ("Твои последние сообщения со стороны (живые люди так не повторяются):\n"
            + "\n".join(f"- {n}" for n in notes))


# --------------------------------------------------------------------------- #
#  Сообщения, на которые не отвечают
# --------------------------------------------------------------------------- #
# «ок», «спс», «понял», одинокий смайлик — живой человек на такое либо ставит
# реакцию, либо просто читает. Модель же на любое сообщение пишет ответ, и
# «ок» → «ага, давай» → «ну давай» тянется бесконечно. Очевидные случаи
# решает код, без хода модели; неочевидные — модель, пометкой [молчу].
# Не решает код, если Сасси сам спросил последним: «скинуть рецепт?» — «ага»
# — это не конец разговора, а просьба.
_CLOSER = re.compile(
    r"^(?:ок(?:ей|и|к+)?|ok(?:ay)?|ага|угу|ну\s+ок|понял[аи]?|принял[аи]?|ясно|ясненько|"
    r"спс|спасибо|спасиб(?:ки|о\s+большое)?|пасиб[оа]?|благодарю|понятно|пон|"
    r"хорошо|ладно|лан|норм|договорились|до\s+связи|давай|пока|всё|все)$", re.I)
_THANKS = re.compile(r"спс|спасиб|пасиб|благодар", re.I)


def closer_action(texts: list[str], my_last: str | None, rng: random.Random) -> str | None:
    """Если вся пачка — очевидное «ок» без повода отвечать: что сделать вместо ответа.

    Вернёт None (пусть решает модель), "read" (просто прочитать) или эмодзи
    реакции. texts — тексты входящих; сообщение с вложением сюда не попадает.
    """
    if not texts:
        return None
    if my_last and my_last.rstrip().rstrip(")").rstrip().endswith("?"):
        return None
    kinds = []
    for text in texts:
        body = re.sub(r"[.!,)\s]+$", "", (text or "").strip()).strip()
        # «)))» и одинокий смайлик — одно и то же: улыбнулся в ответ.
        if all(is_emoji(ch) or ch in chr(0xFE0F) + chr(0x200D) + " " for ch in body):
            kinds.append("emoji")
        elif _CLOSER.match(body):
            kinds.append("thanks" if _THANKS.search(body) else "ok")
        else:
            return None
    if rng.random() < 0.5:
        return "read"
    if "thanks" in kinds:
        return rng.choice(["❤", "🤝", "👍"])
    if kinds == ["emoji"] * len(kinds):
        return rng.choice(["😁", "❤", "👍"])
    return rng.choice(["👍", "👌", "👍"])
