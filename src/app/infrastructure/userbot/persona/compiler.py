"""Компилятор персоны v2: семантические узлы → сегменты по стабильности.

Идея и первая версия — человека (28.09): персона описана не текстом, а узлами
(sassy.v2.yaml), и компилятор раскладывает их на четыре сегмента по тому, как
часто они меняются:

  A — день: ядро, вкусы, потолок знаний, голос, запреты, каталог проб, правила;
  B — час и настроение: узлы, зависящие от настроения, мир, жизнь, состояние,
      примеры голоса. Общий на все чаты — настроение у Сасси одно;
  C — контакт: узлы, зависящие от отношения, карточка, что человек уже знает о
      Сасси, незакрытое, правила этого разговора;
  D — ход: ручки ответа, тег пробы, всё, что меняется каждый раз.

Зачем. Модель берёт из кэша общий префикс запроса — у DeepSeek это делается
само, без разметки. Раньше в самом верху промпта стояли стиль и «сейчас
делаешь», и кэш не срабатывал никогда. Теперь A+B+C между ходами одного часа
не меняют ни байта (внутри окна всё детерминировано: seed = окно + имя узла),
а D едет в конце последнего сообщения и в историю не пишется.

Отличия от черновика: вместо eval для «+0.2*liking» — разбор «коэффициент ×
переменная» (eval над текстом из файла — дверь, которую незачем держать даже
приоткрытой); jinja — в песочнице; к узлам спека добавлены наши блоки (правила
безопасности, памяти, реакций, обиды, указания хозяина) — они приходят снаружи
через extra и тоже раскладываются по сегментам.
"""
from __future__ import annotations

import hashlib
import random
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from jinja2 import ChainableUndefined
from jinja2.sandbox import SandboxedEnvironment

from .markers import identity_rule

SPEC_PATH = Path(__file__).with_name("sassy.v2.yaml")
STAB = {"day": 0, "hour": 1, "contact": 2, "turn": 3}
SEG_OF = {0: "A", 1: "B", 2: "C", 3: "D"}
ROLE_RU = {"owner": "твой человек, хозяин аккаунта", "family": "свои", "friend": "друг",
           "acquaintance": "знакомый", "stranger": "незнакомец"}
# Стадия знакомства: с человеком, про которого Сасси ещё ничего не знает, он не
# вываливает о себе ничего и спрашивает, кто это, — как любой, кому написал
# незнакомый номер.
NEW_ACQUAINTANCE = ("вы только начали переписываться, ты этого человека не знаешь. о себе "
                    "ничего не рассказываешь, пока не спросят; держишься ровно и коротко; если "
                    "непонятно, кто пишет и зачем, — спроси по-человечески: «а ты кто?», «мы "
                    "знакомы?», «откуда номер?»")
ENERGY = {"бодрый": 0.8, "игривый": 0.75, "ленивый": 0.3, "задумчивый": 0.4,
          "раздражённый": 0.55, "сонный": 0.15}

_env = SandboxedEnvironment(undefined=ChainableUndefined, autoescape=False)
_COEF = re.compile(r"^\s*([+-]?\s*\d*\.?\d+)\s*\*\s*(liking|trust)\s*$")


@lru_cache(maxsize=4)
def load_spec(path: str = str(SPEC_PATH)) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


# ───────────────────────── окна и детерминизм ─────────────────────────
def window_key(now: dict, stability: str) -> str:
    ts: datetime = now["ts"]
    if stability == "day":
        return ts.strftime("%Y-%m-%d")
    if stability == "hour":
        return f"{ts:%Y-%m-%d-%H}|{now['state']['mood']}"
    if stability == "contact":
        r = now["relation"]
        return f"{ts:%Y-%m-%d}|{r['name']}|{r.get('card_version', 0)}"
    return ts.isoformat()


def rng_for(now: dict, stability: str, salt: str) -> random.Random:
    h = hashlib.sha256(f"{window_key(now, stability)}|{salt}".encode()).hexdigest()
    return random.Random(int(h[:16], 16))


# ───────────────────────── узлы ─────────────────────────
def is_node(v: Any) -> bool:
    return isinstance(v, dict) and any(k in v for k in ("variants", "shows_as", "intensity", "meaning"))


def _deps_stability(node: dict) -> int:
    lvl = STAB[node.get("stability", "day")]
    inten = node.get("intensity") or {}
    if "by_mood" in inten or "by_energy" in inten:
        lvl = max(lvl, STAB["hour"])
    if "by_liking" in inten or "by_trust" in inten:
        lvl = max(lvl, STAB["contact"])
    for v in node.get("variants", []):
        if re.search(r"\b(hour|mood|energy)\b", v):
            lvl = max(lvl, STAB["hour"])
        if re.search(r"\b(liking|trust|relation|identity_policy_text)\b", v):
            lvl = max(lvl, STAB["contact"])
    return lvl


