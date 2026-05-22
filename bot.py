import asyncio
import json
import logging
import os
import socket
import mimetypes
from typing import Dict, Set, Optional, Callable, Awaitable

import aiohttp
from aiohttp import web

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.exceptions import TelegramRetryAfter

# ===== НАСТРОЙКИ =====
API_TOKEN = "8708432554:AAGZHDCk-7vZvJVjknCus9CJxwEawR8711Y"

# Распределение ролей по ID
ADMIN_ROLES: Dict[int, str] = {
    1110640838: "Владелец",
    5267369683: "Ст. Администратор #2",
    1146908173: "Ст. Администратор #1",
    5268779581: "Мл. Администратор"
}

ADMIN_IDS = list(ADMIN_ROLES.keys())
USER_DATA_FILE = "user_data.json"      # Статусы и информация о пользователях
THREADS_DATA_FILE = "threads_data.json" # Данные о темах админов

# Папка для статических файлов HTTP-сервера
PUBLIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'public')

# Дополнительные MIME-типы
CUSTOM_MIME = {
    '.html': 'text/html',
    '.css': 'text/css',
    '.js': 'text/javascript',
    '.json': 'application/json',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
    '.ico': 'image/x-icon',
    '.svg': 'image/svg+xml',
}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=API_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

class UserSteps(StatesGroup):
    waiting_for_anketa = State()
    registered = State()

