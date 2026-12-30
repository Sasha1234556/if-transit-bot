from io import BytesIO
import re
from urllib.parse import quote
from bs4 import BeautifulSoup
from PIL import Image
import web
import storage
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
import pytz
import requests

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import (
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = 1589200303  # ваш Telegram ID
ALERTS_TOKEN = os.getenv("ALERTS_TOKEN", "").strip()

KYIV_TZ = pytz.timezone("Europe/Kyiv")
SCHEDULES_FILE = "schedules.json"
SUBS_FILE = "subscriptions.json"
EWAY_CHANNEL_URL = "https://t.me/s/eway_frankivsk"

MENU_BUTTONS = [
    "🚎 Маршрути",
    "🚌 Зупинки (маршрутки)",
    "🔔 Мої зупинки",
    "🗺 Онлайн-карта",
    "💬 Відгуки",
    "📢 Канал бота",
]

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


class RemindState(StatesGroup):
    waiting_minutes = State()


class FeedbackState(StatesGroup):
    waiting_feedback = State()
    waiting_reply = State()


class BroadcastState(StatesGroup):
    waiting_text = State()
    confirm_send = State()


class BusStopLookupState(StatesGroup):
    waiting_keyword = State()


def _normalize_stop_text(text: str) -> str:
    cleaned = text.lower()
    cleaned = re.sub(
        r"\b(вул\.?|вулиця|просп\.?|проспект|пл\.?|площа|зуп\.?|зупинка|м-н|с\.)\b",
        " ",
        cleaned,
    )
    cleaned = re.sub(r"[\"«»'’`.,()-]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _get_bus_upcoming(dict_key: str, dir_id: int, stop_idx: int, limit: int = 3) -> list[tuple[str, int]]:
    now = datetime.now(KYIV_TZ)
    day_key = "weekends" if now.weekday() >= 5 else "workdays"

    route_data = schedules.get(dict_key, [])
    if not route_data or dir_id >= len(route_data):
        return []
    direction = route_data[dir_id]
    stops = direction.get("stops", [])
    if stop_idx >= len(stops):
        return []

    offset = stops[stop_idx]["offset"]
    dep_list = direction.get(day_key, [])
    now_min = now.hour * 60 + now.minute

    upcoming = []
    for dep_str in dep_list:
        h, m = map(int, dep_str.split(":"))
        arr_min = h * 60 + m + offset
        if arr_min >= now_min:
            diff = arr_min - now_min
            arr_str = f"{(arr_min // 60) % 24:02d}:{arr_min % 60:02d}"
            upcoming.append((arr_str, diff))
            if len(upcoming) >= limit:
                break
    return upcoming


@dp.message(F.text == "🚌 Зупинки (маршрутки)")
async def ask_bus_stop_keyword(message: types.Message, state: FSMContext):
    await state.clear()
    await record_user_activity(message.from_user)
    await state.set_state(BusStopLookupState.waiting_keyword)
    await message.answer(
        "Яку саме вам потрібно зупинку? Уведіть ключову букву чи слово цієї зупинки "
        "(наприклад: `леп` або `симон`).",
        parse_mode="Markdown",
    )


@dp.message(BusStopLookupState.waiting_keyword, F.text & ~F.text.startswith("/"))
async def show_matching_bus_stops(message: types.Message, state: FSMContext):
    if message.text in MENU_BUTTONS:
        await state.clear()
        raise SkipHandler

    raw_q = message.text.strip()
    norm_q = _normalize_stop_text(raw_q)
    if not norm_q:
        await message.answer("Уведіть хоча б одну букву або слово назви зупинки.")
        return

    # Збираємо унікальні повні назви зупинок (і маршрутки, і тролейбуси)
    unique_names: dict[str, str] = {}
    for r_key, directions in schedules.items():
        for direction in directions:
            for stop in direction.get("stops", []):
                full_name = stop["name"]
                norm_name = _normalize_stop_text(full_name)
                if norm_q in norm_name or raw_q.lower() in full_name.lower():
                    key = re.sub(r"\s+", " ", full_name.strip().lower())
                    unique_names.setdefault(key, full_name.strip())

    if not unique_names:
        await message.answer(
            f"За запитом «{raw_q}» зупинок не знайдено. Спробуйте інше слово або букву."
        )
        return

    names_list = sorted(unique_names.values(), key=str.lower)[:12]
    await state.update_data(lookup_candidates=names_list, lookup_query=raw_q)

    buttons = [
        [InlineKeyboardButton(text=f"🚏 {name}", callback_data=f"bus_pick:{i}")]
        for i, name in enumerate(names_list)
    ]
    await message.answer(
        f"Знайшов зупинки за запитом «{raw_q}». Оберіть повну назву:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("bus_pick:"))
async def show_bus_arrivals_for_picked_stop(callback: types.CallbackQuery, state: FSMContext):
    try:
        idx = int(callback.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await callback.answer("Некоректний вибір", show_alert=True)
        return

    data = await state.get_data()
    candidates = data.get("lookup_candidates") or []
    if idx < 0 or idx >= len(candidates):
        await callback.answer("Список застарів, введіть запит ще раз.", show_alert=True)
        return

    picked_name = candidates[idx]
    picked_norm = _normalize_stop_text(picked_name)

    arrivals_rows = []
    for r_key, directions in schedules.items():
        is_bus = r_key.startswith("bus_")
        route_num = r_key.replace("bus_", "")
        prefix = "b" if is_bus else "t"
        icon = "🚌" if is_bus else "🚎"

        for dir_idx, direction in enumerate(directions):
            for stop_idx, stop in enumerate(direction.get("stops", [])):
                if _normalize_stop_text(stop["name"]) == picked_norm:
                    upcoming = _get_bus_upcoming(r_key, dir_idx, stop_idx, limit=3)
                    first_diff = upcoming[0][1] if upcoming else 10**9
                    arrivals_rows.append((first_diff, prefix, icon, route_num, dir_idx, stop_idx, upcoming))

    arrivals_rows.sort(key=lambda x: x[0])

    back_btn = [InlineKeyboardButton(text="⬅️ Назад до списку зупинок", callback_data="bus_back")]

    if not arrivals_rows:
        await callback.message.edit_text(
            f"🚏 **{picked_name}**\n\nНайближчих рейсів не знайдено.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[back_btn]),
            parse_mode="Markdown",
        )
        await callback.answer()
        return

    lines = [f"🚏 **{picked_name}**\nНайближчий транспорт:\n"]
    remind_buttons = []
    seen_routes = set()

    for _, prefix, icon, route_num, dir_idx, stop_idx, upcoming in arrivals_rows:
        if upcoming:
            times_txt = ", ".join(f"{t} (через {d} хв)" for t, d in upcoming)
        else:
            times_txt = "сьогодні рейсів більше немає"
        lines.append(f"{icon} **№{route_num}** — {times_txt}")

        route_uid = f"{prefix}:{route_num}"
        if route_uid not in seen_routes and len(remind_buttons) < 6:
            seen_routes.add(route_uid)
            remind_buttons.append([
                InlineKeyboardButton(
                    text=f"🔔 Нагадувати про {icon} №{route_num}",
                    callback_data=f"stop:{prefix}:{route_num}:{dir_idx}:{stop_idx}",
                )
            ])

    remind_buttons.append(back_btn)
    kb = InlineKeyboardMarkup(inline_keyboard=remind_buttons)
    await callback.message.edit_text("\n".join(lines), reply_markup=kb, parse_mode="Markdown")
    await callback.answer()


@dp.callback_query(F.data == "bus_back")
async def back_to_bus_stop_list(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    candidates = data.get("lookup_candidates") or []
    raw_q = data.get("lookup_query", "")

    if not candidates:
        await callback.answer("Список застарів, введіть запит ще раз.", show_alert=True)
        return

    buttons = [
        [InlineKeyboardButton(text=f"🚏 {name}", callback_data=f"bus_pick:{i}")]
        for i, name in enumerate(candidates)
    ]
    await callback.message.edit_text(
        f"Знайшов зупинки за запитом «{raw_q}». Оберіть повну назву:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


MIN_REMIND = 1
MAX_REMIND = 60

# Словник для відстеження стану тривоги для користувачів: "none" | "yellow" | "red"
user_alarm_status = {}
# Час останнього реального відбою червоної тривоги (для попередження про збитий графік протягом 1 години)
last_all_clear_time = None
# Ручне перевизначення тривоги адміністратором: None = авто (API), "red" = примусова червона, "yellow" = примусова жовта
manual_alarm_override = None
# Останній відомий рівень тривоги ("none" | "yellow" | "red")
last_effective_alarm_state = "none"
# Чи була поточна/остання червона тривога реальною (зафіксованою через API), а не тренувальною через /alarm_on
was_real_alarm = False


def load_json(filename, default):
    if os.path.exists(filename):
        with open(filename, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(filename, data):
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


schedules = load_json(SCHEDULES_FILE, {})
subscriptions = storage.load_subscriptions()
users_data = storage.load_users()
eway_state = storage.load_eway_state()


def _format_user_label(user_id: str, info: dict) -> str:
    username = info.get("username")
    full_name = info.get("full_name")
    if username:
        return f"@{username} ({user_id})"
    if full_name:
        return f"{full_name} ({user_id})"
    return f"{user_id}"


async def record_user_activity(user: types.User):
    """Записує активність користувача та повідомляє лише адміна про нового користувача."""
    if not user or user.is_bot:
        return

    user_id = str(user.id)
    now_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M")
    is_new = user_id not in users_data
    was_inactive = (not is_new) and (not users_data[user_id].get("active", True))

    entry = users_data.get(user_id, {})
    if is_new:
        entry["first_seen"] = now_str
    entry["username"] = user.username
    entry["full_name"] = user.full_name
    entry["last_seen"] = now_str
    entry["active"] = True
    users_data[user_id] = entry
    storage.save_users(users_data)

    if ADMIN_ID and int(user.id) != ADMIN_ID:
        label = _format_user_label(user_id, entry)
        if is_new:
            try:
                await bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        f"🆕 Новий користувач у боті!\n"
                        f"👤 {label}\n"
                        f"🕒 Час: {now_str}\n"
                        f"👥 Всього користувачів: {len(users_data)}"
                    ),
                )
            except Exception as e:
                logging.error(f"Не вдалося надіслати сповіщення про нового користувача {user_id}: {e}")
        elif was_inactive:
            try:
                await bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        f"♻️ Користувач повернувся до бота!\n"
                        f"👤 {label}\n"
                        f"🕒 Час: {now_str}"
                    ),
                )
            except Exception as e:
                logging.error(f"Не вдалося надіслати сповіщення про повернення користувача {user_id}: {e}")


@dp.my_chat_member()
async def handle_my_chat_member(event: ChatMemberUpdated):
    """Відстежує блокування/зупинку або розблокування бота користувачем (сповіщення лише адміну)."""
    user = event.from_user
    if not user or user.is_bot:
        return

    user_id = str(user.id)
    now_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M")
    new_status = event.new_chat_member.status

    entry = users_data.setdefault(user_id, {"first_seen": now_str})
    entry["username"] = user.username
    entry["full_name"] = user.full_name
    entry["last_seen"] = now_str

    if new_status in ("kicked", "left"):
        entry["active"] = False
        entry["left_at"] = now_str
        storage.save_users(users_data)
        if ADMIN_ID and int(user.id) != ADMIN_ID:
            label = _format_user_label(user_id, entry)
            try:
                await bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        f"🚪 Користувач зупинив/заблокував бота\n"
                        f"👤 {label}\n"
                        f"🕒 Час: {now_str}"
                    ),
                )
            except Exception as e:
                logging.error(f"Не вдалося надіслати сповіщення про вихід користувача {user_id}: {e}")
    elif new_status == "member":
        entry["active"] = True
        storage.save_users(users_data)


@dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    """Статистика користувачів лише для адміністратора."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return

    await record_user_activity(message.from_user)

    all_ids = set(users_data.keys()) | set(subscriptions.keys())
    total_users = len(all_ids)
    active_users = sum(1 for uid in all_ids if users_data.get(uid, {}).get("active", True))
    left_users = total_users - active_users
    users_with_subs = sum(1 for uid, subs in subscriptions.items() if subs)

    sorted_users = sorted(
        users_data.items(),
        key=lambda item: item[1].get("last_seen", ""),
        reverse=True,
    )[:10]

    recent_lines = []
    for uid, info in sorted_users:
        status_icon = "🟢" if info.get("active", True) else "🔴"
        username = info.get("username")
        full_name = info.get("full_name")
        label = f"@{username} ({uid})" if username else f"{full_name or uid} ({uid})"
        seen = info.get("last_seen", "—")
        recent_lines.append(f"{status_icon} {label} — {seen}")

    recent_block = "\n".join(recent_lines) if recent_lines else "Поки немає даних."

    await message.answer(
        f"📊 Статистика бота\n"
        f"👥 Всього користувачів: {total_users}\n"
        f"🟢 Активних: {active_users}\n"
        f"🔴 Заблокували/зупинили: {left_users}\n"
        f"🔔 Зі збереженими зупинками: {users_with_subs}\n\n"
        f"🕒 Останні активні користувачі:\n{recent_block}"
    )


@dp.message(Command("alarm_on"))
async def cmd_alarm_on(message: types.Message, state: FSMContext):
    """Примусово вмикає тренувальний/ручний режим червоної тривоги та паузу сповіщень (лише для адміна)."""
    global manual_alarm_override, was_real_alarm
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    manual_alarm_override = "red"
    was_real_alarm = False
    await message.answer(
        "🔴 **Увімкнено ручний режим тривоги (червоний, тренувальний).**\n"
        "Бот сповістить користувачів про червоний рівень небезпеки та призупинить нагадування про вихід на зупинку.\n"
        "Після `/alarm_off` попередження про відхилення від графіка на 1 годину **не вмикатиметься**.",
        parse_mode="Markdown",
    )
    await check_schedules()


@dp.message(Command("alarm_yellow"))
async def cmd_alarm_yellow(message: types.Message, state: FSMContext):
    """Примусово вмикає тренувальний/ручний режим жовтого рівня небезпеки (лише для адміна)."""
    global manual_alarm_override, was_real_alarm
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    manual_alarm_override = "yellow"
    was_real_alarm = False
    await message.answer(
        "🟡 **Увімкнено ручний режим жовтого рівня небезпеки (тренувальний).**\n"
        "Бот попередить користувачів, але нагадування про вихід на зупинку продовжать працювати у звичному режимі.",
        parse_mode="Markdown",
    )
    await check_schedules()


@dp.message(Command("alarm_off"))
async def cmd_alarm_off(message: types.Message, state: FSMContext):
    """Знімає ручну тривогу та повертає бота в автоматичний режим перевірки API (лише для адміна)."""
    global manual_alarm_override, last_all_clear_time, was_real_alarm
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    had_manual_alarm = manual_alarm_override in ("red", "yellow")
    manual_alarm_override = None

    if was_real_alarm and not had_manual_alarm:
        last_all_clear_time = datetime.now(KYIV_TZ)
        was_real_alarm = False
        await message.answer(
            "🟢 **Реальну червону тривогу завершено, відновлено автоперевірку API.**\n"
            "Протягом 1 години у нагадуваннях буде попередження про можливе відхилення від графіка.",
            parse_mode="Markdown",
        )
    else:
        was_real_alarm = False
        last_all_clear_time = None
        await message.answer(
            "🟢 **Ручний режим вимкнено, відновлено автоперевірку API.**\n"
            "Оскільки це була тренувальна перевірка, попередження про відхилення від графіка не вмикається.",
            parse_mode="Markdown",
        )
    await check_schedules()


@dp.message(Command("alarm_status"))
async def cmd_alarm_status(message: types.Message, state: FSMContext):
    """Показує поточний статус тривоги та вікна стабілізації (лише для адміна)."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    now = datetime.now(KYIV_TZ)
    api_level = check_ivano_frankivsk_alarm()
    effective_level = get_effective_alarm_status()
    post_alarm_active = (
        last_all_clear_time is not None
        and (now - last_all_clear_time) < timedelta(hours=1)
    )
    level_labels = {
        "red": "🔴 ЧЕРВОНИЙ РІВЕНЬ (тривога)",
        "yellow": "🟡 ЖОВТИЙ РІВЕНЬ (підвищена небезпека)",
        "none": "🟢 НЕМАЄ",
    }
    if manual_alarm_override == "red":
        mode_label = "🔴 Ручний / тренувальний (/alarm_on)"
    elif manual_alarm_override == "yellow":
        mode_label = "🟡 Ручний жовтий (/alarm_yellow)"
    else:
        mode_label = "🤖 Автоматично через API / Карту"

    clear_str = last_all_clear_time.strftime("%H:%M") if last_all_clear_time else "—"
    await message.answer(
        f"🚨 **Статус тривоги:** {level_labels.get(effective_level, '🟢 НЕМАЄ')}\n"
        f"⚙️ **Режим:** {mode_label}\n"
        f"🌐 **Дані карти / API:** {level_labels.get(api_level, '🟢 НЕМАЄ')}\n"
        f"🕒 **Останній відбій (реальний червоний):** {clear_str}\n"
        f"⏳ **Попередження про відхилення (1 год після реального відбою):** {'так' if post_alarm_active else 'ні'}",
        parse_mode="Markdown",
    )


@dp.message(Command("eway_check"))
async def cmd_eway_check(message: types.Message):
    """Ручна перевірка останнього поста в @eway_frankivsk (лише для адміна)."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await message.answer("🔄 Перевіряю канал @eway_frankivsk...")
    res = await check_eway_channel(force_latest=True)
    await message.answer(res)


async def _broadcast_to_users(text: str, pin_message: bool = True) -> tuple[int, int]:
    """Розсилає повідомлення всім активним користувачам та за потреби закріплює його."""
    all_ids = set(users_data.keys()) | set(subscriptions.keys())
    sent = 0
    failed = 0
    for uid in all_ids:
        if users_data.get(uid, {}).get("active") is False:
            continue
        try:
            msg = await bot.send_message(chat_id=int(uid), text=text)
            if pin_message:
                try:
                    await bot.pin_chat_message(
                        chat_id=int(uid),
                        message_id=msg.message_id,
                        disable_notification=True,
                    )
                except Exception as pin_err:
                    logging.warning(f"Не вдалося закріпити повідомлення для {uid}: {pin_err}")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception as e:
            failed += 1
            logging.warning(f"Не вдалося надіслати розсилку {uid}: {e}")
    return sent, failed


@dp.message(Command("unpin_all"))
async def cmd_unpin_all(message: types.Message):
    """Відкріплює закріплені повідомлення у чатах активних користувачів (лише для адміна)."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    all_ids = set(users_data.keys()) | set(subscriptions.keys())
    unpinned = 0
    for uid in all_ids:
        if users_data.get(uid, {}).get("active") is False:
            continue
        try:
            await bot.unpin_all_chat_messages(chat_id=int(uid))
            unpinned += 1
            await asyncio.sleep(0.05)
        except Exception as e:
            logging.warning(f"Не вдалося відкріпити повідомлення для {uid}: {e}")
    await message.answer(f"📌 Відкріплено повідомлення у чатах: {unpinned}")


@dp.message(Command("news"))
async def cmd_news(message: types.Message, state: FSMContext):
    """Адмін-розсилка всім користувачам: /news або /news Текст повідомлення."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await state.clear()

    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        broadcast_text = parts[1].strip()
        await state.set_state(BroadcastState.confirm_send)
        await state.update_data(broadcast_text=broadcast_text)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Надіслати і закріпити всім", callback_data="news:send"),
                InlineKeyboardButton(text="❌ Скасувати", callback_data="news:cancel"),
            ]
        ])
        await message.answer(
            f"📢 Попередній перегляд розсилки (повідомлення буде закріплено в чатах):\n\n{broadcast_text}\n\nНадіслати всім користувачам?",
            reply_markup=kb,
        )
        return

    await state.set_state(BroadcastState.waiting_text)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Скасувати", callback_data="news:cancel")]
    ])
    await message.answer(
        "📢 Введіть текст повідомлення, яке потрібно надіслати та закріпити всім користувачам бота:",
        reply_markup=kb,
    )


@dp.message(BroadcastState.waiting_text, F.text & ~F.text.startswith("/"))
async def receive_news_text(message: types.Message, state: FSMContext):
    if message.text in MENU_BUTTONS:
        await state.clear()
        raise SkipHandler

    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        await state.clear()
        return

    broadcast_text = message.text.strip()
    await state.set_state(BroadcastState.confirm_send)
    await state.update_data(broadcast_text=broadcast_text)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Надіслати і закріпити всім", callback_data="news:send"),
            InlineKeyboardButton(text="❌ Скасувати", callback_data="news:cancel"),
        ]
    ])
    await message.answer(
        f"📢 Попередній перегляд розсилки (повідомлення буде закріплено в чатах):\n\n{broadcast_text}\n\nНадіслати всім користувачам?",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "news:send")
async def confirm_news_send(callback: types.CallbackQuery, state: FSMContext):
    if not ADMIN_ID or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостатньо прав", show_alert=True)
        return

    data = await state.get_data()
    broadcast_text = data.get("broadcast_text")
    await state.clear()

    if not broadcast_text:
        await callback.answer("Текст розсилки не знайдено", show_alert=True)
        return

    await callback.answer("Розсилаю...")
    await callback.message.edit_text("⏳ Надсилаю та закріплюю повідомлення користувачам...")
    sent, failed = await _broadcast_to_users(broadcast_text, pin_message=True)
    await callback.message.edit_text(
        f"✅ Розсилку завершено!\n"
        f"📨 Доставлено та закріплено: {sent}\n"
        f"⚠️ Не доставлено (заблокували бота): {failed}"
    )


@dp.callback_query(F.data == "news:cancel")
async def cancel_news_send(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Скасовано")
    try:
        await callback.message.edit_text("❌ Розсилку скасовано.")
    except TelegramBadRequest:
        pass


# Клавіатура з посиланнями на живі карти Івано-Франківська та мапу тривог
map_keyboard = InlineKeyboardMarkup(inline_keyboard=[
    [
        InlineKeyboardButton(text="🗺 DozoR (Карта)", url="https://city.dozor.tech/ua/iv-frankivsk/city"),
        InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk")
    ],
    [
        InlineKeyboardButton(text="🚨 Мапа тривог", url="https://map.ukrainealarm.com/"),
        InlineKeyboardButton(text="🚨 Alerts.in.ua", url="https://alerts.in.ua/")
    ]
])


def main_menu_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🚎 Маршрути"), KeyboardButton(text="🔔 Мої зупинки"), KeyboardButton(text="🚌 Зупинки (маршрутки)")],
            [KeyboardButton(text="🗺 Онлайн-карта"), KeyboardButton(text="💬 Відгуки")],
            [KeyboardButton(text="📢 Канал бота")],
        ],
        resize_keyboard=True,
    )


def cancel_feedback_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Скасувати", callback_data="feedback:cancel")]
    ])


def build_admin_feedback_view():
    """Формує текст і клавіатуру історії відгуків для адміністратора."""
    feedbacks = storage.load_feedbacks()
    if not feedbacks:
        return "📭 Поки що немає жодного збереженого відгуку.", None

    indexed_recent = list(enumerate(feedbacks))[-10:]
    indexed_recent.reverse()

    lines = [f"💬 Історія відгуків (всього: {len(feedbacks)}, показані останні {len(indexed_recent)}):\n"]
    buttons = []

    for real_idx, item in indexed_recent:
        uid = item.get("user_id")
        username = item.get("username")
        full_name = item.get("full_name")
        created_at = item.get("created_at", "—")
        text = item.get("text", "")

        if username:
            who = f"@{username} ({uid})"
        elif full_name:
            who = f"{full_name} ({uid})"
        else:
            who = f"{uid}"

        lines.append(
            f"#{real_idx + 1} | 🕒 {created_at}\n"
            f"👤 Від: {who}\n"
            f"📝 {text}\n"
        )

        row = []
        if uid:
            short_name = f"@{username}" if username else (full_name or str(uid))
            short_name = short_name[:12]
            row.append(
                InlineKeyboardButton(
                    text=f"↩️ #{real_idx + 1} ({short_name})",
                    callback_data=f"fb_reply:{real_idx}",
                )
            )
        row.append(
            InlineKeyboardButton(
                text=f"🗑 Видалити #{real_idx + 1}",
                callback_data=f"fb_del:{real_idx}",
            )
        )
        buttons.append(row)

    buttons.append([
        InlineKeyboardButton(text="🧹 Очистити всі відгуки", callback_data="fb_del_all")
    ])

    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    full_text = "\n".join(lines)[:4000]
    return full_text, kb


async def send_admin_feedback_history(target_message: types.Message, edit: bool = False):
    """Показує адміністратору історію відгуків і кнопки швидкої відповіді / видалення."""
    full_text, kb = build_admin_feedback_view()
    if edit:
        try:
            await target_message.edit_text(full_text, reply_markup=kb)
        except TelegramBadRequest:
            pass
    else:
        await target_message.answer(full_text, reply_markup=kb)


@dp.callback_query(F.data.startswith("fb_del:"))
async def delete_single_feedback(callback: types.CallbackQuery):
    if not ADMIN_ID or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостатньо прав", show_alert=True)
        return

    try:
        idx = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некоректний запит", show_alert=True)
        return

    feedbacks = storage.load_feedbacks()
    if idx < 0 or idx >= len(feedbacks):
        await callback.answer("Відгук уже видалено", show_alert=True)
        await send_admin_feedback_history(callback.message, edit=True)
        return

    feedbacks.pop(idx)
    storage.save_all_feedbacks(feedbacks)
    await callback.answer(f"🗑 Відгук #{idx + 1} видалено")
    await send_admin_feedback_history(callback.message, edit=True)


@dp.callback_query(F.data == "fb_del_all")
async def delete_all_feedbacks(callback: types.CallbackQuery):
    if not ADMIN_ID or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостатньо прав", show_alert=True)
        return

    storage.save_all_feedbacks([])
    await callback.answer("🧹 Усі відгуки очищено!")
    await send_admin_feedback_history(callback.message, edit=True)


@dp.message(Command("feedbacks"))
async def cmd_feedbacks(message: types.Message, state: FSMContext):
    """Команда перегляду історії відгуків лише для адміністратора."""
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await record_user_activity(message.from_user)
    await send_admin_feedback_history(message)


@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    await record_user_activity(message.from_user)
    await message.answer(
        "Привіт! Я бот розкладу тролейбусів та автобусів Івано-Франківська.\n"
        "Натисни **«🚎 Маршрути»**, скористайся кнопкою карти внизу або просто напиши назву своєї зупинки текстом, і я знайду її розклад!\n\n"
        "📖 **Як користуватися ботом:**\n"
        "1️⃣ **Знайдіть свою зупинку** — натисніть «🚎 Маршрути» (оберіть тролейбус чи автобус, номер і напрямок) або просто напишіть назву зупинки в чат (наприклад: _Вокзал_ чи _Космос_).\n"
        "2️⃣ **Налаштуйте нагадування** — оберіть, за скільки хвилин до прибуття транспорту вас попередити (5, 10, 15 хв або введіть своє число від 1 до 60).\n"
        "3️⃣ **Керуйте підписками у «🔔 Мої зупинки»** — там видно час прибуття найближчих рейсів, а також можна поставити нагадування на паузу чи видалити зупинку.\n"
        "4️⃣ **Дивіться транспорт наживо** — кнопка «🗺 Онлайн-карта» відкриє GPS-карту DozoR, EasyWay та мапу тривог.\n"
        "5️⃣ **Пишіть нам у «💬 Відгуки»** — якщо помітили неточність у графіку або маєте ідею, повідомте нам напряму.\n\n"
        "🚨 *Бот автоматично враховує повітряні тривоги в місті (ставить нагадування на паузу під час небезпеки) та попереджає про зміни руху по ваших збережених маршрутах.*",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown",
    )


@dp.message(F.text == "📢 Канал бота")
async def open_bot_channel(message: types.Message, state: FSMContext):
    await state.clear()
    await record_user_activity(message.from_user)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📣 Перейти в канал", url="https://t.me/i37cQ1EBblc2ZThi")]
    ])
    await message.answer(
        "Оголошення, новини та попередження про збої публікуємо тут:",
        reply_markup=kb,
    )


@dp.message(F.text == "🗺 Онлайн-карта")
async def open_map_links(message: types.Message, state: FSMContext):
    await state.clear()
    await record_user_activity(message.from_user)
    await message.answer(
        "Оберіть сервіс для перегляду транспорту наживо або мапу тривог:",
        reply_markup=map_keyboard
    )


# --- Відгуки користувачів та історія/відповіді для адміна ---
@dp.message(F.text == "💬 Відгуки")
async def start_feedback(message: types.Message, state: FSMContext):
    await record_user_activity(message.from_user)
    if ADMIN_ID and message.from_user.id == ADMIN_ID:
        await state.clear()
        await send_admin_feedback_history(message)
        return

    await state.set_state(FeedbackState.waiting_feedback)
    await message.answer(
        "💬 Напишіть ваш відгук або пропозицію\n"
        "Поділіться враженнями від роботи бота, зауваженнями щодо розкладів чи ідеями для покращення. "
        "Надішліть текст одним повідомленням:",
        reply_markup=cancel_feedback_kb(),
    )


@dp.callback_query(F.data.startswith("fb_reply:"))
async def start_admin_reply(callback: types.CallbackQuery, state: FSMContext):
    if not ADMIN_ID or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостатньо прав", show_alert=True)
        return

    try:
        idx = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некоректний запит", show_alert=True)
        return

    feedbacks = storage.load_feedbacks()
    if idx < 0 or idx >= len(feedbacks):
        await callback.answer("Відгук не знайдено", show_alert=True)
        return

    item = feedbacks[idx]
    target_user_id = item.get("user_id")
    if not target_user_id:
        await callback.answer("У відгуку відсутній ID користувача", show_alert=True)
        return

    username = item.get("username")
    full_name = item.get("full_name")
    who = f"@{username} ({target_user_id})" if username else f"{full_name or target_user_id} ({target_user_id})"

    await state.set_state(FeedbackState.waiting_reply)
    await state.update_data(
        reply_to_user_id=int(target_user_id),
        reply_to_label=who,
        original_feedback=item.get("text", ""),
    )

    await callback.answer()
    await callback.message.answer(
        f"✍️ Відповідь на відгук #{idx + 1}\n"
        f"👤 Кому: {who}\n"
        f"💬 Відгук: {item.get('text', '')}\n\n"
        f"Напишіть текст відповіді одним повідомленням:",
        reply_markup=cancel_feedback_kb(),
    )


@dp.message(FeedbackState.waiting_reply, F.text & ~F.text.startswith("/"))
async def send_admin_reply(message: types.Message, state: FSMContext):
    if message.text in MENU_BUTTONS:
        await state.clear()
        raise SkipHandler

    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        await state.clear()
        return

    reply_text = message.text.strip()
    if len(reply_text) < 1:
        await message.answer("⚠️ Введіть текст відповіді або натисніть «Скасувати».")
        return

    data = await state.get_data()
    target_user_id = data.get("reply_to_user_id")
    who = data.get("reply_to_label", f"{target_user_id}")
    await state.clear()

    if not target_user_id:
        await message.answer("❌ Не вдалося визначити отримувача.")
        return

    try:
        await bot.send_message(
            chat_id=int(target_user_id),
            text=(
                f"📩 Відповідь від адміністратора бота:\n\n"
                f"{reply_text}"
            ),
        )
        await message.answer(
            f"✅ Відповідь надіслано користувачу {who}.",
            reply_markup=main_menu_kb(),
        )
    except Exception as e:
        logging.error(f"Не вдалося надіслати відповідь користувачу {target_user_id}: {e}")
        await message.answer(
            f"❌ Не вдалося доставити повідомлення користувачу {who} (можливо, він заблокував бота).",
            reply_markup=main_menu_kb(),
        )


@dp.callback_query(F.data == "feedback:cancel")
async def cancel_feedback(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Скасовано")
    try:
        await callback.message.edit_text("Дію скасовано.")
    except TelegramBadRequest:
        pass


@dp.message(FeedbackState.waiting_feedback, F.text & ~F.text.startswith("/"))
async def receive_feedback(message: types.Message, state: FSMContext):
    if message.text in MENU_BUTTONS:
        await state.clear()
        raise SkipHandler

    await record_user_activity(message.from_user)
    feedback_text = message.text.strip()
    if len(feedback_text) < 2:
        await message.answer("⚠️ Відгук занадто короткий. Напишіть, будь ласка, кілька слів або натисніть «Скасувати».")
        return

    now_str = datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M")
    user = message.from_user
    entry = {
        "user_id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "text": feedback_text,
        "created_at": now_str,
    }
    storage.save_feedback(entry)
    await state.clear()

    await message.answer(
        "🙏 Дякуємо за ваш відгук! Ми обов'язково врахуємо його при подальшому розвитку бота.",
        reply_markup=main_menu_kb(),
    )

    if ADMIN_ID:
        user_label = f"@{user.username}" if user.username else (user.full_name or str(user.id))
        reply_kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="↩️ Відповісти користувачу", callback_data=f"fb_reply_uid:{user.id}")]
        ])
        try:
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"💬 Новий відгук!\n"
                    f"👤 Від: {user_label} ({user.id})\n"
                    f"🕒 Час: {now_str}\n\n"
                    f"{feedback_text}"
                ),
                reply_markup=reply_kb,
            )
        except Exception as e:
            logging.error(f"Не вдалося переслати відгук адміну {ADMIN_ID}: {e}")


@dp.callback_query(F.data.startswith("fb_reply_uid:"))
async def start_admin_reply_by_uid(callback: types.CallbackQuery, state: FSMContext):
    """Швидка відповідь прямо з миттєвого сповіщення про новий відгук."""
    if not ADMIN_ID or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостатньо прав", show_alert=True)
        return

    try:
        target_user_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("Некоректний ID", show_alert=True)
        return

    info = users_data.get(str(target_user_id), {})
    who = _format_user_label(str(target_user_id), info)

    await state.set_state(FeedbackState.waiting_reply)
    await state.update_data(reply_to_user_id=target_user_id, reply_to_label=who)
    await callback.answer()
    await callback.message.answer(
        f"✍️ Відповідь користувачу {who}\n"
        f"Напишіть текст відповіді одним повідомленням:",
        reply_markup=cancel_feedback_kb(),
    )


def _detect_level_from_image_url(img_url: str, headers: dict, crop_west: bool = False) -> str | None:
    """Аналізує зображення з поста: повертає 'red', 'yellow' або None."""
    try:
        resp = requests.get(img_url, headers=headers, timeout=8)
        if resp.status_code != 200 or not resp.content:
            return None

        img = Image.open(BytesIO(resp.content)).convert("RGB")
        if crop_west:
            w, h = img.size
            img = img.crop((0, int(h * 0.2), int(w * 0.45), int(h * 0.85)))

        img = img.resize((120, 120))
        pixels = list(img.getdata())
        total = len(pixels)
        if total == 0:
            return None

        red_count = 0
        yellow_count = 0

        for r, g, b in pixels:
            if r >= 165 and 115 <= g <= 215 and b <= 85:
                yellow_count += 1
            elif r >= 95 and (r - g) >= 45 and (r - b) >= 45 and g <= 105 and b <= 105:
                red_count += 1

        red_ratio = red_count / total
        yellow_ratio = yellow_count / total

        if yellow_ratio >= 0.03 and yellow_ratio > red_ratio:
            return "yellow"
        if red_ratio >= 0.03 and red_ratio >= yellow_ratio:
            return "red"
        if yellow_ratio >= 0.03:
            return "yellow"
        return None
    except Exception as e:
        logging.warning(f"Не вдалося проаналізувати зображення {img_url}: {e}")
        return None


# Функція перевірки рівня тривоги в Івано-Франківську ('red', 'yellow' або 'none')
def _check_alarm_sync() -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    yellow_keywords = ("жовт", "🟡", "підвищен", "бпла", "шахед", "дрон")

    # 1. Офіційний API alerts.in.ua (якщо токен додано в Render)
    if ALERTS_TOKEN:
        try:
            resp = requests.get(
                "https://api.alerts.in.ua/v1/alerts/active.json",
                headers={"Authorization": f"Bearer {ALERTS_TOKEN}"},
                timeout=8,
            )
            if resp.status_code == 200:
                entries = resp.json().get("alerts") or []
                found_yellow = False
                for item in entries:
                    loc = str(item.get("location_title") or item.get("location_oblast") or "").lower()
                    oblast = str(item.get("location_oblast") or "").lower()
                    loc_type = str(item.get("location_type") or "").lower()
                    is_if = (
                        "івано-франк" in loc
                        or "івано-франк" in oblast
                        or "франківщ" in loc
                        or "ivano-frank" in loc
                        or (loc_type == "ukraine" and ("україн" in loc or loc == ""))
                    )
                    if not is_if:
                        continue

                    a_type = str(item.get("alert_type") or "").lower()
                    if a_type == "air_raid":
                        logging.info(f"API alerts.in.ua: червона тривога ({loc or oblast})")
                        return "red"
                    if a_type in ("yellow", "potential", "threat", "artillery_shelling", "urban_fights"):
                        found_yellow = True

                if found_yellow:
                    logging.info("API alerts.in.ua: жовтий рівень для Івано-Франківська")
                    return "yellow"
                logging.info("API alerts.in.ua: активної тривоги для Івано-Франківська не знайдено")
                return "none"
            logging.warning(f"API alerts.in.ua повернув статус {resp.status_code}")
        except Exception as e:
            logging.error(f"Помилка API alerts.in.ua: {e}")

    # 2. Публічні дані карти тривог (без токена — читає стан області, який малюється на карті)
    map_has_alert = False
    map_feeds = [
        "https://ubilling.net.ua/aerialalerts/",
        "https://alerts.com.ua/api/states",
    ]
    for url in map_feeds:
        try:
            resp = requests.get(url, headers=headers, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                states = data.get("states") if isinstance(data, dict) else None
                if isinstance(states, dict):
                    if_state = states.get("Івано-Франківська область")
                    if isinstance(if_state, dict):
                        active = bool(if_state.get("alertnow"))
                        a_type = str(if_state.get("type") or if_state.get("alert_type") or "").lower()
                        color = str(if_state.get("color") or "").lower()
                        if active:
                            if "yellow" in a_type or "yellow" in color or "potential" in a_type or a_type == "2":
                                logging.info(f"Карта тривог ({url}): Івано-Франківська область = yellow")
                                return "yellow"
                            map_has_alert = True
                if isinstance(states, list):
                    for st in states:
                        name = str(st.get("name") or "").lower()
                        if "івано-франк" in name:
                            active = bool(st.get("alert"))
                            a_type = str(st.get("type") or st.get("alert_type") or "").lower()
                            if active:
                                if "yellow" in a_type or "potential" in a_type:
                                    logging.info(f"Карта тривог ({url}): {name} = yellow")
                                    return "yellow"
                                map_has_alert = True
        except Exception as e:
            logging.warning(f"Не вдалося отримати дані з {url}: {e}")

    # 3. Резерв: перевірка текстів і зображень у Telegram-каналах тривог
    channels = [
        "https://t.me/s/sirena_if",
        "https://t.me/s/air_alert_if",
        "https://t.me/s/air_alert_ua",
    ]
    yellow_keywords = ("жовт", "🟡", "підвищен", "бпла", "шахед", "дрон")
    if_keywords = (
        "івано-франківськ",
        "івано-франківська",
        "івано-франківський",
        "франківщин",
        "франківськ",
    )
    power_schedule_keywords = (
        "графік",
        "черга",
        "черги",
        "світл",
        "відключ",
        "електроенерг",
        "обленерго",
        "год",
        "хв",
    )
    weather_keywords = (
        "погод",
        "метео",
        "гідромет",
        "ожелед",
        "ожеледиц",
        "вітер",
        "порив",
        "сніг",
        "снігопад",
        "дощ",
        "мороз",
        "туман",
        "опад",
        "температур",
    )
    alarm_context_keywords = (
        "повітряна тривога",
        "тривог",
        "відбій",
        "ракетн",
        "загроз",
        "бпла",
        "шахед",
        "дрон",
        "жовтий рівень",
        "червоний рівень",
    )

    def _is_power_schedule_msg(text_low: str) -> bool:
        has_alarm_word = any(
            w in text_low for w in ("повітряна тривога", "тривог", "відбій", "бпла", "шахед", "дрон"))
        if has_alarm_word:
            return False
        power_hits = sum(1 for kw in power_schedule_keywords if kw in text_low)
        return power_hits >= 2 or ("черг" in text_low and "світл" in text_low) or (
            "графік" in text_low and "світл" in text_low)

    def _is_weather_alert_msg(text_low: str) -> bool:
        has_weather = any(w in text_low for w in weather_keywords)
        has_alarm_cue = any(
            w in text_low for w in ("повітряна тривога", "тривог", "відбій", "ракет", "бпла", "шахед", "дрон")
        )
        return has_weather and not has_alarm_cue

    for ch_url in channels:
        try:
            resp = requests.get(ch_url, headers=headers, timeout=10)
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                is_if_channel = ("sirena_if" in ch_url) or ("air_alert_if" in ch_url)
                is_news_channel = False
                msg_divs = soup.select("div.tgme_widget_message")

                for msg_div in reversed(msg_divs[-10:]):
                    text_div = msg_div.select_one("div.tgme_widget_message_text")
                    msg = text_div.get_text(" ", strip=True).lower() if text_div else ""

                    if _is_power_schedule_msg(msg) or _is_weather_alert_msg(msg):
                        continue

                    img_level = None
                    photo_wrap = msg_div.select_one("a.tgme_widget_message_photo_wrap")
                    if photo_wrap and photo_wrap.get("style"):
                        m_bg = re.search(r"url\(['\"]?(https?://[^'\")]+)['\"]?\)", photo_wrap["style"])
                        if m_bg:
                            img_level = _detect_level_from_image_url(
                                m_bg.group(1),
                                headers=headers,
                                crop_west=not is_if_channel,
                            )

                    has_alarm_cue = any(k in msg for k in alarm_context_keywords) or (
                        img_level in ("red", "yellow"))
                    if is_news_channel and not has_alarm_cue:
                        continue

                    has_if_name = any(k in msg for k in if_keywords)
                    if is_if_channel or has_if_name:
                        if "відбій" in msg or "🟢" in msg:
                            logging.info(f"Канал {ch_url}: знайдено відбій для Івано-Франківська")
                            return "none"

                        has_yellow_kw = any(kw in msg for kw in yellow_keywords)
                        is_explicit_red = (
                            ("червон" in msg and "тривог" in msg)
                            or ("🔴" in msg and any(
                                w in msg for w in ("тривог", "небезпек", "ракет", "област", "франків")))
                        )

                        if not is_explicit_red and (img_level == "yellow" or has_yellow_kw):
                            logging.info(
                                f"Канал {ch_url}: знайдено жовтий рівень / загрозу БпЛА для Франківщини")
                            return "yellow"

                        if img_level == "red" or is_explicit_red or ("повітряна тривога" in msg) or (
                            "тривог" in msg and has_if_name):
                            logging.info(f"Канал {ch_url}: знайдено червону тривогу для Івано-Франківська")
                            return "red"

                for msg_div in reversed(msg_divs[-5:]):
                    text_div = msg_div.select_one("div.tgme_widget_message_text")
                    msg = text_div.get_text(" ", strip=True).lower() if text_div else ""

                    if _is_power_schedule_msg(msg) or _is_weather_alert_msg(msg):
                        continue

                    img_level = None
                    photo_wrap = msg_div.select_one("a.tgme_widget_message_photo_wrap")
                    if photo_wrap and photo_wrap.get("style"):
                        m_bg = re.search(r"url\(['\"]?(https?://[^'\")]+)['\"]?\)", photo_wrap["style"])
                        if m_bg:
                            img_level = _detect_level_from_image_url(
                                m_bg.group(1),
                                headers=headers,
                                crop_west=not is_if_channel,
                            )

                    has_alarm_cue = any(k in msg for k in alarm_context_keywords) or (
                        img_level in ("red", "yellow"))
                    if is_news_channel and not has_alarm_cue:
                        continue

                    if "відбій" in msg and ("всіх областях" in msg or "україн" in msg):
                        return "none"

                    has_yellow_kw = any(kw in msg for kw in yellow_keywords)
                    is_explicit_red = (
                        ("червон" in msg and "тривог" in msg)
                        or ("🔴" in msg and any(
                            w in msg for w in ("тривог", "небезпек", "ракет", "област", "франків")))
                    )

                    if not is_explicit_red and (img_level == "yellow" or has_yellow_kw):
                        if is_if_channel or "франків" in msg or "захід" in msg or img_level == "yellow":
                            logging.info(f"Канал {ch_url}: зафіксовано жовтий рівень")
                            return "yellow"

                    if img_level == "red" or is_explicit_red or (
                        ("тривог" in msg or "🔴" in msg)
                        and ("всіх областях" in msg or "по всій україні" in msg or "масштабна" in msg)
                    ):
                        logging.info(f"Канал {ch_url}: зафіксовано регіональну/масштабну тривогу")
                        return "red"
        except Exception as e:
            logging.error(f"Помилка перевірки каналу {ch_url}: {e}")

    if map_has_alert:
        logging.info("Карта тривог показала активну тривогу без ознак жовтого рівня — повертаємо red")
        return "red"

    logging.info("Перевірка тривоги: активної тривоги не знайдено")
    return "none"


def check_ivano_frankivsk_alarm() -> str:
    """Синхронна обгортка перевірки рівня тривоги ('red', 'yellow', 'none')."""
    return _check_alarm_sync()


def get_effective_alarm_status() -> str:
    """Повертає актуальний рівень тривоги з урахуванням ручного перемикача адміністратора."""
    if manual_alarm_override in ("red", "yellow"):
        return manual_alarm_override
    return check_ivano_frankivsk_alarm()


def is_alarm_notification_allowed(now: datetime) -> bool:
    """Дозволяє надсилати сповіщення про тривогу та відбій лише у денний робочий час (06:00–23:00)."""
    return 6 <= now.hour < 23


# --- Моніторинг змін руху з каналу @eway_frankivsk ---
REROUTE_KEYWORDS = (
    "змінено рух",
    "зміненими схемами",
    "тимчасово змінено",
    "зміна руху",
    "змінено маршрут",
    "змінено схему",
    "обмежено рух",
    "обмеження руху",
    "об'їзд",
    "об’їзд",
    "ремонтн",
    "перекрит",
    "курсують",
    "курсуватимуть",
    "відновлено рух",
    "відновили рух",
    "не курсують",
    "не вийшли",
    "аварі",
    "дтп",
    "затрим",
    "їдуть по",
    "прямують по",
    "рух ускладнен",
    "рух призупинен",
)


def _clean_eway_post_text(post_text: str) -> str:
    cleaned = re.split(
        r"\n?Деталі маршрутів на EasyWay\b.*",
        post_text,
        maxsplit=1,
        flags=re.DOTALL | re.IGNORECASE,
    )[0]
    return cleaned.strip()


def _normalize_uk_word(word: str) -> str:
    w = re.sub(r"[^а-яіїєґ0-9]", "", word.lower())
    for suffix in ("ою", "ею", "ій", "их", "ім", "ої", "а", "у", "і", "и", "о", "е"):
        if len(w) > 5 and w.endswith(suffix):
            return w[: -len(suffix)]
    return w


def extract_routes_from_eway_text(text: str) -> list[str]:
    """Повертає список ключів з schedules.json (напр. ['bus_27', 'bus_40'] або ['3', '7'])."""
    low = text.lower()
    found_keys = []

    is_trolley_mention = "тролейбус" in low
    is_bus_mention = "автобус" in low

    for r_key in schedules.keys():
        is_bus = r_key.startswith("bus_")
        num = r_key.replace("bus_", "")

        if not re.search(rf"(?<!\d){re.escape(num)}(?!\d)", low):
            continue

        if is_bus and is_trolley_mention and not is_bus_mention:
            continue
        if (not is_bus) and is_bus_mention and not is_trolley_mention:
            continue

        found_keys.append(r_key)

    return found_keys


def find_detour_stops_from_text(text: str, r_key: str | None = None) -> tuple[list[str], list[str]]:
    """Витягує з тексту посту вулиці/зупинки об'їзду та зіставляє їх із зупинками маршруту у schedules.json."""
    detour_part = text
    m = re.search(
        r"(рух\s+(?:автобусів|тролейбусів|транспорту)\s+організовано.+)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if m:
        detour_part = m.group(1)

    raw_tokens = [
        _normalize_uk_word(w)
        for w in re.findall(r"[А-ЯІЇЄҐа-яіїєґ0-9'-]+", detour_part)
        if len(w) >= 4
    ]
    stop_words = {
        "вулицями", "вулицею", "напрямках", "обох", "рух",
        "автобусів", "тролейбусів", "організовано", "тимчасово",
        "просять", "пасажирів",
    }
    tokens = [t for t in raw_tokens if t not in stop_words and len(t) >= 4]

    target_entries = schedules[r_key] if (r_key and r_key in schedules) else [
        d for dirs in schedules.values() for d in dirs
    ]

    matched_stops = []
    seen_norm = set()
    for d in target_entries:
        for st in d.get("stops", []):
            st_name = st["name"]
            st_low = st_name.lower()
            if any(tok in st_low for tok in tokens):
                norm_key = re.sub(r"[\s.,'\"()-]+", "", st_low)
                if norm_key not in seen_norm:
                    seen_norm.add(norm_key)
                    matched_stops.append(st_name)

    raw_streets = re.findall(
        r"(?:вул\.|вулицями|вулицею|просп\.|пл\.|площею)\s*([А-ЯІЇЄҐ][а-яіїєґА-ЯІЇЄҐ0-9\s,'’\"-]{2,45})",
        detour_part,
    )
    cleaned_streets = []
    seen_streets = set()
    for s in raw_streets:
        st_clean = s.strip(" .,;\n")
        if st_clean and st_clean.lower() not in seen_streets:
            seen_streets.add(st_clean.lower())
            cleaned_streets.append(st_clean)

    return matched_stops[:6], cleaned_streets


def build_route_reroute_message(r_key: str, post_text: str, user_subs_for_route: list[dict]) -> str:
    is_bus = r_key.startswith("bus_")
    route_num = r_key.replace("bus_", "")
    icon = "🚌" if is_bus else "🚎"
    transport_word = "Автобус" if is_bus else "Тролейбус"

    clean_post = _clean_eway_post_text(post_text)
    matched_stops, raw_streets = find_detour_stops_from_text(clean_post, r_key=r_key)

    user_stop_names = []
    directions = schedules.get(r_key, [])
    for sub in user_subs_for_route:
        try:
            st_name = directions[int(sub["dir_id"])]["stops"][int(sub["stop_idx"])]["name"]
            if st_name not in user_stop_names:
                user_stop_names.append(st_name)
        except Exception:
            pass

    lines = [
        "⚠️ **Зміна руху транспорту (EasyWay ІФ)**",
        f"{icon} **{transport_word} №{route_num}** (є у ваших збережених маршрутах)",
    ]
    if user_stop_names:
        lines.append(f"📍 Ваша збережена зупинка: **{', '.join(user_stop_names)}**")

    lines.append(f"\n📢 **Повідомлення каналу:**\n_{clean_post}_")

    if matched_stops:
        stops_bullets = "\n".join(f"• {s}" for s in matched_stops)
        lines.append(f"\n🚏 **Зупинки, через які орієнтовно курсуватиме / які зачіпає зміна:**\n{stops_bullets}")
    elif raw_streets:
        lines.append(f"\n🛣 **Вулиці об'їзду з повідомлення:** {', '.join(raw_streets)}")

    return "\n".join(lines)


def _user_route_key(sub: dict) -> str:
    prefix = sub.get("prefix", "t")
    route_num = str(sub["route"])
    return route_num if prefix == "t" else f"bus_{route_num}"


async def notify_subscribers_about_reroute(r_key: str, post_id: str, post_text: str):
    """Надсилає сповіщення лише тим користувачам, у яких збережено цей маршрут."""
    for user_id, user_subs in list(subscriptions.items()):
        matching_subs = [s for s in user_subs if _user_route_key(s) == r_key]
        if not matching_subs:
            continue

        msg_text = build_route_reroute_message(r_key, post_text, matching_subs)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🗺 DozoR (Наживо)", url="https://city.dozor.tech/ua/iv-frankivsk/city"),
                InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk"),
            ],
            [
                InlineKeyboardButton(text="📣 Відкрити пост у Telegram", url=f"https://t.me/eway_frankivsk/{post_id}"),
            ],
        ])
        try:
            await bot.send_message(
                chat_id=int(user_id),
                text=msg_text,
                reply_markup=kb,
                parse_mode="Markdown",
            )
        except Exception as e:
            logging.error(f"Не вдалося надіслати сповіщення про зміну руху {user_id}: {e}")