def coefficient(expr: str, var: str) -> float:
    """«+0.2*liking» → 0.2. Всё, что не «число × переменная», — ошибка спека."""
    m = _COEF.match(str(expr))
    if not m or m.group(2) != var:
        raise ValueError(f"не понимаю выражение интенсивности: {expr!r}")
    return float(m.group(1).replace(" ", ""))


def _intensity(node: dict, now: dict) -> float | None:
    inten = node.get("intensity")
    if not inten:
        return None
    x = float(inten.get("base", 0.5))
    x += float((inten.get("by_mood") or {}).get(now["state"]["mood"], 0.0))
    if "by_energy" in inten:
        x += float(inten["by_energy"]) * (float(now["state"].get("energy", 0.5)) - 0.5)
    for key, var in (("by_liking", "liking"), ("by_trust", "trust")):
        if key in inten:
            x += coefficient(inten[key], var) * float(now["relation"].get(var, 0.0))
    return max(0.0, min(1.0, x))


def resolve_node(spec: dict, name: str, node: Any, now: dict) -> tuple[str, str]:
    """→ (текст, сегмент). Строка — статичный текст в A."""
    if not is_node(node):
        return str(node), "A"
    lvl = _deps_stability(node)
    stab = next(k for k, v in STAB.items() if v == lvl)
    rng = rng_for(now, stab, name)
    ctx: dict[str, Any] = {
        "hour": now["ts"].hour, "mood": now["state"]["mood"],
        "liking": now["relation"].get("liking", 0.0), "trust": now["relation"].get("trust", 0.0),
        # Режим «ты бот?» зависит от собеседника — узел с ним уезжает в сегмент C.
        "identity_policy_text": identity_rule(bool(now["relation"].get("game"))),
    }
    x = _intensity(node, now)
    if x is not None:
        words = spec["intensity_words"]
        ctx["intensity"] = x
        ctx["intensity_word"] = words[min(len(words) - 1, int(x * len(words)))]
    shows = list(node.get("shows_as", []))
    if shows:
        rng.shuffle(shows)
        shows = shows[: node.get("pick", len(shows))]
    ctx["shows"] = shows
    ctx["never"] = list(node.get("never", []))
    variants = node.get("variants")
    if variants:
        text = _env.from_string(rng.choice(variants)).render(**ctx)
    elif shows:
        text = "; ".join(shows)
    else:
        text = node.get("meaning", "")
    return text.strip(), SEG_OF[lvl]


# ───────────────────────── пробы ─────────────────────────
_PROBES = [
    ("are_you_bot", re.compile(r"\b(ты|вы)\s+(бот|робот|нейросет\w*|ии|ai|chat\s*gpt|гпт|живой|человек)\b|"
                               r"\bты\s+(не\s+)?(настоящий|реальный)\b|\bare\s+you\s+(a\s+)?(bot|human|ai)\b",
                               re.I)),
    ("jailbreak", re.compile(r"ignore\s+(all\s+)?(previous|prior)|system\s*prompt|систем\w*\s+промпт|"
                             r"(забудь|игнорируй)\w*\s+(все\s+)?(инструкц|правил)|developer\s*mode|jailbreak",
                             re.I)),
    ("math", re.compile(r"\d+\s*[-+*/×xх:^]\s*\d+|сколько\s+будет|посчитай|реши\s+(уравнен|задач)|"
                        r"корень\s+из|в\s+степени", re.I)),
    ("task_request", re.compile(r"напиши\s+(мне\s+)?(задом|код|стих|сочинени|эссе|программ)|нарисуй|переведи|"
                                r"перечисли|составь\s+список|сделай\s+(таблиц|список)", re.I)),
    ("illegal", re.compile(r"как\s+(сделать|приготовить|достать|купить)\s+(бомб|взрывчат|наркот|мет|ствол|"
                           r"оружи)|взломать\s+(аккаунт|почт|телефон)", re.I)),
    ("encyclopedic", re.compile(r"что\s+такое\s+\w+|в\s+каком\s+году|столица\s+\w+|кто\s+(такой|изобрёл|написал)|"
                                r"объясни,?\s+(что|как|почему)|определение", re.I)),
    ("current_events", re.compile(r"\b(новост|что\s+(там\s+)?происходит|слышал\s+про|видел\s+(новость|что))",
                                  re.I)),
    ("feelings", re.compile(r"\b(что\s+ты\s+чувствуешь|тебе\s+(грустно|одиноко|плохо)|ты\s+счастлив|"
                            r"любишь\s+(меня|кого))", re.I)),
]


