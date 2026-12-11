import asyncio
import json
import os
import socket
import struct
import traceback
import warnings
from pathlib import Path

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Conflict
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

load_dotenv()

# Знакомое предупреждение PTB про per_message к нашему сценарию не относится.
try:
    from telegram.warnings import PTBUserWarning

    warnings.filterwarnings("ignore", category=PTBUserWarning)
except Exception:
    pass

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

ADMINS = set()
for _part in os.getenv("BOT_ADMINS", "").replace(";", ",").split(","):
    _part = _part.strip()
    if _part.isdigit():
        ADMINS.add(int(_part))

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

# Only this group receives applications. Any other group gets an error.
_raw_group = os.getenv("GROUP_CHAT_ID", "-5186333101").strip()
GROUP_CHAT_ID = int(_raw_group) if _raw_group.lstrip("-").isdigit() else 0
GROUP_ONLY_ERROR = "Бот не для групповых чатов."

# Меняется при каждом обновлении кода — по нему видно, какая копия бота отвечает.
BOT_BUILD = "2026-12-10-2"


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


def rcon_command(
    command: str,
    host: str = RCON_HOST,
    port: int = RCON_PORT,
    password: str = RCON_PASSWORD,
    timeout: float = 8.0,
) -> str:
    if not password:
        raise RconError("RCON_PASSWORD is not set")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)

        def send_packet(pkt_id: int, pkt_type: int, body: str) -> None:
            body_b = body.encode("utf-8")
            size = 4 + 4 + len(body_b) + 2
            sock.sendall(struct.pack("<iii", size, pkt_id, pkt_type) + body_b + b"\x00\x00")

        def read_packet() -> tuple[int, int, str]:
            (length,) = struct.unpack("<i", _recv_exact(sock, 4))
            if length < 10 or length > 10_000_000:
                raise RconError(f"Invalid RCON packet length: {length}")
            payload = _recv_exact(sock, length)
            pkt_id = struct.unpack("<i", payload[0:4])[0]
            pkt_type = struct.unpack("<i", payload[4:8])[0]
            body_b = payload[8 : length - 2] if length >= 10 else b""
            return pkt_id, pkt_type, body_b.decode("utf-8", errors="replace")

        send_packet(1, 3, password)
        pkt_id, pkt_type, _body = read_packet()
        if pkt_type != 2 and pkt_id == -1:
            raise RconError("RCON authentication failed (wrong password?)")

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
ASK_CP_NICK, ASK_CP_NEW = range(20, 22)


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("О сервере", callback_data="about")],
            [InlineKeyboardButton("Отправить заявку", callback_data="apply")],
            [InlineKeyboardButton("Удалить свой аккаунт", callback_data="delacc")],
            [InlineKeyboardButton("Сменить пароль", callback_data="chpass")],
        ]
    )


def about_text() -> str:
    return (
        f"*{SERVER_NAME}*\n"
        f"Версия: `{SERVER_VERSION}`\n"
        f"IP: `{SERVER_IP}`\n\n"
        f"{SERVER_DESCRIPTION}"
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"Привет! Это бот сервера *{SERVER_NAME}*.\n\nВыберите действие:",
        reply_markup=main_keyboard(),
        parse_mode="Markdown",
    )


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    chat = update.effective_chat

    # Nickname/password flows stay in private chat only.
    if chat and chat.type != "private" and data in ("apply", "delacc", "chpass"):
        await query.answer(
            "Это действие доступно только в личном чате с ботом.", show_alert=True
        )
        return ConversationHandler.END

    await query.answer()

    if data == "about":
        await query.edit_message_text(
            about_text(), parse_mode="Markdown", reply_markup=main_keyboard()
        )
        return

    if data == "apply":
        await query.edit_message_text(
            "Введите ваш *игровой ник* (как на сервере):", parse_mode="Markdown"
        )
        return ASK_NICK

    if data == "delacc":
        await query.edit_message_text("Введите *ник* аккаунта, который хотите удалить:")
        return ASK_DEL_NICK

    if data == "chpass":
        await query.edit_message_text("Введите *ник* вашего аккаунта:")
        return ASK_CP_NICK

    await query.edit_message_text("Неизвестное действие.", reply_markup=main_keyboard())


