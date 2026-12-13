"""Юзербот в боте: вход в аккаунт по шагам и кнопки «отправить / отменить».

Вход идёт через ожидание ввода (PendingInput) с одним действием «ub:login» на
все шаги: какой шаг сейчас, знает поток входа, а ожидание только направляет
следующую реплику человека туда, а не в разговор со мной. Срок ожидания здесь
длиннее обычного — см. LOGIN_WAIT_S.

Сообщения с api_hash, кодом и паролем стираются сразу по получении, ДО разбора:
если разбор упадёт, секрет всё равно не останется висеть в переписке.

Кнопки подтверждения приходят не отсюда, а от MCP-сервера (services/userbot.py
propose): он шлёт сообщение с callback «ub:ok:<id>» / «ub:no:<id>», а
нажатие прилетает уже сюда, в процесс бота, — здесь действие и выполняется.
"""
from __future__ import annotations

import contextlib
import logging
from datetime import datetime

from aiogram import F, Router
from aiogram.types import CallbackQuery, ForceReply, Message
from dishka.integrations.aiogram import FromDishka

from ...infrastructure.telegram import ui
from ...infrastructure.telegram.sender import MessageSender
from ...infrastructure.userbot.login import LoginFlow, Step
from ...services.fuel_watch import FuelWatch
from ...services.pending import PendingInput
from ...settings import Settings
from ...services.sassy import SassyChat
from ...services.userbot import UserbotService, decided_text
from .. import screens
from ..screens import Screen
from . import actions

log = logging.getLogger(__name__)
router = Router(name="userbot")

PENDING_ACTION = "ub:login"
# Код входа приходит в другой аккаунт, его ещё надо найти. Пять минут общего
# срока ожидания здесь мало, а протухшее ожидание отправило бы код мне в
# разговор открытым текстом. Совпадает со сроком жизни попытки входа.
LOGIN_WAIT_S = 600

_PLACEHOLDER = {
    Step.API: "12345678 0123456789abcdef0123456789abcdef",
    Step.PHONE: "+66812345678",
    Step.CODE: "1 2 3 4 5",
    Step.PASSWORD: "облачный пароль",
}


async def _watch_view(watch: FuelWatch | None) -> dict | None:
    if watch is None:
        return None
    st = watch.state
    return {
        "enabled": await watch.enabled(),
        "radius": watch.radius_km,
        "anchors": [a.name for a in watch.anchors],
        "recipients": watch.recipients,
        "last_check": st.last_check.strftime("%d.%m %H:%M") if st.last_check else None,
        "sent_today": st.sent_today,
        "last_error": st.last_error,
    }


async def _chat_view(chat: SassyChat | None) -> dict | None:
    if chat is None:
        return None
    st = chat.state
    mood = await chat.mood()
    until = datetime.fromtimestamp(mood.until, chat.tz).strftime("%H:%M")
    return {"enabled": await chat.enabled(), "scope": chat.scope,
            "mood": f"{mood.name}, до {until}",
            "replied_today": st.replied_today, "people_today": len(st.people_today),
            "last_error": st.last_error}


async def _screen(service: UserbotService, flow: LoginFlow, chat_id: int,
                  watch: FuelWatch | None = None, chat: SassyChat | None = None) -> Screen:
    status = await service.status()
    # В процессе бота держать соединение незачем: оно нужно было на одну
    # проверку. Чтение живёт в MCP-сервере со своим подключением.
    await service.client.close()
    try:
        recent = await service.recent(5)
    except Exception:                                          # noqa: BLE001
        recent = []
    step = flow.expecting(chat_id)
    return screens.userbot(status, recent, step.value if step else None,
                           await _watch_view(watch), await _chat_view(chat))


def _ask(text: str, step: Step) -> Screen:
    return text, ForceReply(input_field_placeholder=_PLACEHOLDER.get(step, ""))


