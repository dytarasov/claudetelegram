import asyncio
from types import SimpleNamespace

from app.presentation.routers import files_router


class FlakyBot:
    def __init__(self, fails):
        self.fails, self.calls = fails, 0

    async def get_file(self, file_id):
        return SimpleNamespace(file_path="voice/x.oga")

    async def download_file(self, file_path, destination):
        self.calls += 1
        if self.calls <= self.fails:
            raise ConnectionResetError("reset")


def test_download_retries(monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(files_router.asyncio, "sleep", no_sleep)
    bot = FlakyBot(fails=2)
    asyncio.run(files_router._download(bot, "f", "/tmp/x"))
    assert bot.calls == 3
    bot = FlakyBot(fails=3)
    try:
        asyncio.run(files_router._download(bot, "f", "/tmp/x"))
        raise AssertionError("должно было упасть")
    except ConnectionResetError:
        pass
