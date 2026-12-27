import sqlite3
import logging
import re
from datetime import datetime
from pathlib import Path

import google.generativeai as genai
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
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
         data["message_id"], datetime.now().isoformat()))
    conn.commit()
    conn.close()

def get_logs(limit=10, chat_id=None):
    conn = sqlite3.connect(DB_FILE)
    if chat_id:
        rows = conn.execute("""SELECT created_at, full_name, user_id, message, word, source, chat_title 
                               FROM logs WHERE chat_id = ? ORDER BY id DESC LIMIT ?""", (chat_id, limit)).fetchall()
    else:
        rows = conn.execute("""SELECT created_at, full_name, user_id, message, word, source, chat_title 
                               FROM logs ORDER BY id DESC LIMIT ?""", (limit,)).fetchall()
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

    if found_word:
        source = "کلمه کلیدی"
    else:
        is_bad = await check_with_gemini(text)
        if is_bad:
            found_word = "تشخیص هوش مصنوعی"
            source = "Gemini"
        else:
            return

    user_info = (
        f"⚠️ پیام مشکوک شناسایی شد\n\n"
        f"📍 گروه: {chat.title}\n"
        f"🆔 آیدی گروه: {chat.id}\n\n"
        f"👤 کاربر:\n"
        f"• نام: {user.full_name}\n"
        f"• یوزرنیم: @{user.username if user.username else 'ندارد'}\n"
        f"• آیدی: {user.id}\n"
        f"• لینک: [پروفایل](tg://user?id={user.id})\n\n"
        f"📝 پیام:\n{text}\n\n"
        f"🔍 دلیل: {found_word}\n"
        f"🤖 منبع: {source}"
    )

    add_log_db({
        "chat_id": chat.id, "chat_title": chat.title, "user_id": user.id,
        "full_name": user.full_name, "username": user.username,
        "message": text, "word": found_word, "source": source,
        "message_id": update.message.message_id
    })

    keyboard = [[
        InlineKeyboardButton("✅ نادیده بگیر", callback_data=f"ignore_{update.message.message_id}_{chat.id}"),
        InlineKeyboardButton("🗑 پاک کردن", callback_data=f"delete_{update.message.message_id}_{chat.id}")
    ], [
        InlineKeyboardButton("🚫 بن کردن", callback_data=f"ban_{user.id}_{chat.id}")
    ]]

    await context.bot.send_message(
        chat_id=ADMIN_ID,
        text=user_info,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
        disable_web_page_preview=True
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data.split("_")
    action = data[0]

    if action == "ignore":
        await query.edit_message_text(query.message.text + "\n\n✅ نادیده گرفته شد", parse_mode="Markdown")
    elif action == "delete":
        try:
            await context.bot.delete_message(chat_id=int(data[2]), message_id=int(data[1]))
            await query.edit_message_text(query.message.text + "\n\n🗑 پیام پاک شد", parse_mode="Markdown")
        except Exception as e:
            await query.edit_message_text(query.message.text + f"\n\n❌ خطا: {e}", parse_mode="Markdown")
    elif action == "ban":
        try:
            await context.bot.ban_chat_member(chat_id=int(data[2]), user_id=int(data[1]))
            await query.edit_message_text(query.message.text + "\n\n🚫 کاربر بن شد", parse_mode="Markdown")
        except Exception as e:
            await query.edit_message_text(query.message.text + f"\n\n❌ خطا: {e}", parse_mode="Markdown")
async def track_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if result.new_chat_member.status in ["member", "administrator"]:
        chat = result.chat
        save_group(chat.id, chat.title or "بدون عنوان")
        try:
            await context.bot.send_message(ADMIN_ID, f"✅ ربات به گروه جدید اضافه شد:\n📍 {chat.title}\n🆔 {chat.id}")
        except:
            pass

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text("ربات فعال است.\n\nدستورات:\n/addword\n/delword\n/listwords\n/groups\n/logs")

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
    await update.message.reply_text("📋 کلمات:\n" + "\n".join(f"• {w}" for w in sorted(words)))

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
    if update.effective_user.id != ADMIN_ID: return
    chat_id = int(context.args[0]) if context.args else None
    logs = get_logs(8, chat_id)
    if not logs:
        return await update.message.reply_text("لاگی نیست")
    text = "📜 لاگ‌ها:\n\n"
    for created, name, uid, msg, word, source, title in logs:
        text += f"📍 {title}\n👤 {name}\n📝 {msg[:50]}...\n🔍 {word} | {source}\n{'─'*20}\n"
    await update.message.reply_text(text)

def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("addword", add_word))
    app.add_handler(CommandHandler("delword", del_word))
    app.add_handler(CommandHandler("listwords", list_words))
    app.add_handler(CommandHandler("groups", list_groups))
    app.add_handler(CommandHandler("logs", show_logs))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, check_message))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(ChatMemberHandler(track_group, ChatMemberHandler.MY_CHAT_MEMBER))

    print("ربات شروع به کار کرد...")
    app.run_polling()

if __name__ == "__main__":
    main()
