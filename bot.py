import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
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
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton


TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
# Храним SQLite в постоянной папке Bothost, чтобы данные не пропадали при пересборке.
_default_data_dir = "/app/data" if Path("/app").is_dir() else "data"
DATA_DIR = Path(os.getenv("DATA_DIR", _default_data_dir).strip() or _default_data_dir)
_configured_db_path = os.getenv("DB_PATH", "").strip()
if _configured_db_path:
    _configured_db = Path(_configured_db_path)
    # Старый путь /app/outcast.sqlite3 был непостоянным — перенаправляем его в DATA_DIR.
    if _configured_db.as_posix() == "/app/outcast.sqlite3":
        DB_PATH = str(DATA_DIR / "outcast.sqlite3")
    # Относительный DB_PATH тоже помещаем в постоянную DATA_DIR.
    elif _configured_db.is_absolute():
        DB_PATH = str(_configured_db)
    else:
        DB_PATH = str(DATA_DIR / _configured_db.name)
else:
    DB_PATH = str(DATA_DIR / "outcast.sqlite3")
SHOP_URL = os.getenv(
    "SHOP_URL", "https://outcast-shop.dimakadylinskiy.workers.dev/"
).strip()
SHOP_CHANNEL_URL = os.getenv("SHOP_CHANNEL_URL", "https://t.me/outcastshoop").strip()
CURRENCY_SYMBOL = os.getenv("CURRENCY_SYMBOL", "₽").strip()

Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
BRAND = "OUTCAST"
# Уровень личной скидки агента зависит от количества уникальных приведённых покупателей.
TIERS = [(1, 5), (3, 10), (5, 15), (10, 20)]
# Комиссия агента за каждую подтверждённую продажу — фиксированные 20% от суммы заказа.
COMMISSION_PERCENT = 20

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("outcast")


