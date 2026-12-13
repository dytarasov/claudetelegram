"""Сторож сервера: состояние и безопасность, алерты хозяину (просьба 12.12:
«сторожа, который наблюдает за безопасностью сервера и его состоянием в целом
и алерты мне кидает»).

Только наблюдает — ничего не чинит и не трогает: чужие сервисы на сервере
он только видит.
Без sudo: хватает группы adm (auth.log, журнал ядра) и docker.

Раз в минуту — проверки. Каждая отдаёт список активных проблем с ключом.
Новая проблема — алерт; держится — напоминание раз в REMIND; ушла — «прошло»
(только для состояния: событие безопасности «прошедшим» не бывает). Базовая
линия (известные ключи SSH, IP, порты, контейнеры, хэши файлов) — в kv: первый
прогон её запоминает молча, дальше алертит только изменения.

Раз в сутки (10:00 по поясу хозяина) — короткая сводка: диск, память, попытки
входа, обновления безопасности, нужна ли перезагрузка.
"""
from __future__ import annotations

import asyncio
import getpass
import hashlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

INTERVAL_S = 60
REMIND_S = 6 * 3600
STATE_KEY = "server_watch:state"
AUTH_LOG = Path("/var/log/auth.log")
OUR_CONTAINERS = ("tgassistant-db", "tgassistant-gigaam", "tgassistant-embed")
MINERS = re.compile(r"xmrig|kdevtmpfsi|kinsing|minerd|cpuminer|nbminer|t-rex|lolminer|\.x86_64\.\w+$")
SUSPICIOUS_DIRS = ("/tmp/", "/dev/shm/", "/var/tmp/")
TAILSCALE = re.compile(r"^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.")   # 100.64.0.0/10


@dataclass
class Alert:
    key: str
    level: str          # crit | warn | info
    text: str
    sticky: bool = True  # состояние (может «пройти») или событие (разовое)


# ---------------------------------------------------------------- проверки состояния

def check_disk() -> list[Alert]:
    out = []
    for mount in ("/",):
        u = shutil.disk_usage(mount)
        pct = u.used / u.total * 100
        free_gb = u.free / 2**30
        if pct >= 95:
            out.append(Alert(f"disk:{mount}", "crit", f"Диск {mount} занят на {pct:.0f}%, свободно {free_gb:.0f} ГБ"))
        elif pct >= 90:
            out.append(Alert(f"disk:{mount}", "warn", f"Диск {mount} занят на {pct:.0f}%, свободно {free_gb:.0f} ГБ"))
    return out


def meminfo() -> dict[str, int]:
    out = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        out[k] = int(v.split()[0])
    return out


def check_memory() -> list[Alert]:
    m = meminfo()
    avail = m["MemAvailable"] / m["MemTotal"] * 100
    if avail < 8:
        return [Alert("mem", "warn", f"Мало памяти: доступно {avail:.0f}% "
                      f"({m['MemAvailable'] // 2**20} из {m['MemTotal'] // 2**20} ГБ)")]
    return []


def check_load(cores: int, history: list[float]) -> list[Alert]:
    load5 = os.getloadavg()[1]
    history.append(load5)
    del history[:-10]
    # 10 минут подряд выше 1.5 × ядер — не всплеск, а затянувшаяся перегрузка
    if len(history) >= 10 and min(history) > 1.5 * cores:
        return [Alert("load", "warn", f"Сервер перегружен 10+ минут: нагрузка {load5:.0f} при {cores} потоках")]
    return []


def read_temps() -> dict[str, float]:
    temps = {}
    for hw in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            name = (hw / "name").read_text().strip()
            t = int((hw / "temp1_input").read_text()) / 1000
        except (OSError, ValueError):
            continue
        temps[name] = t
    return temps


def check_temps() -> list[Alert]:
    t = read_temps()
    out = []
    if t.get("k10temp", 0) >= 90:
        out.append(Alert("temp:cpu", "warn", f"Процессор греется: {t['k10temp']:.0f}°C"))
    if t.get("nvme", 0) >= 70:
        out.append(Alert("temp:nvme", "warn", f"SSD греется: {t['nvme']:.0f}°C"))
    return out


