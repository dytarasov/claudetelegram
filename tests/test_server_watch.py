import asyncio

from app.services import server_watch as sw

L_OK = ("2026-12-12T03:08:35+00:00 h sshd-session[1]: Accepted publickey for " + sw.OWNER_USER + " from "
        "203.0.113.7 port 54428 ssh2: ED25519 SHA256:KNOWN")
L_NEWKEY = L_OK.replace("SHA256:KNOWN", "SHA256:EVIL")
L_PW = "x sshd[2]: Accepted password for root from 1.2.3.4 port 1 ssh2"
L_NEWIP = L_OK.replace("203.0.113.7", "9.9.9.9")
L_TS = L_OK.replace("203.0.113.7", "100.64.0.20")


def test_parse_auth_baseline_and_events():
    known = {}
    sw.parse_auth([L_OK], known)                     # засев базовой линии
    assert known == {"keys": ["SHA256:KNOWN"], "ips": ["203.0.113.7"]}
    known = {"keys": ["SHA256:KNOWN"], "ips": ["203.0.113.7"]}
    assert sw.parse_auth([L_OK, L_TS], known) == []          # свой ключ, свой адрес, tailscale
    kinds = {a.key.split(":")[1]: a.level for a in sw.parse_auth([L_NEWKEY, L_PW, L_NEWIP], known)}
    assert kinds["key"] == "crit" and kinds["pw"] == "crit" and kinds["ip"] == "info"
    assert "SHA256:EVIL" in known["keys"]


def test_failed_and_ports():
    lines = ["sshd: Invalid user test from 1.1.1.1 port 2", "sshd: Invalid user a from 1.1.1.1 port 3",
             "sshd: Failed password for root from 2.2.2.2 port 4 ssh2"]
    total, top = sw.failed_logins(lines)
    assert total == 3 and top[0] == ("1.1.1.1", 2)
    ss = ("LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*\nLISTEN 0 4096 127.0.0.1:5433 0.0.0.0:*\n"
          "LISTEN 0 4096 *:3389 *:*\nLISTEN 0 4096 [::]:22 [::]:*\n")
    assert sw.public_ports(ss) == {"22", "3389"}


class KV:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def set(self, k, v):
        self.d[k] = v


class Sender:
    def __init__(self):
        self.out = []

    async def send(self, chat, text, **kw):
        self.out.append(text)


def test_dispatch_new_remind_resolved(monkeypatch):
    s = Sender()
    w = sw.ServerWatch(s, KV(), 1, None, None)
    disk = sw.Alert("disk:/", "warn", "Диск 91%")
    ev = sw.Alert("ssh:key:X", "crit", "новый ключ", sticky=False)
    t = [1000.0]
    monkeypatch.setattr(sw.time, "time", lambda: t[0])
    asyncio.run(w._dispatch([disk], [ev]))
    assert "Внимание" in s.out[-1] and "Тревога" in s.out[-1]
    s.out.clear()
    asyncio.run(w._dispatch([disk], [ev]))          # держится, событие уже было
    assert s.out == []
    t[0] += sw.REMIND_S + 1
    asyncio.run(w._dispatch([disk], []))
    assert "держится" in s.out[-1]
    asyncio.run(w._dispatch([], []))
    assert "Прошло" in s.out[-1]


def test_repeat_password_login_alerts_again():
    """Повторный вход паролем с того же адреса — новая тревога, а не дубль недели."""
    known = {"keys": [], "ips": ["1.2.3.4"]}
    a = sw.parse_auth(["Dec 10 " + L_PW], known)
    b = sw.parse_auth(["Dec 12 " + L_PW], known)
    assert a[0].key != b[0].key
    assert sw.parse_auth(["Dec 10 " + L_PW], known)[0].key == a[0].key   # стабилен


def test_docker_silence_is_not_resolved(monkeypatch):
    """docker не ответил — тревога о контейнере не «прошла», и новых нет."""
    s = Sender()
    w = sw.ServerWatch(s, KV(), 1, None, None)
    ct = sw.Alert("ct:tgassistant-db", "crit", "Контейнер пропал")
    asyncio.run(w._dispatch([ct], []))
    s.out.clear()
    asyncio.run(w._dispatch([], [], {"ct:tgassistant-db"}))
    assert s.out == []
    asyncio.run(w._dispatch([], []))
    assert "Прошло" in s.out[-1]


def test_try_reports_failure():
    assert asyncio.run(sw._try("no-such-binary-xyz")) is None
    assert asyncio.run(sw._try("false")) is None
    assert asyncio.run(sw._try("echo", "hi")) == "hi\n"


def test_containers_alert_only_once_seen(monkeypatch):
    """На установке без GigaAM/эмбеддера их отсутствие — не тревога; пропажа виденного — тревога."""
    async def fake_try(*a, **k):
        return "tgassistant-db\trunning\tUp 1h\n"
    monkeypatch.setattr(sw, "_try", fake_try)
    known = set()
    assert asyncio.run(sw.check_containers(known)) == []
    assert known == {"tgassistant-db"}

    async def gone(*a, **k):
        return ""
    monkeypatch.setattr(sw, "_try", gone)
    out = asyncio.run(sw.check_containers(known))
    assert [a.key for a in out] == ["ct:tgassistant-db"]


def test_no_backup_alert_where_backups_never_existed(tmp_path):
    assert sw.check_backup(tmp_path, had_before=False) == []
    assert sw.check_backup(tmp_path, had_before=True)[0].key == "backup"
