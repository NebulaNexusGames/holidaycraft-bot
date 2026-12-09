import asyncio
import json
import os
import socket
import struct
import time
import warnings
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

load_dotenv()

# The per_message warning does not apply to our conversation flow.
try:
    from telegram.warnings import PTBUserWarning

    warnings.filterwarnings("ignore", category=PTBUserWarning)
except Exception:
    pass

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ADMINS = set()
_raw_admins = os.getenv("BOT_ADMINS", "").strip()
if _raw_admins:
    for part in _raw_admins.split(","):
        part = part.strip()
        if part.isdigit():
            ADMINS.add(int(part))

SERVER_NAME = os.getenv("SERVER_NAME", "Minecraft Server")
SERVER_VERSION = os.getenv("SERVER_VERSION", "1.7.10")
SERVER_IP = os.getenv("SERVER_IP", "holidaycraft.aurorix.pro")
SERVER_DESCRIPTION = os.getenv(
    "SERVER_DESCRIPTION",
    "Описание сервера не задано. Укажите SERVER_DESCRIPTION в .env",
)

RCON_HOST = os.getenv("RCON_HOST", "127.0.0.1")
RCON_PORT = int(os.getenv("RCON_PORT", "25575"))
RCON_PASSWORD = os.getenv("RCON_PASSWORD", "")

DATA_FILE = Path(os.getenv("DATA_FILE", "./data.json"))

# Only this group may receive applications. Any other group gets an error.
_raw_group = os.getenv("GROUP_CHAT_ID", "-5186333101").strip()
GROUP_CHAT_ID = int(_raw_group) if _raw_group.lstrip("-").isdigit() else 0
GROUP_ONLY_ERROR = "Бот не для групповых чатов."


# --- Simple JSON storage ---

def load_data() -> dict:
    if not DATA_FILE.exists():
        return {"applications": [], "links": {}, "next_app_id": 1}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"applications": [], "links": {}, "next_app_id": 1}


def save_data(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# --- Minimal RCON client (Source RCON protocol) ---

class RconError(Exception):
    pass


def rcon_command(command: str, host: str = RCON_HOST, port: int = RCON_PORT, password: str = RCON_PASSWORD, timeout: float = 8.0) -> str:
    if not password:
        raise RconError("RCON_PASSWORD is not set")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)

        def send_packet(pkt_id: int, pkt_type: int, body: str) -> None:
            body_b = body.encode("utf-8")
            # request format: size(int32 LE) + id(int32 LE) + type(int32 LE) + body + \x00\x00
            size = 4 + 4 + len(body_b) + 2
            pkt = struct.pack("<iii", size, pkt_id, pkt_type) + body_b + b"\x00\x00"
            sock.sendall(pkt)

        def read_packet() -> tuple[int, int, str]:
            raw_len = _recv_exact(sock, 4)
            (length,) = struct.unpack("<i", raw_len)
            if length < 10 or length > 10_000_000:
                raise RconError(f"Invalid RCON packet length: {length}")
            payload = _recv_exact(sock, length)
            pkt_id = struct.unpack("<i", payload[0:4])[0]
            pkt_type = struct.unpack("<i", payload[4:8])[0]
            # body is length-10 bytes (ends with two nulls)
            body_b = payload[8 : length - 2] if length >= 10 else b""
            return pkt_id, pkt_type, body_b.decode("utf-8", errors="replace")

        # auth
        send_packet(1, 3, password)
        _pkt_id, pkt_type, _body = read_packet()
        # On auth failure, many servers send id = -1
        if pkt_type != 2 and _pkt_id == -1:
            raise RconError("RCON authentication failed (wrong password?)")

        # command
        send_packet(2, 2, command)
        _pkt_id2, _pkt_type2, resp_body = read_packet()
        return resp_body


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise RconError("RCON connection closed unexpectedly")
        buf += chunk
    return buf


