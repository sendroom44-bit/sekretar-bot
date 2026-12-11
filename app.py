import asyncio
import json
import logging
import os
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import aiohttp
import sqlite3
import re
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sekretar")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "8544629300"))
DB_PATH = os.getenv("DB_PATH", "sekretar.sqlite3")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
DB = None
HTTP: aiohttp.ClientSession | None = None
gift_lock = asyncio.Lock()

MAIN_MENU = {
    "inline_keyboard": [
        [{"text": "✉️ Обратная связь", "callback_data": "support"}],
        [{"text": "⭐ Поддержать автора", "callback_data": "donate"}],
        [{"text": "🌤 Погода", "callback_data": "weather"}],
        [{"text": "ℹ️ О боте", "callback_data": "about"}],
    ]
}

async def tg(method: str, data: dict | None = None):
    if not BOT_TOKEN or HTTP is None:
        raise RuntimeError("BOT_TOKEN is not configured")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    async with HTTP.post(url, json=data or {}) as response:
        body = await response.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method}: {body.get('description', 'unknown error')}")
        return body.get("result")

async def send_text(chat_id: int, text: str, reply_markup: dict | None = None):
    data = {"chat_id": chat_id, "text": text}
    if reply_markup:
        data["reply_markup"] = reply_markup
    return await tg("sendMessage", data)


class SQLiteConnection:
    def __init__(self, connection):
        self.connection = connection

    @staticmethod
    def _sql(query):
        query = query.replace("TIMESTAMPTZ", "TEXT").replace("BIGINT", "INTEGER")
        query = query.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        query = query.replace("NOW()", "CURRENT_TIMESTAMP")
        query = query.replace("GREATEST(", "MAX(")
        query = re.sub(r"\s+FOR UPDATE\b", "", query, flags=re.I)
        return re.sub(r"\$[0-9]+", "?", query)

    async def execute(self, query, *args):
        if not args and query.count(";") > 1:
            self.connection.executescript(self._sql(query))
            return None
        cur = self.connection.execute(self._sql(query), args)
        if not self.connection.in_transaction:
            self.connection.commit()
        return cur

    async def fetchrow(self, query, *args):
        cur = self.connection.execute(self._sql(query), args)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    async def fetch(self, query, *args):
        cur = self.connection.execute(self._sql(query), args)
        return [dict(row) for row in cur.fetchall()]

    async def fetchval(self, query, *args):
        cur = self.connection.execute(self._sql(query), args)
        row = cur.fetchone()
        return row[0] if row is not None else None

    def acquire(self):
        return SQLiteAcquire(self)


class SQLiteAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def transaction(self):
        return SQLiteTransaction(self.connection.connection)


class SQLiteTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.connection.execute("BEGIN")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.connection.commit() if exc_type is None else self.connection.rollback()
        return False


