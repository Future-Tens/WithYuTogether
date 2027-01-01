"""群友名言集的資料表與 SQL。"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))

SCHEMA = [
    # said_at / created_at / last_posted 是 UTC Unix 秒；author_name 是收藏當下的暱稱，本人離開伺服器後仍可顯示
    # blocked = 1：本人刪掉的，內容已清空，只留紀錄避免同一則再被收藏
    """CREATE TABLE IF NOT EXISTS quotes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, message_id TEXT NOT NULL,
        author_id TEXT NOT NULL, author_name TEXT NOT NULL, saved_by TEXT NOT NULL,
        content TEXT NOT NULL, said_at INTEGER NOT NULL, created_at INTEGER NOT NULL,
        last_posted INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0,
        UNIQUE (guild_id, message_id))""",
    # 每日名言；last_day = 最後一次貼的日期（UTC+8）
    """CREATE TABLE IF NOT EXISTS quote_settings (
        guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, last_day TEXT)""",
]


def day_key(now):
    return datetime.fromtimestamp(now, TPE).date().isoformat()


class QuoteDB:
    def __init__(self, db_path=None):
        if db_path is None:
            from utils.db_manager import DatabaseManager
            db_path = DatabaseManager().db_path
        self.db_path = db_path
        with self._conn() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:  # 成功就 commit，出錯就 rollback
                yield conn
        finally:
            conn.close()

    def add(self, guild_id, channel_id, message_id, author_id, author_name, saved_by, content, said_at, now):
        """收藏一則名言，回傳 id；已經收藏過（或被本人刪掉）就回傳 None。"""
        with self._conn() as conn:
            row = conn.execute(
                """INSERT INTO quotes (guild_id, channel_id, message_id, author_id, author_name, saved_by,
                                       content, said_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT (guild_id, message_id) DO NOTHING RETURNING id""",
                (str(guild_id), str(channel_id), str(message_id), str(author_id), author_name, str(saved_by),
                 content, said_at, now)).fetchone()
        return row["id"] if row else None

    def find(self, guild_id, message_id):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE guild_id=? AND message_id=?",
                               (str(guild_id), str(message_id))).fetchone()
        return dict(row) if row else None

    def get(self, guild_id, quote_id):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE guild_id=? AND id=? AND blocked=0",
                               (str(guild_id), quote_id)).fetchone()
        return dict(row) if row else None

    def delete(self, quote_id, by_author):
        with self._conn() as conn:
            if by_author:
                conn.execute("UPDATE quotes SET content='', blocked=1 WHERE id=?", (quote_id,))
            else:
                conn.execute("DELETE FROM quotes WHERE id=?", (quote_id,))

    def channels(self, guild_id):
        """有名言的頻道 ID（int）。"""
        with self._conn() as conn:
            return [int(r[0]) for r in conn.execute(
                "SELECT DISTINCT channel_id FROM quotes WHERE guild_id=? AND blocked=0", (str(guild_id),))]

    @staticmethod
    def _scope(guild_id, channel_ids):
        marks = ",".join("?" * len(channel_ids))
        return f"guild_id=? AND blocked=0 AND channel_id IN ({marks})", [str(guild_id), *map(str, channel_ids)]

    def draw(self, guild_id, channel_ids, author_id=None, exclude=None):
        """從這些頻道的名言隨機抽一句；exclude 是剛剛那句，只剩它時才會再抽到。"""
        where, args = self._scope(guild_id, channel_ids)
        if author_id:
            where += " AND author_id=?"
            args.append(str(author_id))
        with self._conn() as conn:
            row = conn.execute(f"SELECT * FROM quotes WHERE {where} ORDER BY id = ?, RANDOM() LIMIT 1",
                               (*args, exclude or 0)).fetchone()
        return dict(row) if row else None

    def draw_daily(self, guild_id, channel_ids, now):
        """每日名言：優先往年的今天，其次最久沒貼過的。回傳 (名言, 是不是往年今天)，並記下貼過了。"""
        where, args = self._scope(guild_id, channel_ids)
        today = day_key(now)
        with self._conn() as conn:
            row = conn.execute(
                f"""SELECT *, (strftime('%m-%d', said_at + 28800, 'unixepoch') = ?
                               AND strftime('%Y', said_at + 28800, 'unixepoch') < ?) AS anniversary
                    FROM quotes WHERE {where} ORDER BY anniversary DESC, last_posted, RANDOM() LIMIT 1""",
                (today[5:], today[:4], *args)).fetchone()
            if row is None:
                return None, False
            conn.execute("UPDATE quotes SET last_posted=? WHERE id=?", (now, row["id"]))
        return dict(row), bool(row["anniversary"])

    def leaderboard(self, guild_id, limit):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT author_id, COUNT(*) AS n FROM quotes WHERE guild_id=? AND blocked=0
                   GROUP BY author_id ORDER BY n DESC, MIN(id) LIMIT ?""", (str(guild_id), limit))]

    # ---------- 每日名言設定 ----------

    def get_daily(self, guild_id):
        with self._conn() as conn:
            row = conn.execute("SELECT channel_id FROM quote_settings WHERE guild_id=?", (str(guild_id),)).fetchone()
        return int(row["channel_id"]) if row else None

    def set_daily(self, guild_id, channel_id, now):
        """設定每日名言的頻道，從明天開始貼；channel_id=None 代表關閉。"""
        with self._conn() as conn:
            if channel_id is None:
                conn.execute("DELETE FROM quote_settings WHERE guild_id=?", (str(guild_id),))
                return
            conn.execute("""INSERT INTO quote_settings (guild_id, channel_id, last_day) VALUES (?,?,?)
                            ON CONFLICT (guild_id) DO UPDATE SET channel_id = excluded.channel_id""",
                         (str(guild_id), str(channel_id), day_key(now)))

    def take_due(self, now):
        """今天還沒貼的伺服器 [(guild_id, channel_id)]，同時標記成今天已貼，避免重複。"""
        today = day_key(now)
        with self._conn() as conn:
            rows = conn.execute("""UPDATE quote_settings SET last_day=? WHERE last_day IS NOT ?
                                   RETURNING guild_id, channel_id""", (today, today)).fetchall()
        return [(int(r["guild_id"]), int(r["channel_id"])) for r in rows]