# --- Conversation states ---
ASK_NICK, ASK_PASS, ASK_WHY = range(3)
ASK_DEL_NICK = 10
ASK_CP_NICK, ASK_CP_OLD, ASK_CP_NEW = range(20, 23)


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("О сервере", callback_data="about")],
            [InlineKeyboardButton("Отправить заявку", callback_data="apply")],
            [InlineKeyboardButton("Удалить свой аккаунт", callback_data="delacc")],
            [InlineKeyboardButton("Сменить пароль", callback_data="chpass")],
        ]
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        f"Привет! Это бот сервера *{SERVER_NAME}*.\n\n"
        "Выберите действие:"
    )
    await update.message.reply_text(text, reply_markup=main_keyboard(), parse_mode="Markdown")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    chat = update.effective_chat

    # Nickname/password flows must stay in private chat, otherwise the data
    # would be posted into the group.
    if chat and chat.type != "private" and data in ("apply", "delacc", "chpass"):
        await query.answer(
            "Это действие доступно только в личном чате с ботом.", show_alert=True
        )
        return ConversationHandler.END

    await query.answer()

    if data == "about":
        msg = (
            f"*{SERVER_NAME}*\n"
            f"Версия: `{SERVER_VERSION}`\n"
            f"IP: `{SERVER_IP}`\n\n"
            f"{SERVER_DESCRIPTION}"
        )
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
        return

    if data == "apply":
        await query.edit_message_text("Введите ваш *игровой ник* (как на сервере):", parse_mode="Markdown")
        return ASK_NICK

    if data == "delacc":
        await query.edit_message_text("Введите *ник* аккаунта, который хотите удалить:")
        return ASK_DEL_NICK

    if data == "chpass":
        await query.edit_message_text("Введите *ник* вашего аккаунта:")
        return ASK_CP_NICK

    await query.edit_message_text("Неизвестное действие.", reply_markup=main_keyboard())


# --- Application flow ---
async def apply_nick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["app_nick"] = update.message.text.strip()
    await update.message.reply_text("Введите *пароль* для аккаунта (его укажете в заявке):", parse_mode="Markdown")
    return ASK_PASS


async def apply_pass(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["app_pass"] = update.message.text.strip()
    await update.message.reply_text("Чем планируете заниматься на сервере? (кратко)")
    return ASK_WHY


async def apply_why(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    why = update.message.text.strip()
    nick = context.user_data.get("app_nick", "")
    pwd = context.user_data.get("app_pass", "")
    user = update.effective_user
    tg_id = user.id if user else 0
    username = f"@{user.username}" if user and user.username else "(без username)"

    data = load_data()
    app_id = data.get("next_app_id", 1)
    data["next_app_id"] = app_id + 1
    app = {
        "id": app_id,
        "tg_id": tg_id,
        "tg_name": username,
        "nick": nick,
        "password": pwd,
        "why": why,
        "status": "pending",
    }
    data.setdefault("applications", []).append(app)
    save_data(data)

    # notify admins (with password) and the review group (without password)
    base_text = (
        f"🆕 Заявка #{app_id}\n"
        f"От: {username} (tg_id={tg_id})\n"
        f"Ник: {nick}\n"
        f"Занятия: {why}\n"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Принять", callback_data=f"approve:{app_id}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"reject:{app_id}"),
            ]
        ]
    )
    for aid in sorted(ADMINS):
        try:
            await context.bot.send_message(
                chat_id=aid,
                text=base_text + f"Пароль: {pwd}\n",
                reply_markup=kb,
            )
        except Exception as e:
            print(f"Failed to notify admin {aid}: {e}")

    if GROUP_CHAT_ID:
        try:
            await context.bot.send_message(
                chat_id=GROUP_CHAT_ID,
                text=base_text + "Пароль: скрыт (бот зарегистрирует сам)\n",
                reply_markup=kb,
            )
        except Exception as e:
            print(f"Failed to send application to group {GROUP_CHAT_ID}: {e}")

    await update.message.reply_text(
        "Заявка отправлена! Ожидайте решения администратора. Если заявка не будет принята, бот сообщит.",
        reply_markup=main_keyboard(),
    )
    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Отменено.", reply_markup=main_keyboard())
    context.user_data.clear()
    return ConversationHandler.END


