import asyncio
import sqlite3
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import google.generativeai as genai
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    MessageHandler,
    CallbackQueryHandler,
    CommandHandler,
    ChatMemberHandler,
    filters,
    ContextTypes,
)

# ================== تنظیمات ==================
import os

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# ============================================

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-1.5-flash")

DB_FILE = Path("bot.db")
IRAN_TZ = ZoneInfo("Asia/Tehran")

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)

def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS words (id INTEGER PRIMARY KEY AUTOINCREMENT, word TEXT UNIQUE NOT NULL)")
    c.execute("CREATE TABLE IF NOT EXISTS groups (chat_id INTEGER PRIMARY KEY, title TEXT, joined_at TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER, chat_title TEXT, user_id INTEGER, full_name TEXT,
        username TEXT, message TEXT, word TEXT, source TEXT, message_id INTEGER, created_at TEXT)""")
    
    default_words = ["اعتراضات", "گوه", "اغتشاش", "کس", "جنده", "حرومزاده"]
    for w in default_words:
        c.execute("INSERT OR IGNORE INTO words (word) VALUES (?)", (w,))
    conn.commit()
    conn.close()

def get_words():
    conn = sqlite3.connect(DB_FILE)
    words = {row[0] for row in conn.execute("SELECT word FROM words")}
    conn.close()
    return words

def add_word_db(word):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("INSERT OR IGNORE INTO words (word) VALUES (?)", (word,))
    conn.commit()
    conn.close()

def delete_word_db(word):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.execute("DELETE FROM words WHERE word = ?", (word,))
    conn.commit()
    deleted = cur.rowcount > 0
    conn.close()
    return deleted

def save_group(chat_id, title):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("INSERT OR REPLACE INTO groups (chat_id, title, joined_at) VALUES (?, ?, ?)",
                 (chat_id, title, datetime.now().isoformat()))
    conn.commit()
    conn.close()

def add_log_db(data):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""INSERT INTO logs 
        (chat_id, chat_title, user_id, full_name, username, message, word, source, message_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (data["chat_id"], data["chat_title"], data["user_id"], data["full_name"],
         data["username"], data["message"], data["word"], data["source"],
         data["message_id"], datetime.now(timezone.utc).isoformat(timespec="seconds")))
    conn.commit()
    conn.close()

def get_logs(chat_id=None):
    conn = sqlite3.connect(DB_FILE)
    query = """
        WITH user_totals AS (
            SELECT user_id, COUNT(*) AS message_count
            FROM (
                SELECT DISTINCT user_id, chat_id, message_id
                FROM logs
                WHERE user_id IS NOT NULL
            )
            GROUP BY user_id
        )
        SELECT logs.created_at, logs.full_name, logs.user_id, logs.message,
               logs.word, logs.source, logs.chat_title, logs.chat_id,
               logs.username, logs.message_id, user_totals.message_count
        FROM logs LEFT JOIN user_totals ON logs.user_id = user_totals.user_id
    """
    params = ()
    if chat_id is not None:
        query += " WHERE logs.chat_id = ?"
        params = (chat_id,)
    rows = conn.execute(query + " ORDER BY logs.id DESC", params).fetchall()
    conn.close()
    return rows

def get_groups():
    conn = sqlite3.connect(DB_FILE)
    rows = conn.execute("SELECT chat_id, title, joined_at FROM groups ORDER BY joined_at DESC").fetchall()
    conn.close()
    return rows

def normalize_text(text):
    text = text.lower().replace("\u200c", " ")
    return re.sub(r"\s+", " ", text).strip()

def contains_sensitive_word(text, words):
    normalized = normalize_text(text)
    for word in words:
        if word.lower() in normalized:
            return word
    return None

ADDRESS_WORDS = (
    "خیابان", "خیابون", "کوچه", "میدان", "میدون", "بلوار", "پلاک",
    "طبقه", "واحد", "آدرس", "ادرس", "نشانی", "بن بست", "بنبست",
    "چهارراه", "چهار راه", "فلکه", "تقاطع", "بزرگراه", "اتوبان",
    "محله", "جنب", "کد پستی", "کدپستی",
)
ADDRESS_PATTERN = re.compile(
    r"(?<!\w)(" + "|".join(map(re.escape, ADDRESS_WORDS)) + r")(?!\w)"
)


async def check_with_gemini(text: str) -> bool:
    prompt = f"""
تو یک سیستم نظارتی بسیار سخت‌گیر برای گروه تلگرام هستی.
قوانین گروه بسیار سخت‌گیرانه است:
1. هرگونه توهین، فحش، تهمت، تمسخر و کنایه توهین‌آمیز ممنوع است.
2. هرگونه بحث سیاسی، اظهارنظر سیاسی، حمایت یا انتقاد از افراد سیاسی، حکومت، احزاب، جناح‌ها، انتخابات، اعتراضات و مسائل سیاسی به هر شکلی ممنوع است.
3. حتی پیام‌هایی که به صورت غیرمستقیم یا کنایه‌ای به مسائل سیاسی اشاره کنند نیز ممنوع هستند.
4. در موارد مشکوک، سخت‌گیرانه عمل کن و پیام را خلاف قانون بدان.

