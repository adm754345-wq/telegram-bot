import asyncio
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

MAX_USERS = 1000
MAX_ACTIVE_GROUPS = 3
MAX_UPLOAD = 2 * 1024 * 1024
SCAN_INTERVAL = 1.0
DELETE_INTERVAL = 0.4
UNKNOWN_MEMBERSHIP_NOTE = "(تلگرام وضعیت عضویت را اعلام نکرد)"
MEDIA_FIELDS = (
    "photo", "video", "voice", "audio", "document", "animation", "sticker",
    "video_note", "contact", "location", "venue", "poll", "dice",
)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_ids(payload):
    try:
        with ZipFile(BytesIO(payload)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 32 * MAX_UPLOAD:
                raise ValueError("حجم بازشدهٔ فایل اکسل بیش از حد مجاز است.")
        workbook = load_workbook(BytesIO(payload), read_only=True, data_only=False)
    except (BadZipFile, InvalidFileException, KeyError, OSError) as error:
        raise ValueError("فایل اکسل معتبر نیست.") from error

    try:
        if not workbook.worksheets:
            raise ValueError("فایل هیچ برگه‌ای ندارد.")
        rows = workbook.worksheets[0].iter_rows(values_only=True)
        header = [str(value or "").strip().lower() for value in next(rows, ())]
        if header.count("user_id") != 1:
            raise ValueError("ردیف اول برگه باید دقیقاً یک ستون user_id داشته باشد.")
        column = header.index("user_id")
        ids = set()
        for row_number, row in enumerate(rows, start=2):
            if row_number > 10001:
                raise ValueError("تعداد ردیف‌های فایل بیش از حد مجاز است.")
            value = row[column] if column < len(row) else None
            if value is None or (isinstance(value, str) and not value.strip()):
                continue
            raw = str(value).strip()
            if not re.fullmatch(r"[0-9]{1,16}", raw) or not 0 < int(raw) < 2**52:
                raise ValueError(f"آیدی ردیف {row_number} باید یک عدد صحیح معتبر باشد.")
            ids.add(int(raw))
            if len(ids) > MAX_USERS:
                raise ValueError("حداکثر ۱۰۰۰ آیدی یکتا قابل ورود است.")
        if not ids:
            raise ValueError("هیچ آیدی‌ای در فایل پیدا نشد.")
        return sorted(ids)
    finally:
        workbook.close()


def workbook_bytes(sheets):
    workbook = Workbook(write_only=True)
    from openpyxl.cell import WriteOnlyCell

    for title, headers, rows in sheets:
        sheet = workbook.create_sheet(title)
        sheet.sheet_view.rightToLeft = True
        sheet.freeze_panes = "A2"
        sheet.append(headers)
        for row in rows:
            cells = []
            for value in row:
                cell = WriteOnlyCell(sheet, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"
                cells.append(cell)
            sheet.append(cells)
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


async def telegram_call(method, *args, **kwargs):
    for attempt in range(5):
        try:
            return await method(*args, **kwargs)
        except RetryAfter as error:
            if attempt == 4:
                raise
            delay = error.retry_after
            await asyncio.sleep((delay.total_seconds() if hasattr(delay, "total_seconds") else delay) + 1)


async def read_membership(bot, chat_id, user_id):
    for attempt in range(3):
        try:
            member = await telegram_call(bot.get_chat_member, chat_id, user_id)
            break
        except BadRequest:
            return None, "قابل تأیید نیست"
        except NetworkError:
            if attempt == 2:
                return None, "قابل تأیید نیست"
            await asyncio.sleep(2 ** (attempt + 1))
        except TelegramError:
            return None, "قابل تأیید نیست"

    active = member.status in {"creator", "administrator", "member"}
    if member.status == "restricted":
        active = getattr(member, "is_member", False)
    return member, "عضو است" if active else "عضو نیست"


class WatchAdmin:
    def __init__(self, db_file, admin_id):
        self.db_file = db_file
        self.admin_id = admin_id
        self.scan_task = None
        self.purge_task = None

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.db_file, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init(self):
        with self.db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS watched_users (
                    user_id INTEGER PRIMARY KEY, full_name TEXT, username TEXT, enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS watch_groups (chat_id INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS watch_group_archive (chat_id INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS watch_membership (
                    user_id INTEGER, chat_id INTEGER, status TEXT, checked_at TEXT,
                    PRIMARY KEY (user_id, chat_id)
                );
                CREATE TABLE IF NOT EXISTS watched_messages (
                    chat_id INTEGER, message_id INTEGER, user_id INTEGER, sent_at TEXT,
                    kind TEXT, body TEXT, PRIMARY KEY (chat_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS watched_messages_user
                    ON watched_messages(user_id, chat_id);
                CREATE INDEX IF NOT EXISTS sensitive_logs_user
                    ON logs(user_id, chat_id);
                INSERT OR IGNORE INTO watch_group_archive(chat_id)
                    SELECT chat_id FROM watch_groups
                    UNION SELECT chat_id FROM watch_membership
                    UNION SELECT chat_id FROM watched_messages;
                CREATE TABLE IF NOT EXISTS watch_scan_progress (
                    id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL,
                    total INTEGER NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
                    unknown INTEGER NOT NULL DEFAULT 0, chat_id INTEGER
                );
                CREATE TABLE IF NOT EXISTS watch_scan_group_results (
                    chat_id INTEGER PRIMARY KEY, total INTEGER NOT NULL,
                    members INTEGER NOT NULL DEFAULT 0, nonmembers INTEGER NOT NULL DEFAULT 0,
                    unknown INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS watch_scan_unknown_ids (
                    chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS watch_purge_archive (
                    id INTEGER PRIMARY KEY, user_id INTEGER, chat_id INTEGER,
                    created_at TEXT, snapshot TEXT, status TEXT, result TEXT
                );
            """)
            if "enabled" not in {row["name"] for row in conn.execute("PRAGMA table_info(watched_users)")}:
                conn.execute("ALTER TABLE watched_users ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
            conn.execute("UPDATE watch_scan_progress SET state='interrupted' WHERE state='running'")

    def is_admin(self, update):
        return bool(
            update.effective_user and update.effective_user.id == self.admin_id
            and update.effective_chat and update.effective_chat.type == "private"
        )

    def register(self, app):
        private_admin = filters.ChatType.PRIVATE & filters.User(user_id=self.admin_id)
        app.add_handler(CommandHandler("watchgroups", self.select_groups, filters=private_admin))
        app.add_handler(CommandHandler("watchoff", self.stop_group, filters=private_admin))
        app.add_handler(CommandHandler("watchscan", self.scan, filters=private_admin))
        app.add_handler(CommandHandler("watchid", self.check_user, filters=private_admin))
        app.add_handler(CommandHandler("watchstatus", self.scan_status, filters=private_admin))
        app.add_handler(CommandHandler("watchreport", self.report, filters=private_admin))
        app.add_handler(CommandHandler("purge", self.purge, filters=private_admin))
        app.add_handler(MessageHandler(private_admin & filters.Document.ALL, self.import_xlsx))
        app.add_handler(CallbackQueryHandler(self.confirm_purge, pattern=r"^wpurge:-?[0-9]+:[0-9]+$"))
        app.add_handler(CallbackQueryHandler(self.archive_button, pattern=r"^warchive:(?:page:[0-9]+|group:-[0-9]+)$"))
        # A separate handler group lets the original moderation handlers also see text.
        app.add_handler(MessageHandler(filters.ChatType.GROUPS, self.capture), group=-1)

    async def import_xlsx(self, update, context):
        message = update.effective_message
        document = message.document
        if not (document.file_name or "").lower().endswith(".xlsx"):
            await message.reply_text("یک فایل با پسوند xlsx بفرست.")
            return
        if document.file_size is not None and document.file_size > MAX_UPLOAD:
            await message.reply_text("حداکثر حجم فایل ۲ مگابایت است.")
            return
        attachment = await document.get_file()
        payload = await attachment.download_as_bytearray()
        if len(payload) > MAX_UPLOAD:
            await message.reply_text("حداکثر حجم فایل ۲ مگابایت است.")
            return
        try:
            ids = await asyncio.to_thread(parse_ids, payload)
        except (ValueError, BadZipFile, InvalidFileException) as error:
            await message.reply_text(f"فایل پذیرفته نشد. {error}")
            return
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = {row[0] for row in conn.execute("SELECT user_id FROM watched_users WHERE enabled=1")}
            total = len(existing.union(ids))
            if total <= MAX_USERS:
                conn.executemany("""INSERT INTO watched_users(user_id) VALUES (?)
                    ON CONFLICT(user_id) DO UPDATE SET enabled=1""", [(uid,) for uid in ids])
        if total > MAX_USERS:
            await message.reply_text("لیست تحت نظر با این فایل از ۱۰۰۰ آیدی بیشتر می‌شود.")
        else:
            await message.reply_text(f"{len(set(ids) - existing)} آیدی جدید اضافه شد. مجموع آیدی‌ها {total} است.")

    async def select_groups(self, update, context):
        message = update.effective_message
        if (self.scan_task and not self.scan_task.done()) or (self.purge_task and not self.purge_task.done()):
            await message.reply_text("بعد از تمام شدن عملیات جاری، گروه‌های فعال را تغییر بده.")
            return
        if not context.args:
            with self.db() as conn:
                current = [str(row[0]) for row in conn.execute("SELECT chat_id FROM watch_groups ORDER BY chat_id")]
            await message.reply_text(
                "گروه‌های انتخاب‌شده: " + ("، ".join(current) or "هنوز انتخاب نشده")
                + "\nبرای انتخاب، ۱ تا ۳ آیدی از /groups را بعد از /watchgroups وارد کن."
            )
            return
        if not all(re.fullmatch(r"-[0-9]{1,16}", arg) for arg in context.args):
            await message.reply_text("آیدی هر گروه باید عدد منفی باشد. آیدی‌ها را از /groups بردار.")
            return
        ids = sorted(set(map(int, context.args)))
        if not 1 <= len(context.args) <= MAX_ACTIVE_GROUPS or len(ids) != len(context.args) or any(gid >= 0 for gid in ids):
            await message.reply_text("هر بار ۱ تا ۳ آیدی منفی و متفاوت وارد کن.")
            return
        titles = {}
        for gid in ids:
            try:
                chat = await telegram_call(context.bot.get_chat, gid)
                member = await telegram_call(context.bot.get_chat_member, gid, context.bot.id)
            except TelegramError:
                await message.reply_text(f"دسترسی به گروه {gid} تأیید نشد.")
                return
            if chat.type not in ("group", "supergroup") or member.status != "administrator":
                await message.reply_text(f"ربات باید در گروه {gid} مدیر باشد.")
                return
            titles[gid] = chat.title
        with self.db() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO groups(chat_id, title, joined_at) VALUES (?, ?, ?)",
                [(gid, titles[gid], utc_now()) for gid in ids],
            )
            conn.execute("DELETE FROM watch_groups")
            conn.executemany("INSERT INTO watch_groups VALUES (?)", [(gid,) for gid in ids])
            conn.executemany("INSERT OR IGNORE INTO watch_group_archive VALUES (?)", [(gid,) for gid in ids])
        await message.reply_text(f"{len(ids)} گروه فعال شد. برای بررسی عضویت /watchscan را بزن.")

    async def stop_group(self, update, context):
        message = update.effective_message
        if (self.scan_task and not self.scan_task.done()) or (self.purge_task and not self.purge_task.done()):
            await message.reply_text("ابتدا صبر کن عملیات جاری تمام شود.")
            return
        with self.db() as conn:
            conn.execute("DELETE FROM watch_groups")
        await message.reply_text("ثبت فهرست تحت نظر متوقف شد. گزارش‌های ذخیره‌شده در /watchreport هستند.")

    async def capture(self, update, context):
        # Edits don't create another stored message. Channel authors have no personal sender ID.
        message = update.message
        if not message or not message.from_user or message.sender_chat:
            return
        kind = "text" if message.text else next((key for key in MEDIA_FIELDS if getattr(message, key, None)), None)
        if not kind:
            return
        user = message.from_user
        with self.db() as conn:
            saved = conn.execute("""
                INSERT OR IGNORE INTO watched_messages
                SELECT ?, ?, watched_users.user_id, ?, ?, ?
                FROM watched_users JOIN watch_groups ON watch_groups.chat_id = ?
                WHERE watched_users.user_id = ? AND watched_users.enabled=1
                """, (message.chat_id, message.message_id, message.date.isoformat(),
                      kind, message.text or message.caption or "", message.chat_id, user.id))
            if saved.rowcount:
                conn.execute("UPDATE watched_users SET full_name=?, username=? WHERE user_id=?",
                             (user.full_name, user.username, user.id))

    @staticmethod
    def single_user_id(args):
        if len(args or []) != 1:
            return None
        digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
        raw = args[0].translate(digits)
        if re.fullmatch(r"[0-9]{1,16}", raw) and 0 < int(raw) < 2**52:
            return int(raw)
        return None

    def update_user_watch(self, uid, enabled):
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT enabled FROM watched_users WHERE user_id=?", (uid,)).fetchone()
            if not enabled:
                if current and current[0]:
                    conn.execute("UPDATE watched_users SET enabled=0 WHERE user_id=?", (uid,))
                    return "ثبت پیام تازه متوقف شد. گزارش‌های قبلی در آرشیو هستند.", False
                return "ثبت پیام برای این آیدی فعال نیست.", False
            if current and current[0]:
                return "ثبت پیام برای این آیدی از قبل فعال است.", True
            active = conn.execute("SELECT COUNT(*) FROM watched_users WHERE enabled=1").fetchone()[0]
            if active >= MAX_USERS:
                return "ثبت پیام شروع نشد. فهرست فعال به سقف ۱۰۰۰ آیدی رسیده است.", False
            conn.execute("""INSERT INTO watched_users(user_id) VALUES (?)
                ON CONFLICT(user_id) DO UPDATE SET enabled=1""", (uid,))
            return "ثبت پیام‌های تازهٔ این آیدی در گروه‌های فعال شروع شد.", True

    async def set_user_watch(self, update, context, *, enabled):
        if not self.is_admin(update):
            return
        uid = self.single_user_id(context.args)
        if uid is None:
            await update.effective_message.reply_text("یک آیدی عددی معتبر بفرست.")
            return
        result, _ = self.update_user_watch(uid, enabled)
        await update.effective_message.reply_text(result)

    async def check_user(self, update, context, *, start_watch=False):
        if not self.is_admin(update):
            return
        message = update.effective_message
        uid = self.single_user_id(context.args)
        if uid is None:
            await message.reply_text("یک آیدی عددی معتبر بفرست. مثال: /watchid 123456789")
            return
        with self.db() as conn:
            groups = conn.execute("""
                SELECT w.chat_id, COALESCE(g.title, '') AS title
                FROM watch_groups w LEFT JOIN groups g USING(chat_id)
                ORDER BY w.chat_id
                """).fetchall()
        if not groups:
            await message.reply_text("اول با دکمهٔ «انتخاب گروه‌ها» یک گروه فعال کن.")
            return

        watch_note, enrolled = self.update_user_watch(uid, True) if start_watch else ("", False)
        found_user = None
        lines = []
        for index, (gid, title) in enumerate(groups):
            if index:
                await asyncio.sleep(SCAN_INTERVAL)
            member, status = await read_membership(context.bot, gid, uid)
            if member:
                found_user = member.user
            if enrolled:
                with self.db() as conn:
                    stored_status = "عضو" if status == "عضو است" else status
                    conn.execute("INSERT OR REPLACE INTO watch_membership VALUES (?, ?, ?, ?)",
                                 (uid, gid, stored_status, utc_now()))
                    if member:
                        conn.execute("UPDATE watched_users SET full_name=?, username=? WHERE user_id=?",
                                     (member.user.full_name, member.user.username, uid))
            display_status = f"{status} {UNKNOWN_MEMBERSHIP_NOTE}" if member is None else status
            lines.append(f"• {title[:100] or 'گروه'} ({gid}) — {display_status}")

        result = [f"🔍 آیدی عددی: {uid}"]
        if found_user:
            result.append(f"نام: {found_user.full_name}")
            if found_user.username:
                result.append(f"نام کاربری: @{found_user.username}")
        if watch_note:
            lines.extend(["", watch_note])
        await telegram_call(message.reply_text, "\n".join([*result, "", *lines]))

    async def scan(self, update, context):
        message = update.effective_message
        if self.scan_task and not self.scan_task.done():
            await message.reply_text("بررسی عضویت در حال اجراست.")
            return
        with self.db() as conn:
            users = [row[0] for row in conn.execute("SELECT user_id FROM watched_users WHERE enabled=1 ORDER BY user_id")]
            groups = [row[0] for row in conn.execute("SELECT chat_id FROM watch_groups ORDER BY chat_id")]
        if not users or not groups:
            await message.reply_text("ابتدا فایل آیدی‌ها را بفرست و گروه‌ها را با /watchgroups انتخاب کن.")
            return
        if len(groups) > MAX_ACTIVE_GROUPS:
            await message.reply_text("برای شروع، ۱ تا ۳ گروه را دوباره با /watchgroups انتخاب کن.")
            return
        total = len(users) * len(groups)
        with self.db() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO watch_scan_progress (id, state, total, chat_id)
                VALUES (1, 'running', ?, ?)
                """, (total, groups[0]))
            conn.execute("DELETE FROM watch_scan_group_results")
            conn.execute("DELETE FROM watch_scan_unknown_ids")
            conn.executemany("INSERT INTO watch_scan_group_results(chat_id, total) VALUES (?, ?)",
                             [(gid, len(users)) for gid in groups])
        self.scan_task = context.application.create_task(self.scan_memberships(context.bot, users, groups))
        await message.reply_text(f"بررسی {total} عضویت در پس‌زمینه شروع شد.")

    async def scan_memberships(self, bot, users, groups):
        failures = 0
        state = "interrupted"
        try:
            for gid in groups:
                with self.db() as conn:
                    conn.execute("UPDATE watch_scan_progress SET chat_id=? WHERE id=1", (gid,))
                for uid in users:
                    member, status = await read_membership(bot, gid, uid)
                    if member is None:
                        failures += 1
                    if status == "عضو است":
                        status = "عضو"
                    with self.db() as conn:
                        conn.execute("INSERT OR REPLACE INTO watch_membership VALUES (?, ?, ?, ?)",
                                     (uid, gid, status, utc_now()))
                        if member:
                            conn.execute("UPDATE watched_users SET full_name=?, username=? WHERE user_id=?",
                                         (member.user.full_name, member.user.username, uid))
                        conn.execute("""UPDATE watch_scan_progress
                            SET completed=completed+1, unknown=? WHERE id=1""", (failures,))
                        conn.execute("""UPDATE watch_scan_group_results
                            SET members=members+?, nonmembers=nonmembers+?, unknown=unknown+?
                            WHERE chat_id=?""",
                            (int(status == "عضو"), int(status == "عضو نیست"), int(member is None), gid))
                        if member is None:
                            conn.execute("INSERT OR IGNORE INTO watch_scan_unknown_ids VALUES (?, ?)", (gid, uid))
                    await asyncio.sleep(SCAN_INTERVAL)
            state = "completed"
        finally:
            with self.db() as conn:
                conn.execute("UPDATE watch_scan_progress SET state=? WHERE id=1", (state,))
        await telegram_call(bot.send_message, self.admin_id, f"بررسی تمام شد. موارد تأییدنشده: {failures}\nگزارش: /watchreport")

    async def scan_status(self, update, context):
        if not self.is_admin(update):
            return
        with self.db() as conn:
            conn.execute("BEGIN")
            progress = conn.execute("SELECT * FROM watch_scan_progress WHERE id=1").fetchone()
            results = conn.execute("""
                SELECT r.*, COALESCE(g.title, '') AS title
                FROM watch_scan_group_results r LEFT JOIN groups g USING(chat_id)
                ORDER BY r.chat_id
                """).fetchall()
            unknown_ids = {}
            for gid, uid in conn.execute(
                "SELECT chat_id, user_id FROM watch_scan_unknown_ids ORDER BY chat_id, user_id"
            ):
                unknown_ids.setdefault(gid, []).append(str(uid))
        if not progress or not results:
            await update.effective_message.reply_text(
                "هنوز نتیجه‌ای برای نمایش نیست. «🔍 بررسی عضویت» را بزن."
            )
            return
        labels = {"running": "در حال بررسی", "completed": "تمام شده", "interrupted": "ناتمام"}
        lines = [
            "📋 نتیجه بررسی یوزرهای وارد شده",
            f"وضعیت: {labels[progress['state']]}",
            f"بررسی‌شده: {progress['completed']} از {progress['total']} بررسی عضویت",
        ]
        for row in results:
            pending = row["total"] - row["members"] - row["nonmembers"] - row["unknown"]
            lines.extend([
                "",
                f"👥 {row['title'][:100] or 'گروه'} ({row['chat_id']})",
                f"✅ عضو بودند: {row['members']}",
                f"❌ عضو نبودند: {row['nonmembers']}",
                f"❔ قابل تأیید نبودند: {row['unknown']} {UNKNOWN_MEMBERSHIP_NOTE}",
                f"⌛ هنوز بررسی نشده: {pending}",
            ])
            ids = unknown_ids.get(row["chat_id"], [])
            if ids:
                lines.append("آیدی‌های تأییدنشده: " + "، ".join(ids))
            if len(ids) < row["unknown"]:
                lines.append("برای نمایش آیدی‌های ثبت‌نشدهٔ این نوبت، بررسی عضویت را دوباره اجرا کن.")

        message = update.effective_message
        report = "\n".join(lines)
        if len(report.encode("utf-16-le")) // 2 <= 4096:
            await telegram_call(message.reply_text, report)
        else:
            await telegram_call(
                message.reply_document, BytesIO(report.encode("utf-8-sig")),
                filename="membership-results.txt",
                caption="نتیجهٔ کامل بررسی همراه با آیدی‌های تأییدنشده",
            )

    def archive_keyboard(self, page):
        page_size = 8
        with self.db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM watch_group_archive").fetchone()[0]
            if not total:
                return None
            last_page = (total - 1) // page_size
            page = min(page, last_page)
            groups = conn.execute("""
                SELECT w.chat_id, COALESCE(g.title, '') AS title
                FROM watch_group_archive w LEFT JOIN groups g USING(chat_id)
                ORDER BY w.rowid DESC LIMIT ? OFFSET ?
                """, (page_size, page * page_size)).fetchall()
        buttons = [[InlineKeyboardButton(
            f"{title[:36]} ({gid})" if title else str(gid), callback_data=f"warchive:group:{gid}"
        )] for gid, title in groups]
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton("صفحهٔ قبل", callback_data=f"warchive:page:{page-1}"))
        if page < last_page:
            navigation.append(InlineKeyboardButton("صفحهٔ بعد", callback_data=f"warchive:page:{page+1}"))
        if navigation:
            buttons.append(navigation)
        return InlineKeyboardMarkup(buttons)

    async def pick_report_group(self, update, context):
        if not self.is_admin(update):
            return
        markup = self.archive_keyboard(0)
        if markup is None:
            await update.effective_message.reply_text("هنوز گروهی در آرشیو نیست.")
        else:
            await update.effective_message.reply_text("برای دریافت اکسل، یک گروه را انتخاب کن.", reply_markup=markup)

    async def archive_button(self, update, context):
        query = update.callback_query
        if not self.is_admin(update):
            await query.answer("مجوز نداری.", show_alert=True)
            return
        await query.answer()
        _, action, value = query.data.split(":")
        if action == "page":
            await query.edit_message_reply_markup(reply_markup=self.archive_keyboard(int(value)))
            return
        output = await asyncio.to_thread(self.build_report, int(value))
        if output is None:
            await query.message.reply_text("گروه در آرشیو پیدا نشد.")
        else:
            await telegram_call(query.message.reply_document, output, filename=f"watch-report-{value}.xlsx")

    async def report(self, update, context):
        message = update.effective_message
        args = context.args or []
        if len(args) > 1 or (args and not re.fullmatch(r"-[0-9]{1,16}", args[0])):
            await message.reply_text("برای همهٔ گروه‌ها /watchreport و برای یک گروه /watchreport GROUP_ID را بزن.")
            return
        gid = int(args[0]) if args else None
        output = await asyncio.to_thread(self.build_report, gid)
        if output is None:
            await message.reply_text("گروهی با این مشخصات در آرشیو نیست.")
            return
        await telegram_call(message.reply_document, output, filename="watch-report.xlsx")

    def build_report(self, gid=None):
        where = " WHERE w.chat_id = ?" if gid is not None else ""
        params = (gid,) if gid is not None else ()
        with self.db() as conn:
            conn.execute("BEGIN")
            groups = conn.execute("""
                SELECT w.chat_id, COALESCE(g.title, '') AS title
                FROM watch_group_archive w LEFT JOIN groups g USING(chat_id)
                """ + where + " ORDER BY w.chat_id", params).fetchall()
            if not groups:
                return None
            users = conn.execute("SELECT * FROM watched_users ORDER BY user_id").fetchall()
            checks = {(r["user_id"], r["chat_id"]): r for r in conn.execute("""
                SELECT c.* FROM watch_membership c JOIN watch_group_archive w USING(chat_id)
                """ + where, params)}
            messages = conn.execute("""
                SELECT m.*, COALESCE(g.title, '') AS title
                FROM watched_messages m JOIN watch_group_archive w USING(chat_id)
                LEFT JOIN groups g USING(chat_id)
                """ + where + " ORDER BY m.user_id, m.sent_at, m.message_id", params).fetchall()
        counts = {}
        statuses = []
        summaries = []
        for row in messages:
            uid = row["user_id"]
            counts[uid] = counts.get(uid, 0) + 1
        for user in users:
            uid, name, username, enabled = user
            memberships = []
            for gid, title in groups:
                result = checks.get((uid, gid))
                status = result["status"] if result else "بررسی نشده"
                display_status = f"{status} {UNKNOWN_MEMBERSHIP_NOTE}" if status == "قابل تأیید نیست" else status
                statuses.append((str(uid), title, str(gid), display_status, result["checked_at"] if result else ""))
                if status == "عضو":
                    memberships.append(f"{title} ({gid})")
            profile = f"https://t.me/{username}" if username else f"tg://user?id={uid}"
            summaries.append((str(uid), name, username, profile, "، ".join(memberships), counts.get(uid, 0), "فعال" if enabled else "متوقف"))
        message_rows = ((str(row["user_id"]), row["title"], str(row["chat_id"]), row["message_id"],
                         row["sent_at"], row["kind"], row["body"]) for row in messages)
        return workbook_bytes([
            ("کاربران", ("user_id", "نام کامل", "یوزرنیم", "لینک پروفایل", "عضویت در آخرین بررسی", "تعداد پیام", "ثبت پیام تازه"), summaries),
            ("عضویت", ("user_id", "گروه", "آیدی گروه", "وضعیت", "زمان بررسی UTC"), statuses),
            ("پیام‌ها", ("user_id", "گروه", "آیدی گروه", "شناسه پیام", "زمان", "نوع", "متن یا کپشن"), message_rows),
        ])

    async def purge(self, update, context):
        message = update.effective_message
        if len(context.args) != 2 or not re.fullmatch(r"[0-9]{1,16}", context.args[0]) or not re.fullmatch(r"-[0-9]{1,16}", context.args[1]):
            await message.reply_text("روش استفاده\n/purge USER_ID GROUP_ID")
            return
        uid, gid = map(int, context.args)
        if uid <= 0 or uid >= 2**52 or uid in (self.admin_id, context.bot.id):
            await message.reply_text("آیدی کاربر برای این عملیات معتبر نیست.")
            return
        with self.db() as conn:
            selected = conn.execute("SELECT 1 FROM watch_groups WHERE chat_id=?", (gid,)).fetchone()
        if not selected:
            await message.reply_text("پاک‌سازی فقط در گروه‌های انتخاب‌شده در /watchgroups ممکن است.")
            return
        await message.reply_text(
            f"ابتدا پیام‌های ذخیره‌شدهٔ {uid} در گروه {gid} بایگانی می‌شوند. سپس حذف بررسی می‌شود.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("تأیید پاک‌سازی", callback_data=f"wpurge:{gid}:{uid}")
            ]]),
        )

    async def confirm_purge(self, update, context):
        if not self.is_admin(update):
            await update.callback_query.answer("مجوز نداری.", show_alert=True)
            return
        query = update.callback_query
        if self.purge_task and not self.purge_task.done():
            await query.answer("یک عملیات پاک‌سازی در حال اجراست.", show_alert=True)
            return
        _, gid, uid = query.data.split(":")
        self.purge_task = context.application.create_task(self.run_purge(context.bot, int(gid), int(uid)))
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=None)

    async def run_purge(self, bot, gid, uid):
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM watch_groups WHERE chat_id=?", (gid,)).fetchone():
                rows = []
            else:
                rows = [dict(row) for row in conn.execute("""
                    SELECT message_id, sent_at, kind, body FROM watched_messages WHERE user_id=? AND chat_id=?
                    UNION ALL
                    SELECT l.message_id, l.created_at, 'text', l.message FROM logs l
                    WHERE l.user_id=? AND l.chat_id=? AND l.message_id IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM watched_messages w WHERE w.chat_id=l.chat_id AND w.message_id=l.message_id)
                    GROUP BY l.message_id ORDER BY message_id
                    """, (uid, gid, uid, gid))]
            if rows:
                cursor = conn.execute("INSERT INTO watch_purge_archive(user_id, chat_id, created_at, snapshot, status) VALUES (?,?,?,?,?)",
                                      (uid, gid, utc_now(), json.dumps(rows, ensure_ascii=False), "archived"))
                archive_id = cursor.lastrowid
        if not rows:
            await telegram_call(bot.send_message, self.admin_id, "پیام ذخیره‌شده‌ای در گروه انتخاب‌شده پیدا نشد.")
            return
        failures = []
        deleted = 0
        banned = False
        note = ""
        try:
            output = await asyncio.to_thread(workbook_bytes, [("مستند پاک‌سازی",
                ("آیدی کاربر", "آیدی گروه", "شناسه پیام", "زمان", "نوع", "متن"),
                ((str(uid), str(gid), row["message_id"], row["sent_at"], row["kind"], row["body"]) for row in rows))])
            await telegram_call(bot.send_document, self.admin_id, output, filename=f"purge-{archive_id}.xlsx")
            chat = await telegram_call(bot.get_chat, gid)
            rights = await telegram_call(bot.get_chat_member, gid, bot.id)
            if not getattr(rights, "can_delete_messages", False):
                raise ValueError("ربات مجوز حذف پیام ندارد.")
            for row in rows:
                try:
                    await telegram_call(bot.delete_message, gid, row["message_id"])
                    deleted += 1
                except TelegramError as error:
                    failures.append((row["message_id"], str(error)))
                await asyncio.sleep(DELETE_INTERVAL)
            if chat.type == "supergroup":
                note = "بن انجام نشد. تلگرام برای سوپرگروه گزینهٔ ابطال پیام‌ها را اجباری می‌کند."
            elif not getattr(rights, "can_restrict_members", False):
                note = "بن انجام نشد. ربات مجوز محدود کردن عضو را ندارد."
            elif failures:
                note = "بن انجام نشد چون حذف همهٔ پیام‌های بایگانی‌شده تأیید نشد."
            else:
                await telegram_call(bot.ban_chat_member, gid, uid, revoke_messages=False)
                banned = True
        except (TelegramError, ValueError) as error:
            note = str(error)
        finally:
            with self.db() as conn:
                conn.execute("UPDATE watch_purge_archive SET status=?, result=? WHERE id=?",
                             ("completed" if banned else "partial",
                              json.dumps({"deleted": deleted, "failed": failures, "banned": banned, "note": note}, ensure_ascii=False),
                              archive_id))
        await telegram_call(bot.send_message, self.admin_id,
                            f"مستند {archive_id} | حذف‌شده {deleted} از {len(rows)} | بن {'انجام شد' if banned else 'انجام نشد'}\n{note}")