async def init_db():
    await DB.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            state TEXT NOT NULL DEFAULT '',
            total_donated BIGINT NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS bot_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            donation_pool BIGINT NOT NULL DEFAULT 0
        );
        INSERT INTO bot_state(id, donation_pool) VALUES(1, 0) ON CONFLICT(id) DO NOTHING;
        CREATE TABLE IF NOT EXISTS donation_intents (
            payload TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            amount BIGINT NOT NULL,
            paid BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS payments (
            charge_id TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            amount BIGINT NOT NULL,
            currency TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS support_messages (
            admin_message_id BIGINT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS gifts_sent (
            id BIGSERIAL PRIMARY KEY,
            gift_id TEXT NOT NULL,
            gift_cost BIGINT NOT NULL,
            recipient_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)

async def ensure_user(user: dict):
    await DB.execute(
        """INSERT INTO users(user_id, username, first_name)
           VALUES($1,$2,$3)
           ON CONFLICT(user_id) DO UPDATE SET username=EXCLUDED.username, first_name=EXCLUDED.first_name""",
        user["id"], user.get("username"), user.get("first_name", "")
    )

async def set_state(user_id: int, state: str):
    await DB.execute("UPDATE users SET state=$2 WHERE user_id=$1", user_id, state)

async def get_state(user_id: int) -> str:
    row = await DB.fetchrow("SELECT state FROM users WHERE user_id=$1", user_id)
    return row["state"] if row else ""

async def show_menu(chat_id: int):
    await send_text(chat_id, "«Секретарь» — связь с автором и добровольная поддержка.\n\nВыберите действие:", MAIN_MENU)

async def forward_support(message: dict):
    user = message["from"]
    user_id = user["id"]
    copied = await tg("copyMessage", {
        "chat_id": ADMIN_ID,
        "from_chat_id": user_id,
        "message_id": message["message_id"]
    })
    admin_message_id = copied["message_id"]
    await DB.execute(
        "INSERT INTO support_messages(admin_message_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING",
        admin_message_id, user_id
    )
    label = f"Обращение от {user.get('first_name','пользователь')} | ID: {user_id}"
    if user.get("username"):
        label += f" | @{user['username']}"
    await send_text(ADMIN_ID, label)
    await send_text(user_id, "Сообщение отправлено автору. Ответ придёт сюда.")

async def create_donation_invoice(user_id: int, amount: int):
    payload = "donate_" + secrets.token_urlsafe(18)
    await DB.execute(
        "INSERT INTO donation_intents(payload,user_id,amount) VALUES($1,$2,$3)",
        payload, user_id, amount
    )
    await tg("sendInvoice", {
        "chat_id": user_id,
        "title": "Поддержка автора",
        "description": "Добровольное пожертвование автору проекта «Секретарь».",
        "payload": payload,
        "provider_token": "",
        "currency": "XTR",
        "prices": [{"label": "Пожертвование", "amount": amount}]
    })

async def maybe_send_gift():
    async with gift_lock:
        pool = int(await DB.fetchval("SELECT donation_pool FROM bot_state WHERE id=1") or 0)
        if pool < 15:
            return
        gifts_result = await tg("getAvailableGifts")
        gifts = gifts_result.get("gifts", [])
        available = [
            gift for gift in gifts
            if isinstance(gift.get("star_count"), int)
            and gift["star_count"] >= 1
            and gift["star_count"] <= pool
            and (gift.get("remaining_count") is None or gift.get("remaining_count", 1) > 0)
        ]
        if not available:
            log.info("Gift threshold reached, but no currently available gift fits the accumulated Stars.")
            return
        gift = min(available, key=lambda item: item["star_count"])
        await tg("sendGift", {
            "user_id": ADMIN_ID,
            "gift_id": gift["id"],
            "text": "Спасибо всем, кто поддержал автора проекта «Секретарь»!"
        })
        await DB.execute(
            "UPDATE bot_state SET donation_pool=GREATEST(donation_pool-$1,0) WHERE id=1",
            int(gift["star_count"])
        )
        await DB.execute(
            "INSERT INTO gifts_sent(gift_id,gift_cost,recipient_id) VALUES($1,$2,$3)",
            gift["id"], int(gift["star_count"]), ADMIN_ID
        )
        log.info("Gift sent: %s (%s Stars)", gift["id"], gift["star_count"])

async def handle_successful_payment(message: dict):
    user = message["from"]
    payment = message.get("successful_payment", {})
    payload = payment.get("invoice_payload", "")
    charge_id = payment.get("telegram_payment_charge_id", "")
    amount = int(payment.get("total_amount", 0))
    currency = payment.get("currency", "")
    if currency != "XTR" or not charge_id or amount < 5:
        log.warning("Ignored invalid payment update.")
        return
    async with DB.acquire() as conn:
        async with conn.transaction():
            intent = await conn.fetchrow(
                "SELECT user_id,amount,paid FROM donation_intents WHERE payload=$1 FOR UPDATE", payload
            )
            if not intent or intent["user_id"] != user["id"] or intent["amount"] != amount or intent["paid"]:
                log.warning("Payment did not match a pending donation intent.")
                return
            inserted = await conn.fetchrow(
                """INSERT INTO payments(charge_id,user_id,amount,currency,payload)
                   VALUES($1,$2,$3,$4,$5) ON CONFLICT(charge_id) DO NOTHING RETURNING charge_id""",
                charge_id, user["id"], amount, currency, payload
            )
            if not inserted:
                return
            await conn.execute("UPDATE donation_intents SET paid=TRUE WHERE payload=$1", payload)
            await conn.execute(
                "UPDATE users SET total_donated=total_donated+$2 WHERE user_id=$1",
                user["id"], amount
            )
            await conn.execute(
                "UPDATE bot_state SET donation_pool=donation_pool+$1 WHERE id=1",
                amount
            )
    await send_text(user["id"], f"Спасибо за поддержку! Получено: {amount} ⭐")
    try:
        await maybe_send_gift()
    except Exception:
        log.exception("Automatic gift attempt failed; donation balance was kept.")

async def handle_pre_checkout(query: dict):
    payload = query.get("invoice_payload", "")
    row = await DB.fetchrow(
        "SELECT user_id,amount,paid FROM donation_intents WHERE payload=$1", payload
    )
    valid = (
        row is not None
        and row["user_id"] == query.get("from", {}).get("id")
        and row["amount"] == query.get("total_amount")
        and query.get("currency") == "XTR"
        and not row["paid"]
    )
    data = {"pre_checkout_query_id": query["id"], "ok": bool(valid)}
    if not valid:
        data["error_message"] = "Не удалось проверить пожертвование. Создайте новый счёт."
    await tg("answerPreCheckoutQuery", data)

async def handle_callback(callback: dict):
    user = callback["from"]
    chat_id = callback["message"]["chat"]["id"]
    data = callback.get("data", "")
    await tg("answerCallbackQuery", {"callback_query_id": callback["id"]})
    if data == "support":
        await set_state(user["id"], "support")
        await send_text(chat_id, "Напишите сообщение автору или отправьте фото/файл. Я передам его лично.")
    elif data == "donate":
        await set_state(user["id"], "amount")
        await send_text(chat_id, "Введите сумму пожертвования в ⭐ (минимум 5). Например: 25")
    elif data == "weather":
        await set_state(user["id"], "weather_city")
        await send_text(chat_id, "Напишите название города, для которого показать погоду.")
    elif data == "about":
        await send_text(chat_id, "«Секретарь» — бот обратной связи и добровольной поддержки автора. Пожертвование не обязательно и не даёт игровых преимуществ.")
    elif data == "menu":
        await show_menu(chat_id)

async def handle_admin_message(message: dict):
    reply = message.get("reply_to_message")
    if reply:
        row = await DB.fetchrow(
            "SELECT user_id FROM support_messages WHERE admin_message_id=$1",
            reply["message_id"]
        )
        if row:
            target = int(row["user_id"])
            await send_text(target, "Ответ автора:")
            await tg("copyMessage", {
                "chat_id": target,
                "from_chat_id": ADMIN_ID,
                "message_id": message["message_id"]
            })
            await send_text(ADMIN_ID, "Ответ доставлен.")
            return True
    text = message.get("text", "")
    if text in ("/admin", "/start"):
        await send_text(ADMIN_ID, "Панель администратора:", {
            "inline_keyboard": [
                [{"text": "📊 Статистика", "callback_data": "admin_stats"}],
                [{"text": "⭐ Пожертвования", "callback_data": "admin_donations"}],
            ]
        })
        return True
    if text == "/stats":
        await admin_stats()
        return True
    if text == "/donations":
        await admin_donations()
        return True
    return False

async def admin_stats():
    row = await DB.fetchrow("""
        SELECT COUNT(*) AS users,
               COALESCE(SUM(total_donated),0) AS donated
        FROM users
    """)
    pool = await DB.fetchval("SELECT donation_pool FROM bot_state WHERE id=1")
    payments = await DB.fetchval("SELECT COUNT(*) FROM payments")
    gifts = await DB.fetchval("SELECT COUNT(*) FROM gifts_sent")
    await send_text(ADMIN_ID,
        "📊 Статистика «Секретаря»\n"
        f"Пользователей: {row['users']}\n"
        f"Всего пожертвовано: {row['donated']} ⭐\n"
        f"Накоплено на подарок: {pool or 0} ⭐\n"
        f"Платежей: {payments}\n"
        f"Отправлено подарков: {gifts}"
    )

async def admin_donations():
    rows = await DB.fetch("""
        SELECT p.user_id,p.amount,p.created_at,u.username
        FROM payments p LEFT JOIN users u ON u.user_id=p.user_id
        ORDER BY p.created_at DESC LIMIT 20
    """)
    if not rows:
        await send_text(ADMIN_ID, "Пожертвований пока нет.")
        return
    lines = ["Последние пожертвования:"]
    for r in rows:
        who = f"@{r['username']}" if r["username"] else f"ID {r['user_id']}"
        created = r["created_at"]
        if isinstance(created, str):
            created = datetime.fromisoformat(created).replace(tzinfo=timezone.utc)
        when = created.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        lines.append(f"• {who} — {r['amount']} ⭐ — {when}")
    await send_text(ADMIN_ID, "\n".join(lines))

WEATHER_CODES = {
    0: "Ясно", 1: "Преимущественно ясно", 2: "Переменная облачность",
    3: "Пасмурно", 45: "Туман", 48: "Изморозь",
    51: "Лёгкая морось", 53: "Морось", 55: "Сильная морось",
    56: "Ледяная морось", 57: "Сильная ледяная морось",
    61: "Небольшой дождь", 63: "Дождь", 65: "Сильный дождь",
    66: "Ледяной дождь", 67: "Сильный ледяной дождь",
    71: "Небольшой снег", 73: "Снег", 75: "Сильный снег",
    77: "Снежная крупа", 80: "Кратковременный дождь",
    81: "Ливень", 82: "Сильный ливень", 85: "Снегопад",
    86: "Сильный снегопад", 95: "Гроза",
    96: "Гроза с небольшим градом", 99: "Гроза с сильным градом"
}

async def get_weather(city: str):
    if HTTP is None:
        raise RuntimeError("HTTP client is not ready")
    async with HTTP.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": city, "count": 1, "language": "ru", "format": "json"}
    ) as response:
        geo = await response.json()
        if response.status != 200:
            raise RuntimeError("Geocoding service unavailable")
    places = geo.get("results") or []
    if not places:
        return None
    place = places[0]
    async with HTTP.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": place["latitude"], "longitude": place["longitude"],
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "forecast_days": 3, "timezone": "auto"
        }
    ) as response:
        forecast = await response.json()
        if response.status != 200:
            raise RuntimeError("Forecast service unavailable")
    current = forecast.get("current", {})
    daily = forecast.get("daily", {})
    place_name = ", ".join(x for x in [place.get("name"), place.get("admin1"), place.get("country")] if x)
    lines = [
        f"🌤 Погода: {place_name}",
        f"Сейчас: {WEATHER_CODES.get(current.get('weather_code'), 'Нет описания')}",
        f"Температура: {current.get('temperature_2m', '—')} °C",
        f"Ощущается как: {current.get('apparent_temperature', '—')} °C",
        f"Влажность: {current.get('relative_humidity_2m', '—')}%",
        f"Ветер: {current.get('wind_speed_10m', '—')} км/ч",
        f"Осадки сейчас: {current.get('precipitation', '—')} мм",
        "",
        "Прогноз на 3 дня:"
    ]
    for i, day in enumerate(daily.get("time", [])):
        code = daily.get("weather_code", [])[i]
        high = daily.get("temperature_2m_max", [])[i]
        low = daily.get("temperature_2m_min", [])[i]
        rain = daily.get("precipitation_probability_max", [])[i]
        lines.append(f"{day}: {WEATHER_CODES.get(code, '—')}, {low}…{high} °C, вероятность осадков {rain}%")
    return "\\n".join(lines)

