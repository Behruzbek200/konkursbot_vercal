import os
import re
import io
import time
import sqlite3
import secrets
import threading
import logging
from datetime import datetime, timedelta, timezone

import openpyxl
import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
from flask import Flask, request, abort

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    psycopg2 = None

# ==============================================================================
# 1. ASOSIY SOZLAMALAR (VERCEL ENVIRONMENT VARIABLES)
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8000000000:AAH_YOUR_BOT_TOKEN_HERE")
BOT_USERNAME = os.getenv("BOT_USERNAME", "KonkursProBot").lstrip("@")
SUPER_ADMINS = [
    int(x.strip())
    for x in os.getenv("SUPER_ADMINS", "123456789").split(",")
    if x.strip().isdigit()
]
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = bool(DATABASE_URL and psycopg2 is not None)
SQLITE_PATH = "/tmp/konkurs_pro.db"

TZ_TASHKENT = timezone(timedelta(hours=5))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("KonkursVercelBot")

# Vercel serverless muhitida threaded=False bo'lishi shart!
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=False)
app = Flask(__name__)
db_lock = threading.RLock()

user_states = {}
broadcast_control = {"running": False, "stop": False, "sent": 0, "failed": 0, "blocked": 0, "total": 0}


# ==============================================================================
# 2. VAQT VA YORDAMCHI FUNKSIYALAR (UTC+5 TOSHKENT)
# ==============================================================================
def now_uz() -> datetime:
    return datetime.now(TZ_TASHKENT)


def now_str() -> str:
    return now_uz().strftime("%Y-%m-%d %H:%M:%S")


def get_period_bounds(period: str):
    now = now_uz()
    if period == "daily":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "weekly":
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "monthly":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        return None
    return start.strftime("%Y-%m-%d %H:%M:%S")


def esc(text) -> str:
    if text is None:
        return ""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def user_link(uid: int, full_name: str, username: str = None) -> str:
    name = esc(full_name or f"User {uid}")
    if username:
        return f'<a href="https://t.me/{username}">{name}</a> (@{username})'
    return f'<a href="tg://user?id={uid}">{name}</a>'


# ==============================================================================
# 3. UNIVERSAL MA'LUMOTLAR BAZASI QATLAMI (PostgreSQL + SQLite Fallback)
# ==============================================================================
class DBWrapper:
    def __init__(self):
        if USE_PG:
            self.conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
            self.cur = self.conn.cursor()
        else:
            self.conn = sqlite3.connect(SQLITE_PATH, check_same_thread=False, timeout=30)
            self.conn.row_factory = sqlite3.Row
            self.cur = self.conn.cursor()

    def _adapt(self, sql: str) -> str:
        if USE_PG:
            return sql.replace("?", "%s")
        return sql

    def execute(self, sql: str, params=()):
        self.cur.execute(self._adapt(sql), params)
        return self.cur

    def fetchone(self, sql: str, params=()):
        self.execute(sql, params)
        return self.cur.fetchone()

    def fetchall(self, sql: str, params=()):
        self.execute(sql, params)
        return self.cur.fetchall()

    def commit(self):
        self.conn.commit()

    def close(self):
        try:
            self.cur.close()
            self.conn.close()
        except Exception:
            pass


_db_initialized = False


def ensure_db():
    global _db_initialized
    if _db_initialized:
        return
    with db_lock:
        if _db_initialized:
            return
        db = DBWrapper()
        pk_auto = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        bigint = "BIGINT" if USE_PG else "INTEGER"

        tables = [
            f"""CREATE TABLE IF NOT EXISTS users (
                user_id {bigint} PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                invited_by {bigint},
                ref_verified INTEGER DEFAULT 0,
                bonus_points INTEGER DEFAULT 0,
                is_blocked INTEGER DEFAULT 0,
                joined_at TEXT,
                last_active TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS admins (
                user_id {bigint} PRIMARY KEY,
                username TEXT,
                role TEXT DEFAULT 'admin',
                added_by {bigint},
                added_at TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS contests (
                id {pk_auto},
                title TEXT NOT NULL,
                description TEXT,
                prizes TEXT,
                winners_count INTEGER DEFAULT 1,
                media_type TEXT,
                media_id TEXT,
                max_participants INTEGER DEFAULT 0,
                min_referrals INTEGER DEFAULT 0,
                start_at TEXT,
                end_at TEXT,
                status TEXT DEFAULT 'active',
                notified_24h INTEGER DEFAULT 0,
                notified_1h INTEGER DEFAULT 0,
                created_by {bigint},
                created_at TEXT,
                closed_at TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS participants (
                id {pk_auto},
                contest_id INTEGER NOT NULL,
                user_id {bigint} NOT NULL,
                ticket_number INTEGER NOT NULL,
                joined_at TEXT,
                status TEXT DEFAULT 'valid',
                UNIQUE(contest_id, user_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS channels (
                id {pk_auto},
                chat_id TEXT NOT NULL,
                title TEXT NOT NULL,
                invite_link TEXT NOT NULL,
                channel_type TEXT DEFAULT 'public',
                contest_id INTEGER DEFAULT 0,
                is_active INTEGER DEFAULT 1,
                created_at TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS join_requests (
                chat_id TEXT NOT NULL,
                user_id {bigint} NOT NULL,
                requested_at TEXT,
                PRIMARY KEY(chat_id, user_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS referrals (
                id {pk_auto},
                referrer_id {bigint} NOT NULL,
                referred_id {bigint} NOT NULL UNIQUE,
                contest_id INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                points INTEGER DEFAULT 1,
                created_at TEXT,
                verified_at TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS winners (
                id {pk_auto},
                contest_id INTEGER NOT NULL,
                user_id {bigint} NOT NULL,
                place INTEGER NOT NULL,
                is_reserve INTEGER DEFAULT 0,
                prize_delivered INTEGER DEFAULT 0,
                selected_at TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS support_tickets (
                id {pk_auto},
                user_id {bigint} NOT NULL,
                message TEXT,
                admin_reply TEXT,
                status TEXT DEFAULT 'open',
                created_at TEXT
            )""",
            f"""CREATE TABLE IF NOT EXISTS audit_logs (
                id {pk_auto},
                admin_id {bigint},
                action TEXT,
                details TEXT,
                created_at TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )""",
        ]

        for ddl in tables:
            db.execute(ddl)

        defaults = {
            "notify_new_user": "0",
            "notify_ref": "1",
            "rules_text": (
                "📜 <b>Konkurs qoidalari:</b>\n"
                "1. Barcha majburiy kanal va guruhlarga obuna bo‘lish (yoki zayavkali kanalga so‘rov yuborish) shart.\n"
                "2. Soxta akkauntlar aniqlansa, ishtirok bekor qilinadi.\n"
                "3. G‘oliblar tasodifiy qur'a (secrets) orqali adolatli aniqlanadi."
            ),
            "rating_prizes": "🏆 Haftalik va oylik TOP referalchilar uchun maxsus sovrinlar administrator tomonidan e'lon qilinadi!",
        }
        for k, v in defaults.items():
            if USE_PG:
                db.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING", (k, v))
            else:
                db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))

        for sa in SUPER_ADMINS:
            if USE_PG:
                db.execute(
                    "INSERT INTO admins(user_id, role, added_by, added_at) VALUES (?, 'superadmin', ?, ?) ON CONFLICT (user_id) DO NOTHING",
                    (sa, sa, now_str()),
                )
            else:
                db.execute(
                    "INSERT OR IGNORE INTO admins(user_id, role, added_by, added_at) VALUES (?, 'superadmin', ?, ?)",
                    (sa, sa, now_str()),
                )

        db.commit()
        db.close()
        _db_initialized = True


def log_audit(admin_id: int, action: str, details: str = ""):
    db = DBWrapper()
    db.execute(
        "INSERT INTO audit_logs(admin_id, action, details, created_at) VALUES (?, ?, ?, ?)",
        (admin_id, action, details, now_str()),
    )
    db.commit()
    db.close()


def get_setting(key: str, default: str = "") -> str:
    db = DBWrapper()
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (key,))
    db.close()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    db = DBWrapper()
    if USE_PG:
        db.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (key, value),
        )
    else:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (key, value))
    db.commit()
    db.close()


def get_admin_role(user_id: int):
    if user_id in SUPER_ADMINS:
        return "superadmin"
    db = DBWrapper()
    row = db.fetchone("SELECT role FROM admins WHERE user_id=?", (user_id,))
    db.close()
    return row["role"] if row else None


def is_admin(user_id: int) -> bool:
    return get_admin_role(user_id) is not None


def get_active_contest():
    db = DBWrapper()
    row = db.fetchone("SELECT * FROM contests WHERE status IN ('active', 'paused') ORDER BY id DESC LIMIT 1")
    db.close()
    return row


# ==============================================================================
# 4. FOYDALANUVCHI RO'YXATDAN O'TISH VA REFERAL TIZIMI
# ==============================================================================
def register_or_update_user(tg_user, ref_id: int = None):
    uid = tg_user.id
    username = tg_user.username
    full_name = f"{tg_user.first_name or ''} {tg_user.last_name or ''}".strip()
    now = now_str()

    db = DBWrapper()
    existing = db.fetchone("SELECT * FROM users WHERE user_id=?", (uid,))
    if existing:
        db.execute(
            "UPDATE users SET username=?, full_name=?, last_active=? WHERE user_id=?",
            (username, full_name, now, uid),
        )
        db.commit()
        db.close()
        return existing, False

    valid_ref = None
    if ref_id and ref_id != uid:
        inviter = db.fetchone("SELECT user_id, is_blocked FROM users WHERE user_id=?", (ref_id,))
        if inviter and not inviter["is_blocked"]:
            valid_ref = ref_id

    db.execute(
        "INSERT INTO users(user_id, username, full_name, invited_by, joined_at, last_active) VALUES (?, ?, ?, ?, ?, ?)",
        (uid, username, full_name, valid_ref, now, now),
    )

    if valid_ref:
        active = db.fetchone("SELECT id FROM contests WHERE status='active' LIMIT 1")
        cid = active["id"] if active else 0
        if USE_PG:
            db.execute(
                """INSERT INTO referrals(referrer_id, referred_id, contest_id, status, points, created_at)
                   VALUES (?, ?, ?, 'pending', 1, ?) ON CONFLICT (referred_id) DO NOTHING""",
                (valid_ref, uid, cid, now),
            )
        else:
            db.execute(
                """INSERT OR IGNORE INTO referrals(referrer_id, referred_id, contest_id, status, points, created_at)
                   VALUES (?, ?, ?, 'pending', 1, ?)""",
                (valid_ref, uid, cid, now),
            )

    db.commit()
    user_row = db.fetchone("SELECT * FROM users WHERE user_id=?", (uid,))
    db.close()

    if get_setting("notify_new_user") == "1":
        for sa in SUPER_ADMINS:
            try:
                bot.send_message(
                    sa,
                    f"🆕 <b>Yangi foydalanuvchi:</b> {user_link(uid, full_name, username)}\n"
                    f"🆔 ID: <code>{uid}</code> | Taklifchi: <code>{valid_ref or 'Yo‘q'}</code>",
                )
            except Exception:
                pass

    return user_row, True


