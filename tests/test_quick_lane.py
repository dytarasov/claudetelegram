"""Быстрая полоса: вопрос во время долгого хода отвечает копия сессии."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.domain.dto import TurnRequest
from app.services import quick_lane
from app.services.conversation import ConversationService
from app.services.terms import TermsService

from test_terms import FakeTermRepository


class FakeFork:
    def __init__(self, answer: str) -> None:
        self.answer, self.stopped, self.prompts = answer, False, []

    async def ask(self, text, on_event):
        self.prompts.append(text)
        await on_event({"type": "result", "result": self.answer})
        return {"type": "result", "result": self.answer, "usage": {}}

    async def stop(self):
        self.stopped = True


class FakeProcess:
    def __init__(self, answer: str) -> None:
        self.forks: list[FakeFork] = []
        self.answer = answer
        self.fork_args = None

    def status(self):
        return {"session_id": "abc"}

    def fork(self, extra_args, model=None):
        self.fork_args = extra_args
        f = FakeFork(self.answer)
        self.forks.append(f)
        return f


class FakeView:
    def __init__(self) -> None:
        self._show_activity = True
        self.answer, self.tools, self.finished = "", [], False

    async def on_event(self, e):
        if e.get("type") == "result":
            self.answer = e["result"]

    async def finish(self, result):
        self.finished = True

    def close(self):
        pass


class Notifier:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, **kw):
        self.sent.append(text)

    async def typing(self, chat_id):
        pass


class Turns:
    def __init__(self):
        self.added = []

    async def add(self, turn):
        self.added.append(turn)
        return SimpleNamespace(id=len(self.added))


def _svc(answer: str):
    views = []

    def create(chat_id, reply_to=None):
        v = FakeView()
        views.append(v)
        return v

    proc = FakeProcess(answer)
    svc = ConversationService(
        process=proc, notifier=Notifier(), presenters=SimpleNamespace(create=create),
        turns=Turns(), kv=None, terms=TermsService(FakeTermRepository()),
        settings=SimpleNamespace(quick_lane=True, quick_lane_model=""))
    svc._active = TurnRequest(chat_id=1, text="долгая задача")   # основная занята
    return svc, proc, views


async def _drain(svc):
    await asyncio.gather(*list(svc._quick_tasks))


async def test_question_during_busy_turn_answered_aside():
    svc, proc, views = _svc("Сейчас 21:00 в Пхукете.")
    waiting = await svc.enqueue(TurnRequest(chat_id=1, text="который час?"))
    assert waiting == 0
    await _drain(svc)
    assert svc.queued == 0
    assert views[0].finished and views[0]._show_activity is False
    assert proc.forks[0].stopped
    assert "--fork-session" in proc.fork_args and "quick_lane_guard" in " ".join(proc.fork_args)
    assert proc.forks[0].prompts[0].startswith("[Ты — быстрая полоса")
    assert len(svc._turns.added) == 1
    note = svc.take_side_notes()
    assert "который час?" in note and "21:00" in note
    assert svc.take_side_notes() == ""


async def test_task_addition_goes_to_main_queue():
    svc, proc, views = _svc(quick_lane.MARK)
    await svc.enqueue(TurnRequest(chat_id=1, text="а ещё добавь тесты"))
    await _drain(svc)
    assert svc.queued == 1
    assert not views[0].finished
    assert any("в очередь" in t for t in svc._notifier.sent)


async def test_idle_session_uses_normal_queue():
    svc, proc, views = _svc("x")
    svc._active = None
    assert await svc.enqueue(TurnRequest(chat_id=1, text="привет")) == 1
    assert not proc.forks


def test_wants_queue():
    assert quick_lane.wants_queue("[в очередь]")
    assert quick_lane.wants_queue(" `[в очередь]` ")
    assert not quick_lane.wants_queue("[в очередь] — потому что это правка, а вот ещё мысль про X")


def test_guard_blocks_writes():
    import json, subprocess, sys
    def run(call):
        return subprocess.run([sys.executable, str(quick_lane.GUARD)], input=json.dumps(call),
                              capture_output=True, text=True).returncode
    assert run({"tool_name": "Edit", "tool_input": {}}) == 2
    assert run({"tool_name": "Bash", "tool_input": {"command": "git commit -m x"}}) == 2
    assert run({"tool_name": "Bash", "tool_input": {"command": "echo hi > /tmp/f"}}) == 2
    assert run({"tool_name": "Bash", "tool_input": {"command": "venv/bin/python src/app/cli.py deploy"}}) == 2
    assert run({"tool_name": "Bash", "tool_input": {"command": "ls -la 2>&1 | head"}}) == 0
    assert run({"tool_name": "Bash", "tool_input": {"command": "grep -rn foo src >/dev/null"}}) == 0
    assert run({"tool_name": "Read", "tool_input": {"file_path": "/x"}}) == 0


def test_queue_mark_after_fork_compacted():
    """Копия сама свернула контекст и ответила меткой — это всё равно «в очередь»."""
    assert quick_lane.wants_queue("_контекст свёрнут (compact)_\n\n[в очередь]")


def test_guard_blocks_writes_lets_reads(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    guard = Path(__file__).resolve().parents[1] / "scripts" / "quick_lane_guard.py"
    cases = {"git status": 0, "git -C /x log --oneline": 0, "git --no-pager diff": 0,
             "find . -name '*.py'": 0, "df -h; du -sh ~": 0, "ss -tlnH 2>/dev/null": 0,
             "venv/bin/python src/app/cli.py versions": 0,
             "git -C . commit -am x": 2, "git add .": 2, "git -c a=b push": 2,
             "psql -c 'DELETE FROM t'": 2, "python3 -c \"open('x','w')\"": 2,
             "touch a": 2, "find . -delete": 2, "cat a > b": 2, "docker ps": 2,
             "python -m app.cli deploy": 2, "venv/bin/python src/app/cli.py deploy": 2}
    for cmd, code in cases.items():
        r = subprocess.run([sys.executable, str(guard)], capture_output=True, text=True,
                           input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}))
        assert r.returncode == code, cmd