def connect():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def migrate_legacy_database():
    """Один раз переносит старую базу из /app в постоянную папку, если она ещё там есть."""
    legacy_path = Path("/app/outcast.sqlite3")
    target_path = Path(DB_PATH)
    if target_path.exists() or not legacy_path.is_file():
        return
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(legacy_path)) as source, sqlite3.connect(str(target_path)) as destination:
            source.backup(destination)
        log.info("Migrated legacy database from %s to %s", legacy_path, target_path)
    except Exception:
        log.exception("Could not migrate legacy database from %s", legacy_path)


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

        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL,
            client_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
            commission_cents INTEGER NOT NULL CHECK(commission_cents >= 0),
            source TEXT NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            paid_at TEXT,
            FOREIGN KEY(agent_id) REFERENCES agents(user_id) ON DELETE CASCADE,
            FOREIGN KEY(client_id) REFERENCES clients(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_sales_agent ON sales(agent_id);
        CREATE INDEX IF NOT EXISTS idx_sales_unpaid ON sales(agent_id, paid_at);
        """)
        con.commit()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_agent(user_id):
    with connect() as con:
        return con.execute("SELECT * FROM agents WHERE user_id=?", (user_id,)).fetchone()


def client_count(user_id):
    with connect() as con:
        return con.execute(
            "SELECT COUNT(*) FROM clients WHERE agent_id=?", (user_id,)
        ).fetchone()[0]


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


def next_goal(count):
    for threshold, percent in TIERS:
        if count < threshold:
            return f"Ещё {threshold - count} до личной скидки {percent}%"
    return "Максимальная личная скидка 20% достигнута"


def commission_totals(user_id):
    with connect() as con:
        row = con.execute("""
            SELECT
                COUNT(*) AS sales_count,
                COALESCE(SUM(amount_cents), 0) AS sales_amount,
                COALESCE(SUM(commission_cents), 0) AS earned,
                COALESCE(SUM(CASE WHEN paid_at IS NOT NULL THEN commission_cents ELSE 0 END), 0) AS paid,
                COALESCE(SUM(CASE WHEN paid_at IS NULL THEN commission_cents ELSE 0 END), 0) AS unpaid
            FROM sales
            WHERE agent_id=?
        """, (user_id,)).fetchone()
    return dict(row)


def money(cents):
    value = f"{Decimal(cents) / Decimal(100):,.2f}"
    value = value.replace(",", " ").replace(".", ",")
    return f"{value} {CURRENCY_SYMBOL}".strip()


def parse_amount(raw_text):
    """Return order amount in cents. Accepts 1250, 1 250,50 or 1250.50."""
    cleaned = (raw_text or "").strip().replace("\u00a0", "").replace(" ", "")
    cleaned = cleaned.replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", cleaned):
        raise ValueError("Некорректная сумма")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError("Некорректная сумма") from exc
    if amount <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    return cents


def commission_for(amount_cents):
    return int(
        (Decimal(amount_cents) * Decimal(COMMISSION_PERCENT) / Decimal(100))
        .quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def personal_shop_link(agent_id: int) -> str:
    """Ссылка с ID агента. Для автоатрибуции сайт должен читать параметр agent."""
    parts = urlsplit(SHOP_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["agent"] = str(agent_id)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def main_menu(is_admin=False):
    rows = [
        [InlineKeyboardButton(text="Мой кабинет", callback_data="cabinet")],
        [InlineKeyboardButton(text="Мои клиенты", callback_data="my_clients"),
         InlineKeyboardButton(text="Моя скидка", callback_data="my_discount")],
        [InlineKeyboardButton(text="Моя комиссия", callback_data="my_commission")],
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
        [InlineKeyboardButton(text="Записать продажу", callback_data="admin_add_client")],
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
    amount = State()


class DiscountForm(StatesGroup):
    agent_id = State()
    percent = State()


def is_admin(user_id):
    return user_id in ADMIN_IDS


async def show_home(message: Message, user_id: int):
    agent = get_agent(user_id)

    # Администратор всегда получает доступ к меню и ADMIN PANEL,
    # даже если его личная заявка агента отклонена или ещё не одобрена.
    if is_admin(user_id):
        name = agent["full_name"] if agent else "Администратор"
        status = agent["status"] if agent else "не зарегистрирован как агент"
        extra = (
            "\nДля одобрения собственного агентского аккаунта отправь /approve_me."
            if status != "approved" else ""
        )
        await message.answer(
            f"🖤 <b>OUTCAST AGENT PROGRAM</b>\n\n"
            f"Привет, {name}.\n"
            f"Администраторский доступ активен.\n"
            f"Статус агентского аккаунта: <b>{status}</b>."
            f"{extra}",
            reply_markup=main_menu(is_admin=True)
        )
        return

    if agent and agent["status"] == "approved":
        await message.answer(
            f"🖤 <b>OUTCAST AGENT PROGRAM</b>\n\n"
            f"Привет, {agent['full_name']}.\n"
            f"Твой кабинет готов к работе.\n\n"
            f"За каждую подтверждённую продажу тебе начисляется <b>{COMMISSION_PERCENT}%</b> от суммы заказа.",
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
            "Продвигай магазин OUTCAST, делись одеждой и приводи покупателей.\n\n"
            f"За каждую подтверждённую продажу агент получает <b>{COMMISSION_PERCENT}%</b> от суммы заказа.\n"
            "Дополнительно растёт личная скидка агента — в зависимости от числа приведённых покупателей.",
            reply_markup=kb
        )


async def notify_admins(bot: Bot, text: str, markup=None):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
        except Exception:
            log.exception("Could not notify admin %s", admin_id)


async def main():
    if not TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в переменных окружения.")
    migrate_legacy_database()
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

    @dp.message(Command("approve_me"))
    async def approve_me_command(message: Message):
        uid = message.from_user.id
        if not is_admin(uid):
            return await message.answer("Нет доступа.")

        # Команда доступна только ID из ADMIN_IDS. Создаёт/одобряет
        # агентскую запись администратора, не затрагивая клиентов и продажи.
        existing = get_agent(uid)
        full_name = (existing["full_name"] if existing else (message.from_user.full_name or "Администратор"))[:100]
        contact = (existing["contact"] if existing else (f"@{message.from_user.username}" if message.from_user.username else str(uid)))[:100]
        with connect() as con:
            con.execute("""
                INSERT INTO agents(user_id, full_name, contact, status, created_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET status='approved'
            """, (uid, full_name, contact, "approved", now()))
            con.commit()

        await message.answer("✅ Твой агентский аккаунт одобрен. Администраторские права сохранены.")
        await show_home(message, uid)

    @dp.callback_query(F.data == "home")
    async def home_cb(call: CallbackQuery):
        await call.answer()
        await show_home(call.message, call.from_user.id)

    @dp.callback_query(F.data == "apply")
    async def apply_cb(call: CallbackQuery, state: FSMContext):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if agent and agent["status"] == "approved":
            return await call.message.answer("Ты уже одобренный агент OUTCAST.")
        if agent and agent["status"] == "pending":
            return await call.message.answer("Твоя заявка уже отправлена. Ожидай решения администрации.")
        # Отклонённую заявку можно подать повторно; UPSERT ниже обновит запись без удаления истории.
        await state.set_state(ApplyForm.full_name)
        await call.message.answer("Как тебя зовут? Напиши имя или имя и фамилию.")

    @dp.message(ApplyForm.full_name)
    async def apply_name(message: Message, state: FSMContext):
        name = (message.text or "").strip()[:100]
        if len(name) < 2:
            return await message.answer("Напиши имя чуть подробнее.")
        await state.update_data(full_name=name)
        await state.set_state(ApplyForm.contact)
        await message.answer("Оставь свой контакт для связи: @username или номер телефона.")

    @dp.message(ApplyForm.contact)
    async def apply_contact(message: Message, state: FSMContext):
        contact = (message.text or "").strip()[:100]
        if len(contact) < 3:
            return await message.answer("Укажи корректный контакт.")
        data = await state.get_data()
        # UPSERT вместо INSERT OR REPLACE: не удаляем старую запись агента с его клиентами/продажами.
        with connect() as con:
            con.execute("""
                INSERT INTO agents(user_id,full_name,contact,status,created_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    full_name=excluded.full_name,
                    contact=excluded.contact,
                    status='pending'
            """, (message.from_user.id, data["full_name"], contact, "pending", now()))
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
            await bot.send_message(
                uid,
                "🖤 Твоя заявка в OUTCAST AGENT PROGRAM одобрена. Добро пожаловать!\n"
                f"За каждую подтверждённую продажу начисляется {COMMISSION_PERCENT}% от суммы заказа.",
                reply_markup=main_menu()
            )
        except Exception:
            log.exception("Could not notify approved agent %s", uid)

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
        totals = commission_totals(call.from_user.id)
        await call.message.answer(
            f"🖤 <b>ТВОЙ КАБИНЕТ</b>\n\n"
            f"Агент: {agent['full_name']}\n"
            f"Приведено уникальных покупателей: <b>{count}</b>\n"
            f"Твоя личная скидка: <b>{discount}%</b>\n"
            f"Подтверждённых продаж: <b>{totals['sales_count']}</b>\n"
            f"Начислено комиссии: <b>{money(totals['earned'])}</b>\n"
            f"Ожидает выплаты: <b>{money(totals['unpaid'])}</b>\n\n"
            f"{next_goal(count)}"
        )

    @dp.callback_query(F.data == "my_clients")
    async def my_clients(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return
        with connect() as con:
            rows = con.execute("""
                SELECT c.customer_name, c.source, c.created_at,
                       COUNT(s.id) AS sales_count,
                       COALESCE(SUM(s.amount_cents), 0) AS sales_amount
                FROM clients c
                LEFT JOIN sales s ON s.client_id=c.id
                WHERE c.agent_id=?
                GROUP BY c.id
                ORDER BY c.id DESC
                LIMIT 30
            """, (call.from_user.id,)).fetchall()
        if not rows:
            return await call.message.answer("Пока у тебя нет записанных покупателей.")
        lines = ["<b>ТВОИ ПОКУПАТЕЛИ</b>\n"]
        for row in rows:
            date = row["created_at"][:10]
            lines.append(
                f"• {row['customer_name']} — {row['source']} ({date})\n"
                f"  Продаж: {row['sales_count']} · Сумма: {money(row['sales_amount'])}"
            )
        await call.message.answer("\n".join(lines))

    @dp.callback_query(F.data == "my_discount")
    async def my_discount(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return
        count = client_count(call.from_user.id)
        await call.message.answer(
            f"<b>ТВОЯ ЛИЧНАЯ СКИДКА: {current_discount(agent)}%</b>\n"
            f"Приведено уникальных покупателей: {count}\n"
            f"{next_goal(count)}\n\n"
            "Эта скидка повышается за новых подтверждённых покупателей.\n"
            f"Комиссия за каждую продажу считается отдельно — {COMMISSION_PERCENT}% от суммы заказа."
        )

    @dp.callback_query(F.data == "my_commission")
    async def my_commission(call: CallbackQuery):
        await call.answer()
        agent = get_agent(call.from_user.id)
        if not agent or agent["status"] != "approved":
            return
        totals = commission_totals(call.from_user.id)
        with connect() as con:
            rows = con.execute("""
                SELECT s.amount_cents, s.commission_cents, s.created_at, s.paid_at,
                       c.customer_name
                FROM sales s
                JOIN clients c ON c.id=s.client_id
                WHERE s.agent_id=?
                ORDER BY s.id DESC
                LIMIT 10
            """, (call.from_user.id,)).fetchall()
        lines = [
            "🖤 <b>МОЯ КОМИССИЯ</b>",
            f"Ставка: <b>{COMMISSION_PERCENT}% с каждой продажи</b>",
            f"Продаж: <b>{totals['sales_count']}</b>",
            f"Общая сумма заказов: <b>{money(totals['sales_amount'])}</b>",
            f"Всего начислено: <b>{money(totals['earned'])}</b>",
            f"Уже выплачено: <b>{money(totals['paid'])}</b>",
            f"К выплате: <b>{money(totals['unpaid'])}</b>",
        ]
        if rows:
            lines.append("\n<b>Последние продажи:</b>")
            for row in rows:
                status = "выплачено" if row["paid_at"] else "ожидает выплаты"
                lines.append(
                    f"• {row['customer_name']} — заказ {money(row['amount_cents'])}; "
                    f"твои {money(row['commission_cents'])} ({status})"
                )
        else:
            lines.append("\nПока нет подтверждённых продаж.")
        await call.message.answer("\n".join(lines))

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
            "3. После покупки сообщи администрации данные клиента, чтобы заказ проверили и записали на тебя.\n\n"
            "Ссылка содержит твой ID, но автоматическое подтверждение заказа пока не подключено. "
            "Продажи и комиссия подтверждаются администрацией вручную.",
            reply_markup=kb
        )

    @dp.callback_query(F.data == "rules")
    async def rules(call: CallbackQuery):
        await call.answer()
        await call.message.answer(
            "<b>ПРАВИЛА OUTCAST AGENT PROGRAM</b>\n\n"
            "1. Агент продвигает магазин и бренд OUTCAST, а не этот бот.\n"
            "2. За каждую подтверждённую продажу агент получает фиксированные <b>20%</b> от суммы заказа.\n"
            "3. Комиссия начисляется после того, как администрация внесёт подтверждённую продажу в бот.\n"
            "4. Личная скидка агента зависит от количества уникальных приведённых покупателей:\n"
            "   • 1 покупатель — 5%;\n"
            "   • 3 покупателя — 10%;\n"
            "   • 5 покупателей — 15%;\n"
            "   • 10 покупателей — 20%.\n"
            "5. Новый уровень личной скидки заменяет предыдущий.\n"
            "6. Один покупатель увеличивает счётчик приведённых покупателей только один раз, "
            "но повторные покупки этого же клиента тоже приносят агенту 20% комиссии.\n"
            "7. Клиентов и продажи добавляет администрация после проверки покупки.\n"
            "8. Нельзя добавлять себя или выдуманных покупателей.\n"
            "9. Выплаты комиссии отмечает администрация в боте."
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
            rows = con.execute(
                "SELECT * FROM agents WHERE status='pending' ORDER BY created_at"
            ).fetchall()
        if not rows:
            return await call.message.answer("Новых заявок нет.")
        for agent_row in rows:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Одобрить", callback_data=f"approve:{agent_row['user_id']}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{agent_row['user_id']}")
            ]])
            await call.message.answer(
                f"<b>{agent_row['full_name']}</b>\nКонтакт: {agent_row['contact']}\n"
                f"ID: <code>{agent_row['user_id']}</code>",
                reply_markup=kb
            )

    @dp.callback_query(F.data == "admin_agents")
    async def agents_list(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        with connect() as con:
            rows = con.execute(
                "SELECT * FROM agents WHERE status='approved' ORDER BY full_name"
            ).fetchall()
        if not rows:
            return await call.message.answer("Пока нет одобренных агентов.")
        for agent_row in rows[:40]:
            uid = agent_row["user_id"]
            count = client_count(uid)
            discount = current_discount(agent_row)
            totals = commission_totals(uid)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Записать продажу", callback_data=f"addto:{uid}")],
                [InlineKeyboardButton(text="Изменить скидку", callback_data=f"setdiscount:{uid}")],
                [InlineKeyboardButton(text="Отметить выплату", callback_data=f"payout:{uid}")]
            ])
            await call.message.answer(
                f"<b>{agent_row['full_name']}</b>\n"
                f"ID: <code>{uid}</code>\n"
                f"Покупателей: {count} · Личная скидка: {discount}%\n"
                f"Продаж: {totals['sales_count']}\n"
                f"Начислено: {money(totals['earned'])} · К выплате: <b>{money(totals['unpaid'])}</b>",
                reply_markup=kb
            )

    @dp.callback_query(F.data == "admin_add_client")
    async def add_client_choose(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        await state.set_state(AddClientForm.agent_id)
        with connect() as con:
            rows = con.execute(
                "SELECT user_id,full_name FROM agents WHERE status='approved' ORDER BY full_name"
            ).fetchall()
        if not rows:
            await state.clear()
            return await call.message.answer("Сначала одобри хотя бы одного агента.")
        buttons = [[InlineKeyboardButton(
            text=row["full_name"], callback_data=f"chooseagent:{row['user_id']}"
        )] for row in rows]
        await call.message.answer(
            "Выбери агента, которому засчитать продажу:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )

    async def begin_sale_for_agent(message: Message, state: FSMContext, uid: int):
        agent = get_agent(uid)
        if not agent or agent["status"] != "approved":
            await state.clear()
            return await message.answer("Этот агент не найден или ещё не одобрен.")
        await state.update_data(agent_id=uid)
        await state.set_state(AddClientForm.customer_name)
        await message.answer(
            f"Агент: <b>{agent['full_name']}</b>\n"
            "Введи имя покупателя (или @username). Если это повторная покупка, укажи того же покупателя."
        )

    @dp.callback_query(F.data.startswith("addto:"))
    async def add_to_agent(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        uid = int(call.data.split(":")[1])
        await begin_sale_for_agent(call.message, state, uid)

    @dp.callback_query(F.data.startswith("chooseagent:"))
    async def choose_agent(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        uid = int(call.data.split(":")[1])
        await begin_sale_for_agent(call.message, state, uid)

    @dp.message(AddClientForm.customer_name)
    async def client_name(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            await state.clear()
            return await message.answer("Нет доступа.")
        name = (message.text or "").strip()[:100]
        if len(name) < 2:
            return await message.answer("Укажи имя покупателя.")
        await state.update_data(customer_name=name)
        await state.set_state(AddClientForm.contact)
        await message.answer(
            "Введи уникальный контакт или ID покупателя (телефон, @username, Avito ID). "
            "Для повторной покупки обязательно используй тот же идентификатор."
        )

    @dp.message(AddClientForm.contact)
    async def client_contact(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            await state.clear()
            return await message.answer("Нет доступа.")
        contact = (message.text or "").strip()[:120]
        key = "".join(ch.lower() for ch in contact if ch.isalnum())
        if len(key) < 3:
            return await message.answer("Слишком короткий идентификатор. Укажи более точный контакт или ID.")
        data = await state.get_data()
        with connect() as con:
            existing = con.execute(
                "SELECT agent_id FROM clients WHERE contact_key=?", (key,)
            ).fetchone()
        if existing and existing["agent_id"] != data.get("agent_id"):
            await state.clear()
            return await message.answer(
                "Этот покупатель уже закреплён за другим агентом. Продажа не записана. "
                "Проверь идентификатор и историю привлечения."
            )
        await state.update_data(contact=contact, contact_key=key)
        await state.set_state(AddClientForm.source)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Сайт OUTCAST", callback_data="source:Сайт OUTCAST"),
             InlineKeyboardButton(text="Telegram", callback_data="source:Telegram")],
            [InlineKeyboardButton(text="Avito", callback_data="source:Avito"),
             InlineKeyboardButton(text="Другое", callback_data="source:Другое")]
        ])
        await message.answer("Где была оформлена покупка?", reply_markup=kb)

    @dp.callback_query(F.data.startswith("source:"))
    async def client_source(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        await state.update_data(source=call.data.split(":", 1)[1])
        await state.set_state(AddClientForm.note)
        await call.message.answer("Комментарий к продаже? Если не нужен, отправь символ -")

    @dp.message(AddClientForm.note)
    async def client_note(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            await state.clear()
            return await message.answer("Нет доступа.")
        note = "" if (message.text or "").strip() == "-" else (message.text or "").strip()[:300]
        await state.update_data(note=note)
        await state.set_state(AddClientForm.amount)
        await message.answer(
            "Введи <b>сумму подтверждённого заказа</b> в валюте магазина.\n"
            "Например: <code>2500</code> или <code>2500,50</code>.\n\n"
            f"Бот автоматически начислит агенту {COMMISSION_PERCENT}% от этой суммы."
        )

    @dp.message(AddClientForm.amount)
    async def sale_amount(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            await state.clear()
            return await message.answer("Нет доступа.")
        try:
            amount_cents = parse_amount(message.text or "")
        except ValueError:
            return await message.answer("Не понял сумму. Введи положительное число, например 2500 или 2500,50.")

        data = await state.get_data()
        uid = data["agent_id"]
        commission_cents = commission_for(amount_cents)
        new_client = False

        try:
            with connect() as con:
                existing = con.execute(
                    "SELECT id,agent_id FROM clients WHERE contact_key=?",
                    (data["contact_key"],)
                ).fetchone()

                if existing and existing["agent_id"] != uid:
                    await state.clear()
                    return await message.answer(
                        "Покупатель уже закреплён за другим агентом. Продажа не записана."
                    )

                if existing:
                    client_id = existing["id"]
                else:
                    cursor = con.execute("""
                        INSERT INTO clients(
                            agent_id,customer_name,contact,contact_key,source,note,created_at
                        ) VALUES(?,?,?,?,?,?,?)
                    """, (
                        uid, data["customer_name"], data["contact"], data["contact_key"],
                        data["source"], data.get("note", ""), now()
                    ))
                    client_id = cursor.lastrowid
                    new_client = True

                con.execute("""
                    INSERT INTO sales(
                        agent_id,client_id,amount_cents,commission_cents,source,note,created_at
                    ) VALUES(?,?,?,?,?,?,?)
                """, (
                    uid, client_id, amount_cents, commission_cents,
                    data["source"], data.get("note", ""), now()
                ))
                con.commit()
        except sqlite3.IntegrityError:
            await state.clear()
            return await message.answer(
                "Не удалось записать продажу: проверь покупателя и его привязку к агенту."
            )

        await state.clear()
        agent = get_agent(uid)
        count = client_count(uid)
        discount = current_discount(agent)
        totals = commission_totals(uid)
        client_label = "Новый покупатель добавлен" if new_client else "Повторная продажа записана"
        await message.answer(
            f"✅ <b>Продажа записана.</b>\n"
            f"{client_label}.\n"
            f"Агент: <b>{agent['full_name']}</b>\n"
            f"Сумма заказа: <b>{money(amount_cents)}</b>\n"
            f"Комиссия {COMMISSION_PERCENT}%: <b>{money(commission_cents)}</b>\n"
            f"Покупателей у агента: {count} · Личная скидка: {discount}%\n"
            f"Всего начислено комиссии: {money(totals['earned'])}\n"
            f"К выплате: <b>{money(totals['unpaid'])}</b>"
        )

        try:
            notification = (
                "🖤 <b>OUTCAST — новая комиссия!</b>\n\n"
                f"{client_label}.\n"
                f"Сумма заказа: <b>{money(amount_cents)}</b>\n"
                f"Твоя комиссия ({COMMISSION_PERCENT}%): <b>{money(commission_cents)}</b>\n"
                f"Всего начислено: <b>{money(totals['earned'])}</b>\n"
                f"Ожидает выплаты: <b>{money(totals['unpaid'])}</b>\n\n"
                f"Уникальных покупателей: {count} · Твоя личная скидка: {discount}%"
            )
            if new_client:
                notification += f"\n{next_goal(count)}"
            await bot.send_message(uid, notification)
        except Exception:
            log.exception("Could not notify agent %s about sale", uid)

    @dp.callback_query(F.data.startswith("payout:"))
    async def mark_payout(call: CallbackQuery):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        uid = int(call.data.split(":")[1])
        agent = get_agent(uid)
        if not agent:
            return await call.answer("Агент не найден", show_alert=True)
        totals_before = commission_totals(uid)
        if totals_before["unpaid"] <= 0:
            return await call.answer("Нет комиссии к выплате", show_alert=True)
        with connect() as con:
            con.execute(
                "UPDATE sales SET paid_at=? WHERE agent_id=? AND paid_at IS NULL",
                (now(), uid)
            )
            con.commit()
        amount_paid = totals_before["unpaid"]
        await call.answer("Выплата отмечена")
        await call.message.answer(
            f"✅ Выплата агенту <b>{agent['full_name']}</b> отмечена.\n"
            f"Сумма: <b>{money(amount_paid)}</b>."
        )
        try:
            await bot.send_message(
                uid,
                f"🖤 Администрация отметила выплату твоей комиссии: <b>{money(amount_paid)}</b>.\n"
                "Статус последних начислений обновлён в разделе «Моя комиссия»."
            )
        except Exception:
            log.exception("Could not notify agent %s about payout", uid)

    @dp.callback_query(F.data.startswith("setdiscount:"))
    async def set_discount_start(call: CallbackQuery, state: FSMContext):
        if not is_admin(call.from_user.id):
            return await call.answer("Нет доступа", show_alert=True)
        await call.answer()
        uid = int(call.data.split(":")[1])
        await state.update_data(agent_id=uid)
        await state.set_state(DiscountForm.percent)
        await call.message.answer(
            "Введи новую личную скидку числом: 0, 5, 10, 15 или 20.\n"
            "Введи 0, чтобы вернуть автоматическую скидку по числу покупателей."
        )

    @dp.message(DiscountForm.percent)
    async def set_discount_finish(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            await state.clear()
            return await message.answer("Нет доступа.")
        try:
            percent = int((message.text or "").strip())
            if percent not in (0, 5, 10, 15, 20):
                raise ValueError
        except ValueError:
            return await message.answer("Допустимые значения: 0, 5, 10, 15, 20.")
        data = await state.get_data()
        override = None if percent == 0 else percent
        with connect() as con:
            con.execute(
                "UPDATE agents SET discount_override=? WHERE user_id=?",
                (override, data["agent_id"])
            )
            con.commit()
        await state.clear()
        await message.answer("Личная скидка обновлена.")

    @dp.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer("Действие отменено.")

    await bot.delete_webhook(drop_pending_updates=True)
    log.info("OUTCAST Agent bot started. Admins: %s. Database: %s", sorted(ADMIN_IDS), DB_PATH)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