def verify_user_referral(user_id: int):
    db = DBWrapper()
    user = db.fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))
    if not user or user["ref_verified"] == 1 or not user["invited_by"]:
        db.close()
        return

    ref_row = db.fetchone("SELECT * FROM referrals WHERE referred_id=? AND status='pending'", (user_id,))
    if not ref_row:
        db.close()
        return

    now = now_str()
    active = db.fetchone("SELECT id FROM contests WHERE status='active' LIMIT 1")
    cid = active["id"] if active else ref_row["contest_id"]

    db.execute("UPDATE users SET ref_verified=1 WHERE user_id=?", (user_id,))
    db.execute(
        "UPDATE referrals SET status='verified', contest_id=?, verified_at=? WHERE id=?",
        (cid, now, ref_row["id"]),
    )
    db.commit()
    referrer_id = ref_row["referrer_id"]
    db.close()

    if get_setting("notify_ref") == "1":
        try:
            bot.send_message(
                referrer_id,
                f"🎉 <b>Tabriklaymiz!</b> Siz taklif qilgan do‘stingiz ({esc(user['full_name'])}) "
                f"barcha shartlarni bajardi.\n⭐ Sizga <b>+1 ball</b> qo‘shildi!",
            )
        except Exception:
            pass


# ==============================================================================
# 5. MAJBURIY OBUNA VA ZAYAVKALI (JOIN REQUEST) TEKSHIRUVI
# ==============================================================================
@bot.chat_join_request_handler()
def handle_join_request(req: types.ChatJoinRequest):
    """Zayavkali kanalga so'rov yuborilgan zahoti bazaga yoziladi va obuna bajarilgan hisoblanadi."""
    chat_id = str(req.chat.id)
    uid = req.from_user.id
    db = DBWrapper()
    if USE_PG:
        db.execute(
            """INSERT INTO join_requests(chat_id, user_id, requested_at) VALUES (?, ?, ?)
               ON CONFLICT (chat_id, user_id) DO UPDATE SET requested_at=EXCLUDED.requested_at""",
            (chat_id, uid, now_str()),
        )
    else:
        db.execute(
            "INSERT OR REPLACE INTO join_requests(chat_id, user_id, requested_at) VALUES (?, ?, ?)",
            (chat_id, uid, now_str()),
        )
    db.commit()
    db.close()


def has_sent_join_request(chat_id: str, user_id: int) -> bool:
    db = DBWrapper()
    row = db.fetchone("SELECT 1 FROM join_requests WHERE chat_id=? AND user_id=?", (str(chat_id), user_id))
    db.close()
    return row is not None


def get_required_channels(contest_id: int = 0):
    db = DBWrapper()
    rows = db.fetchall(
        "SELECT * FROM channels WHERE is_active=1 AND (contest_id=0 OR contest_id=?) ORDER BY id ASC",
        (contest_id,),
    )
    db.close()
    return rows


def check_subscriptions(user_id: int, contest_id: int = 0):
    channels = get_required_channels(contest_id)
    missing = []
    errors = []

    for ch in channels:
        chat_id = str(ch["chat_id"])

        # Zayavkali kanalda so'rov yuborilgan bo'lsa -> RUXSAT
        if ch["channel_type"] == "join_request" and has_sent_join_request(chat_id, user_id):
            continue

        try:
            member = bot.get_chat_member(chat_id, user_id)
            if member.status in ("member", "administrator", "creator"):
                continue
            if member.status == "restricted" and getattr(member, "is_member", False):
                continue
            missing.append(ch)
        except ApiTelegramException as e:
            if "user not found" in str(e).lower():
                missing.append(ch)
            else:
                logger.warning(f"Obuna tekshirish xatosi ({chat_id}): {e}")
                errors.append(ch["title"])
        except Exception as e:
            logger.error(f"Obuna xatosi ({chat_id}): {e}")
            errors.append(ch["title"])

    return (len(missing) == 0 and len(errors) == 0), missing, errors


def build_sub_keyboard(missing_channels, callback_data="check_subs"):
    kb = types.InlineKeyboardMarkup(row_width=1)
    for ch in missing_channels:
        prefix = "🔒 So‘rov yuborish:" if ch["channel_type"] == "join_request" else "📢 Obuna bo‘lish:"
        kb.add(types.InlineKeyboardButton(f"{prefix} {ch['title']}", url=ch["invite_link"]))
    kb.add(types.InlineKeyboardButton("✅ Obunani tekshirish", callback_data=callback_data))
    return kb


# ==============================================================================
# 6. REYTING VA DARAJA TIZIMI
# ==============================================================================
def get_user_rank_badge(ref_count: int) -> str:
    if ref_count >= 100:
        return "👑 Afsona"
    elif ref_count >= 50:
        return "💎 Ekspert"
    elif ref_count >= 25:
        return "🥇 Professional"
    elif ref_count >= 10:
        return "🥈 Faol"
    return "🥉 Boshlovchi"


def get_leaderboard(period: str = "all", contest_id: int = 0, limit: int = 20):
    db = DBWrapper()
    if period == "contest" and contest_id:
        rows = db.fetchall(
            """SELECT u.user_id, u.full_name, u.username,
                      COUNT(r.id) AS score,
                      MIN(r.verified_at) AS first_time
               FROM users u
               JOIN referrals r ON r.referrer_id = u.user_id
               WHERE r.status='verified' AND r.contest_id=? AND u.is_blocked=0
               GROUP BY u.user_id, u.full_name, u.username
               ORDER BY score DESC, first_time ASC
               LIMIT ?""",
            (contest_id, limit),
        )
    elif period in ("daily", "weekly", "monthly"):
        since = get_period_bounds(period)
        rows = db.fetchall(
            """SELECT u.user_id, u.full_name, u.username,
                      COUNT(r.id) AS score,
                      MIN(r.verified_at) AS first_time
               FROM users u
               JOIN referrals r ON r.referrer_id = u.user_id
               WHERE r.status='verified' AND r.verified_at >= ? AND u.is_blocked=0
               GROUP BY u.user_id, u.full_name, u.username
               ORDER BY score DESC, first_time ASC
               LIMIT ?""",
            (since, limit),
        )
    else:
        rows = db.fetchall(
            """SELECT u.user_id, u.full_name, u.username,
                      (COUNT(r.id) + u.bonus_points) AS score,
                      COUNT(r.id) AS real_refs,
                      MIN(r.verified_at) AS first_time
               FROM users u
               LEFT JOIN referrals r ON r.referrer_id = u.user_id AND r.status='verified'
               WHERE u.is_blocked=0
               GROUP BY u.user_id, u.full_name, u.username, u.bonus_points
               HAVING (COUNT(r.id) + u.bonus_points) > 0
               ORDER BY score DESC, real_refs DESC, first_time ASC
               LIMIT ?""",
            (limit,),
        )
    db.close()
    return rows


def get_user_stats(user_id: int):
    db = DBWrapper()
    u = db.fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))
    if not u:
        db.close()
        return None

    total_invited = db.fetchone("SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=?", (user_id,))["c"]
    verified_refs = db.fetchone("SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=? AND status='verified'", (user_id,))["c"]
    pending_refs = db.fetchone("SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=? AND status='pending'", (user_id,))["c"]

    daily_refs = db.fetchone(
        "SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=? AND status='verified' AND verified_at>=?",
        (user_id, get_period_bounds("daily")),
    )["c"]
    weekly_refs = db.fetchone(
        "SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=? AND status='verified' AND verified_at>=?",
        (user_id, get_period_bounds("weekly")),
    )["c"]
    monthly_refs = db.fetchone(
        "SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=? AND status='verified' AND verified_at>=?",
        (user_id, get_period_bounds("monthly")),
    )["c"]

    participations = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE user_id=? AND status='valid'", (user_id,))["c"]
    wins = db.fetchone("SELECT COUNT(*) AS c FROM winners WHERE user_id=? AND is_reserve=0", (user_id,))["c"]
    total_points = verified_refs + u["bonus_points"]

    rank_row = db.fetchone(
        """SELECT COUNT(*) + 1 AS rnk FROM (
             SELECT u2.user_id
             FROM users u2
             LEFT JOIN referrals r2 ON r2.referrer_id = u2.user_id AND r2.status='verified'
             WHERE u2.is_blocked=0
             GROUP BY u2.user_id, u2.bonus_points
             HAVING (COUNT(r2.id) + u2.bonus_points) > ?
           ) AS sub""",
        (total_points,),
    )
    overall_rank = rank_row["rnk"] if total_points > 0 else "—"
    db.close()

    return {
        "user": u,
        "total_invited": total_invited,
        "verified_refs": verified_refs,
        "pending_refs": pending_refs,
        "daily_refs": daily_refs,
        "weekly_refs": weekly_refs,
        "monthly_refs": monthly_refs,
        "total_points": total_points,
        "participations": participations,
        "wins": wins,
        "overall_rank": overall_rank,
        "badge": get_user_rank_badge(verified_refs),
    }


# ==============================================================================
# 7. FOYDALANUVCHI MENYULARI
# ==============================================================================
def main_user_keyboard(user_id: int):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(types.KeyboardButton("🎁 Faol konkurs"), types.KeyboardButton("🎟 Mening ishtirokim"))
    kb.add(types.KeyboardButton("👥 Referal tizimi"), types.KeyboardButton("🏆 Reyting"))
    kb.add(types.KeyboardButton("🥇 G‘oliblar"), types.KeyboardButton("📊 Statistika"))
    kb.add(types.KeyboardButton("👤 Mening profilim"), types.KeyboardButton("📞 Yordam"))
    if is_admin(user_id):
        kb.add(types.KeyboardButton("🛡 Admin Panel"))
    return kb


def is_blocked_user(user_id: int) -> bool:
    if is_admin(user_id):
        return False
    db = DBWrapper()
    row = db.fetchone("SELECT is_blocked FROM users WHERE user_id=?", (user_id,))
    db.close()
    return bool(row and row["is_blocked"])


@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message):
    uid = message.from_user.id
    user_states.pop(uid, None)

    ref_id = None
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            ref_id = int(parts[1].replace("ref_", "").strip())
        except ValueError:
            ref_id = None

    user_row, _ = register_or_update_user(message.from_user, ref_id)
    if user_row["is_blocked"] and not is_admin(uid):
        bot.send_message(uid, "⛔ Siz botdan bloklangansiz.")
        return

    active = get_active_contest()
    contest_banner = ""
    if active:
        contest_banner = (
            f"\n\n🔥 <b>Hozirgi faol konkurs:</b> {esc(active['title'])}\n"
            f"🎁 <b>Sovrinlar:</b> {esc(active['prizes'])}\n"
            f"👇 Qatnashish uchun <b>«🎁 Faol konkurs»</b> tugmasini bosing!"
        )

    bot.send_message(
        uid,
        f"🎉 <b>Assalomu alaykum, {esc(message.from_user.first_name)}!</b>\n\n"
        f"Rasmiy <b>KONKURS PLATFORMASI</b>ga xush kelibsiz!\n"
        f"Konkurslarda qatnashing, do‘stlaringizni taklif qiling va TOP reytingdan joy oling!"
        f"{contest_banner}",
        reply_markup=main_user_keyboard(uid),
    )


