"""Обёртка над systemd — реализация порта ServiceControl.

Здесь же живёт единственный по-настоящему хитрый приём всего проекта:
spawn_detached. Сторож обязан пережить перезапуск бота, а `systemctl restart`
убивает весь cgroup юнита — значит, запускать сторожа из процесса бота обычным
Popen нельзя, он умрёт вместе с ним. systemd-run создаёт отдельный transient-юнит,
то есть отдельный cgroup, и сторож остаётся жив.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from collections.abc import Sequence

from ...domain.errors import InfrastructureError
from .shell import run

log = logging.getLogger(__name__)


def _scope() -> list[str]:
    """Не root — значит бот живёт в пользовательском systemd (`systemctl --user`):
    так он стоит на сервере, где нет sudo без пароля (переезд 04.12.2026)."""
    return [] if os.geteuid() == 0 else ["--user"]


class SystemdClient:
    def restart(self, unit: str) -> None:
        run(["systemctl", *_scope(), "restart", unit], timeout=120)

    def is_active(self, unit: str) -> bool:
        return run(["systemctl", *_scope(), "is-active", unit], check=False) == "active"

    def spawn_detached(self, name: str, argv: Sequence[str]) -> str:
        """Запустить команду вне своего cgroup. Возвращает имя созданного юнита."""
        if not shutil.which("systemd-run"):
            raise InfrastructureError(
                "нет systemd-run: сторожа некуда вынести, выкатка без присмотра запрещена"
            )
        unit = f"{name}-{int(time.time())}"
        run([
            "systemd-run", *_scope(), "--collect", f"--unit={unit}",
            "--description=claude-tg self-update guard", *argv,
        ])
        log.info("сторож запущен отдельным юнитом %s", unit)
        return unit
