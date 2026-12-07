import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from dotenv import load_dotenv

load_dotenv()

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
DB_PATH = os.getenv("DB_PATH", "outcast.sqlite3")
SHOP_URL = os.getenv("SHOP_URL", "https://outcast-shop.dimakadylinskiy.workers.dev/").strip()
SHOP_CHANNEL_URL = os.getenv("SHOP_CHANNEL_URL", "https://t.me/outcastshoop").strip()
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
BRAND = "OUTCAST"
TIERS = [(1, 5), (3, 10), (5, 15), (10, 20)]

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("outcast")


def connect():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            user_id INTEGER PRIMARY KEY,
            full_name TEXT NOT NULL,
            contact TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            discount_override INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            contact TEXT NOT NULL,
            contact_key TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(agent_id) REFERENCES agents(user_id) ON DELETE CASCADE
        );
        """)
        con.commit()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_agent(user_id):
    with connect() as con:
        return con.execute("SELECT * FROM agents WHERE user_id=?", (user_id,)).fetchone()


def client_count(user_id):
    with connect() as con:
        return con.execute("SELECT COUNT(*) FROM clients WHERE agent_id=?", (user_id,)).fetchone()[0]


def earned_discount(count):
    result = 0
    for threshold, percent in TIERS:
        if count >= threshold:
            result = percent
    return result


def current_discount(agent):
    count = client_count(agent["user_id"])
    earned = earned_discount(count)
    if agent["discount_override"] is not None:
        return int(agent["discount_override"])
    return earned


def personal_shop_link(agent_id: int) -> str:
    """Store link tagged with the agent ID. The storefront must read this parameter for automatic attribution."""
    parts = urlsplit(SHOP_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["agent"] = str(agent_id)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def main_menu(is_admin=False):
    rows = [
        [InlineKeyboardButton(text="Мой кабинет", callback_data="cabinet")],
        [InlineKeyboardButton(text="Мои клиенты", callback_data="my_clients"),
         InlineKeyboardButton(text="Моя скидка", callback_data="my_discount")],
        [InlineKeyboardButton(text="Продвигать OUTCAST", callback_data="promotion")],
        [InlineKeyboardButton(text="Магазин", url=SHOP_URL),
         InlineKeyboardButton(text="Telegram-канал", url=SHOP_CHANNEL_URL)],
        [InlineKeyboardButton(text="Правила", callback_data="rules")],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton(text="ADMIN PANEL", callback_data="admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Заявки", callback_data="admin_pending"),
         InlineKeyboardButton(text="Агенты", callback_data="admin_agents")],
        [InlineKeyboardButton(text="Добавить клиента", callback_data="admin_add_client")],
        [InlineKeyboardButton(text="Назад", callback_data="home")]
    ])


class ApplyForm(StatesGroup):
    full_name = State()
    contact = State()


class AddClientForm(StatesGroup):
    agent_id = State()
    customer_name = State()
    contact = State()
    source = State()
    note = State()


class DiscountForm(StatesGroup):
    agent_id = State()
    percent = State()


def is_admin(user_id):
    return user_id in ADMIN_IDS


async def show_home(message: Message, user_id: int):
    agent = get_agent(user_id)
    if agent and agent["status"] == "approved":
        await message.answer(
            f"🖤 <b>OUTCAST AGENT PROGRAM</b>\n\n"
            f"Привет, {agent['full_name']}.\n"
            f"Твой кабинет готов к работе.",
            reply_markup=main_menu(is_admin(user_id))
        )
    elif agent and agent["status"] == "pending":
        await message.answer("Твоя заявка уже отправлена. Ожидай решения администрации.")
    elif agent and agent["status"] == "rejected":
        await message.answer("Твоя заявка пока не одобрена. Если есть вопросы — свяжись с администрацией.")
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть магазин OUTCAST", url=SHOP_URL)],
            [InlineKeyboardButton(text="Telegram-канал", url=SHOP_CHANNEL_URL)],
            [InlineKeyboardButton(text="Стать агентом", callback_data="apply")]
        ])
        await message.answer(
            "🖤 <b>OUTCAST</b>\n"
            "<b>AGENT PROGRAM</b>\n\n"
            "Продвигай именно магазин OUTCAST: делись одеждой и ссылкой на каталог, приводи покупателей и получай скидки.\n\n"
            "Максимальная скидка — <b>20%</b>.",
            reply_markup=kb
        )
        if is_admin(user_id):
            await message.answer("Администраторский доступ:", reply_markup=admin_menu())


async def notify_admins(bot: Bot, text: str, markup=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
        except Exception:
            log.exception("Could not notify admin %s", admin_id)


async def main():
    if not TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в переменных окружения.")
    init_db()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    @dp.message(CommandStart())
    async def start(message: Message):
        await show_home(message, message.from_user.id)

    @dp.message(Command("admin"))
    async def admin_command(message: Message):
        if not is_admin(message.from_user.id):
            return await message.answer("Нет доступа.")
        await message.answer("🖤 <b>OUTCAST ADMIN</b>", reply_markup=admin_menu())

    @dp.callback_query(F.data == "home")
    async def home_cb(call: CallbackQuery):
        await call.answer()
        await show_home(call.message, call.from_user.id)

    @dp.callback_query(F.data == "apply")
    async def apply_cb(call: CallbackQuery, state: FSMContext):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if agent:
            return await call.message.answer("Заявка уже существует.")
        await state.set_state(ApplyForm.full_name)
        await call.message.answer("Как тебя зовут? Напиши имя или имя и фамилию.")

    @dp.message(ApplyForm.full_name)
    async def apply_name(message: Message, state: FSMContext):
        name = message.text.strip()[:100]
        if len(name) < 2:
            return await message.answer("Напиши имя чуть подробнее.")
        await state.update_data(full_name=name)
        await state.set_state(ApplyForm.contact)
        await message.answer("Оставь свой контакт для связи: @username или номер телефона.")

    @dp.message(ApplyForm.contact)
    async def apply_contact(message: Message, state: FSMContext):
        contact = message.text.strip()[:100]
        if len(contact) < 3:
            return await message.answer("Укажи корректный контакт.")
        data = await state.get_data()
        with connect() as con:
            con.execute(
                "INSERT OR REPLACE INTO agents(user_id,full_name,contact,status,created_at) VALUES(?,?,?,?,?)",
                (message.from_user.id, data["full_name"], contact, "pending", now())
            )
            con.commit()
        await state.clear()
        await message.answer("Заявка отправлена. Администрация рассмотрит её и сообщит о решении.")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Одобрить", callback_data=f"approve:{message.from_user.id}"),
            InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{message.from_user.id}")
        ]])
        await notify_admins(
            bot,
            f"🆕 <b>Новая заявка OUTCAST</b>\n\n"
            f"Имя: {data['full_name']}\nКонтакт: {contact}\n"
            f"Telegram ID: <code>{message.from_user.id}</code>",
            kb
        )

    @dp.callback_query(F.data.startswith("approve:"))
    async def approve_agent(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        uid = int(call.data.split(":")[1])
        with connect() as con:
            con.execute("UPDATE agents SET status='approved' WHERE user_id=?", (uid,))
            con.commit()
        await call.answer("Агент одобрен")
        await call.message.edit_reply_markup(reply_markup=None)
        try:
            await bot.send_message(uid, "🖤 Твоя заявка в OUTCAST AGENT PROGRAM одобрена. Добро пожаловать!", reply_markup=main_menu())
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("reject:"))
    async def reject_agent(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        uid = int(call.data.split(":")[1])
        with connect() as con:
            con.execute("UPDATE agents SET status='rejected' WHERE user_id=?", (uid,))
            con.commit()
        await call.answer("Заявка отклонена")
        await call.message.edit_reply_markup(reply_markup=None)
        try:
            await bot.send_message(uid, "К сожалению, заявка в OUTCAST AGENT PROGRAM не одобрена.")
        except Exception:
            pass

    @dp.callback_query(F.data == "cabinet")
    async def cabinet(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return await call.message.answer("Кабинет доступен только одобренным агентам.")
        count = client_count(call.from_user.id)
        discount = current_discount(agent)
        await call.message.answer(
            f"🖤 <b>ТВОЙ КАБИНЕТ</b>\n\n"
            f"Агент: {agent['full_name']}\n"
            f"Приведено клиентов: <b>{count}</b>\n"
            f"Текущая скидка: <b>{discount}%</b>\n\n"
            f"Следующая цель: {next_goal(count)}"
        )

    def next_goal(count):
        for threshold, percent in TIERS:
            if count < threshold:
                return f"{threshold - count} до скидки {percent}%"
        return "Максимальный уровень достигнут"

    @dp.callback_query(F.data == "my_clients")
    async def my_clients(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return
        with connect() as con:
            rows = con.execute(
                "SELECT id,customer_name,source,created_at FROM clients WHERE agent_id=? ORDER BY id DESC LIMIT 30",
                (call.from_user.id,)
            ).fetchall()
        if not rows:
            return await call.message.answer("Пока у тебя нет записанных клиентов.")
        lines = ["<b>ТВОИ КЛИЕНТЫ</b>\n"]
        for r in rows:
            date = r["created_at"][:10]
            lines.append(f"• {r['customer_name']} — {r['source']} ({date})")
        await call.message.answer("\n".join(lines))

    @dp.callback_query(F.data == "my_discount")
    async def my_discount(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return
        count = client_count(call.from_user.id)
        await call.message.answer(
            f"<b>ТВОЯ СКИДКА: {current_discount(agent)}%</b>\n"
            f"Приведено клиентов: {count}\n"
            f"Следующая цель: {next_goal(count)}"
        )

    @dp.callback_query(F.data.in_({"promotion", "my_link"}))
    async def promotion(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return await call.message.answer("Раздел доступен только одобренным агентам.")

        link = personal_shop_link(call.from_user.id)
        share_text = "Посмотри магазин OUTCAST — одежда и вещи бренда: "
        share_url = "https://t.me/share/url?" + urlencode({"url": link, "text": share_text})
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть мой магазин", url=link)],
            [InlineKeyboardButton(text="Поделиться ссылкой", url=share_url)],
            [InlineKeyboardButton(text="Telegram-канал OUTCAST", url=SHOP_CHANNEL_URL)]
        ])
        await call.message.answer(
            "🖤 <b>ПРОДВИГАЙ OUTCAST</b>\n\n"
            "Твоя персональная ссылка на магазин:\n"
            f"<code>{link}</code>\n\n"
            "<b>Как пользоваться:</b>\n"
            "1. Делись этой ссылкой с друзьями и публикуй её там, где рассказываешь об OUTCAST.\n"
            "2. Покупатель должен перейти именно по твоей ссылке.\n"
            "3. После покупки сообщи администрации данные клиента, чтобы покупку проверили и засчитали тебе.\n\n"
            "Можно также вести людей в наш Telegram-канал.\n\n"
            "<i>Важно: ссылка помечает переход твоим ID, но автоматическое подтверждение заказа пока не подключено. До интеграции с оформлением заказа покупки засчитывает администратор вручную.</i>",
            reply_markup=kb
        )

    @dp.callback_query(F.data == "rules")
    async def rules(call: CallbackQuery):
        await call.answer()
        await call.message.answer(
            "<b>ПРАВИЛА OUTCAST AGENT PROGRAM</b>\n\n"
            "1. Агент продвигает магазин и бренд OUTCAST, а не этот бот.\n"
            "2. Скидка зависит от количества подтверждённых клиентов.\n"
            "3. 1 клиент — 5%, 3 — 10%, 5 — 15%, 10 — 20%.\n"
            "4. Новый уровень заменяет предыдущий.\n"
            "5. Клиентов добавляет администрация после подтверждения покупки.\n"
            "6. Один покупатель учитывается только один раз.\n"
            "7. Нельзя добавлять себя или выдуманных покупателей.\n"
            "8. Администрация может исправить ошибочную запись."
        )

    @dp.callback_query(F.data == "admin")
    async def admin_panel(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        await call.message.answer("🖤 <b>OUTCAST ADMIN PANEL</b>", reply_markup=admin_menu())

    @dp.callback_query(F.data == "admin_pending")
    async def pending_list(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        with connect() as con:
            rows = con.execute("SELECT * FROM agents WHERE status='pending' ORDER BY created_at").fetchall()
        if not rows:
            return await call.message.answer("Новых заявок нет.")
        for a in rows:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Одобрить", callback_data=f"approve:{a['user_id']}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{a['user_id']}")
            ]])
            await call.message.answer(
                f"<b>{a['full_name']}</b>\nКонтакт: {a['contact']}\nID: <code>{a['user_id']}</code>",
                reply_markup=kb
            )

    @dp.callback_query(F.data == "admin_agents")
    async def agents_list(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        with connect() as con:
            rows = con.execute("SELECT * FROM agents WHERE status='approved' ORDER BY full_name").fetchall()
        if not rows:
            return await call.message.answer("Пока нет одобренных агентов.")
        for a in rows[:40]:
            count = client_count(a["user_id"])
            discount = current_discount(a)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Добавить клиента", callback_data=f"addto:{a['user_id']}")],
                [InlineKeyboardButton(text="Изменить скидку", callback_data=f"setdiscount:{a['user_id']}")]
            ])
            await call.message.answer(
                f"<b>{a['full_name']}</b>\n"
                f"ID: <code>{a['user_id']}</code>\n"
                f"Клиентов: {count} · Скидка: {discount}%",
                reply_markup=kb
            )

    @dp.callback_query(F.data == "admin_add_client")
    async def add_client_choose(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        await state.set_state(AddClientForm.agent_id)
        with connect() as con:
            rows = con.execute("SELECT user_id,full_name FROM agents WHERE status='approved' ORDER BY full_name").fetchall()
        if not rows:
            await state.clear()
            return await call.message.answer("Сначала одобри хотя бы одного агента.")
        buttons = [[InlineKeyboardButton(text=r["full_name"], callback_data=f"chooseagent:{r['user_id']}")] for r in rows]
        await call.message.answer("Выбери агента:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    @dp.callback_query(F.data.startswith("addto:"))
    async def add_to_agent(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        uid = int(call.data.split(":")[1])
        await state.update_data(agent_id=uid)
        await state.set_state(AddClientForm.customer_name)
        await call.message.answer("Введи имя клиента (например, Алексей или @username).")

    @dp.callback_query(F.data.startswith("chooseagent:"))
    async def choose_agent(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        uid = int(call.data.split(":")[1])
        await state.update_data(agent_id=uid)
        await state.set_state(AddClientForm.customer_name)
        await call.message.answer("Введи имя клиента (например, Алексей или @username).")

    @dp.message(AddClientForm.customer_name)
    async def client_name(message: Message, state: FSMContext):
        name = message.text.strip()[:100]
        if len(name) < 2:
            return await message.answer("Укажи имя клиента.")
        await state.update_data(customer_name=name)
        await state.set_state(AddClientForm.contact)
        await message.answer("Введи уникальный контакт или идентификатор клиента (телефон, @username, Avito ID). Он нужен, чтобы не записать одного покупателя дважды.")

    @dp.message(AddClientForm.contact)
    async def client_contact(message: Message, state: FSMContext):
        contact = message.text.strip()[:120]
        key = "".join(ch.lower() for ch in contact if ch.isalnum())
        if len(key) < 3:
            return await message.answer("Слишком короткий идентификатор. Укажи более точный контакт или ID.")
        await state.update_data(contact=contact, contact_key=key)
        await state.set_state(AddClientForm.source)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Сайт OUTCAST", callback_data="source:Сайт OUTCAST"),
             InlineKeyboardButton(text="Telegram", callback_data="source:Telegram")],
            [InlineKeyboardButton(text="Avito", callback_data="source:Avito"),
             InlineKeyboardButton(text="Другое", callback_data="source:Другое")]
        ])
        await message.answer("Где была покупка?", reply_markup=kb)

    @dp.callback_query(F.data.startswith("source:"))
    async def client_source(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        await state.update_data(source=call.data.split(":", 1)[1])
        await state.set_state(AddClientForm.note)
        await call.message.answer("Комментарий к покупке? Если не нужен, отправь символ -")

    @dp.message(AddClientForm.note)
    async def client_note(message: Message, state: FSMContext):
        data = await state.get_data()
        note = "" if message.text.strip() == "-" else message.text.strip()[:300]
        try:
            with connect() as con:
                con.execute(
                    "INSERT INTO clients(agent_id,customer_name,contact,contact_key,source,note,created_at) VALUES(?,?,?,?,?,?,?)",
                    (data["agent_id"], data["customer_name"], data["contact"], data["contact_key"], data["source"], note, now())
                )
                con.commit()
        except sqlite3.IntegrityError:
            await state.clear()
            return await message.answer("Этот идентификатор уже есть в базе. Возможно, клиент уже записан другому агенту. Проверь список клиентов.")
        await state.clear()
        agent = get_agent(data["agent_id"])
        count = client_count(data["agent_id"])
        discount = current_discount(agent)
        await message.answer(
            f"✅ Клиент добавлен агенту <b>{agent['full_name']}</b>.\n"
            f"Всего клиентов: {count}\nТекущая скидка: {discount}%."
        )
        try:
            await bot.send_message(
                data["agent_id"],
                f"🖤 Тебе засчитан новый клиент!\n"
                f"Теперь у тебя {count} клиентов и скидка {discount}%.\n"
                f"{next_goal(count)}."
            )
        except Exception:
            pass

    @dp.callback_query(F.data.startswith("setdiscount:"))
    async def set_discount_start(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        uid = int(call.data.split(":")[1])
        await state.update_data(agent_id=uid)
        await state.set_state(DiscountForm.percent)
        await call.message.answer("Введи новую скидку числом от 0 до 20. Введи 0, чтобы вернуть автоматическую скидку по количеству клиентов.")

    @dp.message(DiscountForm.percent)
    async def set_discount_finish(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            return await message.answer("Нет доступа.")
        try:
            percent = int(message.text.strip())
            if percent not in (0, 5, 10, 15, 20):
                raise ValueError
        except ValueError:
            return await message.answer("Допустимые значения: 0, 5, 10, 15, 20.")
        data = await state.get_data()
        override = None if percent == 0 else percent
        with connect() as con:
            con.execute("UPDATE agents SET discount_override=? WHERE user_id=?", (override, data["agent_id"]))
            con.commit()
        await state.clear()
        await message.answer("Скидка обновлена.")

    @dp.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Действие отменено.")

    await bot.delete_webhook(drop_pending_updates=True)
    log.info("OUTCAST Agent bot started. Admins: %s", sorted(ADMIN_IDS))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