@bot.message_handler(func=lambda m: m.text == "🎁 Faol konkurs")
def menu_active_contest(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    register_or_update_user(message.from_user)

    contest = get_active_contest()
    if not contest:
        bot.send_message(uid, "📭 <b>Hozirda faol konkurs mavjud emas.</b>\nTez orada yangi sovrinli konkurs boshlanadi!")
        return

    db = DBWrapper()
    p_count = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE contest_id=? AND status='valid'", (contest["id"],))["c"]
    my_part = db.fetchone("SELECT * FROM participants WHERE contest_id=? AND user_id=?", (contest["id"], uid))
    db.close()

    status_badge = "🟢 Faol" if contest["status"] == "active" else "⏸ Vaqtincha to‘xtatilgan"
    limit_str = f"{p_count} / {contest['max_participants']}" if contest["max_participants"] > 0 else f"{p_count} nafar"
    ref_req_str = f"\n👥 <b>Referal sharti:</b> kamida {contest['min_referrals']} ta do‘st" if contest["min_referrals"] > 0 else ""

    caption = (
        f"🎁 <b>{esc(contest['title'])}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{esc(contest['description'])}\n\n"
        f"🏆 <b>Sovrinlar:</b> {esc(contest['prizes'])}\n"
        f"🥇 <b>G‘oliblar soni:</b> {contest['winners_count']} nafar\n"
        f"👥 <b>Ishtirokchilar:</b> {limit_str}\n"
        f"⏳ <b>Tugash vaqti:</b> {esc(contest['end_at'])}\n"
        f"📡 <b>Holati:</b> {status_badge}{ref_req_str}\n"
        f"━━━━━━━━━━━━━━━━━━"
    )

    kb = types.InlineKeyboardMarkup(row_width=2)
    if my_part and my_part["status"] == "valid":
        kb.add(
            types.InlineKeyboardButton(
                f"✅ Siz ishtirokchisiz (Chipta #{my_part['ticket_number']})",
                callback_data=f"my_ticket:{contest['id']}",
            )
        )
    elif contest["status"] == "active":
        kb.add(types.InlineKeyboardButton("🎯 Konkursda qatnashish", callback_data=f"join_contest:{contest['id']}"))

    kb.add(
        types.InlineKeyboardButton("🏆 Konkurs TOP-10", callback_data=f"contest_top:{contest['id']}"),
        types.InlineKeyboardButton("📜 Qoidalar", callback_data="show_rules"),
    )

    if contest["media_type"] == "photo" and contest["media_id"]:
        bot.send_photo(uid, contest["media_id"], caption=caption, reply_markup=kb)
    elif contest["media_type"] == "video" and contest["media_id"]:
        bot.send_video(uid, contest["media_id"], caption=caption, reply_markup=kb)
    else:
        bot.send_message(uid, caption, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "show_rules")
def cb_show_rules(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    bot.send_message(call.from_user.id, get_setting("rules_text"))


@bot.callback_query_handler(func=lambda c: c.data.startswith("my_ticket:"))
def cb_my_ticket(call: types.CallbackQuery):
    cid = int(call.data.split(":")[1])
    db = DBWrapper()
    part = db.fetchone("SELECT * FROM participants WHERE contest_id=? AND user_id=?", (cid, call.from_user.id))
    db.close()
    if part:
        bot.answer_callback_query(call.id, f"🎟 Chipta raqamingiz: #{part['ticket_number']}\nSana: {part['joined_at']}", show_alert=True)
    else:
        bot.answer_callback_query(call.id, "Ma'lumot topilmadi.", show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("join_contest:"))
def cb_join_contest(call: types.CallbackQuery):
    uid = call.from_user.id
    cid = int(call.data.split(":")[1])
    register_or_update_user(call.from_user)

    if is_blocked_user(uid):
        bot.answer_callback_query(call.id, "⛔ Siz bloklangansiz.", show_alert=True)
        return

    contest = get_active_contest()
    if not contest or contest["id"] != cid or contest["status"] != "active":
        bot.answer_callback_query(call.id, "❌ Bu konkurs hozirda faol emas.", show_alert=True)
        return

    db = DBWrapper()
    existing = db.fetchone("SELECT * FROM participants WHERE contest_id=? AND user_id=?", (cid, uid))
    p_count = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE contest_id=? AND status='valid'", (cid,))["c"]
    db.close()

    if existing:
        if existing["status"] == "disqualified":
            bot.answer_callback_query(call.id, "⛔ Siz konkursdan chetlatilgansiz.", show_alert=True)
        else:
            bot.answer_callback_query(call.id, f"✅ Siz allaqachon qatnashgansiz! Raqamingiz: #{existing['ticket_number']}", show_alert=True)
        return

    if contest["max_participants"] > 0 and p_count >= contest["max_participants"]:
        bot.answer_callback_query(call.id, "⚠️ Ishtirokchilar limiti to‘lgan!", show_alert=True)
        return

    all_ok, missing, errors = check_subscriptions(uid, cid)
    if not all_ok:
        bot.answer_callback_query(call.id, "⚠️ Avval barcha kanallarga obuna bo‘ling!")
        err_note = f"\n⚠️ Tekshiruv xatoligi: {', '.join(esc(x) for x in errors)}" if errors else ""
        bot.send_message(
            uid,
            "📡 <b>Konkursda qatnashish uchun quyidagi kanal va guruhlarga obuna bo‘ling:</b>\n\n"
            "🔒 <i>Eslatma: Zayavkali kanallarda «Qo‘shilish uchun so‘rov yuborish» tugmasini bosishingiz kifoya "
            "(admin tasdiqlashini kutish shart emas), so‘ng «✅ Obunani tekshirish» tugmasini bosing.</i>"
            f"{err_note}",
            reply_markup=build_sub_keyboard(missing, f"join_contest:{cid}"),
        )
        return

    verify_user_referral(uid)

    if contest["min_referrals"] > 0:
        db = DBWrapper()
        c_refs = db.fetchone(
            "SELECT COUNT(*) AS c FROM referrals WHERE referrer_id=? AND contest_id=? AND status='verified'",
            (uid, cid),
        )["c"]
        db.close()
        if c_refs < contest["min_referrals"]:
            ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
            bot.answer_callback_query(call.id, "👥 Referal sharti bajarilmagan!", show_alert=True)
            bot.send_message(
                uid,
                f"👥 <b>Referal sharti talab qilinadi!</b>\n"
                f"Kamida <b>{contest['min_referrals']} ta</b> do‘st taklif qilishingiz kerak.\n"
                f"📊 Natijangiz: <b>{c_refs} / {contest['min_referrals']}</b>\n\n"
                f"🔗 <code>{ref_link}</code>",
            )
            return

    db = DBWrapper()
    last_num = db.fetchone("SELECT COALESCE(MAX(ticket_number), 0) AS m FROM participants WHERE contest_id=?", (cid,))["m"]
    ticket_num = last_num + 1
    db.execute(
        "INSERT INTO participants(contest_id, user_id, ticket_number, joined_at, status) VALUES (?, ?, ?, ?, 'valid')",
        (cid, uid, ticket_num, now_str()),
    )
    db.commit()
    db.close()

    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    bot.answer_callback_query(call.id, "🎉 Tabriklaymiz! Siz konkursga qo‘shildingiz!")
    bot.send_message(
        uid,
        f"🎉 <b>Tabriklaymiz! Siz konkurs ishtirokchisiga aylandingiz!</b>\n\n"
        f"🎁 <b>Konkurs:</b> {esc(contest['title'])}\n"
        f"🎟 <b>Ishtirokchi raqamingiz:</b> <code>#{ticket_num}</code>\n\n"
        f"👥 Do‘stlaringizni taklif qilib reytingda <b>TOP-1</b> bo‘ling (+1 ball har bir do‘st uchun):\n"
        f"🔗 <code>{ref_link}</code>",
    )


@bot.message_handler(func=lambda m: m.text == "🎟 Mening ishtirokim")
def menu_my_participation(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    db = DBWrapper()
    rows = db.fetchall(
        """SELECT p.*, c.title
           FROM participants p JOIN contests c ON c.id = p.contest_id
           WHERE p.user_id=? ORDER BY p.id DESC LIMIT 10""",
        (uid,),
    )
    win_ids = {r["contest_id"] for r in db.fetchall("SELECT contest_id FROM winners WHERE user_id=? AND is_reserve=0", (uid,))}
    db.close()

    if not rows:
        bot.send_message(uid, "📭 Siz hali hech bir konkursda qatnashmagansiz.")
        return

    lines = ["🎟 <b>Mening konkurslardagi ishtirokim:</b>\n"]
    for r in rows:
        win_badge = " 🏆 <b>G‘OLIB!</b>" if r["contest_id"] in win_ids else ""
        st = "✅ Tasdiqlangan" if r["status"] == "valid" else "⛔ Chetlatilgan"
        lines.append(f"• <b>{esc(r['title'])}</b>{win_badge}\n  🎫 Chipta: <code>#{r['ticket_number']}</code> | {st}")
    bot.send_message(uid, "\n\n".join(lines))


@bot.message_handler(func=lambda m: m.text == "👥 Referal tizimi")
def menu_referrals(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    register_or_update_user(message.from_user)
    stats = get_user_stats(uid)
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"

    text = (
        f"👥 <b>REFERAL TIZIMI (1 do‘st = 1 ball)</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🔗 <b>Shaxsiy havolangiz:</b>\n<code>{ref_link}</code>\n\n"
        f"• Jami taklif qilinganlar: <b>{stats['total_invited']}</b>\n"
        f"• ✅ Tasdiqlangan (+1 ball): <b>{stats['verified_refs']}</b>\n"
        f"• ⏳ Obuna kutilmoqda: <b>{stats['pending_refs']}</b>\n"
        f"• ⭐ Umumiy ball: <b>{stats['total_points']}</b>\n"
        f"• 🎖 Daraja: <b>{stats['badge']}</b>"
    )
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📤 Do‘stlarga ulashish", url=f"https://t.me/share/url?url={ref_link}&text=Konkursda%20qatnashing!"))
    bot.send_message(uid, text, reply_markup=kb)


@bot.message_handler(func=lambda m: m.text == "🏆 Reyting")
def menu_rating(message: types.Message):
    if not is_blocked_user(message.from_user.id):
        send_rating_view(message.from_user.id, "all")


def send_rating_view(chat_id: int, period: str, msg_id: int = None):
    active = get_active_contest()
    cid = active["id"] if active else 0
    titles = {
        "daily": "📅 BUGUNGI TOP-20 (Kunlik reyting)",
        "weekly": "📆 HAFTALIK TOP-20 (Dushanbadan)",
        "monthly": "🗓 OYLIK TOP-20 (Shu oy)",
        "all": "🏆 UMUMIY TOP-20 (Barcha vaqt)",
        "contest": f"🎯 KONKURS TOP-20 ({esc(active['title']) if active else 'Faol konkurs yo‘q'})",
    }
    rows = get_leaderboard(period, cid, limit=20)
    stats = get_user_stats(chat_id)

    lines = [f"<b>{titles.get(period, '🏆 REYTING')}</b>\n━━━━━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("\n📭 Hozircha reyting ma'lumotlari yo‘q.")
    else:
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        for idx, r in enumerate(rows, 1):
            prefix = medals.get(idx, f"<b>{idx}.</b>")
            lines.append(f"{prefix} {user_link(r['user_id'], r['full_name'], r['username'])} — <b>{r['score']} ball</b>")

    if stats:
        lines.append(
            f"\n━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Sizning natijangiz:</b> {stats['total_points']} ball | Umumiy o‘rningiz: <b>#{stats['overall_rank']}</b>\n"
            f"🎁 <i>{esc(get_setting('rating_prizes'))}</i>"
        )

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("📅 Kunlik TOP", callback_data="rate:daily"),
        types.InlineKeyboardButton("📆 Haftalik TOP", callback_data="rate:weekly"),
    )
    kb.add(
        types.InlineKeyboardButton("🗓 Oylik TOP", callback_data="rate:monthly"),
        types.InlineKeyboardButton("🏆 Umumiy TOP", callback_data="rate:all"),
    )
    if active:
        kb.add(types.InlineKeyboardButton("🎯 Hozirgi konkurs TOP", callback_data="rate:contest"))

    text = "\n".join(lines)
    if msg_id:
        try:
            bot.edit_message_text(text, chat_id, msg_id, reply_markup=kb)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("rate:"))
def cb_rating_switch(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    send_rating_view(call.from_user.id, call.data.split(":")[1], call.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("contest_top:"))
def cb_contest_top(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    send_rating_view(call.from_user.id, "contest")


@bot.message_handler(func=lambda m: m.text == "🥇 G‘oliblar")
def menu_winners(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    db = DBWrapper()
    contests = db.fetchall("SELECT * FROM contests WHERE status='finished' ORDER BY id DESC LIMIT 5")
    if not contests:
        db.close()
        bot.send_message(uid, "📭 Hozircha yakunlangan konkurslar va g‘oliblar tarixi yo‘q.")
        return

    lines = ["🥇 <b>OXIRGI KONKURSLAR G‘OLIBLARI:</b>\n"]
    for c in contests:
        w_rows = db.fetchall(
            """SELECT w.*, u.full_name, u.username
               FROM winners w JOIN users u ON u.user_id = w.user_id
               WHERE w.contest_id=? AND w.is_reserve=0 ORDER BY w.place ASC""",
            (c["id"],),
        )
        lines.append(f"🎁 <b>{esc(c['title'])}</b>")
        for w in w_rows:
            deliv = "✅ Topshirildi" if w["prize_delivered"] else "⏳ Jarayonda"
            lines.append(f"   {w['place']}-o‘rin: {user_link(w['user_id'], w['full_name'], w['username'])} ({deliv})")
        lines.append("")
    db.close()
    bot.send_message(uid, "\n".join(lines))


@bot.message_handler(func=lambda m: m.text == "📊 Statistika")
def menu_public_stats(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    db = DBWrapper()
    total_u = db.fetchone("SELECT COUNT(*) AS c FROM users")["c"]
    today_u = db.fetchone("SELECT COUNT(*) AS c FROM users WHERE joined_at >= ?", (get_period_bounds("daily"),))["c"]
    total_c = db.fetchone("SELECT COUNT(*) AS c FROM contests")["c"]
    total_p = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE status='valid'")["c"]
    total_r = db.fetchone("SELECT COUNT(*) AS c FROM referrals WHERE status='verified'")["c"]
    db.close()

    bot.send_message(
        uid,
        f"📊 <b>UMUMIY STATISTIKA</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 Jami foydalanuvchilar: <b>{total_u}</b> (Bugun: <b>+{today_u}</b>)\n"
        f"🎁 Jami konkurslar: <b>{total_c}</b>\n"
        f"🎟 Jami ishtirokchilar: <b>{total_p}</b>\n"
        f"🤝 Tasdiqlangan referallar: <b>{total_r}</b>",
    )


@bot.message_handler(func=lambda m: m.text == "👤 Mening profilim")
def menu_profile(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    register_or_update_user(message.from_user)
    st = get_user_stats(uid)
    u = st["user"]

    bot.send_message(
        uid,
        f"👤 <b>MENING PROFILIM</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"🆔 Telegram ID: <code>{u['user_id']}</code>\n"
        f"📛 Ism: <b>{esc(u['full_name'])}</b>\n"
        f"🔗 Username: @{u['username'] or 'yo‘q'}\n"
        f"🎖 Daraja: <b>{st['badge']}</b>\n"
        f"⭐ Umumiy ball: <b>{st['total_points']}</b> | Reyting: <b>#{st['overall_rank']}</b>\n"
        f"👥 Referallar: <b>{st['verified_refs']}</b> (Bugun: {st['daily_refs']} | Hafta: {st['weekly_refs']} | Oy: {st['monthly_refs']})\n"
        f"🎟 Konkurslar: <b>{st['participations']}</b> | G‘alabalar: <b>{st['wins']}</b>",
    )


@bot.message_handler(func=lambda m: m.text == "📞 Yordam")
def menu_support(message: types.Message):
    uid = message.from_user.id
    if is_blocked_user(uid):
        return
    user_states[uid] = {"step": "support_msg"}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(uid, "📞 <b>Administratorga murojaat yuborish</b>\nXabaringizni matn ko‘rinishida yozing:", reply_markup=kb)


# ==============================================================================
# 8. ADMINISTRATOR PANELI
# ==============================================================================
def admin_main_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(types.KeyboardButton("🎁 Konkurs boshqaruvi"), types.KeyboardButton("📡 Majburiy obunalar"))
    kb.add(types.KeyboardButton("🏆 G‘oliblar va Qur'a"), types.KeyboardButton("📈 Reyting boshqaruvi"))
    kb.add(types.KeyboardButton("👥 Foydalanuvchilar"), types.KeyboardButton("📢 Ommaviy xabar"))
    kb.add(types.KeyboardButton("📊 Kengaytirilgan stat"), types.KeyboardButton("📩 Murojaatlar"))
    kb.add(types.KeyboardButton("👨‍💻 Adminlar"), types.KeyboardButton("📁 Konkurs arxivi"))
    kb.add(types.KeyboardButton("⚙️ Bot sozlamalari"), types.KeyboardButton("💾 Backup va Excel"))
    kb.add(types.KeyboardButton("🔙 Foydalanuvchi menyusi"))
    return kb


@bot.message_handler(func=lambda m: m.text == "🛡 Admin Panel")
def menu_admin_panel(message: types.Message):
    uid = message.from_user.id
    role = get_admin_role(uid)
    if not role:
        return
    user_states.pop(uid, None)
    bot.send_message(uid, f"🛡 <b>ADMIN PANEL</b> ({role.upper()})", reply_markup=admin_main_keyboard())


@bot.message_handler(func=lambda m: m.text == "🔙 Foydalanuvchi menyusi")
def menu_back_to_user(message: types.Message):
    uid = message.from_user.id
    user_states.pop(uid, None)
    bot.send_message(uid, "👤 Foydalanuvchi menyusi:", reply_markup=main_user_keyboard(uid))


# --- 8.1. KONKURS BOSHQARUVI ---
@bot.message_handler(func=lambda m: m.text == "🎁 Konkurs boshqaruvi" and is_admin(m.from_user.id))
def admin_contest_menu(message: types.Message):
    uid = message.from_user.id
    active = get_active_contest()
    kb = types.InlineKeyboardMarkup(row_width=2)
    if active:
        db = DBWrapper()
        p_cnt = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE contest_id=? AND status='valid'", (active["id"],))["c"]
        db.close()
        st_label = "🟢 Faol" if active["status"] == "active" else "⏸ To‘xtatilgan"
        text = (
            f"🎁 <b>HOZIRGI KONKURS (#{active['id']})</b>\n"
            f"📌 Nomi: <b>{esc(active['title'])}</b> ({st_label})\n"
            f"🏆 Sovrin: {esc(active['prizes'])}\n"
            f"👥 Ishtirokchilar: <b>{p_cnt}</b> | Tugash: {active['end_at']}\n\n"
            f"<i>⚠️ Yangi konkurs ochilsa, avvalgisi bekor qilinib arxivga o‘tadi.</i>"
        )
        if active["status"] == "active":
            kb.add(types.InlineKeyboardButton("⏸ To‘xtatish", callback_data=f"adm_c_pause:{active['id']}"))
        else:
            kb.add(types.InlineKeyboardButton("▶️ Davom ettirish", callback_data=f"adm_c_resume:{active['id']}"))
        kb.add(
            types.InlineKeyboardButton("📢 Kanalga e'lon", callback_data=f"adm_c_publish:{active['id']}"),
            types.InlineKeyboardButton("✏️ Tugash vaqti", callback_data=f"adm_c_edit:{active['id']}"),
        )
        kb.add(
            types.InlineKeyboardButton("❌ Bekor qilish", callback_data=f"adm_c_cancel_ask:{active['id']}"),
            types.InlineKeyboardButton("➕ Yangi (Almashtirish)", callback_data="adm_c_new_confirm"),
        )
    else:
        text = "📭 Hozirda faol konkurs yo‘q."
        kb.add(types.InlineKeyboardButton("➕ Yangi konkurs yaratish", callback_data="adm_c_create"))
    bot.send_message(uid, text, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "adm_c_new_confirm" and is_admin(c.from_user.id))
def cb_adm_c_new_confirm(call: types.CallbackQuery):
    active = get_active_contest()
    bot.answer_callback_query(call.id)
    if not active:
        start_contest_wizard(call.from_user.id)
        return
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("✅ Ha, bekor qilib yangi ochish", callback_data="adm_c_create"),
        types.InlineKeyboardButton("❌ Yo‘q", callback_data="adm_c_keep"),
    )
    bot.send_message(
        call.from_user.id,
        f"⚠️ Hozirgi <b>«{esc(active['title'])}»</b> konkursi bekor qilinib arxivga o‘tadi. Davom etasizmi?",
        reply_markup=kb,
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm_c_keep" and is_admin(c.from_user.id))
def cb_adm_c_keep(call: types.CallbackQuery):
    bot.answer_callback_query(call.id, "Bekor qilindi.")
    bot.delete_message(call.from_user.id, call.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data == "adm_c_create" and is_admin(c.from_user.id))
def cb_adm_c_create(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    start_contest_wizard(call.from_user.id)


def start_contest_wizard(uid: int):
    user_states[uid] = {"step": "c_wiz_title", "data": {}}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(uid, "🎁 <b>YANGI KONKURS (1/7)</b>\nKonkurs nomini kiriting:", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith(("adm_c_pause:", "adm_c_resume:", "adm_c_cancel_do:")) and is_admin(c.from_user.id))
def cb_adm_c_status_ops(call: types.CallbackQuery):
    act, cid_s = call.data.split(":")
    cid = int(cid_s)
    db = DBWrapper()
    if act == "adm_c_pause":
        db.execute("UPDATE contests SET status='paused' WHERE id=?", (cid,))
        msg = "⏸ Konkurs to‘xtatildi."
    elif act == "adm_c_resume":
        db.execute("UPDATE contests SET status='active' WHERE id=?", (cid,))
        msg = "▶️ Konkurs qayta faollashtirildi."
    else:
        db.execute("UPDATE contests SET status='cancelled', closed_at=? WHERE id=?", (now_str(), cid))
        msg = "❌ Konkurs bekor qilindi va arxivga saqlandi."
    db.commit()
    db.close()
    bot.answer_callback_query(call.id, msg, show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_c_cancel_ask:") and is_admin(c.from_user.id))
def cb_adm_c_cancel_ask(call: types.CallbackQuery):
    cid = int(call.data.split(":")[1])
    bot.answer_callback_query(call.id)
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("✅ Ha, bekor qilinsin", callback_data=f"adm_c_cancel_do:{cid}"),
        types.InlineKeyboardButton("🔙 Yo‘q", callback_data="adm_c_keep"),
    )
    bot.send_message(call.from_user.id, "❌ Rostdan ham konkursni bekor qilmoqchimisiz?", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_c_edit:") and is_admin(c.from_user.id))
def cb_adm_c_edit(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "c_edit_end", "cid": int(call.data.split(":")[1])}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(call.from_user.id, "✏️ Yangi tugash vaqtini kiriting (<code>YYYY-MM-DD HH:MM</code>):", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_c_publish:") and is_admin(c.from_user.id))
def cb_adm_c_publish(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "c_publish_target", "cid": int(call.data.split(":")[1])}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(call.from_user.id, "📢 E'lon yuboriladigan kanal @username yoki Chat ID ni kiriting:", reply_markup=kb)


# --- 8.2. MAJBURIY OBUNALAR (USERNAME YOKI MAXFIY HAVOLA t.me/+... ORQALI) ---
@bot.message_handler(func=lambda m: m.text == "📡 Majburiy obunalar" and is_admin(m.from_user.id))
def admin_channels_menu(message: types.Message):
    uid = message.from_user.id
    db = DBWrapper()
    all_chs = db.fetchall("SELECT * FROM channels WHERE is_active=1 ORDER BY id ASC")
    db.close()

    lines = ["📡 <b>MAJBURIY OBUNA MANZILLARI</b>\n━━━━━━━━━━━━━━━━━━"]
    kb = types.InlineKeyboardMarkup(row_width=1)

    if not all_chs:
        lines.append("📭 Hozircha kanal yoki guruh ulanmagan.")
    else:
        t_map = {"public": "📢 Ommaviy", "private": "🔐 Xususiy", "join_request": "🔒 Zayavkali (Join Request)"}
        for ch in all_chs:
            lines.append(
                f"• <b>{esc(ch['title'])}</b> [{t_map.get(ch['channel_type'], ch['channel_type'])}]\n"
                f"  ID: <code>{esc(ch['chat_id'])}</code> | Havola: {esc(ch['invite_link'])}"
            )
            kb.add(types.InlineKeyboardButton(f"🗑 O‘chirish: {ch['title']}", callback_data=f"adm_ch_del:{ch['id']}"))

    kb.add(types.InlineKeyboardButton("➕ Kanal / Guruh qo‘shish", callback_data="adm_ch_add"))
    if all_chs:
        kb.add(types.InlineKeyboardButton("🔍 Bot admin huquqlarini tekshirish", callback_data="adm_ch_check_rights"))
    bot.send_message(uid, "\n".join(lines), reply_markup=kb, disable_web_page_preview=True)


@bot.callback_query_handler(func=lambda c: c.data == "adm_ch_add" and is_admin(c.from_user.id))
def cb_adm_ch_add(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton("📢 Ommaviy kanal / guruh (@username)", callback_data="adm_ch_type:public"),
        types.InlineKeyboardButton("🔐 Maxfiy kanal / guruh (t.me/+...)", callback_data="adm_ch_type:private"),
        types.InlineKeyboardButton("🔒 Zayavkali kanal (t.me/+... Join Request)", callback_data="adm_ch_type:join_request"),
    )
    bot.send_message(call.from_user.id, "📡 Kanal turini tanlang:", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_ch_type:") and is_admin(c.from_user.id))
def cb_adm_ch_type(call: types.CallbackQuery):
    ch_type = call.data.split(":")[1]
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "ch_smart_input", "data": {"channel_type": ch_type}}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))

    if ch_type == "public":
        prompt = (
            "📢 Ommaviy kanalning <b>@username</b> ini yoki havolasini yuboring:\n"
            "Masalan: <code>@kanal_nomi</code> yoki <code>https://t.me/kanal_nomi</code>\n"
            "<i>(Bot avtomatik kanal nomi va ID sini oladi)</i>"
        )
    else:
        prompt = (
            "🔐 Maxfiy havolani yuboring (masalan: <code>t.me/+100gdsHGjh</code> yoki <code>https://t.me/+100gdsHGjh</code>)\n"
            "<i>⚠️ Eslatma: Botni avval o‘sha kanalga Administrator qilib qo‘ying!</i>"
        )
    bot.send_message(call.from_user.id, prompt, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_ch_del:") and is_admin(c.from_user.id))
def cb_adm_ch_del(call: types.CallbackQuery):
    ch_id = int(call.data.split(":")[1])
    db = DBWrapper()
    db.execute("UPDATE channels SET is_active=0 WHERE id=?", (ch_id,))
    db.commit()
    db.close()
    bot.answer_callback_query(call.id, "🗑 Kanal o‘chirildi.", show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data == "adm_ch_check_rights" and is_admin(c.from_user.id))
def cb_adm_ch_check_rights(call: types.CallbackQuery):
    bot.answer_callback_query(call.id, "Tekshirilmoqda...")
    me = bot.get_me()
    db = DBWrapper()
    chs = db.fetchall("SELECT * FROM channels WHERE is_active=1")
    db.close()
    rep = ["🔍 <b>Botning kanallardagi admin holati:</b>\n"]
    for ch in chs:
        try:
            m = bot.get_chat_member(ch["chat_id"], me.id)
            ok = "✅ Admin" if m.status in ("administrator", "creator") else f"⚠️ Status: {m.status}"
        except Exception as e:
            ok = f"❌ Xato: {esc(str(e)[:45])}"
        rep.append(f"• <b>{esc(ch['title'])}</b>: {ok}")
    bot.send_message(call.from_user.id, "\n".join(rep))


# --- 8.3. G'OLIBLAR VA QUR'A ---
@bot.message_handler(func=lambda m: m.text == "🏆 G‘oliblar va Qur'a" and is_admin(m.from_user.id))
def admin_winners_menu(message: types.Message):
    uid = message.from_user.id
    active = get_active_contest()
    kb = types.InlineKeyboardMarkup(row_width=1)
    if active:
        kb.add(
            types.InlineKeyboardButton(f"🎲 Qur'a tashlash: {active['title']}", callback_data=f"adm_draw_start:{active['id']}"),
            types.InlineKeyboardButton("🔄 Qayta qur'a", callback_data=f"adm_draw_redraw:{active['id']}"),
        )
    kb.add(types.InlineKeyboardButton("📦 Sovrin topshirilganini belgilash", callback_data="adm_prize_deliver_list"))
    bot.send_message(uid, "🏆 <b>G‘OLIBLARNI ANIQLASH VA QUR'A</b>", reply_markup=kb)


def execute_contest_draw(contest_id: int, admin_id: int, is_redraw: bool = False):
    db = DBWrapper()
    contest = db.fetchone("SELECT * FROM contests WHERE id=?", (contest_id,))
    if not contest:
        db.close()
        return False, "Konkurs topilmadi."
    participants = db.fetchall("SELECT * FROM participants WHERE contest_id=? AND status='valid'", (contest_id,))
    db.close()

    if not participants:
        return False, "Konkursda ishtirokchi yo‘q."

    eligible = []
    for p in participants:
        ok, _, _ = check_subscriptions(p["user_id"], contest_id)
        if ok:
            eligible.append(p)

    if not eligible:
        return False, "Shartlarni saqlab qolgan ishtirokchi topilmadi."

    win_count = min(contest["winners_count"], len(eligible))
    pool = list(eligible)
    chosen = []
    for _ in range(win_count):
        pick = secrets.choice(pool)
        chosen.append(pick)
        pool.remove(pick)

    reserves = []
    for _ in range(min(2, len(pool))):
        pick = secrets.choice(pool)
        reserves.append(pick)
        pool.remove(pick)

    now = now_str()
    db = DBWrapper()
    if is_redraw:
        db.execute("DELETE FROM winners WHERE contest_id=?", (contest_id,))
    for idx, p in enumerate(chosen, 1):
        db.execute(
            "INSERT INTO winners(contest_id, user_id, place, is_reserve, selected_at) VALUES (?, ?, ?, 0, ?)",
            (contest_id, p["user_id"], idx, now),
        )
    for idx, p in enumerate(reserves, 1):
        db.execute(
            "INSERT INTO winners(contest_id, user_id, place, is_reserve, selected_at) VALUES (?, ?, ?, 1, ?)",
            (contest_id, p["user_id"], idx, now),
        )
    db.execute("UPDATE contests SET status='finished', closed_at=? WHERE id=?", (now, contest_id))
    db.commit()

    lines = [
        f"🎉 <b>KONKURS YAKUNLANDI! G‘OLIBLAR ANIQLANDI!</b>\n"
        f"🎁 <b>Konkurs:</b> {esc(contest['title'])}\n"
        f"🏆 <b>Sovrinlar:</b> {esc(contest['prizes'])}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🥇 <b>ASOSIY G‘OLIBLAR:</b>"
    ]
    for idx, p in enumerate(chosen, 1):
        u = db.fetchone("SELECT * FROM users WHERE user_id=?", (p["user_id"],))
        lines.append(f"{idx}-o‘rin: {user_link(u['user_id'], u['full_name'], u['username'])} (Chipta <code>#{p['ticket_number']}</code>)")
        try:
            bot.send_message(
                u["user_id"],
                f"🎊 <b>TABRIKLAYMIZ! SIZ G‘OLIB BO‘LDINGIZ!</b>\n🎁 Konkurs: {esc(contest['title'])}\n🏆 O‘rningiz: {idx}-o‘rin",
            )
        except Exception:
            pass
    db.close()
    return True, "\n".join(lines)


@bot.callback_query_handler(func=lambda c: c.data.startswith(("adm_draw_start:", "adm_draw_redraw:")) and is_admin(c.from_user.id))
def cb_adm_draw(call: types.CallbackQuery):
    action, cid_s = call.data.split(":")
    bot.answer_callback_query(call.id, "🎲 Qur'a tashlanmoqda...")
    _, res = execute_contest_draw(int(cid_s), call.from_user.id, action == "adm_draw_redraw")
    bot.send_message(call.from_user.id, res)


@bot.callback_query_handler(func=lambda c: c.data == "adm_prize_deliver_list" and is_admin(c.from_user.id))
def cb_adm_prize_deliver_list(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    db = DBWrapper()
    rows = db.fetchall(
        """SELECT w.id, w.place, w.prize_delivered, u.full_name, c.title
           FROM winners w JOIN users u ON u.user_id = w.user_id JOIN contests c ON c.id = w.contest_id
           WHERE w.is_reserve=0 ORDER BY w.id DESC LIMIT 10"""
    )
    db.close()
    if not rows:
        bot.send_message(call.from_user.id, "📭 G‘oliblar ro‘yxati bo‘sh.")
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    for r in rows:
        st = "✅" if r["prize_delivered"] else "⏳"
        kb.add(types.InlineKeyboardButton(f"{st} {r['title'][:18]} | {r['place']}-o‘rin: {r['full_name']}", callback_data=f"adm_toggle_deliv:{r['id']}"))
    bot.send_message(call.from_user.id, "📦 Sovrin holatini o‘zgartirish:", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_toggle_deliv:") and is_admin(c.from_user.id))
def cb_adm_toggle_deliv(call: types.CallbackQuery):
    wid = int(call.data.split(":")[1])
    db = DBWrapper()
    db.execute("UPDATE winners SET prize_delivered = 1 - prize_delivered WHERE id=?", (wid,))
    db.commit()
    db.close()
    bot.answer_callback_query(call.id, "✅ Yangilandi!", show_alert=True)


# --- 8.4. REYTING BOSHQARUVI ---
@bot.message_handler(func=lambda m: m.text == "📈 Reyting boshqaruvi" and is_admin(m.from_user.id))
def admin_rating_menu(message: types.Message):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("➕ Ball qo‘shish", callback_data="adm_pts:add"),
        types.InlineKeyboardButton("➖ Ball ayirish", callback_data="adm_pts:sub"),
    )
    kb.add(
        types.InlineKeyboardButton("🎁 Reyting sovrinlari", callback_data="adm_rate_prizes"),
        types.InlineKeyboardButton("🏆 TOP-10", callback_data="rate:all"),
    )
    bot.send_message(message.from_user.id, "📈 <b>REYTING VA BALLAR BOSHQARUVI</b>", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_pts:") and is_admin(c.from_user.id))
def cb_adm_pts(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "adm_pts_input", "mode": call.data.split(":")[1]}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(call.from_user.id, "Foydalanuvchi ID (yoki @username) va ballni kiriting:\nMasalan: <code>123456789 5</code>", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "adm_rate_prizes" and is_admin(c.from_user.id))
def cb_adm_rate_prizes(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "adm_set_rate_prizes"}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(call.from_user.id, "🎁 Reyting sovrinlari e'lonini kiriting:", reply_markup=kb)


# --- 8.5. FOYDALANUVCHILAR ---
@bot.message_handler(func=lambda m: m.text == "👥 Foydalanuvchilar" and is_admin(m.from_user.id))
def admin_users_menu(message: types.Message):
    user_states[message.from_user.id] = {"step": "adm_user_search"}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(message.from_user.id, "👥 Foydalanuvchi <b>ID</b> yoki <b>@username</b> ni yuboring:", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith(("adm_u_block:", "adm_u_unblock:", "adm_u_disq:")) and is_admin(c.from_user.id))
def cb_adm_user_action(call: types.CallbackQuery):
    act, tid_s = call.data.split(":")
    tid = int(tid_s)
    db = DBWrapper()
    if act == "adm_u_block":
        db.execute("UPDATE users SET is_blocked=1 WHERE user_id=?", (tid,))
        msg = "⛔ Bloklandi!"
    elif act == "adm_u_unblock":
        db.execute("UPDATE users SET is_blocked=0 WHERE user_id=?", (tid,))
        msg = "✅ Blokdan chiqarildi!"
    else:
        active = get_active_contest()
        if active:
            db.execute("UPDATE participants SET status='disqualified' WHERE contest_id=? AND user_id=?", (active["id"], tid))
        msg = "🚫 Konkursdan chetlatildi!"
    db.commit()
    db.close()
    bot.answer_callback_query(call.id, msg, show_alert=True)


# --- 8.6. OMMAVIY XABAR ---
@bot.message_handler(func=lambda m: m.text == "📢 Ommaviy xabar" and is_admin(m.from_user.id))
def admin_broadcast_menu(message: types.Message):
    user_states[message.from_user.id] = {"step": "adm_bc_message"}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(message.from_user.id, "📢 Barcha foydalanuvchilarga yuboriladigan xabarni yuboring:", reply_markup=kb)


def run_broadcast_sync(from_chat_id: int, message_id: int, admin_id: int):
    db = DBWrapper()
    users = [r["user_id"] for r in db.fetchall("SELECT user_id FROM users WHERE is_blocked=0")]
    db.close()
    sent, blocked, failed = 0, 0, 0
    for uid in users:
        try:
            bot.copy_message(uid, from_chat_id, message_id)
            sent += 1
        except ApiTelegramException as e:
            if e.error_code == 403 or "blocked" in str(e).lower():
                blocked += 1
            else:
                failed += 1
        except Exception:
            failed += 1
        time.sleep(0.03)
    bot.send_message(
        admin_id,
        f"✅ <b>Xabar tarqatish tugadi!</b>\nYetkazildi: <b>{sent}</b> | Bloklagan: <b>{blocked}</b> | Xato: <b>{failed}</b>",
    )


# --- 8.7. KENGAYTIRILGAN STATISTIKA ---
@bot.message_handler(func=lambda m: m.text == "📊 Kengaytirilgan stat" and is_admin(m.from_user.id))
def admin_detailed_stats(message: types.Message):
    db = DBWrapper()
    u_all = db.fetchone("SELECT COUNT(*) AS c FROM users")["c"]
    u_day = db.fetchone("SELECT COUNT(*) AS c FROM users WHERE joined_at>=?", (get_period_bounds("daily"),))["c"]
    u_week = db.fetchone("SELECT COUNT(*) AS c FROM users WHERE joined_at>=?", (get_period_bounds("weekly"),))["c"]
    u_month = db.fetchone("SELECT COUNT(*) AS c FROM users WHERE joined_at>=?", (get_period_bounds("monthly"),))["c"]
    r_ver = db.fetchone("SELECT COUNT(*) AS c FROM referrals WHERE status='verified'")["c"]
    r_pen = db.fetchone("SELECT COUNT(*) AS c FROM referrals WHERE status='pending'")["c"]
    p_all = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE status='valid'")["c"]
    db.close()

    bot.send_message(
        message.from_user.id,
        f"📊 <b>KENGAYTIRILGAN STATISTIKA</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 Jami foydalanuvchilar: <b>{u_all}</b>\n"
        f"   • Bugun: <b>+{u_day}</b> | Hafta: <b>+{u_week}</b> | Oy: <b>+{u_month}</b>\n"
        f"🤝 Referallar: ✅ <b>{r_ver}</b> | ⏳ <b>{r_pen}</b>\n"
        f"🎟 Jami konkurs ishtiroklari: <b>{p_all}</b>",
    )


# --- 8.8. MUROJAATLAR ---
@bot.message_handler(func=lambda m: m.text == "📩 Murojaatlar" and is_admin(m.from_user.id))
def admin_tickets_menu(message: types.Message):
    db = DBWrapper()
    tickets = db.fetchall(
        """SELECT t.*, u.full_name, u.username
           FROM support_tickets t JOIN users u ON u.user_id = t.user_id
           WHERE t.status='open' ORDER BY t.id ASC LIMIT 10"""
    )
    db.close()
    if not tickets:
        bot.send_message(message.from_user.id, "✅ Yangi murojaatlar yo‘q.")
        return
    for t in tickets:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("✍️ Javob yozish", callback_data=f"adm_reply_ticket:{t['id']}"))
        bot.send_message(
            message.from_user.id,
            f"📩 <b>Murojaat #{t['id']}</b>\n👤 {user_link(t['user_id'], t['full_name'], t['username'])}\n💬 <i>{esc(t['message'])}</i>",
            reply_markup=kb,
        )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_reply_ticket:") and is_admin(c.from_user.id))
def cb_adm_reply_ticket(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "adm_ticket_reply_text", "tid": int(call.data.split(":")[1])}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(call.from_user.id, "✍️ Javob matnini kiriting:", reply_markup=kb)


# --- 8.9. ADMINLAR BOSHQARUVI (ID YOKI @USERNAME ORQALI) ---
@bot.message_handler(func=lambda m: m.text == "👨‍💻 Adminlar" and is_admin(m.from_user.id))
def admin_roles_menu(message: types.Message):
    uid = message.from_user.id
    db = DBWrapper()
    rows = db.fetchall("SELECT * FROM admins ORDER BY added_at ASC")
    db.close()

    lines = ["👨‍💻 <b>ADMINISTRATORLAR RO‘YXATI:</b>\n"]
    kb = types.InlineKeyboardMarkup(row_width=1)
    for r in rows:
        uname = f" (@{r['username']})" if r.get("username") else ""
        lines.append(f"• <code>{r['user_id']}</code>{uname} — <b>{r['role'].upper()}</b>")
        if r["user_id"] not in SUPER_ADMINS and get_admin_role(uid) == "superadmin":
            kb.add(types.InlineKeyboardButton(f"🗑 O‘chirish: {r['user_id']}", callback_data=f"adm_del_admin:{r['user_id']}"))

    if get_admin_role(uid) == "superadmin":
        kb.add(types.InlineKeyboardButton("➕ Yangi admin qo‘shish (ID yoki @username)", callback_data="adm_add_admin"))
    bot.send_message(uid, "\n".join(lines), reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "adm_add_admin" and get_admin_role(c.from_user.id) == "superadmin")
def cb_adm_add_admin(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "adm_new_admin_input"}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(
        call.from_user.id,
        "👨‍💻 Yangi adminning <b>Telegram ID</b> raqamini yoki <b>@username</b> ni kiriting.\n\n"
        "Misollar:\n"
        "• <code>987654321</code>\n"
        "• <code>@username</code>\n"
        "• <code>@username moderator</code> (rollar: admin, moderator, operator)",
        reply_markup=kb,
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_del_admin:") and get_admin_role(c.from_user.id) == "superadmin")
def cb_adm_del_admin(call: types.CallbackQuery):
    target = int(call.data.split(":")[1])
    db = DBWrapper()
    db.execute("DELETE FROM admins WHERE user_id=?", (target,))
    db.commit()
    db.close()
    bot.answer_callback_query(call.id, "🗑 Admin o‘chirildi.", show_alert=True)


# --- 8.10. KONKURS ARXIVI ---
@bot.message_handler(func=lambda m: m.text == "📁 Konkurs arxivi" and is_admin(m.from_user.id))
def admin_archive_menu(message: types.Message):
    db = DBWrapper()
    rows = db.fetchall("SELECT * FROM contests WHERE status IN ('finished', 'cancelled') ORDER BY id DESC LIMIT 15")
    lines = ["📁 <b>KONKURSLAR ARXIVI:</b>\n"]
    if not rows:
        lines.append("📭 Arxiv bo‘sh.")
    else:
        for c in rows:
            cnt = db.fetchone("SELECT COUNT(*) AS c FROM participants WHERE contest_id=? AND status='valid'", (c["id"],))["c"]
            st = "🏆 Yakunlangan" if c["status"] == "finished" else "❌ Bekor qilingan"
            lines.append(f"• <b>#{c['id']} {esc(c['title'])}</b> [{st}] — 👥 {cnt} ta")
    db.close()
    bot.send_message(message.from_user.id, "\n".join(lines))


# --- 8.11. BOT SOZLAMALARI ---
@bot.message_handler(func=lambda m: m.text == "⚙️ Bot sozlamalari" and is_admin(m.from_user.id))
def admin_settings_menu(message: types.Message):
    n_ref = "✅ Yoqilgan" if get_setting("notify_ref") == "1" else "❌ O‘chirilgan"
    n_usr = "✅ Yoqilgan" if get_setting("notify_new_user") == "1" else "❌ O‘chirilgan"
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton(f"🔔 Referal xabari: {n_ref}", callback_data="adm_set_tog:notify_ref"),
        types.InlineKeyboardButton(f"🔔 Yangi user xabari: {n_usr}", callback_data="adm_set_tog:notify_new_user"),
        types.InlineKeyboardButton("📜 Qoidalar matnini tahrirlash", callback_data="adm_set_rules"),
    )
    bot.send_message(message.from_user.id, "⚙️ <b>BOT SOZLAMALARI</b>", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm_set_tog:") and is_admin(c.from_user.id))
def cb_adm_set_tog(call: types.CallbackQuery):
    key = call.data.split(":")[1]
    set_setting(key, "0" if get_setting(key, "0") == "1" else "1")
    bot.answer_callback_query(call.id, "✅ O‘zgartirildi!", show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data == "adm_set_rules" and is_admin(c.from_user.id))
def cb_adm_set_rules(call: types.CallbackQuery):
    bot.answer_callback_query(call.id)
    user_states[call.from_user.id] = {"step": "adm_edit_rules_text"}
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(types.KeyboardButton("❌ Bekor qilish"))
    bot.send_message(call.from_user.id, "📜 Yangi qoidalar matnini yuboring:", reply_markup=kb)


# --- 8.12. EXCEL EKSPORT ---
@bot.message_handler(func=lambda m: m.text == "💾 Backup va Excel" and is_admin(m.from_user.id))
def admin_backup_excel(message: types.Message):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📥 Excel hisobot (.xlsx)", callback_data="adm_export_xlsx"))
    bot.send_message(message.from_user.id, "💾 <b>MA'LUMOTLAR EKSPORTI</b>", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "adm_export_xlsx" and is_admin(c.from_user.id))
def cb_adm_export_xlsx(call: types.CallbackQuery):
    bot.answer_callback_query(call.id, "Excel fayl tayyorlanmoqda...")
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Foydalanuvchilar_Reyting"
    ws1.append(["User ID", "Ism", "Username", "Tasdiqlangan Referal", "Bonus Ball", "Jami Ball", "Qo'shilgan sana"])

    db = DBWrapper()
    users = db.fetchall(
        """SELECT u.user_id, u.full_name, u.username,
                  COUNT(r.id) AS refs, u.bonus_points,
                  (COUNT(r.id) + u.bonus_points) AS total_pts, u.joined_at
           FROM users u
           LEFT JOIN referrals r ON r.referrer_id = u.user_id AND r.status='verified'
           GROUP BY u.user_id, u.full_name, u.username, u.bonus_points, u.joined_at
           ORDER BY total_pts DESC"""
    )
    for u in users:
        ws1.append([u["user_id"], u["full_name"], u["username"], u["refs"], u["bonus_points"], u["total_pts"], u["joined_at"]])
    db.close()

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.name = f"konkurs_hisobot_{now_uz().strftime('%Y%m%d_%H%M')}.xlsx"
    bot.send_document(call.from_user.id, buf, caption="📊 Excel hisobot tayyor!")


# ==============================================================================
# 9. BOSQICHMA-BOSQICH KIRITISHLAR (FSM HANDLER)
# ==============================================================================
@bot.message_handler(
    func=lambda m: m.from_user.id in user_states,
    content_types=["text", "photo", "video", "document"],
)
def handle_states(message: types.Message):
    uid = message.from_user.id
    state = user_states.get(uid)
    if not state:
        return

    if message.text == "❌ Bekor qilish":
        user_states.pop(uid, None)
        kb = admin_main_keyboard() if is_admin(uid) else main_user_keyboard(uid)
        bot.send_message(uid, "❌ Amal bekor qilindi.", reply_markup=kb)
        return

    step = state.get("step")

    # --- MUROJAAT ---
    if step == "support_msg":
        if not message.text:
            bot.send_message(uid, "⚠️ Matn kiriting:")
            return
        db = DBWrapper()
        db.execute("INSERT INTO support_tickets(user_id, message, created_at) VALUES (?, ?, ?)", (uid, message.text, now_str()))
        db.commit()
        db.close()
        user_states.pop(uid, None)
        bot.send_message(uid, "✅ Murojaatingiz yuborildi!", reply_markup=main_user_keyboard(uid))

    # --- KONKURS YARATISH ---
    elif step == "c_wiz_title":
        state["data"]["title"] = message.text.strip()
        state["step"] = "c_wiz_desc"
        bot.send_message(uid, "2️⃣ Konkurs tavsifini kiriting:")

    elif step == "c_wiz_desc":
        state["data"]["description"] = message.text.strip()
        state["step"] = "c_wiz_prizes"
        bot.send_message(uid, "3️⃣ Sovrinlar ro‘yxatini kiriting:")

    elif step == "c_wiz_prizes":
        state["data"]["prizes"] = message.text.strip()
        state["step"] = "c_wiz_winners"
        bot.send_message(uid, "4️⃣ Nechta g‘olib tanlansin? (Raqam kiriting):")

    elif step == "c_wiz_winners":
        if not message.text or not message.text.isdigit() or int(message.text) < 1:
            bot.send_message(uid, "⚠️ 1 yoki undan katta raqam kiriting:")
            return
        state["data"]["winners_count"] = int(message.text)
        state["step"] = "c_wiz_min_ref"
        bot.send_message(uid, "5️⃣ Minimal referal sharti nechta bo‘lsin? (Shart bo‘lmasa <code>0</code>):")

    elif step == "c_wiz_min_ref":
        if not message.text or not message.text.isdigit():
            bot.send_message(uid, "⚠️ 0 yoki undan katta raqam kiriting:")
            return
        state["data"]["min_referrals"] = int(message.text)
        state["step"] = "c_wiz_end"
        bot.send_message(
            uid,
            f"6️⃣ Tugash vaqtini kiriting (<code>YYYY-MM-DD HH:MM</code>)\nHozir: <code>{now_uz().strftime('%Y-%m-%d %H:%M')}</code>:",
        )

    elif step == "c_wiz_end":
        try:
            dt = datetime.strptime(message.text.strip(), "%Y-%m-%d %H:%M")
            state["data"]["end_at"] = dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            bot.send_message(uid, "⚠️ Format xato! Masalan: <code>2026-12-20 20:00</code>")
            return
        state["step"] = "c_wiz_media"
        kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
        kb.add(types.KeyboardButton("⏭ Rasmsiz davom etish"), types.KeyboardButton("❌ Bekor qilish"))
        bot.send_message(uid, "7️⃣ Konkurs rasmi/videosini yuboring yoki «⏭ Rasmsiz davom etish» ni bosing:", reply_markup=kb)

    elif step == "c_wiz_media":
        d = state["data"]
        if message.photo:
            d["media_type"], d["media_id"] = "photo", message.photo[-1].file_id
        elif message.video:
            d["media_type"], d["media_id"] = "video", message.video.file_id
        else:
            d["media_type"], d["media_id"] = "none", None

        now = now_str()
        db = DBWrapper()
        db.execute("UPDATE contests SET status='cancelled', closed_at=? WHERE status IN ('active', 'paused')", (now,))
        db.execute(
            """INSERT INTO contests
               (title, description, prizes, winners_count, media_type, media_id,
                min_referrals, start_at, end_at, status, created_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
            (d["title"], d["description"], d["prizes"], d["winners_count"], d["media_type"], d["media_id"], d["min_referrals"], now, d["end_at"], uid, now),
        )
        db.commit()
        db.close()
        user_states.pop(uid, None)
        bot.send_message(uid, "✅ Yangi konkurs yaratildi va faollashtirildi!", reply_markup=admin_main_keyboard())

    # --- KANAL QO'SHISH (USERNAME YOKI MAXFIY HAVOLA t.me/+... ORQALI) ---
    elif step == "ch_smart_input":
        raw = (message.text or "").strip()
        ch_type = state["data"]["channel_type"]

        # 1) Ommaviy kanal (@username yoki https://t.me/username)
        if ch_type == "public":
            clean = re.sub(r"^https?://(t\.me|telegram\.me)/", "", raw).lstrip("@").split("/")[0].split("?")[0]
            if not clean or clean.startswith("+"):
                bot.send_message(uid, "⚠️ Ommaviy kanal uchun @username kiriting (masalan: <code>@kanal</code>):")
                return
            chat_ref = f"@{clean}"
            try:
                chat_obj = bot.get_chat(chat_ref)
                chat_id_str = str(chat_obj.id)
                title = chat_obj.title or chat_ref
                invite_link = f"https://t.me/{clean}"
            except Exception as e:
                bot.send_message(uid, f"❌ Kanal topilmadi yoki bot admin emas: {esc(e)}")
                return

            db = DBWrapper()
            db.execute(
                "INSERT INTO channels(chat_id, title, invite_link, channel_type, contest_id, is_active, created_at) VALUES (?, ?, ?, 'public', 0, 1, ?)",
                (chat_id_str, title, invite_link, now_str()),
            )
            db.commit()
            db.close()
            user_states.pop(uid, None)
            bot.send_message(
                uid,
                f"✅ <b>Ommaviy kanal qo‘shildi!</b>\n📌 Nomi: <b>{esc(title)}</b>\n🆔 ID: <code>{chat_id_str}</code>\n🔗 Havola: {invite_link}",
                reply_markup=admin_main_keyboard(),
            )
            return

        # 2) Maxfiy yoki Zayavkali kanal (t.me/+100gdsHGjh yoki https://t.me/+100gdsHGjh)
        link_match = re.search(r"(https?://)?(t\.me|telegram\.me)/(\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)", raw)
        if not link_match:
            bot.send_message(
                uid,
                "⚠️ Maxfiy havola noto‘g‘ri! Masalan: <code>t.me/+100gdsHGjh</code> yoki <code>https://t.me/+100gdsHGjh</code>",
            )
            return

        full_link = raw if raw.startswith("http") else f"https://{raw}"
        state["data"]["invite_link"] = full_link

        # Agar admin xabarni kanaldan forward qilsa yoki keyingi qadamda kanaldan 1 ta post forward qilsa ID avtomatik olinadi
        state["step"] = "ch_private_forward_or_id"
        bot.send_message(
            uid,
            f"🔗 Havola qabul qilindi: <code>{full_link}</code>\n\n"
            f"Endi bot ushbu kanalni tekshirishi uchun <b>kanaldan istalgan 1 ta postni shu yerga Forward (uzatish) qiling</b> "
            f"yoki kanalning <b>Chat ID</b> raqamini yuboring (masalan: <code>-1001234567890</code>):",
        )

    elif step == "ch_private_forward_or_id":
        chat_id_str = None
        title = None

        if message.forward_from_chat:
            chat_id_str = str(message.forward_from_chat.id)
            title = message.forward_from_chat.title
        elif message.text:
            val = message.text.strip()
            if val.lstrip("-").isdigit():
                chat_id_str = val if val.startswith("-100") else f"-100{val.lstrip('-')}"
                try:
                    c_obj = bot.get_chat(chat_id_str)
                    title = c_obj.title
                except Exception:
                    title = "Maxfiy kanal"

        if not chat_id_str:
            bot.send_message(uid, "⚠️ Kanaldan post forward qiling yoki <code>-100...</code> ko‘rinishidagi ID ni yuboring:")
            return

        d = state["data"]
        db = DBWrapper()
        db.execute(
            "INSERT INTO channels(chat_id, title, invite_link, channel_type, contest_id, is_active, created_at) VALUES (?, ?, ?, ?, 0, 1, ?)",
            (chat_id_str, title or "Maxfiy kanal", d["invite_link"], d["channel_type"], now_str()),
        )
        db.commit()
        db.close()
        user_states.pop(uid, None)
        bot.send_message(
            uid,
            f"✅ <b>Kanal muvaffaqiyatli qo‘shildi!</b>\n"
            f"📌 Nomi: <b>{esc(title)}</b>\n"
            f"🆔 ID: <code>{chat_id_str}</code>\n"
            f"🔗 Havola: {d['invite_link']}",
            reply_markup=admin_main_keyboard(),
        )

    # --- YANGI ADMIN QO'SHISH (ID YOKI @USERNAME ORQALI) ---
    elif step == "adm_new_admin_input":
        parts = (message.text or "").strip().split()
        if not parts:
            return
        ident = parts[0].strip()
        role = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("admin", "moderator", "operator") else "admin"

        target_id = None
        target_username = None

        if ident.isdigit():
            target_id = int(ident)
            db = DBWrapper()
            u_row = db.fetchone("SELECT username FROM users WHERE user_id=?", (target_id,))
            db.close()
            if u_row:
                target_username = u_row["username"]
        else:
            clean_u = ident.lstrip("@")
            target_username = clean_u
            db = DBWrapper()
            u_row = db.fetchone("SELECT user_id, username FROM users WHERE LOWER(username)=LOWER(?)", (clean_u,))
            db.close()
            if u_row:
                target_id = u_row["user_id"]
                target_username = u_row["username"]
            else:
                try:
                    chat_u = bot.get_chat(f"@{clean_u}")
                    target_id = chat_u.id
                    target_username = chat_u.username
                except Exception:
                    bot.send_message(
                        uid,
                        f"❌ <code>@{esc(clean_u)}</code> foydalanuvchisi topilmadi.\n"
                        f"<i>Eslatma: Admin bo‘ladigan odam avval botga /start bosgan bo‘lishi yoki uning ID raqamini yuborishingiz kerak.</i>",
                    )
                    return

        db = DBWrapper()
        if USE_PG:
            db.execute(
                """INSERT INTO admins(user_id, username, role, added_by, added_at) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (user_id) DO UPDATE SET username=EXCLUDED.username, role=EXCLUDED.role""",
                (target_id, target_username, role, uid, now_str()),
            )
        else:
            db.execute(
                "INSERT OR REPLACE INTO admins(user_id, username, role, added_by, added_at) VALUES (?, ?, ?, ?, ?)",
                (target_id, target_username, role, uid, now_str()),
            )
        db.commit()
        db.close()

        user_states.pop(uid, None)
        u_txt = f" (@{target_username})" if target_username else ""
        bot.send_message(
            uid,
            f"✅ <b>Yangi admin qo‘shildi!</b>\n🆔 ID: <code>{target_id}</code>{u_txt}\n🛡 Rol: <b>{role.upper()}</b>",
            reply_markup=admin_main_keyboard(),
        )

    # --- QOLGAN ADMIN HOLATLARI ---
    elif step == "c_edit_end":
        try:
            dt = datetime.strptime(message.text.strip(), "%Y-%m-%d %H:%M")
            new_end = dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            bot.send_message(uid, "⚠️ Format: <code>2026-12-25 21:00</code>")
            return
        db = DBWrapper()
        db.execute("UPDATE contests SET end_at=?, notified_24h=0, notified_1h=0 WHERE id=?", (new_end, state["cid"]))
        db.commit()
        db.close()
        user_states.pop(uid, None)
        bot.send_message(uid, f"✅ Tugash vaqti yangilandi: <code>{new_end}</code>", reply_markup=admin_main_keyboard())

    elif step == "c_publish_target":
        target = message.text.strip()
        db = DBWrapper()
        c = db.fetchone("SELECT * FROM contests WHERE id=?", (state["cid"],))
        db.close()
        if c:
            post_text = (
                f"🎁 <b>{esc(c['title'])}</b>\n\n{esc(c['description'])}\n\n"
                f"🏆 <b>Sovrinlar:</b> {esc(c['prizes'])}\n🥇 <b>G‘oliblar:</b> {c['winners_count']} nafar\n"
                f"⏳ <b>Tugash vaqti:</b> {c['end_at']}\n\n👇 Qatnashish uchun tugmani bosing!"
            )
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("🎯 Konkursda qatnashish", url=f"https://t.me/{BOT_USERNAME}?start=contest"))
            try:
                if c["media_type"] == "photo" and c["media_id"]:
                    bot.send_photo(target, c["media_id"], caption=post_text, reply_markup=kb)
                elif c["media_type"] == "video" and c["media_id"]:
                    bot.send_video(target, c["media_id"], caption=post_text, reply_markup=kb)
                else:
                    bot.send_message(target, post_text, reply_markup=kb)
                bot.send_message(uid, "✅ Kanalga yuborildi!", reply_markup=admin_main_keyboard())
            except Exception as e:
                bot.send_message(uid, f"❌ Xato: {esc(e)}", reply_markup=admin_main_keyboard())
        user_states.pop(uid, None)

    elif step == "adm_pts_input":
        parts = message.text.strip().split()
        if len(parts) != 2 or not parts[1].isdigit():
            bot.send_message(uid, "⚠️ Format: <code>USER_ID BALL</code> (yoki <code>@username BALL</code>)")
            return
        ident, pts = parts[0].lstrip("@"), int(parts[1])
        delta = pts if state["mode"] == "add" else -pts
        db = DBWrapper()
        if ident.isdigit():
            db.execute("UPDATE users SET bonus_points = MAX(0, bonus_points + ?) WHERE user_id=?", (delta, int(ident)))
        else:
            db.execute("UPDATE users SET bonus_points = MAX(0, bonus_points + ?) WHERE LOWER(username)=LOWER(?)", (delta, ident))
        db.commit()
        db.close()
        user_states.pop(uid, None)
        bot.send_message(uid, f"✅ Ball yangilandi ({delta:+}).", reply_markup=admin_main_keyboard())

    elif step == "adm_set_rate_prizes":
        set_setting("rating_prizes", message.text.strip())
        user_states.pop(uid, None)
        bot.send_message(uid, "✅ Reyting sovrinlari matni yangilandi!", reply_markup=admin_main_keyboard())

    elif step == "adm_user_search":
        q = message.text.strip().lstrip("@")
        db = DBWrapper()
        u = db.fetchone("SELECT * FROM users WHERE user_id=?", (int(q),)) if q.isdigit() else db.fetchone("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (q,))
        db.close()
        if not u:
            bot.send_message(uid, "❌ Foydalanuvchi topilmadi.")
            return
        st = get_user_stats(u["user_id"])
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("✅ Blokdan chiqarish" if u["is_blocked"] else "⛔ Bloklash", callback_data=f"{'adm_u_unblock' if u['is_blocked'] else 'adm_u_block'}:{u['user_id']}"),
            types.InlineKeyboardButton("🚫 Konkursdan chetlatish", callback_data=f"adm_u_disq:{u['user_id']}"),
        )
        user_states.pop(uid, None)
        bot.send_message(
            uid,
            f"👤 <b>{esc(u['full_name'])}</b> (<code>{u['user_id']}</code>)\n⭐ Ball: <b>{st['total_points']}</b> | Ref: {st['verified_refs']}",
            reply_markup=admin_main_keyboard(),
        )
        bot.send_message(uid, "Boshqarish:", reply_markup=kb)

    elif step == "adm_bc_message":
        user_states.pop(uid, None)
        bot.send_message(uid, "🚀 Xabar tarqatilmoqda...", reply_markup=admin_main_keyboard())
        run_broadcast_sync(uid, message.message_id, uid)

    elif step == "adm_ticket_reply_text":
        tid = state["tid"]
        db = DBWrapper()
        t = db.fetchone("SELECT * FROM support_tickets WHERE id=?", (tid,))
        if t:
            db.execute("UPDATE support_tickets SET admin_reply=?, status='answered' WHERE id=?", (message.text.strip(), tid))
            db.commit()
        db.close()
        user_states.pop(uid, None)
        if t:
            try:
                bot.send_message(t["user_id"], f"📩 <b>Administrator javobi (#{tid}):</b>\n\n{esc(message.text.strip())}")
            except Exception:
                pass
        bot.send_message(uid, "✅ Javob yuborildi!", reply_markup=admin_main_keyboard())

    elif step == "adm_edit_rules_text":
        set_setting("rules_text", message.text)
        user_states.pop(uid, None)
        bot.send_message(uid, "✅ Qoidalar yangilandi!", reply_markup=admin_main_keyboard())


# ==============================================================================
# 10. VERCEL WEBHOOK VA CRON ENDPOINTLARI
# ==============================================================================
@app.route("/", methods=["GET"])
def index():
    return "KONKURS PRO BOT (Vercel Webhook) ishlamoqda!", 200


@app.route("/set_webhook", methods=["GET"])
def set_webhook():
    ensure_db()
    host = request.headers.get("Host")
    webhook_url = f"https://{host}/webhook"
    bot.remove_webhook()
    time.sleep(0.3)
    ok = bot.set_webhook(
        url=webhook_url,
        allowed_updates=["message", "callback_query", "chat_join_request"],
    )
    return f"Webhook o'rnatildi: {webhook_url} -> {ok}", 200


@app.route("/cron", methods=["GET"])
def cron_check():
    """Tashqi cron-job.org (har 1 daqiqada) chaqirishi uchun avtomatik qur'a va eslatmalar."""
    ensure_db()
    active = get_active_contest()
    if not active or active["status"] != "active":
        return "No active contest", 200

    end_dt = datetime.strptime(active["end_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_TASHKENT)
    diff = (end_dt - now_uz()).total_seconds()

    if diff <= 0:
        _, res_text = execute_contest_draw(active["id"], admin_id=0, is_redraw=False)
        for sa in SUPER_ADMINS:
            try:
                bot.send_message(sa, f"⏰ <b>Avtomatik qur'a natijasi:</b>\n\n{res_text}")
            except Exception:
                pass
        return "Auto draw executed", 200

    return f"Active contest ends in {int(diff)}s", 200


@app.route("/webhook", methods=["POST"])
def telegram_webhook():
    if request.headers.get("content-type") != "application/json":
        abort(403)
    ensure_db()
    json_str = request.get_data().decode("utf-8")
    update = types.Update.de_json(json_str)
    bot.process_new_updates([update])
    return "OK", 200
if __name__ == "__main__":
    ensure_db()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