async def handle_message(message: dict):
    user = message.get("from")
    if not user or message["chat"]["type"] != "private":
        return
    user_id = user["id"]
    await ensure_user(user)
    text = message.get("text", "")
    if user_id == ADMIN_ID:
        if await handle_admin_message(message):
            return
        return
    if text.startswith("/start"):
        await set_state(user_id, "")
        await show_menu(user_id)
        return
    state = await get_state(user_id)
    if state == "weather_city":
        city = text.strip() if text else ""
        if not city or len(city) > 100:
            await send_text(user_id, "Напишите название города текстом.")
            return
        await set_state(user_id, "")
        try:
            report = await get_weather(city)
            if report is None:
                await send_text(user_id, "Не нашёл такой город. Проверьте название и попробуйте снова.")
            else:
                await send_text(user_id, report, MAIN_MENU)
        except Exception:
            log.exception("Weather lookup failed")
            await send_text(user_id, "Не удалось получить погоду. Попробуйте чуть позже.", MAIN_MENU)
        return
    if state == "amount":
        try:
            amount = int(text.strip())
        except (ValueError, AttributeError):
            await send_text(user_id, "Введите целое число ⭐. Минимум — 5.")
            return
        if amount < 5 or amount > 100000:
            await send_text(user_id, "Сумма должна быть от 5 до 100 000 ⭐.")
            return
        await set_state(user_id, "")
        await create_donation_invoice(user_id, amount)
        return
    if state == "support":
        await forward_support(message)
        await set_state(user_id, "")
        return
    if text in ("/menu", "Меню"):
        await show_menu(user_id)
    else:
        await send_text(user_id, "Выберите действие в меню:", MAIN_MENU)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global DB, HTTP
    connection = sqlite3.connect(DB_PATH, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    DB = SQLiteConnection(connection)
    HTTP = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
    await init_db()
    if BOT_TOKEN and PUBLIC_URL and WEBHOOK_SECRET:
        await tg("setWebhook", {
            "url": f"{PUBLIC_URL}/telegram/{WEBHOOK_SECRET}",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message", "callback_query", "pre_checkout_query"]
        })
        log.info("Telegram webhook configured.")
    else:
        log.warning("BOT_TOKEN or webhook settings missing; add the secret in Render Environment and redeploy.")
    yield
    await HTTP.close()
    DB.connection.close()

app = FastAPI(title="Sekretar Bot", lifespan=lifespan)

@app.get("/")
async def root():
    return {"service": "sekretar-bot", "status": "ok"}

@app.get("/health")
async def health():
    return {"status": "ok", "bot_configured": bool(BOT_TOKEN)}

@app.post("/telegram/{path_secret}")
async def telegram_webhook(request: Request, path_secret: str, x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if not WEBHOOK_SECRET or not secrets.compare_digest(path_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=404)
    if not x_telegram_bot_api_secret_token or not secrets.compare_digest(x_telegram_bot_api_secret_token, WEBHOOK_SECRET):
        raise HTTPException(status_code=403)
    update = await request.json()
    try:
        if "pre_checkout_query" in update:
            await handle_pre_checkout(update["pre_checkout_query"])
        elif "callback_query" in update:
            user = update["callback_query"]["from"]
            await ensure_user(user)
            data = update["callback_query"].get("data", "")
            if data == "admin_stats" and user["id"] == ADMIN_ID:
                await tg("answerCallbackQuery", {"callback_query_id": update["callback_query"]["id"]})
                await admin_stats()
            elif data == "admin_donations" and user["id"] == ADMIN_ID:
                await tg("answerCallbackQuery", {"callback_query_id": update["callback_query"]["id"]})
                await admin_donations()
            else:
                await handle_callback(update["callback_query"])
        elif "message" in update:
            message = update["message"]
            if message.get("successful_payment"):
                await handle_successful_payment(message)
            else:
                await handle_message(message)
    except Exception:
        log.exception("Failed to process Telegram update; asking Telegram to retry.")
        raise HTTPException(status_code=500, detail="Temporary processing failure")
    return JSONResponse({"ok": True})
