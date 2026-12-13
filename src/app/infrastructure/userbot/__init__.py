"""Юзербот: аккаунт Telegram, через который я читаю чаты и, с подтверждения
человека, пишу от его имени. Подробности — в client.py и store.py."""
from .client import Userbot, UserbotNotReady
from .refs import ChatRef, parse_api, parse_code, parse_phone, parse_ref
from .store import Credentials, SessionStore

__all__ = ["ChatRef", "Credentials", "SessionStore", "Userbot", "UserbotNotReady",
           "parse_api", "parse_code", "parse_phone", "parse_ref"]