فقط با یکی از این دو کلمه جواب بده:
YES
NO

اگر پیام حتی احتمال کمی دارد که خلاف قوانین باشد → YES
فقط وقتی کاملاً مطمئن هستی که هیچ بار سیاسی یا توهین‌آمیزی ندارد → NO

پیام:
{text}
"""
    try:
        response = model.generate_content(prompt)
        answer = response.text.strip().upper()
        return "YES" in answer
    except Exception as e:
        logging.error(f"خطا در جمینای: {e}")
        return False

async def check_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    text = update.message.text
    user = update.message.from_user
    chat = update.message.chat

    save_group(chat.id, chat.title or "بدون عنوان")

    words = get_words()
    found_word = contains_sensitive_word(text, words)
    source = None

    address_text = normalize_text(text).translate(str.maketrans("يك‐‑–-", "یک    "))
    address_words = list(dict.fromkeys(ADDRESS_PATTERN.findall(address_text)))

    if found_word:
        source = "کلمه کلیدی"
    elif address_words:
        found_word = "واژه‌های مرتبط با آدرس: " + "، ".join(address_words)
        source = "کلمه کلیدی"
    elif await check_with_gemini(text):
        found_word = "تشخیص هوش مصنوعی"
        source = "Gemini"
    else:
        return

    sender_chat = update.message.sender_chat
    add_log_db({
        "chat_id": chat.id, "chat_title": chat.title,
        "user_id": user.id if user and not sender_chat else None,
        "full_name": sender_chat.title if sender_chat else user.full_name if user else "نامشخص",
        "username": sender_chat.username if sender_chat else user.username if user else None,
        "message": text, "word": found_word, "source": source,
        "message_id": update.message.message_id,
    })


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != ADMIN_ID or update.effective_chat.type != "private":
        await query.answer("این گزینه فقط برای مدیر ربات است.", show_alert=True)
        return
    await query.answer()
    data = query.data.split("_")
    action = data[0]

    if action == "ignore":
        await query.edit_message_text(query.message.text + "\n\n✅ نادیده گرفته شد")
    elif action == "delete":
        try:
            await context.bot.delete_message(chat_id=int(data[2]), message_id=int(data[1]))
            await query.edit_message_text(query.message.text + "\n\n🗑 پیام پاک شد")
        except Exception as e:
            await query.edit_message_text(query.message.text + f"\n\n❌ خطا: {e}")
    elif action == "ban":
        try:
            await context.bot.ban_chat_member(chat_id=int(data[2]), user_id=int(data[1]))
            await query.edit_message_text(query.message.text + "\n\n🚫 کاربر بن شد")
        except Exception as e:
            await query.edit_message_text(query.message.text + f"\n\n❌ خطا: {e}")
async def track_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if result.new_chat_member.status in ["member", "administrator"]:
        chat = result.chat
        save_group(chat.id, chat.title or "بدون عنوان")
        try:
            await context.bot.send_message(ADMIN_ID, f"✅ ربات به گروه جدید اضافه شد:\n📍 {chat.title}\n🆔 {chat.id}")
        except:
            pass

ADMIN_MENU = ReplyKeyboardMarkup(
    [
        ["➕ افزودن کلمهٔ حساس", "➖ حذف کلمهٔ حساس"],
        ["📝 فهرست کلمات حساس", "👥 گروه‌ها"],
        ["📋 گزارش‌های اخیر", "↩️ لغو"],
    ],
    resize_keyboard=True,
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("برای باز کردن پنل مدیریت، به چت خصوصی ربات برو.")
        return

    context.user_data.pop("word_action", None)
    await update.message.reply_text(
        "🛡 پنل مدیریت نگهبان گروه\nاز دکمه‌های پایین استفاده کن.",
        reply_markup=ADMIN_MENU,
    )


async def handle_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    text = message.text.strip()
    if text == "➕ افزودن کلمهٔ حساس":
        context.user_data["word_action"] = "add"
        await message.reply_text("چه کلمه یا عبارتی اضافه کنم؟")
        return
    if text == "➖ حذف کلمهٔ حساس":
        context.user_data["word_action"] = "delete"
        await message.reply_text("کدام کلمه یا عبارت را حذف کنم؟")
        return

    menu_actions = {
        "📝 فهرست کلمات حساس": list_words,
        "👥 گروه‌ها": list_groups,
        "📋 گزارش‌های اخیر": show_logs,
    }
    if text in menu_actions:
        context.user_data.pop("word_action", None)
        context.args = []
        await menu_actions[text](update, context)
        return
    if text == "↩️ لغو":
        context.user_data.pop("word_action", None)
        await message.reply_text("عملیات لغو شد.")
        return

    action = context.user_data.get("word_action")
    if action and text:
        context.args = [text]
        await (add_word if action == "add" else del_word)(update, context)
        context.user_data.pop("word_action", None)
    elif action:
        await message.reply_text("یک کلمه یا عبارت بفرست.")


async def add_word(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    if not context.args:
        return await update.message.reply_text("مثال: /addword سگ")
    add_word_db(" ".join(context.args))
    await update.message.reply_text("✅ اضافه شد")

async def del_word(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    if not context.args:
        return await update.message.reply_text("مثال: /delword سگ")
    if delete_word_db(" ".join(context.args)):
        await update.message.reply_text("🗑 حذف شد")
    else:
        await update.message.reply_text("پیدا نشد")

async def list_words(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    words = get_words()
    if not words:
        return await update.message.reply_text("هنوز کلمه‌ای به فهرست اضافه نکردی.")
    await update.message.reply_text("📋 کلمات حساس:\n" + "\n".join(f"• {w}" for w in sorted(words)))

async def list_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    groups = get_groups()
    if not groups:
        return await update.message.reply_text("هنوز گروهی ثبت نشده")
    text = "👥 گروه‌ها:\n\n"
    for cid, title, joined in groups:
        text += f"📍 {title}\n🆔 {cid}\n{'─'*20}\n"
    await update.message.reply_text(text, parse_mode="Markdown")

async def show_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or update.effective_chat.type != "private":
        return

    try:
        chat_id = int(context.args[0]) if context.args else None
    except ValueError:
        await update.message.reply_text("آیدی گروه را به‌صورت عددی وارد کن.")
        return

    logs = get_logs(chat_id)
    if not logs:
        await update.message.reply_text("هنوز گزارشی ثبت نشده.")
        return

    for log in logs:
        created, name, uid, msg, word, source, title, gid, username, mid, message_count = log
        registered = datetime.fromisoformat(created)
        if registered.tzinfo is None:
            # Older records were written using the server clock without an offset.
            registered_at = registered.strftime("%Y-%m-%d %H:%M:%S") + " (زمان قدیمی سرور)"
        else:
            registered_at = registered.astimezone(IRAN_TZ).strftime("%Y-%m-%d %H:%M:%S")
            registered_at += " (به وقت ایران)"
        username_text = f"@{username}" if username else "ندارد"
        user_id_text = str(uid) if uid is not None else "در دسترس نیست"
        count_text = str(message_count) if message_count is not None else "در دسترس نیست"
        report = (
            f"🛡 گزارش پیام حساس\n\n"
            f"👥 گروه: {title or 'بدون عنوان'}\n"
            f"🆔 آیدی گروه: {gid}\n"
            f"👤 نام کامل: {name or 'نامشخص'}\n"
            f"🔹 نام کاربری: {username_text}\n"
            f"🆔 آیدی عددی فرستنده: {user_id_text}\n"
            f"📊 تعداد کل پیام‌های گزارش‌شده: {count_text}\n"
            f"🕒 زمان ثبت: {registered_at}\n"
            "\n"
            f"🔍 دلیل تشخیص: {word[:250]}\n"
            f"⚙️ روش تشخیص: {source}\n\n"
            f"📝 متن پیام:\n"
        )
        buttons = [[InlineKeyboardButton("🗑 حذف پیام", callback_data=f"delete_{mid}_{gid}")]]
        if uid is not None:
            buttons[0].append(
                InlineKeyboardButton("🚫 مسدود کردن عضو", callback_data=f"ban_{uid}_{gid}")
            )
        if uid is not None:
            profile_url = f"https://t.me/{username}" if username else f"tg://user?id={uid}"
            buttons.insert(0, [InlineKeyboardButton("👤 باز کردن پروفایل", url=profile_url)])

        parts = [msg[i:i + 1200] for i in range(0, len(msg), 1200)] or [""]
        for index, part in enumerate(parts):
            header = report if index == 0 else "📝 ادامهٔ پیام\n"
            while True:
                try:
                    await update.message.reply_text(
                        header + part,
                        reply_markup=InlineKeyboardMarkup(buttons) if index == 0 else None,
                        disable_web_page_preview=True,
                    )
                    break
                except RetryAfter as error:
                    delay = error.retry_after
                    if hasattr(delay, "total_seconds"):
                        delay = delay.total_seconds()
                    await asyncio.sleep(delay + 1)


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("addword", add_word))
    app.add_handler(CommandHandler("delword", del_word))
    app.add_handler(CommandHandler("listwords", list_words))
    app.add_handler(CommandHandler("groups", list_groups))
    app.add_handler(CommandHandler("logs", show_logs))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.User(user_id=ADMIN_ID) & filters.TEXT & ~filters.COMMAND,
        handle_admin_menu,
    ))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, check_message))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(ChatMemberHandler(track_group, ChatMemberHandler.MY_CHAT_MEMBER))

    print("ربات شروع به کار کرد...")
    app.run_polling()

if __name__ == "__main__":
    main()