# --- Group chats ---
async def group_only_guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The bot reviews applications in one group only; others get an error."""
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return
    if GROUP_CHAT_ID and chat.id == GROUP_CHAT_ID:
        return

    # Do not spam: warn at most once per 10 minutes per chat.
    warned = context.bot_data.setdefault("group_warned", {})
    now = time.monotonic()
    if now - warned.get(chat.id, 0.0) < 600:
        return
    warned[chat.id] = now
    print(f"Group chat id={chat.id} title={chat.title!r}; expected GROUP_CHAT_ID={GROUP_CHAT_ID}")
    await update.effective_message.reply_text(GROUP_ONLY_ERROR)


async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """React to the bot being added to / removed from a group."""
    chat = update.effective_chat
    member = update.my_chat_member
    if not chat or not member or chat.type not in ("group", "supergroup"):
        return
    if member.new_chat_member.status not in ("member", "administrator"):
        return
    if GROUP_CHAT_ID and chat.id == GROUP_CHAT_ID:
        await context.bot.send_message(
            chat.id, "Бот подключён к группе. Сюда будут приходить новые заявки."
        )
    else:
        await context.bot.send_message(chat.id, GROUP_ONLY_ERROR)


# --- Admin approve/reject ---
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    chat = update.effective_chat
    uid = query.from_user.id if query.from_user else 0
    is_review_group = bool(GROUP_CHAT_ID) and chat is not None and chat.id == GROUP_CHAT_ID

    # Approve/deny is allowed for private admins and for the review group.
    if uid not in ADMINS and not is_review_group:
        await query.answer("Нет прав.", show_alert=True)
        return
    await query.answer()

    if data.startswith("approve:"):
        app_id = int(data.split(":", 1)[1])
        await do_approve(query, context, app_id)
    elif data.startswith("reject:"):
        app_id = int(data.split(":", 1)[1])
        await do_reject(query, context, app_id)


async def do_approve(query, context: ContextTypes.DEFAULT_TYPE, app_id: int):
    store = load_data()
    app = None
    for a in store.get("applications", []):
        if a["id"] == app_id:
            app = a
            break
    if not app:
        await query.edit_message_text("Заявка не найдена.")
        return
    if app.get("status") != "pending":
        await query.edit_message_text(f"Заявка уже обработана: {app.get('status')}")
        return

    nick = app["nick"]
    pwd = app["password"]
    # AuthMe register command
    cmd = f"authme register {nick} {pwd}"
    try:
        resp = rcon_command(cmd)
        # mark done
        app["status"] = "approved"
        # link tg user to nick (simple: allow one nick per tg user for now)
        store.setdefault("links", {})[str(app["tg_id"])] = nick
        save_data(store)
        await query.edit_message_text(f"✅ Заявка #{app_id} принята. Аккаунт {nick} создан.\nRCON: {resp[:500]}")
        try:
            await context.bot.send_message(
                chat_id=app["tg_id"],
                text=f"Ваша заявка принята! Аккаунт создан: ник `{nick}`. Теперь можно зайти на сервер.",
                parse_mode="Markdown",
            )
        except Exception as e:
            print(f"Cannot notify user: {e}")
    except Exception as e:
        await query.edit_message_text(f"❌ Ошибка RCON при создании аккаунта: {e}")


async def do_reject(query, context: ContextTypes.DEFAULT_TYPE, app_id: int):
    store = load_data()
    app = None
    for a in store.get("applications", []):
        if a["id"] == app_id:
            app = a
            break
    if not app:
        await query.edit_message_text("Заявка не найдена.")
        return
    if app.get("status") != "pending":
        await query.edit_message_text(f"Заявка уже обработана: {app.get('status')}")
        return
    app["status"] = "rejected"
    save_data(store)
    await query.edit_message_text(f"❌ Заявка #{app_id} отклонена.")
    try:
        await context.bot.send_message(chat_id=app["tg_id"], text="Ваша заявка на сервер была отклонена.")
    except Exception as e:
        print(f"Cannot notify user: {e}")


# --- Delete account ---
async def del_nick_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    nick = update.message.text.strip()
    tg_id = update.effective_user.id if update.effective_user else 0
    store = load_data()
    linked = store.get("links", {}).get(str(tg_id))

    # Simple rule: if user has a linked nick and tries to delete different nick, warn.
    # But also allow if admin? No, this is user flow. For safety, require it matches linked nick OR allow if no link (legacy).
    if linked and linked.lower() != nick.lower():
        await update.message.reply_text(
            "У вас нет прав удалять чужой аккаунт. Вы можете удалить только привязанный к вам ник: "
            f"`{linked}`",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return ConversationHandler.END

    cmd = f"authme unregister {nick}"
    try:
        resp = rcon_command(cmd)
        # remove link if matches
        if linked and linked.lower() == nick.lower():
            del store["links"][str(tg_id)]
            save_data(store)
        await update.message.reply_text(f"Аккаунт `{nick}` удалён.\nRCON: {resp[:300]}", parse_mode="Markdown", reply_markup=main_keyboard())
    except Exception as e:
        await update.message.reply_text(f"Ошибка при удалении: {e}", reply_markup=main_keyboard())
    return ConversationHandler.END


# --- Change password ---
async def cp_nick_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["cp_nick"] = update.message.text.strip()
    await update.message.reply_text("Введите *новый пароль* для этого аккаунта:", parse_mode="Markdown")
    return ASK_CP_NEW


async def cp_new_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    newpass = update.message.text.strip()
    nick = context.user_data.get("cp_nick", "")
    tg_id = update.effective_user.id if update.effective_user else 0
    store = load_data()
    linked = store.get("links", {}).get(str(tg_id))

    if linked and linked.lower() != nick.lower():
        await update.message.reply_text(
            f"Вы можете менять пароль только для привязанного ника: `{linked}`",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        context.user_data.clear()
        return ConversationHandler.END

    cmd = f"authme changepassword {nick} {newpass}"
    try:
        resp = rcon_command(cmd)
        await update.message.reply_text(f"Пароль для `{nick}` изменён.\nRCON: {resp[:300]}", parse_mode="Markdown", reply_markup=main_keyboard())
    except Exception as e:
        await update.message.reply_text(f"Ошибка при смене пароля: {e}", reply_markup=main_keyboard())
    context.user_data.clear()
    return ConversationHandler.END


TELEGRAM_API_HOST = "api.telegram.org"
# Some ISPs block the IP that api.telegram.org resolves to. At startup we pick
# the first reachable Telegram API IP and route the hostname to it.
TELEGRAM_API_IPS = [
    "149.154.167.220",
    "149.154.167.197",
    "149.154.167.198",
    "149.154.175.50",
    "149.154.175.100",
    "149.154.167.51",
    "91.108.56.130",
]


def pick_telegram_ip() -> str:
    explicit = os.getenv("TELEGRAM_API_IP", "").strip()
    if explicit:
        return explicit
    candidates = []
    try:
        for info in socket.getaddrinfo(
            TELEGRAM_API_HOST, 443, socket.AF_INET, socket.SOCK_STREAM
        ):
            ip = info[4][0]
            if ip not in candidates:
                candidates.append(ip)
    except Exception:
        pass
    for ip in TELEGRAM_API_IPS:
        if ip not in candidates:
            candidates.append(ip)
    for ip in candidates:
        try:
            s = socket.create_connection((ip, 443), timeout=1.5)
            s.close()
            return ip
        except OSError:
            continue
    return ""


def get_proxy() -> str:
    for name in ("PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def build_app() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set in environment/.env")

    builder = (
        Application.builder()
        .token(BOT_TOKEN)
        # Slow/unstable networks: default 5s is often too low.
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .pool_timeout(30.0)
        .get_updates_connect_timeout(30.0)
        .get_updates_read_timeout(30.0)
        .get_updates_write_timeout(30.0)
        .get_updates_pool_timeout(30.0)
    )
    proxy = get_proxy()
    if proxy:
        print(f"Using proxy: {proxy}")
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    app = builder.build()

    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))

    # application conversation
    conv_apply = ConversationHandler(
        entry_points=[CallbackQueryHandler(on_button, pattern="^apply$")],
        states={
            ASK_NICK: [MessageHandler(filters.TEXT & ~filters.COMMAND, apply_nick)],
            ASK_PASS: [MessageHandler(filters.TEXT & ~filters.COMMAND, apply_pass)],
            ASK_WHY: [MessageHandler(filters.TEXT & ~filters.COMMAND, apply_why)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(conv_apply)

    conv_del = ConversationHandler(
        entry_points=[CallbackQueryHandler(on_button, pattern="^delacc$")],
        states={
            ASK_DEL_NICK: [MessageHandler(filters.TEXT & ~filters.COMMAND, del_nick_received)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(conv_del)

    conv_cp = ConversationHandler(
        entry_points=[CallbackQueryHandler(on_button, pattern="^chpass$")],
        states={
            ASK_CP_NICK: [MessageHandler(filters.TEXT & ~filters.COMMAND, cp_nick_received)],
            ASK_CP_NEW: [MessageHandler(filters.TEXT & ~filters.COMMAND, cp_new_received)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(conv_cp)

    # "О сервере" button and admin approve/reject buttons.
    # NOTE: these must be registered AFTER the conversations, otherwise a
    # generic CallbackQueryHandler swallows "apply"/"delacc"/"chpass" and the
    # conversation never starts (the bot then ignores the nickname).
    app.add_handler(CallbackQueryHandler(on_button, pattern="^about$"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern="^(approve|reject):"))

    # The bot works only in the allowed review group; warn in other groups.
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, group_only_guard))
    app.add_handler(ChatMemberHandler(my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    return app


def main() -> None:
    proxy = get_proxy()

    # Some ISPs have broken IPv6 and/or block the DNS-resolved Telegram IP.
    # Force IPv4 and, if direct connection is used, route api.telegram.org
    # to the first reachable Telegram API IP.
    force_ipv4 = os.getenv("FORCE_IPV4", "1").strip().lower() not in ("0", "false", "no")
    chosen_ip = ""
    if force_ipv4 and not proxy:
        chosen_ip = pick_telegram_ip()

    if force_ipv4 or chosen_ip:
        _orig_getaddrinfo = socket.getaddrinfo

        def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            if chosen_ip and host == TELEGRAM_API_HOST:
                return _orig_getaddrinfo(chosen_ip, port, socket.AF_INET, type, proto, flags)
            return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)

        socket.getaddrinfo = _patched_getaddrinfo

    if force_ipv4:
        print("Force IPv4: on")
    if chosen_ip:
        print(f"Telegram API IP: {chosen_ip}")
    elif not proxy and force_ipv4:
        print("Telegram API IP: none reachable, using DNS")

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    app = build_app()
    print("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
