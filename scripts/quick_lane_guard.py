#!/usr/bin/env python3
"""Хук PreToolUse быстрой полосы: копия сессии только читает.

Запрет хуком, а не --disallowedTools: список инструментов стоит в самом начале
промпта, и любое его изменение ломает кэш — каждый быстрый вопрос заново
прогонял бы весь разговор. Хук проверяет вызов и не трогает промпт.
Выход 2 + текст в stderr — вызов отклонён, модель видит причину.
"""
import json
import re
import sys

DENY_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "Agent", "Task", "Workflow",
              "mcp__tg__send", "mcp__tg__join", "mcp__memory__forget", "mcp__memory__remember"}
# Чтение на сервере бывает только такое: всё, что не в этом списке у git,
# считается записью. Остальные команды — список запретов.
GIT_READ = r"(status|log|diff|show|blame|grep|ls-files|ls-tree|rev-parse|describe|shortlog|reflog|cat-file)"
DENY_BASH = re.compile(
    r"(^|[;&|(`]\s*|\s|\$\()("
    r"git(\s+(-C|-c)\s+\S+|\s+--no-pager)*\s+(?!-|" + GIT_READ + r"\b)\S+"
    r"|rm|rmdir|mv|cp|ln|touch|mkdir|install|dd|shred|docker|podman|"
    r"systemctl|systemd-run|kill|pkill|killall|pip|pip3|uv|npm|npx|crontab|chmod|chown|"
    r"tee|truncate|sed\s+-i|perl\s+-i|psql|pg_dump|pg_restore|curl\s.*-X\s*(POST|PUT|DELETE|PATCH)"
    r")\b"
    r"|\bfind\b.*\s-(delete|exec|execdir|ok)\b"
    r"|\bpython[\d.]*\b.*\s-c\b|\bpython[\d.]*\s+-\s*(<|$)|<<"
    r"|cli\.py\s+(?!(versions|status|chess|reel|places|send)\b)\S+|-m\s+app\.cli"
    r"|>\s*(?!/dev/null|&)[\w/~.$\"']",
    re.S)


def main() -> int:
    try:
        call = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    tool = call.get("tool_name", "")
    if tool in DENY_TOOLS:
        print(f"быстрая полоса только читает: {tool} запрещён. Если нужно действие — "
              "ответь ровно [в очередь].", file=sys.stderr)
        return 2
    if tool == "Bash":
        cmd = (call.get("tool_input") or {}).get("command", "")
        if DENY_BASH.search(cmd):
            print("быстрая полоса только читает: эта команда меняет систему. Если нужно "
                  "действие — ответь ровно [в очередь].", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