async def _try(*args: str, timeout: float = 20, any_code: bool = False) -> str | None:
    """Вывод команды или None, если она не отработала (нет бинаря, таймаут, ошибка).

    «Не смогли спросить» и «пустой ответ» — разные вещи: пустой `docker ps`
    значит «контейнеров нет», а упавший — что спросить не удалось."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    if proc.returncode != 0 and not any_code:
        return None
    return out.decode("utf-8", "replace")


async def _run(*args: str, timeout: float = 20) -> str:
    """То же, но сбой — пустой вывод: там, где пустое безвредно."""
    return await _try(*args, timeout=timeout, any_code=True) or ""


async def check_containers(known: set[str] | None = None) -> list[Alert] | None:
    """None — docker не ответил: о контейнерах сейчас ничего не известно.

    known — наши контейнеры, которые сторож уже видел (пополняется здесь).
    Тревога — только о пропаже виденного: на установке без GigaAM или своего
    эмбеддера их отсутствие — норма, а не «пропал»."""
    known = set() if known is None else known
    raw = await _try("docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Status}}")
    if raw is None:
        return None
    state = {ln.split("\t")[0]: ln.split("\t")[1:] for ln in raw.splitlines() if "\t" in ln}
    out = []
    for name in OUR_CONTAINERS:
        st = state.get(name)
        if st is not None:
            known.add(name)
        if st is None:
            if name in known:
                out.append(Alert(f"ct:{name}", "crit", f"Контейнер {name} пропал"))
        elif st[0] != "running":
            out.append(Alert(f"ct:{name}", "crit", f"Контейнер {name}: {st[1]}"))
    return out


async def check_user_units() -> list[Alert]:
    raw = await _run("systemctl", "--user", "--failed", "--no-legend", "--plain")
    names = [ln.split()[0] for ln in raw.splitlines() if ln.strip()]
    names = [n for n in names if not n.startswith(("deploy-", "run-"))]   # разовые выкатки
    return [Alert(f"unit:{n}", "warn", f"Служба {n} упала") for n in names]


def check_backup(backups: Path, had_before: bool = True) -> list[Alert]:
    """had_before=False — бэкапов тут ещё не бывало (их не настраивали): молчим."""
    files = sorted(backups.glob("tgassistant-*.sql.gz"))
    if not files:
        return [Alert("backup", "warn", "Нет ни одного бэкапа базы")] if had_before else []
    age_h = (time.time() - files[-1].stat().st_mtime) / 3600
    if age_h > 30:
        return [Alert("backup", "warn", f"Последний бэкап базы {age_h:.0f} ч назад")]
    return []


# ---------------------------------------------------------------- безопасность

# Под кем работает бот — его вход ожидаемый, любой другой пользователь — повод сказать.
OWNER_USER = getpass.getuser()

SSH_ACCEPT = re.compile(r"Accepted (\S+) for (\S+) from (\S+) port \d+ ssh2(?:: (\S+) (\S+))?")
SUDO = re.compile(r"sudo:\s+(\S+) : .*COMMAND=(.*)$")
NEW_USER = re.compile(r"useradd\[\d+\]: new user: name=(\S+?),")


def _h(text: str) -> str:
    """Стабильный между перезапусками хэш (встроенный hash() солится)."""
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def parse_auth(lines: list[str], known: dict) -> list[Alert]:
    """События из новых строк auth.log. known — базовая линия: ключи и IP."""
    out = []
    keys, ips = set(known.setdefault("keys", [])), set(known.setdefault("ips", []))
    for line in lines:
        # Ключ события — сама строка журнала (в ней время): повторный вход
        # тем же паролем через день — это новая тревога, а не дубль.
        tag = _h(line)
        m = SSH_ACCEPT.search(line)
        if m:
            method, user, ip, _alg, fp = m.groups()
            where = "через Tailscale" if TAILSCALE.match(ip) else f"с {ip}"
            if method != "publickey":
                out.append(Alert(f"ssh:pw:{user}:{ip}:{tag}", "crit",
                                 f"Вход по SSH ПАРОЛЕМ: {user} {where}", sticky=False))
            elif fp and fp not in keys:
                out.append(Alert(f"ssh:key:{fp}", "crit",
                                 f"Вход по SSH НОВЫМ ключом: {user} {where}, {fp}", sticky=False))
                keys.add(fp)
            elif user != OWNER_USER:
                out.append(Alert(f"ssh:user:{user}:{tag}", "warn", f"Вход по SSH под {user} {where}", sticky=False))
            if ip not in ips and not TAILSCALE.match(ip):
                out.append(Alert(f"ssh:ip:{ip}", "info", f"Вход по SSH с нового адреса {ip} ({user}, ключ известен)"
                                 if fp in keys else f"Вход по SSH с нового адреса {ip} ({user})", sticky=False))
                ips.add(ip)
            continue
        m = SUDO.search(line)
        if m:
            out.append(Alert(f"sudo:{m.group(1)}:{tag}", "warn",
                             f"sudo от {m.group(1)}: {m.group(2)[:160]}", sticky=False))
            continue
        m = NEW_USER.search(line)
        if m:
            out.append(Alert(f"user:new:{m.group(1)}", "crit", f"Создан пользователь {m.group(1)}", sticky=False))
    known["keys"], known["ips"] = sorted(keys), sorted(ips)
    return out


def failed_logins(lines: list[str]) -> tuple[int, list[tuple[str, int]]]:
    ips: dict[str, int] = {}
    for line in lines:
        m = re.search(r"(?:Invalid user \S* from|Failed \S+ for (?:invalid user )?\S+ from) (\S+)", line)
        if m:
            ips[m.group(1)] = ips.get(m.group(1), 0) + 1
    top = sorted(ips.items(), key=lambda kv: -kv[1])[:3]
    return sum(ips.values()), top


def public_ports(ss_output: str) -> set[str]:
    out = set()
    for line in ss_output.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        addr = parts[3]
        host, _, port = addr.rpartition(":")
        if host in ("0.0.0.0", "[::]", "*"):
            out.add(port)
    return out


def file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "-"


def watched_files() -> dict[str, Path]:
    home = Path.home()
    return {"authorized_keys": home / ".ssh" / "authorized_keys", "passwd": Path("/etc/passwd"),
            "group": Path("/etc/group"), "sshd_config": Path("/etc/ssh/sshd_config")}


def suspicious_processes() -> list[Alert]:
    out = []
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if not cmd:
            continue
        exe = cmd.split()[0]
        if MINERS.search(exe.rsplit("/", 1)[-1]):
            out.append(Alert(f"proc:miner:{exe}", "crit", f"Похоже на майнер: pid {p.name} {cmd[:120]}"))
        elif exe.startswith(SUSPICIOUS_DIRS) and "claude" not in exe:
            out.append(Alert(f"proc:tmp:{exe}", "warn", f"Процесс запущен из временной папки: pid {p.name} {cmd[:120]}"))
    return out


# ---------------------------------------------------------------- сторож

class ServerWatch:
    def __init__(self, sender, kv, chat_id: int, tz, backups: Path) -> None:
        self._sender = sender
        self._kv = kv
        self._chat = chat_id
        self._tz = tz
        self._backups = backups
        self._cores = os.cpu_count() or 1
        self._load_hist: list[float] = []
        self._state: dict = {}

    async def _load(self) -> None:
        raw = await self._kv.get(STATE_KEY)
        self._state = json.loads(raw) if raw else {}
        known = self._state.setdefault("known", {})
        if not known.get("keys"):
            # Первый запуск: свои ключи и адреса берём из истории входов молча,
            # иначе первый же вход хозяина выглядел бы «новым ключом».
            for log_file in (AUTH_LOG.with_suffix(".log.1"), AUTH_LOG):
                try:
                    parse_auth(log_file.read_text("utf-8", "replace").splitlines(), known)
                except OSError:
                    pass

    async def _save(self) -> None:
        await self._kv.set(STATE_KEY, json.dumps(self._state, ensure_ascii=False))

    def _new_auth_lines(self) -> list[str]:
        st = self._state.setdefault("auth", {})
        try:
            stat = AUTH_LOG.stat()
        except OSError:
            return []
        pos = st.get("pos", 0)
        if st.get("ino") != stat.st_ino or pos > stat.st_size:   # ротация
            pos = 0 if st.get("ino") else stat.st_size   # первый запуск — с конца
        with AUTH_LOG.open("rb") as f:
            f.seek(pos)
            data = f.read(5 * 2**20)
        st["ino"], st["pos"] = stat.st_ino, pos + len(data)
        return data.decode("utf-8", "replace").splitlines()

    async def _baseline_changes(self) -> list[Alert]:
        out = []
        base = self._state.setdefault("base", {})
        first = "ports" not in base     # засев: базовой линии портов ещё нет
        # публичные порты
        ports = public_ports(await _run("ss", "-tlnH"))
        if not ports and base.get("ports"):   # ss не ответил — не «все порты закрылись»
            ports = set(base["ports"])
        known = set(base.get("ports", []))
        for p in sorted(ports - known):
            if not first:
                out.append(Alert(f"port:{p}", "crit", f"Открылся новый публичный порт {p}", sticky=False))
        base["ports"] = sorted(ports | known) if not first else sorted(ports)
        # контейнеры
        raw = await _try("docker", "ps", "-a", "--format", "{{.Names}}")
        if raw is not None:
            names = set(raw.split())
            known_ct = set(base.get("containers", []))
            for n in sorted(names - known_ct):
                if not first:
                    out.append(Alert(f"ct:new:{n}", "info", f"Появился новый контейнер: {n}", sticky=False))
            base["containers"] = sorted(names | known_ct)
        # файлы
        hashes = base.setdefault("files", {})
        for name, path in watched_files().items():
            d = file_digest(path)
            if name in hashes and hashes[name] != d:
                level = "crit" if name in ("authorized_keys", "passwd", "sshd_config") else "warn"
                out.append(Alert(f"file:{name}:{d}", level, f"Изменился {path}", sticky=False))
            hashes[name] = d
        cron = hashlib.sha256((await _run("crontab", "-l")).encode()).hexdigest()[:16]
        if "cron" in base and base["cron"] != cron:
            out.append(Alert(f"cron:{cron}", "warn", "Изменился crontab пользователя", sticky=False))
        base["cron"] = cron
        return out

    async def tick(self) -> None:
        active: list[Alert] = []
        active += check_disk() + check_memory() + check_load(self._cores, self._load_hist)
        base = self._state.setdefault("base", {})
        if any(self._backups.glob("tgassistant-*.sql.gz")):
            base["had_backup"] = True
        active += check_temps() + check_backup(self._backups, bool(base.get("had_backup")))
        active += suspicious_processes()
        keep: set[str] = set()
        known_ct = set(base.get("our_containers", []))
        cts = await check_containers(known_ct)
        base["our_containers"] = sorted(known_ct)
        if cts is None:          # docker молчит: прежние тревоги о контейнерах не «прошли»
            keep = {k for k in self._state.get("open", {}) if k.startswith("ct:")}
            cts = []
        active += cts + await check_user_units()
        events = parse_auth(self._new_auth_lines(), self._state.setdefault("known", {}))
        events += await self._baseline_changes()
        oom = await _run("journalctl", "-k", "--since", "-2min", "--no-pager", "-q", "-g", "Out of memory")
        for line in oom.splitlines():
            m = re.search(r"Killed process \d+ \((\S+)\)", line)
            if m:
                events.append(Alert(f"oom:{m.group(1)}:{line[:15]}", "warn",
                                    f"Ядру не хватило памяти, убит процесс {m.group(1)}", sticky=False))
        await self._dispatch(active, events, keep)

    async def _dispatch(self, active: list[Alert], events: list[Alert],
                        keep: set[str] = frozenset()) -> None:
        now = time.time()
        open_ = self._state.setdefault("open", {})     # key -> {"since", "last", "text"}
        msgs: list[str] = []
        for a in active:
            rec = open_.get(a.key)
            if rec is None:
                open_[a.key] = {"since": now, "last": now, "text": a.text}
                msgs.append(_fmt(a))
            elif now - rec["last"] >= REMIND_S:
                rec["last"] = now
                hours = (now - rec["since"]) / 3600
                msgs.append(_fmt(a, f" (держится {hours:.0f} ч)"))
        gone = [k for k in open_ if k not in {a.key for a in active} and k not in keep]
        for k in gone:
            msgs.append(f"<b>Прошло:</b> {_esc(open_.pop(k)['text'])}")
        seen = self._state.setdefault("seen", {})
        for e in events:
            if e.key in seen:
                continue
            seen[e.key] = now
            msgs.append(_fmt(e))
        # старые разовые события забываем через неделю, чтобы kv не рос
        for k in [k for k, t in seen.items() if now - t > 7 * 86400]:
            seen.pop(k)
        if msgs:
            await self._sender.send(self._chat, "<b>Сервер</b>\n" + "\n".join(msgs))
        await self._save()

    async def digest(self) -> str:
        u = shutil.disk_usage("/")
        m = meminfo()
        lines = []
        try:
            with AUTH_LOG.open("rb") as f:
                f.seek(max(0, AUTH_LOG.stat().st_size - 8 * 2**20))
                tail = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            tail = []
        since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        day = [ln for ln in tail if ln[:16] >= since]
        failed, top = failed_logins(day)
        ok = sum(1 for ln in day if "Accepted " in ln)
        upd = await _run("apt", "list", "--upgradable", timeout=60)
        sec = sum(1 for ln in upd.splitlines() if "-security" in ln)
        total_upd = sum(1 for ln in upd.splitlines() if "/" in ln)
        uptime_d = float(Path("/proc/uptime").read_text().split()[0]) / 86400
        lines.append(f"Диск: {u.used / u.total * 100:.0f}%, свободно {u.free / 2**30:.0f} ГБ")
        lines.append(f"Память: доступно {m['MemAvailable'] // 2**20} из {m['MemTotal'] // 2**20} ГБ")
        temps = read_temps()
        if temps:
            lines.append("Температура: " + ", ".join(f"{k} {v:.0f}°C" for k, v in temps.items()
                                                     if k in ("k10temp", "nvme")))
        lines.append(f"SSH за сутки: входов {ok}, неудачных попыток {failed}"
                     + (" (больше всех: " + ", ".join(f"{ip} ×{n}" for ip, n in top) + ")" if top else ""))
        lines.append(f"Обновления: {total_upd}, из них безопасности {sec}")
        if Path("/var/run/reboot-required").exists():
            lines.append(f"Нужна перезагрузка (ядро/libc обновлены), сервер работает {uptime_d:.0f} дн")
        ports = public_ports(await _run("ss", "-tlnH"))
        lines.append("Открыто наружу: " + ", ".join(sorted(ports, key=lambda p: int(p) if p.isdigit() else 0)))
        return "<b>Сервер за сутки</b>\n" + "\n".join(lines)

    async def run_loop(self) -> None:
        await self._load()
        while True:
            try:
                await self.tick()
                now = datetime.now(self._tz)
                today = now.strftime("%Y-%m-%d")
                if now.hour >= 10 and self._state.get("digest_day") != today:
                    self._state["digest_day"] = today
                    await self._sender.send(self._chat, await self.digest())
                    await self._save()
            except Exception:  # noqa: BLE001 — сторож не роняет бота
                log.warning("server_watch: проверка упала", exc_info=True)
            await asyncio.sleep(INTERVAL_S)


LEVEL = {"crit": "Тревога", "warn": "Внимание", "info": "Заметка"}


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fmt(a: Alert, suffix: str = "") -> str:
    return f"<b>{LEVEL[a.level]}:</b> {_esc(a.text)}{suffix}"
