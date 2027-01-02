"""提醒的資料表、SQL 與時間計算。時間一律是台灣時間（UTC+8），不看主機時區。"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))
EVERY_DAY = "0123456"  # days 存星期幾的數字，0 = 星期一
MONTH_END = "7"        # 也可以放在 days 裡，代表每個月的最後一天
TITLE_MAX = 50
CATCH_UP = 600         # 重開機器人錯過提醒時，10 分鐘內會補發

SCHEMA = [
    # message_id：設定完成時發的那則訊息，刪除提醒時一起刪；從舊檔案搬來的沒有
    # last_at：上次處理到哪個時間，避免重複發；新增時是建立時間，所以不會補發建立之前的
    """CREATE TABLE IF NOT EXISTS guild_reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
        hour INTEGER NOT NULL, minute INTEGER NOT NULL, days TEXT NOT NULL,
        title TEXT NOT NULL, content TEXT NOT NULL, last_at INTEGER NOT NULL,
        message_id TEXT)""",
    # 按了「私訊提醒我」的人
    """CREATE TABLE IF NOT EXISTS reminder_subs (
        reminder_id INTEGER, user_id TEXT, PRIMARY KEY (reminder_id, user_id))""",
]


def is_day(days, day):
    """day 這天要不要提醒。"""
    month_end = (day + timedelta(days=1)).day == 1
    return str(day.weekday()) in days or MONTH_END in days and month_end


def last_due(reminder, now):
    """到現在為止，最近一次該提醒的時間；今天和昨天都沒有就回傳 None。"""
    today = datetime.fromtimestamp(now, TPE).replace(
        hour=reminder["hour"], minute=reminder["minute"], second=0, microsecond=0)
    for day in (today, today - timedelta(days=1)):
        if day.timestamp() <= now and is_day(reminder["days"], day):
            return int(day.timestamp())
    return None


def parse_old(rem):
    """reminders.json 的一筆 → (頻道, 時, 分, 星期, 標題, 內容)；舊的沒有標題，用內容的開頭代替。
    格式不對就丟出 ValueError 之類的錯誤。"""
    t = datetime.strptime(rem["time"].strip(), "%H:%M")
    freq = rem["freq"].strip()
    days = EVERY_DAY if freq == "daily" else "".join(sorted(set(re.findall(r"[0-6]", freq))))
    if not days:
        raise ValueError(f"看不懂的頻率：{freq}")
    title = " ".join(rem["content"].split())[:TITLE_MAX] or "提醒"
    return str(int(rem["channel_id"])), t.hour, t.minute, days, title, rem["content"]


class ReminderDB:
    def __init__(self, db_path=None):
        if db_path is None:
            from utils.db_manager import DatabaseManager
            db_path = DatabaseManager().db_path
        self.db_path = db_path
        with self._tx() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)
            # 舊資料表補欄位
            if "message_id" not in [r["name"] for r in conn.execute("PRAGMA table_info(guild_reminders)")]:
                conn.execute("ALTER TABLE guild_reminders ADD COLUMN message_id TEXT")

    @contextmanager
    def _tx(self):
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _insert(conn, guild_id, channel_id, hour, minute, days, title, content, now):
        return conn.execute(
            """INSERT INTO guild_reminders (guild_id, channel_id, hour, minute, days, title, content, last_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (str(guild_id), str(channel_id), hour, minute, days, title, content, now)).lastrowid

    def import_json(self, path, now):
        """把舊的 reminders.json 搬進資料庫，原檔改名成 .bak。回傳 (搬了幾筆, 看不懂的)。"""
        if not os.path.exists(path):
            return 0, []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        count, bad = 0, []
        with self._tx() as conn:
            for guild_id, reminders in data.items():
                for rem in reminders:
                    try:
                        self._insert(conn, guild_id, *parse_old(rem), now)
                        count += 1
                    except (ValueError, KeyError, TypeError, AttributeError):
                        bad.append(rem)
        os.replace(path, path + ".bak")
        return count, bad

    def add(self, guild_id, channel_id, hour, minute, days, title, content, now):
        with self._tx() as conn:
            rid = self._insert(conn, guild_id, channel_id, hour, minute, days, title, content, now)
            return dict(conn.execute("SELECT * FROM guild_reminders WHERE id=?", (rid,)).fetchone())

    def edit(self, reminder_id, hour, minute, days, title, content, now):
        """回傳 (改之前, 改之後)，訂閱私訊的人不變；已經刪除就回傳 None。"""
        with self._tx() as conn:
            load = lambda: conn.execute("SELECT * FROM guild_reminders WHERE id=?", (reminder_id,)).fetchone()
            before = load()
            if before is None:
                return None
            conn.execute("""UPDATE guild_reminders SET hour=?, minute=?, days=?, title=?, content=?, last_at=?
                            WHERE id=?""", (hour, minute, days, title, content, now, reminder_id))
            return dict(before), dict(load())

    def subscribers(self, reminder_id):
        with self._tx() as conn:
            return [int(r["user_id"]) for r in conn.execute(
                "SELECT user_id FROM reminder_subs WHERE reminder_id=?", (reminder_id,))]

    def get(self, reminder_id):
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM guild_reminders WHERE id=?", (reminder_id,)).fetchone()
            return dict(row) if row else None

    def list(self, guild_id):
        """依編號排序。"""
        with self._tx() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM guild_reminders WHERE guild_id=? ORDER BY id", (str(guild_id),))]

    def find(self, guild_id, text):
        """用編號（5 或 #5）或標題找提醒；編號優先，同名的標題會回傳好幾個。"""
        text, rows = text.strip(), self.list(guild_id)
        number = text.removeprefix("#")
        return ([r for r in rows if str(r["id"]) == number]
                or [r for r in rows if r["title"].casefold() == text.casefold()])

    def set_message(self, reminder_id, message_id):
        with self._tx() as conn:
            conn.execute("UPDATE guild_reminders SET message_id=? WHERE id=?", (str(message_id), reminder_id))

    def remove(self, guild_id, reminder_id):
        """回傳被刪掉的提醒；找不到就回傳 None。"""
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM guild_reminders WHERE guild_id=? AND id=?",
                               (str(guild_id), reminder_id)).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM guild_reminders WHERE id=?", (reminder_id,))
            conn.execute("DELETE FROM reminder_subs WHERE reminder_id=?", (reminder_id,))
            return dict(row)

    def subscribe(self, reminder_id, user_id):
        """回傳是不是新訂閱的。"""
        with self._tx() as conn:
            return bool(conn.execute(
                """INSERT OR IGNORE INTO reminder_subs
                   SELECT id, ? FROM guild_reminders WHERE id=?""", (str(user_id), reminder_id)).rowcount)

    def unsubscribe(self, reminder_id, user_id):
        with self._tx() as conn:
            return bool(conn.execute("DELETE FROM reminder_subs WHERE reminder_id=? AND user_id=?",
                                     (reminder_id, str(user_id))).rowcount)

    def tick(self, now):
        """回傳這次要發的提醒（附上訂閱的人 users），並在同一個交易裡標記，所以不會重複發。"""
        due = []
        with self._tx() as conn:
            for row in conn.execute("SELECT * FROM guild_reminders").fetchall():
                t = last_due(row, now)
                if t is None or t <= row["last_at"]:
                    continue
                conn.execute("UPDATE guild_reminders SET last_at=? WHERE id=?", (t, row["id"]))
                if now - t <= CATCH_UP:
                    users = [int(r["user_id"]) for r in conn.execute(
                        "SELECT user_id FROM reminder_subs WHERE reminder_id=?", (row["id"],))]
                    due.append({**dict(row), "users": users})
        return due
