"""Где лежит доступ к аккаунту и почему именно так.

Строка сессии Telethon — это полный доступ к аккаунту: с ней можно читать все
чаты и писать от имени человека, не зная ни пароля, ни кода. Поэтому три
правила, и каждое закрывает свой путь утечки.

  • **Не в базе.** База каждую ночь уходит в бэкап, а бэкап живёт дольше и
    хранится хуже, чем рабочий сервер. Секрет в дампе — секрет, про который
    через год никто не вспомнит, что он там.
  • **Не в .env.** Туда человек смотрит глазами и копирует куски в чат, когда
    что-то чинит. Отдельный файл в отдельном каталоге так не светится.
  • **Права 600 на файл и 700 на каталог.** На сервере один пользователь, но
    это бесплатно, а другой исход не бесплатный.

Рядом с сессией лежат api_id и api_hash. Они не тайна того же порядка — без
сессии с ними не сделать ничего, — но им нужно быть там же, где сессия: её
нельзя использовать с другим api_id. Разнести их по разным местам значило бы
получить состояние «сессия есть, а приложение от неё потеряли».

Файл читается заново при каждом подключении, а не один раз при старте. Это
важно для MCP-сервера: он поднимается вместе с сессией Claude, задолго до того,
как человек войдёт в аккаунт через бота, и должен увидеть вход без перезапуска.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Credentials:
    """Всё, что нужно для подключения, плюс кто мы, чтобы не спрашивать сеть."""

    api_id: int
    api_hash: str
    session: str = ""                 # пусто, пока вход не завершён
    user_id: int | None = None
    username: str | None = None
    name: str | None = None
    saved_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    @property
    def ready(self) -> bool:
        return bool(self.api_id and self.api_hash and self.session)

    @property
    def label(self) -> str:
        """Как показывать аккаунт человеку: @ник, иначе имя, иначе id."""
        if self.username:
            return f"@{self.username}"
        return self.name or (str(self.user_id) if self.user_id else "—")


class SessionStore:
    """Файл с доступом к аккаунту. Единственное место, которое его трогает."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> Credentials | None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("userbot.store: unreadable session file: %s", exc)
            return None
        try:
            return Credentials(
                api_id=int(raw.get("api_id") or 0),
                api_hash=str(raw.get("api_hash") or ""),
                session=str(raw.get("session") or ""),
                user_id=raw.get("user_id"),
                username=raw.get("username"),
                name=raw.get("name"),
                saved_at=str(raw.get("saved_at") or ""),
            )
        except (TypeError, ValueError) as exc:
            log.warning("userbot.store: malformed session file: %s", exc)
            return None

    def save(self, creds: Credentials) -> None:
        """Записать атомарно и сразу с правильными правами.

        Права выставляются на временный файл ДО записи содержимого: если
        сначала записать, а потом сделать chmod, между этими шагами секрет
        лежит на диске с правами по умолчанию.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self._path.parent, 0o700)
        tmp = self._path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(asdict(creds), fh, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        tmp.replace(self._path)
        log.info("userbot.store: saved account=%s", creds.label)

    def clear(self) -> bool:
        try:
            self._path.unlink()
        except FileNotFoundError:
            return False
        log.info("userbot.store: session removed")
        return True