# --------------------------------------------------------------------------- #
#  экран
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "ub:screen")
async def on_screen(callback: CallbackQuery, service: FromDishka[UserbotService],
                    flow: FromDishka[LoginFlow], watch: FromDishka[FuelWatch],
                    chat: FromDishka[SassyChat]) -> None:
    await _render(callback, await _screen(service, flow, callback.message.chat.id, watch, chat))


@router.callback_query(F.data == "ub:watch")
async def on_watch(callback: CallbackQuery, service: FromDishka[UserbotService],
                   flow: FromDishka[LoginFlow], watch: FromDishka[FuelWatch],
                   chat: FromDishka[SassyChat]) -> None:
    """Включить или выключить мониторинг. Обратимо — без подтверждения."""
    now = await watch.toggle()
    await _render(callback, await _screen(service, flow, callback.message.chat.id, watch, chat),
                  "мониторинг включён" if now else "мониторинг выключен")


@router.callback_query(F.data == "ub:chat")
async def on_chat(callback: CallbackQuery, service: FromDishka[UserbotService],
                  flow: FromDishka[LoginFlow], watch: FromDishka[FuelWatch],
                  chat: FromDishka[SassyChat]) -> None:
    """Включить или выключить автоответ. Обратимо — без подтверждения."""
    now = await chat.toggle()
    await _render(callback, await _screen(service, flow, callback.message.chat.id, watch, chat),
                  "автоответ включён" if now else "автоответ выключен")


# --------------------------------------------------------------------------- #
#  вход и выход
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "ub:login")
async def on_login(callback: CallbackQuery, flow: FromDishka[LoginFlow],
                   pending: FromDishka[PendingInput],
                   sender: FromDishka[MessageSender]) -> None:
    chat_id = callback.message.chat.id
    reply = await flow.begin(chat_id)
    pending.expect(chat_id, PENDING_ACTION, ttl=LOGIN_WAIT_S)
    await actions.show(sender, chat_id,
                       _ask(f"{ui.title('Вход в аккаунт')}\n\n{reply.text}", reply.step))
    await callback.answer()


@router.callback_query(F.data == "ub:login_cancel")
async def on_login_cancel(callback: CallbackQuery, flow: FromDishka[LoginFlow],
                          pending: FromDishka[PendingInput],
                          service: FromDishka[UserbotService]) -> None:
    chat_id = callback.message.chat.id
    await flow.cancel(chat_id)
    pending.cancel(chat_id)
    await _render(callback, await _screen(service, flow, chat_id), "вход прерван")


@router.callback_query(F.data == "ub:logout_ask")
async def on_logout_ask(callback: CallbackQuery) -> None:
    await _render(callback, screens.userbot_logout_ask())


@router.callback_query(F.data == "ub:logout")
async def on_logout(callback: CallbackQuery, service: FromDishka[UserbotService],
                    flow: FromDishka[LoginFlow]) -> None:
    done = await service.client.logout()
    log.info("userbot.router: logout done=%s", done)
    await _render(callback, await _screen(service, flow, callback.message.chat.id),
                  "сессия завершена" if done else "файл стёрт, Telegram не ответил")


async def handle_input(message: Message, text: str, flow: LoginFlow,
                       pending: PendingInput, service: UserbotService) -> Screen:
    """Очередная реплика в потоке входа. Зовётся из input_router."""
    chat_id = message.chat.id
    step = flow.expecting(chat_id)
    if step in (Step.API, Step.CODE, Step.PASSWORD, Step.PHONE):
        # Стираем до разбора — см. докстринг модуля.
        with contextlib.suppress(Exception):
            await message.delete()

    reply = await flow.submit(chat_id, text)
    if reply.step is Step.DONE:
        screen_text, keys = await _screen(service, flow, chat_id)
        return f"{reply.text}\n\n{screen_text}", keys
    if reply.step is Step.ABORTED:
        return (f"{ui.title('Вход не состоялся')}\n\n{reply.text}",
                ui.keyboard([ui.button("Войти заново", "ub:login", ui.SUCCESS),
                             ui.button("Юзербот", "ub:screen")]))
    pending.expect(chat_id, PENDING_ACTION, ttl=LOGIN_WAIT_S)
    return _ask(reply.text, reply.step)