# ===== ЗАГРУЗКА / СОХРАНЕНИЕ ДАННЫХ =====
def load_threads_data():
    if os.path.exists(THREADS_DATA_FILE):
        with open(THREADS_DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_threads_data(data):
    with open(THREADS_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_user_data():
    """Загружает данные о пользователях: статус, имя, username, флаг уведомления о блокировке."""
    if os.path.exists(USER_DATA_FILE):
        with open(USER_DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_user_data(data):
    with open(USER_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# Глобальные переменные
storage_data = load_threads_data()
user_data = load_user_data()

# ===== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ДЛЯ РАБОТЫ С ПОЛЬЗОВАТЕЛЯМИ =====
def get_user_info(user_id: int) -> dict:
    """Возвращает словарь с информацией о пользователе."""
    return user_data.get(str(user_id), {})

def set_user_status(user_id: int, status: str, name: str = None, username: str = None):
    """Устанавливает статус пользователя (active, closed, banned) и сохраняет имя/username."""
    uid = str(user_id)
    if uid not in user_data:
        user_data[uid] = {}
    if name:
        user_data[uid]["name"] = name
    if username is not None:
        user_data[uid]["username"] = username
    user_data[uid]["status"] = status
    # При смене статуса сбрасываем флаг уведомления о блокировке, если статус не banned
    if status != "banned":
        user_data[uid]["notified_banned"] = False
    save_user_data(user_data)

def is_user_banned(user_id: int) -> bool:
    return get_user_info(user_id).get("status") == "banned"

def is_user_closed(user_id: int) -> bool:
    return get_user_info(user_id).get("status") == "closed"

def was_notified_banned(user_id: int) -> bool:
    return get_user_info(user_id).get("notified_banned", False)

def set_notified_banned(user_id: int):
    uid = str(user_id)
    if uid in user_data:
        user_data[uid]["notified_banned"] = True
        save_user_data(user_data)

def get_user_link(user_id: int, username: str = None) -> str:
    """Формирует ссылку на чат с пользователем."""
    if username:
        return f"https://t.me/{username}"
    else:
        return f"tg://openmessage?user_id={user_id}"

# ===== УТИЛИТЫ ДЛЯ ПОВТОРНЫХ ПОПЫТОК =====
async def retry_call(
    func: Callable[..., Awaitable],
    *args,
    max_retries: int = 10,
    base_delay: float = 2.0,
    **kwargs
):
    attempt = 0
    while attempt < max_retries:
        try:
            return await func(*args, **kwargs)
        except TelegramRetryAfter as e:
            retry_after = e.retry_after
            logging.warning(f"Flood wait {retry_after} секунд для {func.__name__}")
            await asyncio.sleep(retry_after)
            attempt += 1
        except Exception as e:
            logging.error(f"Ошибка при вызове {func.__name__}: {e}")
            if attempt + 1 >= max_retries:
                raise
            delay = base_delay * (2 ** attempt)
            logging.info(f"Повтор через {delay} секунд (попытка {attempt+1}/{max_retries})")
            await asyncio.sleep(delay)
            attempt += 1
    raise RuntimeError(f"Не удалось выполнить {func.__name__} после {max_retries} попыток")

async def safe_send_message(chat_id: int, text: str, **kwargs) -> Optional[types.Message]:
    try:
        return await retry_call(bot.send_message, chat_id, text, **kwargs)
    except Exception as e:
        logging.error(f"Не удалось отправить сообщение в {chat_id}: {e}")
        return None

async def safe_copy_message(
    target_chat_id: int,
    from_chat_id: int,
    message_id: int,
    **kwargs
) -> Optional[types.Message]:
    try:
        return await retry_call(
            bot.copy_message, target_chat_id, from_chat_id, message_id, **kwargs
        )
    except Exception as e:
        logging.error(f"Не удалось скопировать сообщение в {target_chat_id}: {e}")
        return None

async def safe_create_forum_topic(chat_id: int, name: str) -> Optional[types.ForumTopic]:
    try:
        return await retry_call(bot.create_forum_topic, chat_id, name)
    except Exception as e:
        logging.error(f"Не удалось создать тему '{name}' в {chat_id}: {e}")
        return None

async def safe_delete_forum_topic(chat_id: int, thread_id: int) -> bool:
    try:
        await retry_call(bot.delete_forum_topic, chat_id, thread_id)
        return True
    except Exception as e:
        logging.error(f"Не удалось удалить тему {thread_id} в {chat_id}: {e}")
        return False

# ===== ФУНКЦИИ ТЕМ АДМИНИСТРАТОРОВ =====
async def get_admin_setup(admin_id: int):
    admin_id_str = str(admin_id)
    if admin_id_str not in storage_data:
        storage_data[admin_id_str] = {"main": None, "archive": None, "threads": {}}

    setup = storage_data[admin_id_str]

    if not setup.get("main"):
        topic = await safe_create_forum_topic(admin_id, "💬 Общий чат")
        if topic:
            setup["main"] = topic.message_thread_id
            await safe_send_message(
                admin_id,
                "📌 Тема 'Общий чат' создана.",
                message_thread_id=topic.message_thread_id
            )

    if not setup.get("archive"):
        topic = await safe_create_forum_topic(admin_id, "📁 АРХИВЫ")
        if topic:
            setup["archive"] = topic.message_thread_id
            await safe_send_message(
                admin_id,
                "🗂️ Тема 'АРХИВЫ' создана.",
                message_thread_id=topic.message_thread_id
            )

    save_threads_data(storage_data)
    return setup

async def create_user_topic(user_id: int, user_name: str, is_reopen: bool = False):
    """Создаёт тему для пользователя у всех админов."""
    topic_name = f"👤 {user_name}" + (" (повторно)" if is_reopen else "")
    for admin_id in ADMIN_IDS:
        setup = await get_admin_setup(admin_id)
        # Проверяем, нет ли уже темы для этого пользователя
        existing = next((tid for tid, uid in setup["threads"].items() if uid == user_id), None)
        if existing:
            continue
        topic = await safe_create_forum_topic(admin_id, topic_name)
        if topic:
            tid = str(topic.message_thread_id)
            setup["threads"][tid] = user_id
            if is_reopen:
                await safe_send_message(
                    admin_id,
                    f"🔄 Пользователь {user_name} повторно открыл чат",
                    message_thread_id=topic.message_thread_id
                )
    save_threads_data(storage_data)

async def remove_user_topic(user_id: int):
    """Удаляет темы пользователя у всех админов."""
    for admin_id in ADMIN_IDS:
        admin_id_str = str(admin_id)
        setup = storage_data.get(admin_id_str, {})
        thread_id = next(
            (tid for tid, uid in setup.get("threads", {}).items() if uid == user_id),
            None
        )
        if thread_id:
            await safe_delete_forum_topic(admin_id, int(thread_id))
            if thread_id in setup["threads"]:
                del setup["threads"][thread_id]
    save_threads_data(storage_data)

# ===== ОТПРАВКА АНКЕТЫ =====
async def send_anketa_to_admin(
    admin_id: int,
    user_id: int,
    user_name: str,
    message: types.Message
):
    while True:
        try:
            setup = storage_data.get(str(admin_id), {})
            thread_id = next(
                (int(tid) for tid, uid in setup.get("threads", {}).items() if uid == user_id),
                None
            )
            if not thread_id:
                logging.warning(f"Нет темы для пользователя {user_id} у админа {admin_id}")
                break

            await safe_copy_message(
                admin_id,
                message.chat.id,
                message.message_id,
                message_thread_id=thread_id
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="🔒 Закрыть тему", callback_data=f"close_{user_id}"),
                    InlineKeyboardButton(text="🚫 Заблокировать", callback_data=f"ban_{user_id}")
                ]
            ])
            await safe_send_message(
                admin_id,
                "Анкета получена!",
                message_thread_id=thread_id,
                reply_markup=kb
            )
            logging.info(f"Анкета для {user_id} успешно отправлена админу {admin_id}")
            break
        except Exception as e:
            logging.error(f"Ошибка отправки анкеты админу {admin_id}: {e}")
            await asyncio.sleep(5)

async def send_anketa_to_all_admins(user_id: int, user_name: str, message: types.Message):
    tasks = [asyncio.create_task(send_anketa_to_admin(admin_id, user_id, user_name, message))
             for admin_id in ADMIN_IDS]
    await asyncio.gather(*tasks, return_exceptions=True)

# ===== ОБРАБОТКА КОМАНД ПОЛЬЗОВАТЕЛЕЙ =====
@dp.message(Command("start"), F.chat.id.func(lambda id: id not in ADMIN_IDS))
async def cmd_start(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    user_status = get_user_info(user_id).get("status")

    if user_status == "banned":
        if not was_notified_banned(user_id):
            await message.answer("Чат закрыт")
            set_notified_banned(user_id)
        return
    elif user_status == "active" or user_id in [int(uid) for uid, data in user_data.items() if data.get("status") == "active"]:
        await message.answer("Вы уже отправили анкету")
        return
    # Если статус не установлен или closed, начинаем анкетирование заново
    await message.answer(
        "Отправьте, пожалуйста, свою анкету такого формата\n"
        "1. Имя/Псевдоним\n2. Возраст (14+)\n3. Ник Roblox\n4. Юзернейм TG\n"
        "5. LVL Evade (50+)\n6. Фото скина\n7. Ваши умения\nДоп. вопросы (с помощью них шанс того, что вас примут, повышается)\n8. Почему вы решили выбрать именно наш клан?\n9. Немного информации о себе"
    )
    await state.set_state(UserSteps.waiting_for_anketa)

@dp.message(UserSteps.waiting_for_anketa)
async def process_anketa(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    user_name = message.from_user.full_name
    username = message.from_user.username

    # Сохраняем информацию о пользователе
    set_user_status(user_id, "active", name=user_name, username=username)

    # Создаём темы (если они уже были закрыты, пересоздаём)
    await remove_user_topic(user_id)  # на всякий случай удаляем старые темы
    await create_user_topic(user_id, user_name, is_reopen=False)

    # Отправляем анкету
    await send_anketa_to_all_admins(user_id, user_name, message)

    await message.answer("Анкета отправлена на рассмотрение администраторам!")
    await state.set_state(UserSteps.registered)

@dp.message(UserSteps.registered, F.chat.id.func(lambda id: id not in ADMIN_IDS))
async def user_to_admin(message: types.Message):
    user_id = message.from_user.id
    user_status = get_user_info(user_id).get("status")

    # Если заблокирован
    if user_status == "banned":
        if not was_notified_banned(user_id):
            await message.answer("Чат закрыт")
            set_notified_banned(user_id)
        return

    # Если закрыт (closed), пересоздаём темы и отправляем сообщение
    if user_status == "closed":
        # Переводим в активный статус
        set_user_status(user_id, "active", name=message.from_user.full_name, username=message.from_user.username)
        await remove_user_topic(user_id)
        await create_user_topic(user_id, message.from_user.full_name, is_reopen=True)
        # После пересоздания темы, пересылаем текущее сообщение
        # (продолжаем ниже)

    # Теперь отправляем сообщение админам
    for admin_id in ADMIN_IDS:
        setup = storage_data.get(str(admin_id), {})
        thread_id = next(
            (int(tid) for tid, uid in setup.get("threads", {}).items() if uid == user_id),
            None
        )
        if thread_id:
            await safe_copy_message(
                admin_id, message.chat.id, message.message_id,
                message_thread_id=thread_id
            )

# ===== ОБРАБОТКА ДЕЙСТВИЙ АДМИНОВ =====
@dp.callback_query(F.data.startswith("close_"))
async def handle_close_topic(callback: types.CallbackQuery):
    user_id = int(callback.data.split("_")[1])
    admin_id_clicker = callback.from_user.id
    role = ADMIN_ROLES.get(admin_id_clicker, "Администратор")
    admin_name = callback.from_user.full_name

    # Получаем данные пользователя
    user_info = get_user_info(user_id)
    user_name = user_info.get("name", "Неизвестно")
    username = user_info.get("username", "")
    user_link = get_user_link(user_id, username)

    # Изменяем статус на closed (НЕ блокировка)
    set_user_status(user_id, "closed")

    # Удаляем темы у админов
    await remove_user_topic(user_id)

    # Отправляем отчёт в архив каждому админу
    for admin_id in ADMIN_IDS:
        setup = storage_data.get(str(admin_id), {})
        archive_tid = setup.get("archive")
        if archive_tid:
            report = (
                f"🗑 <b>Тема закрыта (без блокировки)</b>\n"
                f"👤 Пользователь: {user_name}\n"
                f"🆔 ID: <code>{user_id}</code>\n"
                f"🔗 Ссылка: {user_link}\n"
                f"⚙️ Закрыл: {role} {admin_name}"
            )
            await safe_send_message(
                admin_id,
                report,
                message_thread_id=archive_tid,
                parse_mode="HTML"
            )

    await callback.answer("Тема закрыта (пользователь не заблокирован)")

@dp.callback_query(F.data.startswith("ban_"))
async def handle_ban_user(callback: types.CallbackQuery):
    user_id = int(callback.data.split("_")[1])
    admin_id_clicker = callback.from_user.id
    role = ADMIN_ROLES.get(admin_id_clicker, "Администратор")
    admin_name = callback.from_user.full_name

    # Получаем данные пользователя
    user_info = get_user_info(user_id)
    user_name = user_info.get("name", "Неизвестно")
    username = user_info.get("username", "")
    user_link = get_user_link(user_id, username)

    # Устанавливаем статус banned и сбрасываем флаг уведомления
    set_user_status(user_id, "banned")

    # Удаляем темы у админов
    await remove_user_topic(user_id)

    # Отправляем уведомление пользователю (один раз)
    await safe_send_message(user_id, "Чат закрыт")
    set_notified_banned(user_id)  # помечаем, что уведомление отправлено

    # Отправляем отчёт в архив каждому админу
    for admin_id in ADMIN_IDS:
        setup = storage_data.get(str(admin_id), {})
        archive_tid = setup.get("archive")
        if archive_tid:
            report = (
                f"🚫 <b>Пользователь заблокирован</b>\n"
                f"👤 Пользователь: {user_name}\n"
                f"🆔 ID: <code>{user_id}</code>\n"
                f"🔗 Ссылка: {user_link}\n"
                f"⚙️ Заблокировал: {role} {admin_name}"
            )
            await safe_send_message(
                admin_id,
                report,
                message_thread_id=archive_tid,
                parse_mode="HTML"
            )

    await callback.answer("Пользователь заблокирован")

# ===== ОБРАБОТКА СООБЩЕНИЙ АДМИНИСТРАТОРОВ =====
@dp.message(F.chat.id.in_(ADMIN_IDS))
async def admin_messages_handler(message: types.Message):
    admin_id = message.from_user.id
    admin_id_str = str(admin_id)
    thread_id = message.message_thread_id

    if not thread_id:
        return

    setup = storage_data.get(admin_id_str, {})
    role = ADMIN_ROLES.get(admin_id, "Администратор")
    admin_name = message.from_user.full_name

    # 1. Сообщение в теме пользователя
    user_id = setup.get("threads", {}).get(str(thread_id))
    if user_id:
        # Проверяем статус пользователя (возможно, его заблокировали во время диалога)
        if is_user_banned(user_id):
            await message.answer("Этот пользователь заблокирован, отвечать нельзя")
            return

        prefix = f"<b>{role}:</b>"
        # Пересылаем другим админам
        for other_id in ADMIN_IDS:
            if other_id == admin_id:
                continue
            other_setup = storage_data.get(str(other_id), {})
            other_thread_id = next(
                (int(tid) for tid, uid in other_setup.get("threads", {}).items() if uid == user_id),
                None
            )
            if other_thread_id:
                if message.text:
                    await safe_send_message(
                        other_id, f"{prefix}\n{message.text}",
                        message_thread_id=other_thread_id, parse_mode="HTML"
                    )
                else:
                    await safe_send_message(
                        other_id, prefix,
                        message_thread_id=other_thread_id, parse_mode="HTML"
                    )
                    await safe_copy_message(
                        other_id, message.chat.id, message.message_id,
                        message_thread_id=other_thread_id
                    )

        # Отправляем пользователю
        if message.text:
            await safe_send_message(user_id, f"{prefix}\n{message.text}", parse_mode="HTML")
        else:
            await safe_send_message(user_id, prefix, parse_mode="HTML")
            await safe_copy_message(user_id, message.chat.id, message.message_id)
        return

    # 2. Сообщение в "Общем чате"
    if thread_id == setup.get("main"):
        for other_id in ADMIN_IDS:
            if other_id == admin_id:
                continue
            other_setup = storage_data.get(str(other_id), {})
            other_main = other_setup.get("main")
            if not other_main:
                continue
            header = f"💬 <b>{admin_name}:</b>"
            if message.text:
                await safe_send_message(
                    other_id, f"{header}\n{message.text}",
                    message_thread_id=other_main, parse_mode="HTML"
                )
            else:
                await safe_send_message(
                    other_id, header,
                    message_thread_id=other_main, parse_mode="HTML"
                )
                await safe_copy_message(
                    other_id, message.chat.id, message.message_id,
                    message_thread_id=other_main
                )
        return

    # 3. Игнорируем сообщения в архиве или неизвестных темах

# ===== HTTP-СЕРВЕР =====
async def handle_static(request):
    """Отдаёт статические файлы из папки public"""
    rel_path = request.match_info.get('tail', '')
    if not rel_path or rel_path == '/':
        rel_path = 'index.html'

    public_dir = os.path.abspath(PUBLIC_DIR)
    file_path = os.path.abspath(os.path.join(public_dir, rel_path))

    if not file_path.startswith(public_dir + os.sep) and file_path != public_dir:
        return web.Response(status=403, text='Forbidden')

    if not os.path.isfile(file_path):
        return web.Response(status=404, text='File not found')

    ext = os.path.splitext(file_path)[1].lower()
    content_type = CUSTOM_MIME.get(ext) or mimetypes.guess_type(file_path)[0] or 'application/octet-stream'

    return web.FileResponse(file_path, headers={'Content-Type': content_type})

async def handle_health(request):
    return web.json_response({'status': 'ok', 'timestamp': datetime.now().isoformat()})

async def start_http_server():
    os.makedirs(PUBLIC_DIR, exist_ok=True)

    app = web.Application()
    app.router.add_get('/health', handle_health)
    app.router.add_get('/{tail:.*}', handle_static)

    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, '0.0.0.0', 3000)
        await site.start()

        hostname = socket.gethostname()
        local_ip = socket.gethostbyname(hostname)

        logging.info(f"✅ HTTP сервер запущен на http://0.0.0.0:3000")
        logging.info(f"   Статические файлы из папки: {PUBLIC_DIR}")
        logging.info(f"   Локальный IP: {local_ip}")

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get('https://api.ipify.org', timeout=5) as resp:
                    public_ip = await resp.text()
                    logging.info(f"   Внешний IP: {public_ip}")
        except Exception:
            logging.warning("   Внешний IP определить не удалось")

    except Exception as e:
        logging.error(f"Ошибка запуска HTTP-сервера: {e}")
        return

    try:
        await asyncio.Future()
    except asyncio.CancelledError:
        await runner.cleanup()
        raise

# ===== ЗАПУСК =====
async def main():
    # Инициализируем служебные темы для всех администраторов
    for admin_id in ADMIN_IDS:
        await get_admin_setup(admin_id)

    await bot.delete_webhook(drop_pending_updates=True)

    # Запускаем HTTP-сервер параллельно с ботом
    await asyncio.gather(
        dp.start_polling(bot),
        start_http_server(),
        return_exceptions=True
    )

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass