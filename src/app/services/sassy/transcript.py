"""Как переписка выглядит для модели: сообщение одной строкой.

Модель не видит Telegram — она видит текст. Всё, что человек замечает глазами
(на что ему ответили цитатой, что переслано, что по ссылке, что на кружочке,
что сообщение правили, что был пропущенный звонок), должно попасть в эту
строку, иначе Сасси отвечает невпопад. Здесь только чистые функции над
сообщением: ни сети, ни состояния.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ...infrastructure.userbot.client import media_kind


@dataclass(frozen=True, slots=True)
class Peer:
    ref: str          # @ник
    about: str        # кто это — для промпта


def parse_peers(raw: str) -> list[Peer]:
    """«@owner_username=Александр, хозяин;@partner_username=Мари, девушка Александра»."""
    out = []
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part:
            continue
        ref, _, about = part.partition("=")
        out.append(Peer(ref.strip(), about.strip() or ref.strip()))
    return out


def display(entity) -> str:
    name = " ".join(x for x in (getattr(entity, "first_name", None),
                                getattr(entity, "last_name", None)) if x).strip()
    return name or (getattr(entity, "username", None) or "без имени")


def reactions_of(msg) -> tuple[list[str], list[str]]:
    """Реакции на сообщение: (поставил Сасси, поставил собеседник).

    В личке их не больше двух сторон, и Telegram помечает свои порядковым
    номером chosen_order — по нему и отличаем.
    """
    mine, theirs = [], []
    results = getattr(getattr(msg, "reactions", None), "results", None) or []
    for r in results:
        emoji = getattr(getattr(r, "reaction", None), "emoticon", None)
        if not emoji:
            continue
        chosen = getattr(r, "chosen_order", None) is not None
        if chosen:
            mine.append(emoji)
        if getattr(r, "count", 0) > (1 if chosen else 0):
            theirs.append(emoji)
    return mine, theirs


def service_text(action) -> str:
    """Служебное сообщение словами. Главное — звонок: при receive_updates=False
    сам звонок мы не видим, но пропущенный остаётся в чате таким сообщением, и
    Сасси отвечает на него, как человек: «не могу говорить, пиши»."""
    name = type(action).__name__
    if name == "MessageActionPhoneCall":
        reason = type(getattr(action, "reason", None)).__name__
        kind = "видеозвонок" if getattr(action, "video", False) else "звонок"
        if "Missed" in reason:
            return f"пропущенный {kind} — ты не взял трубку"
        if "Busy" in reason:
            return f"{kind}, ты сбросил"
        return f"{kind}, {getattr(action, 'duration', 0) or 0} с"
    return "служебное сообщение"


def forward_from(msg) -> str | None:
    """От кого переслано — насколько Telegram это отдаёт."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    name = getattr(fwd, "from_name", None)
    forward = getattr(msg, "forward", None)
    for attr in ("chat", "sender"):
        entity = getattr(forward, attr, None) if forward is not None else None
        if entity is not None and not name:
            name = getattr(entity, "title", None) or display(entity)
    return name or "кого-то"


def link_preview(msg) -> str | None:
    """Превью ссылки, которое собрал сам Telegram: заголовок и описание.
    Страницу качал Telegram, а не наш сервер, — изоляция Сасси не страдает."""
    page = getattr(getattr(msg, "media", None), "webpage", None)
    title = getattr(page, "title", None)
    if not title:
        return None
    site = getattr(page, "site_name", None)
    desc = " ".join((getattr(page, "description", None) or "").split())[:200]
    return " — ".join(x for x in (site, title, desc) if x)


def as_line(msg, peer_name: str, extra: dict[int, str] | None = None,
            quoted: dict[int, str] | None = None) -> str:
    """Сообщение переписки одной строкой: номер, кто, текст, вложения, реакции.

    Номер нужен, чтобы модель могла поставить реакцию или ответить цитатой на
    конкретное сообщение («[реакция #48: …]»), а не только на последнее.

    extra — что Сасси «услышал и увидел» во вложении: расшифровка голосового,
    пометка, что фото приложено к ходу. Без этого он получал «[голосовое]» и
    отвечал вслепую — это выдавало его сильнее всего.
    """
    out = getattr(msg, "out", False)
    who = "Ты" if out else peer_name
    text = (getattr(msg, "message", "") or "").strip()
    action = getattr(msg, "action", None)
    if action is not None:
        text = f"[{service_text(action)}]"
    kind = media_kind(msg)
    if kind:
        label = {"sticker": "стикер", "photo": "фото", "voice": "голосовое",
                 "video": "видео", "video_note": "кружочек", "gif": "гифка"}.get(kind, kind)
        alt = getattr(getattr(msg, "file", None), "emoji", None) if kind == "sticker" else None
        if alt:
            label += f" {alt}"
        seen = (extra or {}).get(getattr(msg, "id", None))
        if seen:
            label += f": {seen}"
        text = f"[{label}] {text}".strip()
    preview = link_preview(msg)
    if preview:
        text = f"{text} [ссылка: {preview}]".strip()
    source = forward_from(msg)
    if source:
        text = f"[переслано от {source}] {text}".strip()
    # Цитата собеседника: на что именно он отвечает. Без этого Мари, ответившая
    # цитатами на три разных его сообщения, выглядела для Сасси тремя репликами
    # подряд — и получила один абзац на всё.
    target = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
    if target:
        said = (quoted or {}).get(target)
        text = (f"(в ответ на #{target}" + (f" {said}" if said else "") + f") {text}").strip()
    # edit_hide — правки, которых человек не видит (например, от инлайн-ботов).
    if getattr(msg, "edit_date", None) and not getattr(msg, "edit_hide", False):
        text += " (изменено)"
    line = f"#{msg.id} {who}: {text or '[пусто]'}" if getattr(msg, "id", None) else \
        f"{who}: {text or '[пусто]'}"
    mine, theirs = reactions_of(msg)
    if theirs:
        line += f"  ({'собеседник' if out else 'ещё кто-то'} поставил {' '.join(theirs)})"
    if mine and not out:
        line += f"  (ты поставил {' '.join(mine)})"
    return line


def clean_reply(text: str, limit: int = 1500) -> str:
    """Снять то, что модель иногда добавляет от себя: «Сасси:», кавычки."""
    text = (text or "").strip()
    text = re.sub(r"^(?:сасси|sassy|ты)\s*:\s*", "", text, flags=re.I)
    if len(text) >= 2 and (text[0], text[-1]) in {('"', '"'), ("«", "»"), ("'", "'")}:
        text = text[1:-1].strip()
    return text[:limit]


def image_mime(data: bytes) -> str | None:
    """Тип картинки по первым байтам. Модель принимает jpeg, png, gif и webp;
    остальное (анимированные стикеры, пустое превью) не отправляем."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None
