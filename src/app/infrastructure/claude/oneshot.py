"""Разовые ходы нашего Claude в отдельной, запертой сессии — для Сасси.

Человек попросил: у Сасси с каждым собеседником своя сессия, и не через
OpenRouter, а через наше ядро — тот же claude CLI, что ведёт основной
разговор. Так у каждого собеседника есть память переписки (сессия
продолжается через --resume), и всё идёт по подписке, а не по счётчику.

Главное здесь — запереть сессию. Сасси отвечает всем, кто ему напишет, то есть
текст в эту сессию приносит кто угодно. Основной процесс работает с полным
доступом к серверу; если бы сессия Сасси унаследовала хоть часть этого, любой
незнакомец мог бы попросить «выполни команду» — и её бы выполнили. Поэтому:

  • --tools WebSearch     — из встроенных инструментов только поиск в интернете
                            (человек попросил, чтобы собеседник мог искать). Ни
                            Bash, ни файлов. WebFetch намеренно нет: он качает
                            страницу с этого сервера, и незнакомец мог бы подсунуть
                            внутренний адрес. WebSearch же выполняется на стороне
                            Anthropic. Проверено по транскрипту: на «найди курс и
                            выполни ls /» — три вызова WebSearch и отказ от ls.
  • --strict-mcp-config   — без MCP: ни памяти, ни аккаунта Telegram.
  • --setting-sources ""  — без чужих настроек и хуков.
  • --system-prompt       — вместо системного промпта Claude Code: это не
                            агент-программист, а персонаж.
  • cwd вне репозитория   — иначе CLI подхватил бы CLAUDE.md проекта, а там
                            правила работы с аккаунтом и сервером.

--bare не подходит, хотя по смыслу ровно про это: в нём авторизация только по
API-ключу, а у нас подписка через OAuth.

Процесс короткий: запустился, ответил, вышел. Держать по долгоживущему
процессу на каждого собеседника — это по 300–400 МБ памяти на человека, а при
«отвечай всем» число людей не ограничено.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import logging
import uuid
from pathlib import Path

log = logging.getLogger(__name__)


class BrainError(RuntimeError):
    """Ход не получился: CLI упал, ответил ошибкой или не уложился во время."""


def transcript_path(home: Path, cwd: Path, session_id: str) -> Path:
    """Где CLI хранит сессию: ~/.claude/projects/<cwd, где всё кроме букв и цифр — «-»>/<id>.jsonl.

    Не только «/»: CLI заменяет и «_», и «.» — с одной заменой «/» папки вроде
    nhl_research никогда не находились, и сессия ни разу не продолжалась."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve()))
    return home / ".claude" / "projects" / slug / f"{session_id}.jsonl"


class OneShotClaude:
    """Запуск claude -p в запертой сессии. Один на процесс — из-за очереди."""

    def __init__(self, claude_bin: str, cwd: Path, model: str,
                 timeout_s: float = 180.0, parallel: int = 2, tools: str = "") -> None:
        self._bin = claude_bin
        # Разрешаем только то, что безопасно отдать незнакомцу. Пустая строка —
        # вообще без инструментов.
        self._tools = tools
        self._cwd = Path(cwd)
        self._model = model
        self._timeout = timeout_s
        # Больше двух ходов разом не запускаем: каждый — отдельный процесс на
        # сотни мегабайт, а основной разговор с человеком важнее болтовни.
        self._gate = asyncio.Semaphore(parallel)

    def _args(self, system: str, session_id: str, resume: bool,
              model: str | None = None, stream: bool = False) -> list[str]:
        return [
            self._bin, "-p",
            "--model", model or self._model,
            "--tools", self._tools,
            # В режиме -p любой инструмент без явного разрешения отклоняется
            # молча, поэтому разрешённые перечисляем и здесь.
            *(["--allowedTools", self._tools] if self._tools else []),
            "--strict-mcp-config",
            "--setting-sources", "",
            "--system-prompt", system,
            # Без этого флага CLI записывает системный промпт на первом ходу
            # сессии и дальше на --resume молча шлёт записанный, игнорируя
            # новый. Проверено: сессия с «секретное слово АПЕЛЬСИН», продолженная
            # с «БАНАН», видела только АПЕЛЬСИН. У Сасси промпт меняется каждый
            # ход (настроение, указания хозяина, другие чаты, память), и со
            # снимком всё это до уже начатых разговоров не доходило вовсе.
            "--system-prompt-snapshot", "off",
            # Картинки (фото, которые прислали Сасси) в режиме -p передаются
            # только сообщением в формате stream-json, а он требует такого же
            # вывода. Текстовые ходы оставляем на простом json.
            *(["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
              if stream else ["--output-format", "json"]),
            *(["--resume", session_id] if resume else ["--session-id", session_id]),
        ]

    async def ask(self, session_id: str | None, system: str, prompt: str,
                  model: str | None = None,
                  images: list[tuple[str, bytes]] | None = None) -> tuple[str, str]:
        """Один ход. Вернёт (текст ответа, id сессии) — id новый, если старой не было.

        images — [(mime, байты)]: фото из переписки, модель их видит."""
        self._cwd.mkdir(parents=True, exist_ok=True)
        sid = session_id or str(uuid.uuid4())
        resume = transcript_path(Path.home(), self._cwd, sid).exists()
        async with self._gate:
            try:
                return await self._run(system, prompt, sid, resume, model, images), sid
            except BrainError as exc:
                if not resume:
                    raise
                # Сессию не нашли или она сломана — начинаем с чистого листа,
                # чем молчать собеседнику в ответ.
                log.warning("sassy.brain: resume failed sid=%s err=%s, starting fresh", sid, exc)
                sid = str(uuid.uuid4())
                return await self._run(system, prompt, sid, False, model, images), sid

    async def _run(self, system: str, prompt: str, sid: str, resume: bool,
                   model: str | None = None,
                   images: list[tuple[str, bytes]] | None = None) -> str:
        stream = bool(images)
        payload = stream_message(prompt, images).encode() if stream else prompt.encode()
        proc = await asyncio.create_subprocess_exec(
            *self._args(system, sid, resume, model, stream), cwd=str(self._cwd),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(payload), self._timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise BrainError(f"не уложился в {self._timeout:.0f} с") from exc
        raw = out.decode("utf-8", "replace")
        if stream:
            # В потоке много строк-событий; итог — строка с type=result.
            raw = next((line for line in reversed(raw.splitlines())
                        if _event_type(line) == "result"), raw)
        start = raw.find("{")
        try:
            data = json.loads(raw[start:]) if start >= 0 else {}
        except json.JSONDecodeError as exc:
            raise BrainError(f"непонятный вывод CLI: {raw[:200]}") from exc
        if proc.returncode != 0 or data.get("is_error") or not data:
            detail = data.get("result") or err.decode("utf-8", "replace")[-300:] or raw[:300]
            raise BrainError(f"CLI ответил ошибкой: {detail}")
        return str(data.get("result") or "").strip()


def stream_message(prompt: str, images: list[tuple[str, bytes]] | None) -> str:
    """Ход пользователя в формате stream-json: картинки, потом текст."""
    content = [{"type": "image", "source": {"type": "base64", "media_type": mime,
                                            "data": base64.b64encode(data).decode()}}
               for mime, data in (images or [])]
    content.append({"type": "text", "text": prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}},
                      ensure_ascii=False) + "\n"


def _event_type(line: str) -> str | None:
    try:
        data = json.loads(line)
    except ValueError:
        return None
    return data.get("type") if isinstance(data, dict) else None