def fetch_eway_posts() -> list[tuple[str, str]]:
    """Повертає список (post_id, text) зі сторінки https://t.me/s/eway_frankivsk."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    resp = requests.get(EWAY_CHANNEL_URL, headers=headers, timeout=10)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    posts = []
    for msg_div in soup.select("div.tgme_widget_message[data-post]"):
        data_post = msg_div.get("data-post", "")
        if "/" not in data_post:
            continue
        post_id = data_post.split("/")[-1]
        text_div = msg_div.select_one("div.tgme_widget_message_text")
        if not text_div:
            continue
        text = text_div.get_text("\n", strip=True)
        if text:
            posts.append((post_id, text))
    return posts


async def check_eway_channel(force_latest: bool = False) -> str:
    """Перевіряє нові пости в @eway_frankivsk та розсилає зміни руху підписникам відповідних маршрутів."""
    global eway_state
    try:
        posts = await asyncio.to_thread(fetch_eway_posts)
    except Exception as e:
        logging.error(f"Помилка читання @eway_frankivsk: {e}")
        return f"❌ Не вдалося прочитати канал: {e}"

    if not posts:
        return "⚠️ У каналі не знайдено текстових постів."

    seen_ids = set(str(x) for x in eway_state.get("seen_post_ids", []))
    active_alerts = eway_state.setdefault("active_alerts", {})

    if not seen_ids and not force_latest:
        eway_state["seen_post_ids"] = [pid for pid, _ in posts[-50:]]
        storage.save_eway_state(eway_state)
        return "ℹ️ Ініціалізовано список постів каналу (старі пости не розсилались)."

    candidates = posts[-1:] if force_latest else [(pid, txt) for pid, txt in posts if pid not in seen_ids]
    processed_count = 0

    for pid, txt in candidates:
        seen_ids.add(pid)
        low = txt.lower()
        route_keys = extract_routes_from_eway_text(txt)
        if not route_keys:
            continue

        has_reroute_kw = any(kw in low for kw in REROUTE_KEYWORDS)
        has_context_cue = any(cue in low for cue in ("вул.", "просп.", "маршрут", "рух", "зупин"))
        if not (has_reroute_kw or has_context_cue):
            continue

        is_restored = ("відновлено рух" in low) or ("відновили рух" in low)
        now_iso = datetime.now(KYIV_TZ).isoformat()

        for r_key in route_keys:
            if is_restored:
                active_alerts.pop(r_key, None)
            else:
                active_alerts[r_key] = {
                    "post_id": pid,
                    "text": txt,
                    "updated_at": now_iso,
                }
            await notify_subscribers_about_reroute(r_key, pid, txt)
            processed_count += 1

    eway_state["seen_post_ids"] = list(seen_ids)[-100:]
    storage.save_eway_state(eway_state)
    return f"✅ Перевірку завершено. Розіслано оновлень по маршрутах: {processed_count}."


# Допоміжна функція для пошуку найближчого часу прибуття на зупинку
def get_next_arrival_info(dict_key, dir_id, stop_idx):
    now = datetime.now(KYIV_TZ)
    is_weekend = now.weekday() >= 5
    day_key = "weekends" if is_weekend else "workdays"

    route_data = schedules.get(dict_key, [])
    if not route_data or int(dir_id) >= len(route_data):
        return "Немає даних", "Невідомо"

    direction = route_data[int(dir_id)]
    stops = direction.get("stops", [])
    if int(stop_idx) >= len(stops):
        return "Немає даних", "Невідомо"

    offset = stops[int(stop_idx)]["offset"]
    dep_list = direction.get(day_key, [])

    if not dep_list:
        return "Розклад відсутній", "Невідомо"

    current_minutes = now.hour * 60 + now.minute
    next_arrival_str = None
    diff_minutes = None

    for dep_str in dep_list:
        h, m = map(int, dep_str.split(":"))
        dep_total_min = h * 60 + m
        arr_total_min = dep_total_min + offset

        if arr_total_min >= current_minutes:
            diff_minutes = arr_total_min - current_minutes
            arr_h = (arr_total_min // 60) % 24
            arr_m = arr_total_min % 60
            next_arrival_str = f"{arr_h:02d}:{arr_m:02d}"
            break

    if next_arrival_str is None and dep_list:
        h, m = map(int, dep_list[0].split(":"))
        arr_total_min = h * 60 + m + offset
        arr_h = (arr_total_min // 60) % 24
        arr_m = arr_total_min % 60
        next_arrival_str = f"{arr_h:02d}:{arr_m:02d} (завтра)"
        diff_minutes = (24 * 60 - current_minutes) + arr_total_min

    return next_arrival_str, diff_minutes


# 1. Головна кнопка «Маршрути»
@dp.message(F.text == "🚎 Маршрути")
async def choose_transport_type(message: types.Message, state: FSMContext):
    await state.clear()
    await record_user_activity(message.from_user)

    bot_info = await bot.get_me()
    share_url = f"https://t.me/{bot_info.username}"
    share_text = (
        "🚎 Зручний бот з розкладом тролейбусів та автобусів Івано-Франківська! "
        "Нагадує про прибуття на зупинку та враховує тривоги:"
    )
    tg_share_link = f"https://t.me/share/url?url={quote(share_url)}&text={quote(share_text)}"

    buttons = [
        [
            InlineKeyboardButton(text="🚎 Тролейбуси", callback_data="type:trolley"),
            InlineKeyboardButton(text="🚌 Автобуси", callback_data="type:bus"),
        ],
        [
            InlineKeyboardButton(text="📤 Поділитися ботом", url=tg_share_link),
        ],
    ]
    await message.answer("Оберіть вид транспорту:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("type:"))
async def choose_route_type(callback: types.CallbackQuery):
    t_type = callback.data.split(":")[1]
    buttons = []
    row = []

    if t_type == "trolley":
        route_keys = [k for k in schedules.keys() if not k.startswith("bus_")]
        title = "тролейбуса"
        prefix = "t"
    else:
        route_keys = [k.replace("bus_", "") for k in schedules.keys() if k.startswith("bus_")]
        title = "автобуса"
        prefix = "b"

    for route_num in route_keys:
        icon = "🚎" if t_type == "trolley" else "🚌"
        row.append(InlineKeyboardButton(text=f"{icon} №{route_num}", callback_data=f"route:{prefix}:{route_num}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    await callback.message.edit_text(f"Оберіть номер {title}:",
                                     reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()


@dp.callback_query(F.data.startswith("route:"))
async def choose_direction(callback: types.CallbackQuery):
    _, prefix, route_num = callback.data.split(":")
    dict_key = route_num if prefix == "t" else f"bus_{route_num}"
    directions = schedules.get(dict_key, [])
    icon = "🚎" if prefix == "t" else "🚌"

    buttons = []
    for d in directions:
        clean_name = d["direction"].replace(f"Тролейбус №{route_num}", "").replace(f"Автобус №{route_num}", "").strip()
        buttons.append(
            [InlineKeyboardButton(text=f"➡️ {clean_name}", callback_data=f"dir:{prefix}:{route_num}:{d['dir_id']}")])

    await callback.message.edit_text(
        f"{icon} Маршрут №{route_num}. Оберіть напрямок руху:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("dir:"))
async def choose_stop(callback: types.CallbackQuery):
    _, prefix, route_num, dir_id = callback.data.split(":")
    dict_key = route_num if prefix == "t" else f"bus_{route_num}"
    direction = schedules[dict_key][int(dir_id)]
    stops = direction["stops"]

    buttons = []
    for idx, stop in enumerate(stops):
        buttons.append([
            InlineKeyboardButton(
                text=f"{stop['name']} (+{stop['offset']} хв)",
                callback_data=f"stop:{prefix}:{route_num}:{dir_id}:{idx}",
            )
        ])

    buttons.extend([
        [
            InlineKeyboardButton(text="🗺 DozoR", url="https://city.dozor.tech/ua/iv-frankivsk/city"),
            InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk")
        ],
        [
            InlineKeyboardButton(text="🚨 Мапа тривог", url="https://map.ukrainealarm.com/"),
            InlineKeyboardButton(text="🚨 Alerts.in.ua", url="https://alerts.in.ua/")
        ]
    ])

    await callback.message.edit_text(
        "Оберіть вашу зупинку або перевірте рух на карті:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.message(RemindState.waiting_minutes, F.text & ~F.text.startswith("/"))
async def receive_custom_time(message: types.Message, state: FSMContext):
    text = message.text.strip()

    if not (text.isascii() and text.isdigit()):
        await state.clear()
        raise SkipHandler

    minutes = int(text)
    if not (MIN_REMIND <= minutes <= MAX_REMIND):
        await message.answer(f"❌ Введіть число від {MIN_REMIND} до {MAX_REMIND}.")
        return

    data = await state.get_data()
    await state.clear()
    result = add_subscription(
        str(message.from_user.id),
        data["prefix"], data["route_num"], data["dir_id"], data["stop_idx"], minutes,
    )
    await message.answer(result, parse_mode="Markdown")


@dp.message(F.text & ~F.text.in_(MENU_BUTTONS) & ~F.text.startswith("/"))
async def search_stop_by_text(message: types.Message):
    await record_user_activity(message.from_user)
    query = message.text.strip().lower()
    found = []

    for r_key, directions in schedules.items():
        is_bus = r_key.startswith("bus_")
        route_num = r_key.replace("bus_", "")
        prefix = "b" if is_bus else "t"

        for dir_idx, direction in enumerate(directions):
            for stop_idx, stop in enumerate(direction.get("stops", [])):
                if query in stop["name"].lower():
                    found.append((prefix, route_num, str(dir_idx), stop_idx, stop["name"], direction["direction"]))

    if not found:
        await message.answer(
            "❌ Зупинку не знайдено. Спробуйте ввести іншу назву або скористайтесь кнопкою «🚎 Маршрути».",
            parse_mode="Markdown")
        return

    buttons = []
    for prefix, route_num, dir_id, stop_idx, stop_name, direction_text in found[:10]:
        icon = "🚌" if prefix == "b" else "🚎"
        buttons.append([
            InlineKeyboardButton(
                text=f"{icon} №{route_num} — {stop_name}",
                callback_data=f"stop:{prefix}:{route_num}:{dir_id}:{stop_idx}"
            )
        ])

    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    await message.answer(f"🔍 Знайдено зупинки за запитом «{message.text}»:", reply_markup=kb)


@dp.callback_query(F.data.startswith("stop:"))
async def choose_remind_time(callback: types.CallbackQuery):
    _, prefix, route_num, dir_id, stop_idx = callback.data.split(":")
    buttons = [
        [
            InlineKeyboardButton(text="За 5 хв", callback_data=f"save:{prefix}:{route_num}:{dir_id}:{stop_idx}:5"),
            InlineKeyboardButton(text="За 10 хв", callback_data=f"save:{prefix}:{route_num}:{dir_id}:{stop_idx}:10"),
            InlineKeyboardButton(text="За 15 хв", callback_data=f"save:{prefix}:{route_num}:{dir_id}:{stop_idx}:15"),
        ],
        [
            InlineKeyboardButton(text="✏️ Своє число (1–60)", callback_data=f"custom:{prefix}:{route_num}:{dir_id}:{stop_idx}"),
        ],
    ]
    await callback.message.answer(
        "За скільки хвилин до прибуття на зупинку вас попереджати?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("custom:"))
async def ask_custom_time(callback: types.CallbackQuery, state: FSMContext):
    _, prefix, route_num, dir_id, stop_idx = callback.data.split(":")
    await state.set_state(RemindState.waiting_minutes)
    await state.update_data(prefix=prefix, route_num=route_num, dir_id=dir_id, stop_idx=stop_idx)
    await callback.message.answer(
        f"✏️ Введіть число хвилин від {MIN_REMIND} до {MAX_REMIND} — за скільки попереджати про прибуття:"
    )
    await callback.answer()


def add_subscription(user_id, prefix, route_num, dir_id, stop_idx, remind_before):
    """Зберігає підписку (або оновлює існуючу для тієї ж зупинки) та повертає текст підтвердження."""
    dict_key = route_num if prefix == "t" else f"bus_{route_num}"
    direction = schedules[dict_key][int(dir_id)]
    stop = direction["stops"][int(stop_idx)]

    next_time, diff_min = get_next_arrival_info(dict_key, dir_id, stop_idx)
    time_info_str = f"🕒 Найближчий рейс: о **{next_time}** (через ~{diff_min} хв)" if isinstance(diff_min, int) else f"🕒 Найближчий рейс: {next_time}"

    user_subs = subscriptions.setdefault(user_id, [])
    existing_idx = None
    for idx, item in enumerate(user_subs):
        if (
            str(item.get("prefix", "t")) == str(prefix)
            and str(item.get("route")) == str(route_num)
            and str(item.get("dir_id")) == str(dir_id)
            and int(item.get("stop_idx", -1)) == int(stop_idx)
        ):
            existing_idx = idx
            break

    if existing_idx is not None:
        user_subs[existing_idx]["remind_before"] = int(remind_before)
        user_subs[existing_idx]["active"] = True
    else:
        user_subs.append({
            "prefix": prefix,
            "route": route_num,
            "dir_id": dir_id,
            "stop_idx": int(stop_idx),
            "remind_before": int(remind_before),
            "active": True,
        })
    storage.save_subscriptions(subscriptions)

    icon = "🚎" if prefix == "t" else "🚌"
    return (
        f"✅ **Збережено!**\n"
        f"{icon} Маршрут №{route_num}\n"
        f"📍 Зупинка: **{stop['name']}**\n"
        f"{time_info_str}\n"
        f"⏰ Нагадування: за **{remind_before} хв** (+ буфер на дорогу) до прибуття.\n\n"
        f"Керувати збереженими маршрутами можна у меню «🔔 Мої зупинки»."
    )


@dp.callback_query(F.data.startswith("save:"))
async def save_subscription(callback: types.CallbackQuery):
    _, prefix, route_num, dir_id, stop_idx, remind_before = callback.data.split(":")
    result = add_subscription(str(callback.from_user.id), prefix, route_num, dir_id, stop_idx, remind_before)
    await callback.message.edit_text(result, parse_mode="Markdown")


# --- Перегляд та керування збереженими зупинками (з групуванням за маршрутом) ---
def _format_stop_live_line(sub: dict, index_label: str | None = None) -> str:
    prefix = sub.get("prefix", "t")
    route_num = str(sub["route"])
    dir_id = int(sub["dir_id"])
    stop_idx = int(sub["stop_idx"])

    dict_key = route_num if prefix == "t" else f"bus_{route_num}"
    d = schedules[dict_key][dir_id]
    stop = d["stops"][stop_idx]
    status = "🟢 Увімкнено" if sub.get("active", True) else "⏸ На паузі"

    next_time, diff_min = get_next_arrival_info(dict_key, dir_id, stop_idx)
    live_status = f"прибуде о {next_time} (через {diff_min} хв)" if isinstance(diff_min, int) else f"{next_time}"

    prefix_str = f"{index_label}. " if index_label else "• "
    return (
        f"{prefix_str}📍 **{stop['name']}**\n"
        f"   ⏳ Наступний: **{live_status}**\n"
        f"   Сповіщення: за {sub['remind_before']} хв ({status})\n\n"
    )


def build_subscriptions_view(user_id: str, selected_route_key: str | None = None):
    user_subs = subscriptions.get(user_id, [])
    if not user_subs:
        return "У вас ще немає збережених зупинок. Натисніть «🚎 Маршрути», щоб додати.", None

    grouped_routes: list[tuple[str, list[tuple[int, dict]]]] = []
    route_positions: dict[str, int] = {}

    for real_idx, sub in enumerate(user_subs):
        r_key = _user_route_key(sub)
        if r_key not in route_positions:
            route_positions[r_key] = len(grouped_routes)
            grouped_routes.append((r_key, []))
        grouped_routes[route_positions[r_key]][1].append((real_idx, sub))

    buttons = []

    if selected_route_key is not None:
        matched_group = next(((rk, items) for rk, items in grouped_routes if rk == selected_route_key), None)
        if not matched_group:
            return build_subscriptions_view(user_id, selected_route_key=None)

        r_key, indexed_items = matched_group
        is_bus = r_key.startswith("bus_")
        route_num = r_key.replace("bus_", "")
        icon = "🚌" if is_bus else "🚎"
        transport_word = "Автобус" if is_bus else "Тролейбус"

        text = f"{icon} **{transport_word} №{route_num}** — збережені зупинки ({len(indexed_items)}):\n\n"

        for pos, (real_idx, sub) in enumerate(indexed_items, start=1):
            text += _format_stop_live_line(sub, index_label=str(pos))
            toggle_label = "⏸ Пауза" if sub.get("active", True) else "▶️ Увімкнути"
            short_stop = schedules[r_key][int(sub["dir_id"])]["stops"][int(sub["stop_idx"])]["name"][:18]
            buttons.append([
                InlineKeyboardButton(text=f"{toggle_label} ({short_stop})", callback_data=f"toggle:{real_idx}:{r_key}"),
                InlineKeyboardButton(text=f"🗑 Видалити ({short_stop})", callback_data=f"del:{real_idx}:{r_key}"),
            ])

        buttons.append([
            InlineKeyboardButton(text="⬅️ Усі збережені маршрути", callback_data="fav_back")
        ])
        buttons.extend([
            [
                InlineKeyboardButton(text="🗺 DozoR (Карта)", url="https://city.dozor.tech/ua/iv-frankivsk/city"),
                InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk")
            ],
            [
                InlineKeyboardButton(text="🚨 Мапа тривог", url="https://map.ukrainealarm.com/"),
                InlineKeyboardButton(text="🚨 Alerts.in.ua", url="https://alerts.in.ua/")
            ]
        ])
        return text, InlineKeyboardMarkup(inline_keyboard=buttons)

    text = "Ваші збережені маршрути та зупинки:\n\n"

    any_active = any(sub.get("active", True) for sub in user_subs)
    if any_active:
        buttons.append([InlineKeyboardButton(text="⏸ Вимкнути всі сповіщення", callback_data="toggle:all")])
    else:
        buttons.append([InlineKeyboardButton(text="▶️ Увімкнути всі сповіщення", callback_data="toggle:all")])

    route_row = []
    for route_idx, (r_key, indexed_items) in enumerate(grouped_routes, start=1):
        is_bus = r_key.startswith("bus_")
        route_num = r_key.replace("bus_", "")
        icon = "🚌" if is_bus else "🚎"
        stop_count = len(indexed_items)

        stop_names_preview = []
        active_stops_count = 0
        nearest_lines = []

        for _, sub in indexed_items:
            if sub.get("active", True):
                active_stops_count += 1
            st_name = schedules[r_key][int(sub["dir_id"])]["stops"][int(sub["stop_idx"])]["name"]
            if st_name not in stop_names_preview:
                stop_names_preview.append(st_name)
            next_time, diff_min = get_next_arrival_info(r_key, int(sub["dir_id"]), int(sub["stop_idx"]))
            live_str = f"{next_time} (через {diff_min} хв)" if isinstance(diff_min, int) else f"{next_time}"
            nearest_lines.append(f"   • {st_name}: **{live_str}**")

        count_badge = f" ({stop_count} зуп.)" if stop_count > 1 else ""
        state_badge = "🟢" if active_stops_count > 0 else "⏸"

        text += (
            f"{route_idx}. {icon} **Маршрут №{route_num}**{count_badge} — {state_badge}\n"
            f"{''.join(nearest_lines)}\n\n"
        )

        btn_label = f"{icon} №{route_num} ({stop_count} зуп.)" if stop_count > 1 else f"{icon} №{route_num}"
        route_row.append(InlineKeyboardButton(text=btn_label, callback_data=f"fav_route:{r_key}"))
        if len(route_row) == 2:
            buttons.append(route_row)
            route_row = []

    if route_row:
        buttons.append(route_row)

    buttons.extend([
        [
            InlineKeyboardButton(text="🗺 DozoR (Карта)", url="https://city.dozor.tech/ua/iv-frankivsk/city"),
            InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk")
        ],
        [
            InlineKeyboardButton(text="🚨 Мапа тривог", url="https://map.ukrainealarm.com/"),
            InlineKeyboardButton(text="🚨 Alerts.in.ua", url="https://alerts.in.ua/")
        ]
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def show_subscriptions(
    user_id: str,
    message: types.Message,
    edit: bool = False,
    selected_route_key: str | None = None,
):
    try:
        text, kb = build_subscriptions_view(user_id, selected_route_key=selected_route_key)
        if edit:
            await message.edit_text(text, reply_markup=kb, parse_mode="Markdown")
        else:
            await message.answer(text, reply_markup=kb, parse_mode="Markdown")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logging.error(f"Помилка Telegram у моїх зупинках: {e}")
    except Exception as e:
        logging.error(f"Помилка в моїх зупинках: {e}")
        await message.answer(
            "Сталася помилка при завантаженні вашого списку зупинок. Спробуйте зберегти зупинку заново через «🚎 Маршрути».")


@dp.message(F.text == "🔔 Мої зупинки")
async def my_subscriptions(message: types.Message, state: FSMContext):
    await state.clear()
    await record_user_activity(message.from_user)
    await show_subscriptions(str(message.from_user.id), message)


@dp.callback_query(F.data.startswith("fav_route:"))
async def open_favorite_route(callback: types.CallbackQuery):
    r_key = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    await callback.answer()
    await show_subscriptions(user_id, callback.message, edit=True, selected_route_key=r_key)


@dp.callback_query(F.data == "fav_back")
async def back_to_favorite_routes(callback: types.CallbackQuery):
    user_id = str(callback.from_user.id)
    await callback.answer()
    await show_subscriptions(user_id, callback.message, edit=True, selected_route_key=None)


@dp.callback_query(F.data.startswith("toggle:"))
async def toggle_sub(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    target = parts[1]
    return_route_key = parts[2] if len(parts) > 2 else None
    user_id = str(callback.from_user.id)

    if user_id not in subscriptions or not subscriptions[user_id]:
        await callback.answer("У вас немає збережених зупинок!")
        return

    if target == "all":
        any_active = any(sub.get("active", True) for sub in subscriptions[user_id])
        new_state = not any_active
        for sub in subscriptions[user_id]:
            sub["active"] = new_state
        storage.save_subscriptions(subscriptions)
        await callback.answer("Всі сповіщення увімкнено! 🟢" if new_state else "Всі сповіщення на паузі! ⏸")
    else:
        idx = int(target)
        if idx < len(subscriptions[user_id]):
            curr = subscriptions[user_id][idx].get("active", True)
            subscriptions[user_id][idx]["active"] = not curr
            storage.save_subscriptions(subscriptions)
        await callback.answer("Статус змінено!")

    await show_subscriptions(user_id, callback.message, edit=True, selected_route_key=return_route_key)


@dp.callback_query(F.data.startswith("del:"))
async def delete_sub(callback: types.CallbackQuery):
    parts = callback.data.split(":")
    idx = int(parts[1])
    return_route_key = parts[2] if len(parts) > 2 else None
    user_id = str(callback.from_user.id)

    if user_id in subscriptions and idx < len(subscriptions[user_id]):
        subscriptions[user_id].pop(idx)
        storage.save_subscriptions(subscriptions)

    if return_route_key:
        remaining = [s for s in subscriptions.get(user_id, []) if _user_route_key(s) == return_route_key]
        if not remaining:
            return_route_key = None

    await callback.answer("Видалено!")
    await show_subscriptions(user_id, callback.message, edit=True, selected_route_key=return_route_key)


# --- Фонова перевірка розкладу щохвилини (з урахуванням червоного/жовтого рівнів та відбою) ---
async def check_schedules():
    global last_all_clear_time, last_effective_alarm_state, was_real_alarm
    now = datetime.now(KYIV_TZ)
    can_notify_alarm = is_alarm_notification_allowed(now)

    if manual_alarm_override in ("red", "yellow"):
        alarm_level = manual_alarm_override
    else:
        alarm_level = await asyncio.to_thread(_check_alarm_sync)
        if alarm_level == "red":
            was_real_alarm = True

    last_effective_alarm_state = alarm_level

    alarm_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🚨 Мапа тривог", url="https://map.ukrainealarm.com/"),
            InlineKeyboardButton(text="🚨 Alerts.in.ua", url="https://alerts.in.ua/")
        ]
    ])

    for user_id in list(subscriptions.keys()):
        prev_state = user_alarm_status.get(user_id, "none")
        if prev_state is True:
            prev_state = "red"
        elif prev_state is False:
            prev_state = "none"

        if alarm_level == "red":
            if manual_alarm_override != "red":
                was_real_alarm = True
            if prev_state != "red" and can_notify_alarm:
                user_alarm_status[user_id] = "red"
                try:
                    await bot.send_message(
                        chat_id=int(user_id),
                        text=(
                            "🔴 **Увага! В місті Івано-Франківськ повітряна тривога (червоний рівень небезпеки).**\n"
                            "Нагадування про вихід на зупинку тимчасово призупинено до відбою."
                        ),
                        reply_markup=alarm_kb,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logging.error(f"Не вдалося надіслати сповіщення про червону тривогу {user_id}: {e}")
            continue

        elif alarm_level == "yellow":
            if prev_state != "yellow" and can_notify_alarm:
                user_alarm_status[user_id] = "yellow"
                try:
                    await bot.send_message(
                        chat_id=int(user_id),
                        text=(
                            "🟡 **Увага! Жовтий рівень небезпеки!**\n"
                            "Пройдіть в укриття, але транспорт курсує у звичному режимі, коли жовтий рівень."
                        ),
                        reply_markup=alarm_kb,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logging.error(f"Не вдалося надіслати сповіщення про жовтий рівень {user_id}: {e}")
            # При жовтому рівні не робимо continue — нагадування про транспорт працюють у звичному режимі!

        else:  # alarm_level == "none"
            if prev_state != "none" and can_notify_alarm:
                user_alarm_status[user_id] = "none"
                if prev_state == "red":
                    if was_real_alarm:
                        last_all_clear_time = now
                    try:
                        live_kb = InlineKeyboardMarkup(inline_keyboard=[
                            [
                                InlineKeyboardButton(text="🗺 DozoR (Наживо)",
                                                     url="https://city.dozor.tech/ua/iv-frankivsk/city"),
                                InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk")
                            ]
                        ])
                        await bot.send_message(
                            chat_id=int(user_id),
                            text=(
                                "🟢 **Відбій повітряної тривоги!**\n"
                                "⚠️ Протягом найближчої години транспорт може бути відхилений від графіка "
                                "(згодом рух поступово стабілізується). Рекомендуємо звірятися з онлайн-картою:"
                            ),
                            reply_markup=live_kb,
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logging.error(f"Не вдалося надіслати сповіщення про відбій {user_id}: {e}")
                elif prev_state == "yellow":
                    try:
                        await bot.send_message(
                            chat_id=int(user_id),
                            text="🟢 **Відбій жовтого рівня небезпеки!** Транспорт продовжує курсувати у звичному режимі.",
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logging.error(f"Не вдалося надіслати сповіщення про відбій жовтого рівня {user_id}: {e}")
                else:
                    try:
                        await bot.send_message(
                            chat_id=int(user_id),
                            text="🟢 **Відбій повітряної тривоги!** Сповіщення про зупинки працюють у звичайному режимі.",
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logging.error(f"Не вдалося надіслати сповіщення про відбій {user_id}: {e}")

        if alarm_level == "none" and was_real_alarm:
            was_real_alarm = False

    if alarm_level == "red":
        return

    is_post_alarm = (
        last_all_clear_time is not None
        and (now - last_all_clear_time) < timedelta(hours=1)
    )

    is_weekend = now.weekday() >= 5
    day_key = "weekends" if is_weekend else "workdays"

    for user_id, user_subs in list(subscriptions.items()):
        for sub in list(user_subs):
            if not sub.get("active", True):
                continue

            prefix = sub.get("prefix", "t")
            route_num = str(sub["route"])
            dict_key = route_num if prefix == "t" else f"bus_{route_num}"

            try:
                route_data = schedules.get(dict_key, [])[int(sub["dir_id"])]
                stop_info = route_data["stops"][int(sub["stop_idx"])]
            except (IndexError, KeyError, ValueError, TypeError) as e:
                logging.error(f"Некоректна підписка {user_id}: {sub} ({e})")
                continue
            offset = stop_info["offset"]

            safety_buffer = 2
            remind_before = sub["remind_before"] + safety_buffer

            for dep_str in route_data.get(day_key, []):
                hour, minute = map(int, dep_str.split(":"))
                dep_time = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                arrival_time = dep_time + timedelta(minutes=offset)
                notify_time = arrival_time - timedelta(minutes=remind_before)

                if now.hour == notify_time.hour and now.minute == notify_time.minute:
                    arr_str = arrival_time.strftime("%H:%M")
                    icon = "🚎" if prefix == "t" else "🚌"

                    msg_text = (
                        f"⚠️ **Час виходити на зупинку!**\n"
                        f"{icon} **Маршрут №{route_num}** буде на зупинці **{stop_info['name']}** "
                        f"приблизно о **{arr_str}** (з урахуванням запасу часу на дорогу)."
                    )
                    reply_kb = None

                    if is_post_alarm:
                        msg_text += (
                            "\n\n🚨 *Увага: після недавньої тривоги транспорт може бути відхилений від графіка "
                            "(прибувати раніше або пізніше), але згодом рух поступово стабілізується. "
                            "Перевірте GPS на карті:*"
                        )
                        reply_kb = InlineKeyboardMarkup(inline_keyboard=[
                            [
                                InlineKeyboardButton(text="🗺 DozoR", url="https://city.dozor.tech/ua/iv-frankivsk/city"),
                                InlineKeyboardButton(text="🚍 EasyWay", url="https://www.eway.in.ua/ua/cities/frankivsk")
                            ]
                        ])

                    try:
                        await bot.send_message(
                            chat_id=int(user_id),
                            text=msg_text,
                            reply_markup=reply_kb,
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logging.error(f"Не вдалося надіслати повідомлення {user_id}: {e}")


async def main():
    scheduler = AsyncIOScheduler(timezone=KYIV_TZ)
    scheduler.add_job(check_schedules, "cron", second=5)
    scheduler.add_job(check_eway_channel, "interval", minutes=3)
    scheduler.start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())