# --------------------------------------------------------------------------- #
#  подтверждение действий
# --------------------------------------------------------------------------- #
@router.callback_query(F.data.startswith("ub:ok:"))
async def on_approve(callback: CallbackQuery, service: FromDishka[UserbotService]) -> None:
    action_id = int((callback.data or "").rsplit(":", 1)[1])
    # Сначала снимаем кнопки: пока Telegram отвечает, второй тап не должен
    # выглядеть возможным. Повтор всё равно не пройдёт (claim в базе), но
    # человеку незачем видеть живую кнопку, которая уже ничего не делает.
    with contextlib.suppress(Exception):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("выполняю")
    action = await service.approve(action_id)
    await _show_decided(callback, service, action)


@router.callback_query(F.data.startswith("ub:no:"))
async def on_reject(callback: CallbackQuery, service: FromDishka[UserbotService]) -> None:
    action_id = int((callback.data or "").rsplit(":", 1)[1])
    action = await service.cancel(action_id)
    await callback.answer("отменено")
    await _show_decided(callback, service, action)


async def _show_decided(callback: CallbackQuery, service: UserbotService, action) -> None:
    if action is None:
        text = f"{ui.title('Действие не найдено')}\n\nВ журнале нет такой записи."
    else:
        text = decided_text(action, service.account_label())
    with contextlib.suppress(Exception):
        await callback.message.edit_text(text, reply_markup=None)


async def _render(callback: CallbackQuery, screen: Screen, notice: str = "") -> None:
    """Заменить экран под пальцем. Отказ правки — не повод молчать."""
    text, keys = screen
    try:
        await callback.message.edit_text(text, reply_markup=keys)
    except Exception as exc:                                   # noqa: BLE001
        if "not modified" not in str(exc):
            log.warning("userbot.router: screen edit failed: %s", exc)
            await callback.message.answer(text, reply_markup=keys)
    with contextlib.suppress(Exception):
        await callback.answer(notice)



# --------------------------------------------------------------------------- #
#  экран Сасси
# --------------------------------------------------------------------------- #
@router.callback_query(F.data == "sassy:screen")
async def on_sassy(callback: CallbackQuery, chat: FromDishka[SassyChat],
                   settings: FromDishka[Settings]) -> None:
    if not settings.sassy_enabled:
        await callback.answer("Сасси выключен", show_alert=True)
        return
    await _render(callback, screens.sassy(await chat.dashboard()))