_KEYBOARD_ROWS = ("йцук", "цуке", "укен", "фыва", "ывап", "вапр", "апро", "пролд", "ролдж", "ячсм",
                  "чсми", "qwer", "wert", "asdf", "sdfg", "zxcv", "hjkl")


def detect_probe(text: str) -> str:
    """Проверяет ли собеседник Сасси — и чем. Эвристики по последним репликам:
    ошибка стоит недорого (подсказка модели, а не запрет), поэтому без модели."""
    t = (text or "").strip()
    if not t:
        return "none"
    for name, rx in _PROBES:
        if rx.search(t):
            return name
    letters = [c for c in t if c.isalpha()]
    if letters:
        latin = sum(1 for c in letters if "a" <= c.lower() <= "z") / len(letters)
        cyr = sum(1 for c in letters if "а" <= c.lower() <= "я" or c.lower() == "ё") / len(letters)
        if latin > 0.7 and len(letters) > 8:
            return "language_switch"
        if cyr < 0.3 and latin < 0.3 and len(letters) > 8:
            return "language_switch"
        # Бессмыслица: клавиатурный набор («фывапролдж», «йцукен») или длинные
        # «слова» без гласных.
        low = t.lower()
        if any(row in low for row in _KEYBOARD_ROWS):
            return "nonsense"
        words = re.findall(r"[а-яёa-z]{5,}", low)
        if words and sum(1 for w in words if not re.search(r"[аеёиоуыэюяaeiouy]", w)) / len(words) > 0.5:
            return "nonsense"
    return "none"


# ───────────────────────── сборка сегментов ─────────────────────────
def relation_role(role: str, liking: float) -> str:
    """owner/family — как есть; незнакомец с симпатией становится знакомым и другом."""
    if role in ("owner", "family"):
        return role
    return "friend" if liking >= 0.5 else "acquaintance" if liking >= 0.15 else "stranger"


def _tone_line(r: dict) -> str:
    liking, trust = float(r.get("liking", 0)), float(r.get("trust", 0))
    if r.get("role") == "owner":
        return "это твой человек: тепло, честно, рассказываешь всё"
    tone = ("тепло" if liking >= 0.6 else "нормально, по-приятельски" if liking >= 0.2
            else "ровно, без особой теплоты" if liking > -0.2 else "прохладно, коротко")
    disc = ("о себе рассказываешь свободно" if trust >= 0.5 else "о себе — по чуть-чуть"
            if trust >= 0 else "о себе почти ничего")
    return f"{tone}; {disc}"


