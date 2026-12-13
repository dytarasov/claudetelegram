"""Точка входа: собрать контейнер, поднять бота, ровно закрыться.

Здесь нет ни одной бизнес-строчки — только порядок запуска:

  1. настройки и проверка, что бот вообще имеет право стартовать;
  2. контейнер (app/di.py) и получение долгоживущих объектов;
  3. диспетчер aiogram: сначала защита (AuthMiddleware), потом роутеры,
     потом dishka — чтобы хендлеры получали сервисы прямо в аргументах;
  4. фоновые задачи: обработчик очереди ходов и пульс;
  5. поллинг Telegram, а в finally — аккуратное закрытие всего.

Пульс на четвёртом шаге — то, по чему сторож снаружи поймёт, что новая версия
поднялась. Пока эта корутина крутится, откат не случится.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

from aiogram import Bot, Dispatcher
from dishka.integrations.aiogram import setup_dishka


from .di import build_container
from .domain.enums import DeployPhase
from .domain.ports import AssistantProcess, SpeechToText
from .infrastructure.telegram.formatting import esc
from .infrastructure.logs.setup import setup_logging
from .infrastructure.telegram.sender import MessageSender
from .presentation.middlewares.auth import AuthMiddleware
from .presentation.middlewares.widget_query import WidgetQueries, WidgetQueryMiddleware
from .presentation.routers import build_root_router
from .services import events
from .services.conversation import ConversationService
from .services.health import HealthService
from .services.emotion_diary import EmotionDiary
from .services.dashboard import DashboardService
from .services.nhl_digest import NhlDigest
from .services.fuel_watch import FuelWatch
from .services.sassy import SassyChat
from .services.journal import JournalService
from .services.media_memory import MediaMemory
from .services.doc_memory import DocumentMemory
from .services.selfupdate import SelfUpdateService
from .settings import Settings

log = logging.getLogger("app")

# Попап «/» в Telegram. Только то, что реально быстрее набрать, чем нажать: у
# каждого пункта есть аргумент или он нужен в момент, когда меню далеко.
# Остальные команды продолжают работать, просто не занимают место в списке —
# 30 пунктов в попапе никто не читает, всё это есть в /menu.
# Попап команд — только повседневное. Техника (сессия, модель, контекст, код,
# логи, откат) живёт в разделе «Разработка» по команде /dev и в его экране;
# сами слэш-команды при этом продолжают работать, просто не маячат в списке.


async def announce_update(selfupdate: SelfUpdateService, sender: MessageSender) -> None:
    """Сказать в чат, что поднялись на новой версии.

    Сообщение отправляется один раз: если бот войдёт в цикл перезапусков, он не
    завалит чат — флаг announced лежит в том же файле, что читает сторож.
    """
    marker = selfupdate.read_marker()
    if not marker or marker.get("announced"):
        return
    if marker.get("phase") not in (DeployPhase.PENDING, DeployPhase.APPLYING,
                                   DeployPhase.SOAKING):
        return
    chat_id = marker.get("chat_id")
    if not chat_id:
        return
    selfupdate.mark_announced()

    files = marker.get("files") or []
    lines = [
        f"<b>Поднялся на новой версии</b> <code>{esc(str(marker.get('new'))[:7])}</code>",
        esc(str(marker.get("note") or "")),
    ]
    if files:
        lines.append(f"<i>{esc(', '.join(files[:8]))}</i>")
    lines += [
        "",
        "Сторож смотрит ещё пару минут: не взлетит — сам вернёт "
        f"<code>{esc(str(marker.get('prev'))[:7])}</code>.",
        "Что-то не так на глаз — /rollback",
    ]
    await sender.send(int(chat_id), "\n".join(lines))


async def index_memory(journal: JournalService, every_s: int,
                       media: "MediaMemory | None" = None,
                       docs: "DocumentMemory | None" = None) -> None:
    """Досчитывать векторы для новых записей — фоном и без спешки.

    Отдельной задачей, а не в цикле пульса: обращение к чужому API может
    подвиснуть на десятки секунд, а пульс обязан стучать ровно, иначе сторож
    решит, что бот умер, и откатит живую версию.
    """
    while True:
        if docs is not None:
            try:
                await docs.scan()
            except Exception:  # noqa: BLE001
                log.warning("индексация документов не удалась", exc_info=True)
        try:
            await journal.index_pending()
        except Exception:  # noqa: BLE001 — фоновая работа не роняет бота
            log.warning("индексация памяти не удалась", exc_info=True)
        if media is not None and media.available:
            try:
                await media.index_pending()
            except Exception:  # noqa: BLE001
                log.warning("индексация картинок не удалась", exc_info=True)
        await asyncio.sleep(every_s)


async def run() -> None:
    container = build_container()
    settings = await container.get(Settings)

    # Логи настраиваем первым делом: всё, что случится дальше, должно попасть
    # и в journald, и в файлы (подробный лог и человеческая лента событий).
    setup_logging(settings)
    problems = settings.problems()
    if any("TELEGRAM_BOT_TOKEN" in p or "ALLOWED_USER_IDS" in p for p in problems):
        for p in problems:
            log.error(p)
        raise SystemExit(1)
    for p in problems:
        log.warning(p)

    bot = await container.get(Bot)
    sender = await container.get(MessageSender)
    process = await container.get(AssistantProcess)
    conversation = await container.get(ConversationService)
    health = await container.get(HealthService)
    selfupdate = await container.get(SelfUpdateService)
    stt = await container.get(SpeechToText)
    journal = await container.get(JournalService)

    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    settings.run_dir.mkdir(parents=True, exist_ok=True)

    dp = Dispatcher()
    # Колбэки виджетов (widget_query) — раньше авторизации: у такого апдейта нет
    # пользователя в понятном aiogram 3.31 виде, авторизацию middleware делает сам.
    widget_queries = WidgetQueries()
    dp.update.outer_middleware(WidgetQueryMiddleware(widget_queries, settings.allowed_user_ids))
    dp.update.outer_middleware(AuthMiddleware(settings.allowed_user_ids))
    dp.include_router(build_root_router())
    setup_dishka(container=container, router=dp, auto_inject=True)

    await process.start()
    status = process.status()
    log.info("сессия claude: %s", status.get("session_id"))
    events.started(health.snapshot().commit or "?", status.get("session_id"),
                   status.get("model") or settings.claude_model)

    tasks = [
        asyncio.create_task(conversation.run_worker(), name="turns"),
        # Пульс заодно переносит вердикт сторожа из файла в БД: сторож про
        # Postgres не знает и знать не должен.
        asyncio.create_task(
            health.run_loop(on_beat=selfupdate.sync_from_guard), name="heartbeat",
        ),
    ]
    # Локальная модель распознавания грузится с полминуты — лучше заранее.
    tasks.append(asyncio.create_task(stt.warm_up(), name="stt-warmup"))
    # Мониторинг АИ-100 через аккаунт Telegram. Без входа в аккаунт цикл
    # просто ждёт: состояние видно на экране /userbot.
    fuel_watch = await container.get(FuelWatch)
    tasks.append(asyncio.create_task(fuel_watch.run_loop(), name="fuel-watch"))
    # Дневник эмоций: бот сам спрашивает состояние 0–10 несколько раз в день.
    # Цикл сам проверяет тумблер (kv emotion_diary:enabled, по умолчанию вкл) и
    # наличие единственного адресата — без них просто ничего не шлёт.
    diary = await container.get(EmotionDiary)
    tasks.append(asyncio.create_task(diary.run_loop(), name="emotion-diary"))
    # Живой дашборд-виджет: если он прислан (kv dashboard:message_id), цикл
    # раз в dashboard_refresh_s правит его данные, не создавая сообщений.
    dashboard = await container.get(DashboardService)
    tasks.append(asyncio.create_task(dashboard.run_loop(), name="dashboard"))
    # Утренняя сводка НХЛ: раз в сутки виджет, дальше — живая линия и счёт.
    nhl = await container.get(NhlDigest)
    widget_queries.register("n:", nhl.answer_query)
    tasks.append(asyncio.create_task(nhl.run_loop(), name="nhl-digest"))
    # Сторож сервера: состояние и безопасность, алерты хозяину (только наблюдает).
    if settings.server_watch:
        from .domain.ports import KeyValueRepository
        from .services.server_watch import ServerWatch
        watch = ServerWatch(sender, await container.get(KeyValueRepository),
                            next(iter(settings.allowed_user_ids)), settings.tz,
                            settings.root_dir / "backups")
        tasks.append(asyncio.create_task(watch.run_loop(), name="server-watch"))
    # Автоответ в личке аккаунта — всем или только знакомым, см. настройки.
    # Вся подсистема Сасси — подключаемая: при sassy_enabled=False цикл не
    # запускается вовсе (ни ответов, ни рефлексии, ни жизни, ни групп), и
    # SassyChat даже не строится. Остальной бот от этого не зависит.
    if settings.sassy_enabled:
        sassy_chat = await container.get(SassyChat)
        tasks.append(asyncio.create_task(sassy_chat.run_loop(), name="sassy-chat"))
    if journal.semantic_available:
        tasks.append(asyncio.create_task(
            index_memory(journal, settings.embeddings_index_interval_s,
                         await container.get(MediaMemory),
                         await container.get(DocumentMemory)), name="memory-index",
        ))
        log.info("семантическая память включена")

    # Интерфейс — чистый диалог: попап команд пустой (слэш-команд больше нет).
    await bot.set_my_commands([])
    await announce_update(selfupdate, sender)
    # Рестарт мог оборвать ход (чаще всего — выкатка, которую этот ход и
    # запустил): ответ человеку тогда не ушёл. Продолжаем его.
    await conversation.resume_interrupted()

    try:
        # widget_query aiogram 3.31 сам не запрашивает — добавляем к списку явно.
        await dp.start_polling(bot, handle_signals=True,
                               allowed_updates=[*dp.resolve_used_update_types(), "widget_query"])
    finally:
        events.stopping()
        for task in tasks:
            task.cancel()
        await process.stop()
        await container.close()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())


if __name__ == "__main__":
    main()
