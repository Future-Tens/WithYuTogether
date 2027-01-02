"""語音陪伴榜的資料表與 SQL。時間以分鐘計，按月（UTC+8）累計。"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import combinations

TPE = timezone(timedelta(hours=8))

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS voice_time (
        guild_id TEXT, user_id TEXT, month TEXT, minutes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, month))""",
    # 兩個人一起的時間；user_a < user_b（字串比較），同一對只有一筆
    """CREATE TABLE IF NOT EXISTS voice_pairs (
        guild_id TEXT, user_a TEXT, user_b TEXT, month TEXT, minutes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_a, user_b, month))""",
    # 年度回顧用：每天的時數（單日最長）和每個月各時段的時數（都在幾點掛）
    """CREATE TABLE IF NOT EXISTS voice_daily (
        guild_id TEXT, user_id TEXT, day TEXT, minutes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, day))""",
    """CREATE TABLE IF NOT EXISTS voice_hours (
        guild_id TEXT, user_id TEXT, month TEXT, hour INTEGER, minutes INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, month, hour))""",
    # 不想被記錄的人
    "CREATE TABLE IF NOT EXISTS voice_optout (guild_id TEXT, user_id TEXT, PRIMARY KEY (guild_id, user_id))",
]


def month_key(now):
    return datetime.fromtimestamp(now, TPE).strftime("%Y-%m")


class VoiceDB:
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

    def add_minute(self, groups, now):
        """groups = [(guild_id, [同一個頻道的 user_id])]，每個人和每一對各加 1 分鐘。"""
        month, t = month_key(now), datetime.fromtimestamp(now, TPE)
        with self._conn() as conn:
            optout = {(r["guild_id"], r["user_id"]) for r in conn.execute("SELECT * FROM voice_optout")}
            for guild_id, user_ids in groups:
                g = str(guild_id)
                users = sorted(u for u in map(str, user_ids) if (g, u) not in optout)
                conn.executemany("""INSERT INTO voice_time VALUES (?,?,?,1)
                                    ON CONFLICT DO UPDATE SET minutes = minutes + 1""",
                                 [(g, u, month) for u in users])
                conn.executemany("""INSERT INTO voice_daily VALUES (?,?,?,1)
                                    ON CONFLICT DO UPDATE SET minutes = minutes + 1""",
                                 [(g, u, t.date().isoformat()) for u in users])
                conn.executemany("""INSERT INTO voice_hours VALUES (?,?,?,?,1)
                                    ON CONFLICT DO UPDATE SET minutes = minutes + 1""",
                                 [(g, u, month, t.hour) for u in users])
                conn.executemany("""INSERT INTO voice_pairs VALUES (?,?,?,?,1)
                                    ON CONFLICT DO UPDATE SET minutes = minutes + 1""",
                                 [(g, a, b, month) for a, b in combinations(users, 2)])

    # month=None 代表累積全部月份

    def top_time(self, guild_id, month, limit):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT user_id, SUM(minutes) AS minutes FROM voice_time
                   WHERE guild_id=? AND (? IS NULL OR month=?)
                   GROUP BY user_id ORDER BY 2 DESC, user_id LIMIT ?""", (str(guild_id), month, month, limit))]

    def top_pairs(self, guild_id, month, limit):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT user_a, user_b, SUM(minutes) AS minutes FROM voice_pairs
                   WHERE guild_id=? AND (? IS NULL OR month=?)
                   GROUP BY user_a, user_b ORDER BY 3 DESC, user_a, user_b LIMIT ?""",
                (str(guild_id), month, month, limit))]

    def minutes(self, guild_id, user_id, month=None):
        with self._conn() as conn:
            return conn.execute(
                """SELECT COALESCE(SUM(minutes), 0) FROM voice_time
                   WHERE guild_id=? AND user_id=? AND (? IS NULL OR month=?)""",
                (str(guild_id), str(user_id), month, month)).fetchone()[0]

    def partners(self, guild_id, user_id, limit):
        """最常一起掛語音的人（累積）。"""
        u = str(user_id)
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                """SELECT CASE WHEN user_a=? THEN user_b ELSE user_a END AS user_id, SUM(minutes) AS minutes
                   FROM voice_pairs WHERE guild_id=? AND ? IN (user_a, user_b)
                   GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT ?""", (u, str(guild_id), u, limit))]

    # ---------- 隱私 ----------

    def is_optout(self, guild_id, user_id):
        with self._conn() as conn:
            return conn.execute("SELECT 1 FROM voice_optout WHERE guild_id=? AND user_id=?",
                                (str(guild_id), str(user_id))).fetchone() is not None

    def opt_out(self, guild_id, user_id):
        """停止記錄並刪掉這個人在這個伺服器的全部語音紀錄。"""
        g, u = str(guild_id), str(user_id)
        with self._conn() as conn:
            conn.execute("INSERT OR IGNORE INTO voice_optout VALUES (?,?)", (g, u))
            for table in ("voice_time", "voice_daily", "voice_hours"):
                conn.execute(f"DELETE FROM {table} WHERE guild_id=? AND user_id=?", (g, u))
            conn.execute("DELETE FROM voice_pairs WHERE guild_id=? AND ? IN (user_a, user_b)", (g, u))

    def opt_in(self, guild_id, user_id):
        with self._conn() as conn:
            conn.execute("DELETE FROM voice_optout WHERE guild_id=? AND user_id=?", (str(guild_id), str(user_id)))