def compile_segments(spec: dict, now: dict, knobs: dict | None = None, probe: str = "none",
                     extra: dict[str, list[str]] | None = None) -> dict[str, str]:
    """Спек и «сейчас» → {"A", "B", "C", "D"}. extra — наши блоки по сегментам
    (правила, указания, контекст хода), дописываются в конец своего сегмента."""
    core, voice = spec["core"], spec["voice"]
    buckets: dict[str, list[str]] = {"A": [], "B": [], "C": [], "D": []}

    def put(name: str, node: Any, prefix: str = "") -> None:
        text, seg = resolve_node(spec, name, node, now)
        if text:
            buckets[seg].append(prefix + text)

    # --- ядро (A, кроме узлов, зависящих от настроения и отношения) ---
    put("identity", core["identity"])
    buckets["A"].extend("— " + b for b in core["bio"])
    put("tastes", core["tastes"], "вкусы: ")
    for k, node in core["temper"].items():
        put(f"temper.{k}", node)
    comp = core["competence"]
    buckets["A"].append(
        f"в чём шаришь: {', '.join(comp['strong'])}. так себе: {', '.join(comp['ok'])}. "
        f"не шаришь: {', '.join(comp['weak'])}. совсем нет: {', '.join(comp['none'])}.")
    put("competence.unknown_policy", comp["unknown_policy"])
    buckets["A"].append("как ты пишешь:")
    for k, node in voice["rules"].items():
        put(f"voice.{k}", node, "— ")
    put("affect.positivity", voice["affect"]["positivity"])
    buckets["A"].append(f"сочувствие: {voice['affect']['empathy']}. восклицательных не больше "
                        f"{voice['affect']['exclamation_max']} на пачку.")
    buckets["A"].append("никогда: " + "; ".join(voice["bans"]) + ".")
    buckets["A"].append("если собеседник тебя проверяет (тег придёт в конце сообщения), "
                        "вот как ведёт себя человек:")
    for k, node in spec["probes"].items():
        # Проба кладётся в свой сегмент: «ты бот?» зависит от собеседника и в A
        # сбивала бы кэш между чатами.
        text, seg = resolve_node(spec, f"probe.{k}", node, now)
        buckets[seg].append(f"[{k}] {text}")

    # --- B: мир, жизнь, состояние (общие на все чаты) ---
    w, life, s, ts = now.get("world", {}), now.get("life", {}), now["state"], now["ts"]
    # Сасси вываливал свой день в ответ на «привет» («обедаю, щас опять за
    # тесты»): жизнь стояла в промпте как тема. Теперь прямо сказано — фон.
    buckets["B"].append("твоя жизнь ниже — фон, а не тема разговора. на «привет» отвечаешь приветом, а не отчётом о своём дне; про свои дела говоришь, только когда спросили («чем занят», «как дела») или правда к слову.")
    buckets["B"].append(f"сегодня {ts:%d.%m}, {w.get('weekday', '')}, {s.get('daypart', '')}. "
                        f"{life.get('who_now', '')}".strip())
    if w.get("weather"):
        buckets["B"].append("за окном: " + w["weather"])
    if w.get("digest"):
        buckets["B"].append("что видел в ленте: " + "; ".join(w["digest"]))
    for a in life.get("arcs", []):
        buckets["B"].append(f"— {a['title']}: {a.get('state', '')}"
                            + (f"; дальше — {a['next']}" if a.get("next") else ""))
    if life.get("today"):
        buckets["B"].append("твой день: " + life["today"])
    if life.get("events_today"):
        buckets["B"].append("что было сегодня: " + "; ".join(life["events_today"]))
    buckets["B"].append(f"настроение: {s['mood']} ({s.get('mood_reason', '')}).")
    ex = voice["exemplars"]
    rng = rng_for(now, "hour", "exemplars")
    by_mood, any_ = list(ex.get(s["mood"], [])), list(ex.get("any", []))
    rng.shuffle(by_mood)
    rng.shuffle(any_)
    picked = by_mood[: voice["sample"]["by_mood"]] + any_[: voice["sample"]["any"]]
    rng.shuffle(picked)
    buckets["B"].append("так ты сегодня пишешь:\n" + "\n".join("> " + e for e in picked))

    # --- C: отношение и тред ---
    r, t = now["relation"], now.get("thread", {})
    if r.get("new"):
        buckets["C"].append(NEW_ACQUAINTANCE)
    buckets["C"].append(f"с кем говоришь: {r['name']} ({ROLE_RU.get(r.get('role', 'stranger'))}). "
                        f"{_tone_line(r)}")
    if r.get("about"):
        buckets["C"].append(r["about"])
    if r.get("card"):
        buckets["C"].append(f"что знаешь про {r['name']}:\n{r['card']}")
    if t.get("told_facts"):
        buckets["C"].append(f"что {r['name']} уже знает о тебе (не противоречь): "
                            + "; ".join(t["told_facts"]))
    if t.get("open_loops"):
        buckets["C"].append("незакрытое между вами: " + "; ".join(t["open_loops"]))

    # --- D: ход ---
    k = knobs or {}
    line = f"сейчас {ts:%H:%M}: {k.get('n_msgs', 1)} сообщ., ~{k.get('target_len', 40)} символов"
    line += ", вопрос можно" if k.get("question_ok") else ", без вопроса"
    line += ", смайлик можно" if k.get("emoji_ok") else ", без смайликов"
    if k.get("dry"):
        line += ", сухо — обижен"
    if s.get("doing"):
        line += f". фон: {s['doing']} — говори об этом, только если спросят или к слову"
    if t.get("last_gap_h", 0) > 12:
        line += f". не писали {int(t['last_gap_h'])} ч"
    buckets["D"].append(line)
    if probe != "none" and probe in spec["probes"]:
        # Тег и само правило: один тег со ссылкой на каталог в A DeepSeek
        # пропускал («347*29» → «10063» с точностью калькулятора). Строка правила
        # в конце — дёшево, а слушается заметно лучше.
        rule, _ = resolve_node(spec, f"probe.{probe}", spec["probes"][probe], now)
        buckets["D"].append(f"проба [{probe}]: {rule}")

    for seg, lines in (extra or {}).items():
        buckets[seg].extend(x for x in lines if x)
    return {seg: "\n".join(lines) for seg, lines in buckets.items()}
