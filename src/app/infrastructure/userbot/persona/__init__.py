"""Личность Сасси: характер, настроение и манера вести переписку.

Человек попросил, чтобы автоответ вёл себя как живой человек, а не как
справочная: «пускай будет реально характер», настроение «переменчивое и
рандомное», иногда быстро, иногда долго, иногда пачкой коротких сообщений,
иногда стикер или гифка, «печатает» — и замолчал — и только потом ответил.

Три слоя, и каждый отвечает за своё.

  1. **Характер** (CHARACTER) — постоянное: кто он, откуда, что любит, как
     пишет. Уходит в системный промпт модели каждый ход. Характер держится на
     реакциях, а не на словечках: словечки и фирменные фразы уже делали
     прошлый вариант «дурацким».
  2. **Настроение** (Mood) — плавает. Меняется само, когда истекает его срок,
     и изредка скачет на ровном месте. Выбор зависит от времени суток: ночью
     чаще сонный, вечером — игривый. Хранится в kv, чтобы перезапуск бота не
     делал Сасси каждый раз «новым человеком».
  3. **Поведение** (plan) — как именно этот ответ будет доставлен: когда
     прочитает, будет ли ложное «печатает», сколько сообщений, стикер ли.
     Считается кодом из настроения, а не моделью: модель пишет текст, а
     тайминги у неё выходят одинаковыми и «машинными».

Всё здесь — чистые функции над случайным генератором, который можно подменить,
поэтому поведение проверяется в тестах без сети и без ожиданий.


Модули пакета:
  character — кто он (постоянное);
  mood      — настроение;
  manner    — тайминги, стиль хода, ручки RSI, тики, «на это не отвечают»;
  markers   — пометки в ответе модели и правила к ним;
  rhythm    — сон и «написать первым»;
  bonds     — отношение к каждому человеку;
  grudge    — обида и блок.
Здесь всё переэкспортировано: снаружи пакет выглядит одним модулем.
"""
from __future__ import annotations

from .bonds import FAMILY, STRANGER, Bond
from .character import CHARACTER, CHARACTER_SHORT, LIFE_HINTS
from .grudge import (BLOCK_RULES, GRUDGE_RULES, Feelings, extract_feelings, sulk_hours,
                     sulk_note)
from .manner import (KNOB_BOUNDS, KNOB_STEP, TIC_WORDS, Knobs, Plan, closer_action, humanize,
                     is_emoji, plan_reply, style_brief, tics_note, typing_time)
from .markers import (ASK_RULES, BASIC_REACTIONS, FALLBACK_REACTION, MEMORY_RULES, OWNER_RULES,
                      REACTION_RULES, Control, Memo, Part, extract_control, extract_memos,
                      normalize_reaction, split_long, split_reply, trim_parts,
                      GAME_RULE, HONEST_RULE, identity_rule)
from .mood import (MOOD_RULES, MOODS, Mood, MoodTraits, current_mood, extract_mood, pick_mood,
                   set_mood)
from .rhythm import (INITIATIVE_PROMPT, MORNING_NOTE, SILENT, SLEEPY_NOTE, WAKE_WORDS, last_sleep,
                     morning_delay_min, sleep_window)

__all__ = [
    "LIFE_HINTS",
    "GAME_RULE",
    "HONEST_RULE",
    "identity_rule",
    "trim_parts",
    "BLOCK_RULES",
    "GRUDGE_RULES",
    "Feelings",
    "extract_feelings",
    "sulk_hours",
    "sulk_note",
    "Bond",
    "FAMILY",
    "STRANGER",
    "ASK_RULES",
    "BASIC_REACTIONS",
    "CHARACTER",
    "CHARACTER_SHORT",
    "Control",
    "FALLBACK_REACTION",
    "INITIATIVE_PROMPT",
    "KNOB_BOUNDS",
    "KNOB_STEP",
    "Knobs",
    "MEMORY_RULES",
    "MOODS",
    "MOOD_RULES",
    "MORNING_NOTE",
    "Memo",
    "Mood",
    "MoodTraits",
    "OWNER_RULES",
    "Part",
    "Plan",
    "REACTION_RULES",
    "SILENT",
    "SLEEPY_NOTE",
    "TIC_WORDS",
    "WAKE_WORDS",
    "closer_action",
    "current_mood",
    "extract_control",
    "extract_memos",
    "extract_mood",
    "humanize",
    "is_emoji",
    "last_sleep",
    "morning_delay_min",
    "normalize_reaction",
    "pick_mood",
    "plan_reply",
    "set_mood",
    "sleep_window",
    "split_long",
    "split_reply",
    "style_brief",
    "tics_note",
    "typing_time",
]