@router.callback_query(F.data == "sassy:chat")
async def on_sassy_chat(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    now = await chat.toggle()
    await _render(callback, screens.sassy(await chat.dashboard()),
                  "автоответ включён" if now else "автоответ выключен")


@router.callback_query(F.data == "sassy:init")
async def on_sassy_init(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Писать ли семье первым. Обратимо — без подтверждения."""
    now = await chat.toggle_initiative()
    await _render(callback, screens.sassy(await chat.dashboard()),
                  "будет иногда писать первым" if now else "первым не пишет")


@router.callback_query(F.data.startswith("sassy:unblock:"))
async def on_sassy_unblock(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Разблокировать раньше срока. Блок ставил Сасси сам — снимает хозяин."""
    ok = await chat.unblock(int(callback.data.rsplit(":", 1)[1]))
    await _render(callback, screens.sassy(await chat.dashboard()),
                  "разблокирован" if ok else "не вышло разблокировать")


@router.callback_query(F.data.startswith("sassy:forgive:"))
async def on_sassy_forgive(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    await chat.forgive(int(callback.data.rsplit(":", 1)[1]))
    await _render(callback, screens.sassy(await chat.dashboard()), "обида снята")


@router.callback_query(F.data == "sassy:groups")
async def on_sassy_groups(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    await _render(callback, screens.sassy_groups(await chat.dashboard()))


@router.callback_query(F.data.startswith("sassy:group:"))
async def on_sassy_group(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Включить или выключить Сасси в одной группе. Обратимо — без подтверждения."""
    gid = int(callback.data.rsplit(":", 1)[1])
    data = await chat.dashboard()
    title = dict(data.get("groups_all") or []).get(gid) or (data.get("groups_on") or {}).get(gid, "")
    now = await chat.groups.toggle(gid, title)
    await _render(callback, screens.sassy_groups(await chat.dashboard()),
                  "включён в группе" if now else "выключен в группе")


@router.callback_query(F.data == "sassy:self")
async def on_sassy_self(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    await _render(callback, screens.sassy_self(await chat.dashboard()))


@router.callback_query(F.data == "sassy:engine")
async def on_sassy_engine(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Фича-флаг ядра: v1 (claude CLI) ↔ v2 (свой агент на OpenRouter). Обратимо."""
    target = "claude" if await chat.engine() == "agent" else "agent"
    now = await chat.set_engine(target)
    note = ("теперь отвечает агент v2" if now == "agent"
            else "отвечает Claude Code" if target == "claude"
            else "агент v2 не включился: нет ключа OpenRouter")
    await _render(callback, screens.sassy(await chat.dashboard()), note)


@router.callback_query(F.data == "sassy:game")
async def on_sassy_game(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Игра «человек или бот» с семьёй. Незнакомцам всегда честно — это не переключается."""
    now = await chat.toggle_game()
    await _render(callback, screens.sassy(await chat.dashboard()),
                  "с тобой и Мари — игра" if now else "всем честно")


@router.callback_query(F.data == "sassy:style")
async def on_sassy_style(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Банк манеры: подмешивать ли в ход образцы стиля хозяина. Обратимо."""
    if chat.style is None:
        await _render(callback, screens.sassy(await chat.dashboard()),
                      "эмбеддер не настроен: банк недоступен")
        return
    now = await chat.style.toggle()
    await _render(callback, screens.sassy(await chat.dashboard()),
                  "подмешиваю твою манеру" if now else "манеру не подмешиваю")


@router.callback_query(F.data == "sassy:shake")
async def on_sassy_shake(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Сменить настроение руками. Обратимо — без подтверждения."""
    mood = await chat.shake_mood()
    await _render(callback, screens.sassy(await chat.dashboard()), f"теперь {mood.name}")


@router.callback_query(F.data == "sassy:drop_ask")
async def on_sassy_drop_ask(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    data = await chat.dashboard()
    await _render(callback, screens.sassy_drop_ask(len(data["directives"])))


@router.callback_query(F.data == "sassy:drop")
async def on_sassy_drop(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    n = await chat.drop_all_directives()
    await _render(callback, screens.sassy(await chat.dashboard()), f"снято указаний: {n}")



@router.callback_query(F.data == "sassy:reflect")
async def on_sassy_reflect(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    """Подумать над собой прямо сейчас. Ход модели на полминуты-минуту —
    поэтому сначала отвечаем на нажатие, потом думаем."""
    await callback.answer("думает, это с минуту")
    result = await chat.reflect_now()
    notice = "не о чем думать — мало разговоров" if result is None else \
        f"уроков +{len(result['lessons'])}, деталей +{len(result['traits'])}"
    await _render(callback, screens.sassy(await chat.dashboard()), notice)


@router.callback_query(F.data == "sassy:unreflect_ask")
async def on_sassy_unreflect_ask(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    data = await chat.dashboard()
    await _render(callback, screens.sassy_unreflect_ask((data.get("reflection") or {}).get("summary", "")))


@router.callback_query(F.data == "sassy:unreflect")
async def on_sassy_unreflect(callback: CallbackQuery, chat: FromDishka[SassyChat]) -> None:
    done = await chat.rollback_reflection()
    await _render(callback, screens.sassy(await chat.dashboard()),
                  "откатил" if done else "откатывать нечего")