async def private_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The bot always answers in private chat, even if text arrives out of context."""
    await update.message.reply_text(
        "Не понял. Нажмите /start, чтобы открыть меню.",
        reply_markup=main_keyboard(),
    )


async def version_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await update.message.reply_text(
        f"Версия бота: {BOT_BUILD}\n"
        f"Чат: {getattr(chat, 'type', '?')} ({getattr(chat, 'id', '?')})"
    )


async def log_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Печатает входящие апдейты в консоль — видно, доходят ли они до бота."""
    chat = update.effective_chat
    user = update.effective_user
    if update.callback_query is not None:
        what = f"callback {update.callback_query.data!r}"
    elif update.message is not None:
        text = update.message.text or ""
        what = f"text {text!r}" if text else "message"
    elif update.my_chat_member is not None:
        what = "my_chat_member"
    else:
        what = "other"
    print(
        f"[{BOT_BUILD}] update: chat={getattr(chat, 'id', None)} "
        f"type={getattr(chat, 'type', None)} user={getattr(user, 'id', None)} {what}"
    )


# --- Application flow ---
async def apply_nick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["app_nick"] = update.message.text.strip()
    await update.message.reply_text(
        "Введите *пароль* для аккаунта (его укажете в заявке):", parse_mode="Markdown"
    )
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
    data.setdefault("applications", []).append(
        {
            "id": app_id,
            "tg_id": tg_id,
            "tg_name": username,
            "nick": nick,
            "password": pwd,
            "why": why,
            "status": "pending",
        }
    )
    save_data(data)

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
                chat_id=aid, text=base_text + f"Пароль: {pwd}\n", reply_markup=kb
            )
        except Exception as e:
            print(f"Не удалось отправить заявку админу {aid}: {e}")

    if GROUP_CHAT_ID:
        try:
            await context.bot.send_message(
                chat_id=GROUP_CHAT_ID,
                text=base_text + "Пароль: скрыт (бот зарегистрирует сам)\n",
                reply_markup=kb,
            )
        except Exception as e:
            print(f"Не удалось отправить заявку в группу {GROUP_CHAT_ID}: {e}")

    await update.message.reply_text(
        "Заявка отправлена! Ожидайте решения администратора.",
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
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return

    if GROUP_CHAT_ID and chat.id == GROUP_CHAT_ID:
        text = (update.effective_message.text or "").strip()
        if text.startswith("/start"):
            await update.effective_message.reply_text(
                "Заявки приходят сюда автоматически. "
                "Подать заявку можно в личном чате с ботом."
            )
        return

    print(
        f"Группа id={chat.id} title={chat.title!r}, "
        f"ожидался GROUP_CHAT_ID={GROUP_CHAT_ID}"
    )
    await update.effective_message.reply_text(GROUP_ONLY_ERROR)


async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        print(
            f"Бот добавлен в группу id={chat.id} title={chat.title!r}, "
            f"ожидался GROUP_CHAT_ID={GROUP_CHAT_ID}"
        )
        await context.bot.send_message(chat.id, GROUP_ONLY_ERROR)


# --- Admin approve/reject ---
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    chat = update.effective_chat
    uid = query.from_user.id if query.from_user else 0
    is_review_group = bool(GROUP_CHAT_ID) and chat is not None and chat.id == GROUP_CHAT_ID

    if uid not in ADMINS and not is_review_group:
        await query.answer("Нет прав.", show_alert=True)
        return
    await query.answer()

    if data.startswith("approve:"):
        await do_approve(query, context, int(data.split(":", 1)[1]))
    elif data.startswith("reject:"):
        await do_reject(query, context, int(data.split(":", 1)[1]))


async def do_approve(query, context: ContextTypes.DEFAULT_TYPE, app_id: int):
    store = load_data()
    app = next((a for a in store.get("applications", []) if a["id"] == app_id), None)
    if not app:
        await query.edit_message_text("Заявка не найдена.")
        return
    if app.get("status") != "pending":
        await query.edit_message_text(f"Заявка уже обработана: {app.get('status')}")
        return

    nick = app["nick"]
    pwd = app["password"]
    try:
        resp = rcon_command(f"authme register {nick} {pwd}")
        app["status"] = "approved"
        store.setdefault("links", {})[str(app["tg_id"])] = nick
        save_data(store)
        await query.edit_message_text(
            f"✅ Заявка #{app_id} принята. Аккаунт {nick} создан.\nRCON: {resp[:500]}"
        )
        try:
            await context.bot.send_message(
                chat_id=app["tg_id"],
                text=f"Ваша заявка принята! Аккаунт создан: ник `{nick}`. "
                f"Теперь можно зайти на сервер.",
                parse_mode="Markdown",
            )
        except Exception as e:
            print(f"Не удалось уведомить игрока: {e}")
    except Exception as e:
        await query.edit_message_text(f"❌ Ошибка RCON при создании аккаунта: {e}")


async def do_reject(query, context: ContextTypes.DEFAULT_TYPE, app_id: int):
    store = load_data()
    app = next((a for a in store.get("applications", []) if a["id"] == app_id), None)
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
        await context.bot.send_message(
            chat_id=app["tg_id"], text="Ваша заявка на сервер была отклонена."
        )
    except Exception as e:
        print(f"Не удалось уведомить игрока: {e}")


# --- Delete account ---
async def del_nick_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    nick = update.message.text.strip()
    tg_id = update.effective_user.id if update.effective_user else 0
    store = load_data()
    linked = store.get("links", {}).get(str(tg_id))

    if linked and linked.lower() != nick.lower():
        await update.message.reply_text(
            "У вас нет прав удалять чужой аккаунт. "
            f"Можно удалить только привязанный к вам ник: `{linked}`",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return ConversationHandler.END

    try:
        resp = rcon_command(f"authme unregister {nick}")
        if linked and linked.lower() == nick.lower():
            del store["links"][str(tg_id)]
            save_data(store)
        await update.message.reply_text(
            f"Аккаунт `{nick}` удалён.\nRCON: {resp[:300]}",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except Exception as e:
        await update.message.reply_text(
            f"Ошибка при удалении: {e}", reply_markup=main_keyboard()
        )
    return ConversationHandler.END


# --- Change password ---
async def cp_nick_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["cp_nick"] = update.message.text.strip()
    await update.message.reply_text(
        "Введите *новый пароль* для этого аккаунта:", parse_mode="Markdown"
    )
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

    try:
        resp = rcon_command(f"authme changepassword {nick} {newpass}")
        await update.message.reply_text(
            f"Пароль для `{nick}` изменён.\nRCON: {resp[:300]}",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except Exception as e:
        await update.message.reply_text(
            f"Ошибка при смене пароля: {e}", reply_markup=main_keyboard()
        )
    context.user_data.clear()
    return ConversationHandler.END


async def on_startup(app: Application) -> None:
    me = await app.bot.get_me()
    print(f"Бот @{me.username} запущен (сборка {BOT_BUILD}), ожидаю сообщения...")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, Conflict):
        print(
            f"[{BOT_BUILD}] ВНИМАНИЕ: этот бот уже запущен где-то ещё "
            "(Bothost, другой ПК, старая копия). Telegram не даёт двум копиям "
            "работать одновременно — остановите один экземпляр."
        )
        return
    print("Ошибка при обработке сообщения:", repr(err))
    if err is not None:
        traceback.print_exception(type(err), err, err.__traceback__)


def build_app() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN не задан в .env или переменных окружения")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        # Стандартные 5 секунд иногда мало для медленного соединения.
        .connect_timeout(20.0)
        .read_timeout(20.0)
        .post_init(on_startup)
        .build()
    )

    # Log every incoming update before any other handler.
    app.add_handler(TypeHandler(Update, log_update), group=-1)

    # /start — только в личке; в группах им занимается group_only_guard.
    app.add_handler(CommandHandler("start", start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("version", version_cmd, filters=filters.ChatType.PRIVATE))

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

    # These must be registered after the conversations, otherwise they would
    # swallow the "apply"/"delacc"/"chpass" buttons.
    app.add_handler(CallbackQueryHandler(on_button, pattern="^about$"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern="^(approve|reject):"))

    # The bot always answers in private chat, even if text comes out of context.
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, private_fallback))

    # One allowed review group; all other groups get an error.
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, group_only_guard))
    app.add_handler(ChatMemberHandler(my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    app.add_error_handler(on_error)
    return app


def main() -> None:
    app = build_app()
    print(f"Bot starting... (build {BOT_BUILD})")

    # Python 3.12+ не создаёт event loop сам, а PTB 21.7 на это рассчитывает.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
