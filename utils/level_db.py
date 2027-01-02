"""聊天等級：經驗公式、資料表與 SQL。等級不存資料庫，一律從累積經驗算出來。"""
import sqlite3
from contextlib import contextmanager

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS level_users (
        guild_id TEXT, user_id TEXT,
        xp INTEGER NOT NULL DEFAULT 0,
        messages INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""",
    # 升級通知，沒有這一列 = 不通知；notify_channel 是 NULL = 私訊本人，有值 = 發在那個頻道。
    # 舊資料庫可能還有 channel_id 欄位，那是改成私訊之前的設定，不再使用
    """CREATE TABLE IF NOT EXISTS level_settings (
        guild_id TEXT PRIMARY KEY,
        notify INTEGER NOT NULL DEFAULT 0,
        notify_channel TEXT)""",
    # 在哪些頻道聊天才算經驗；一個都沒有 = 完全不算
    "CREATE TABLE IF NOT EXISTS level_channels (guild_id TEXT, channel_id TEXT, PRIMARY KEY (guild_id, channel_id))",
]


def xp_to_next(level):
    """從 level 升到下一級需要的經驗。"""
    return 5 * level * level + 50 * level + 100


def progress(total_xp):
    """累積經驗 → (等級, 這一級已有的經驗, 升級需要的經驗)。"""
    level = 0
    while total_xp >= (need := xp_to_next(level)):
        total_xp -= need
        level += 1
    return level, total_xp, need


class LevelDB:
    def __init__(self, db_path=None):
        if db_path is None:
            from utils.db_manager import DatabaseManager
            db_path = DatabaseManager().db_path
        self.db_path = db_path
        with self._conn() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)
            # 舊資料表補欄位
            if "notify_channel" not in [r["name"] for r in conn.execute("PRAGMA table_info(level_settings)")]:
                conn.execute("ALTER TABLE level_settings ADD COLUMN notify_channel TEXT")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:  # 成功就 commit，出錯就 rollback
                yield conn
        finally:
            conn.close()

    def add_xp(self, guild_id, user_id, xp):
        """加經驗並記一則訊息，回傳 (原本的等級, 現在的等級)。"""
        with self._conn() as conn:
            total = conn.execute(
                """INSERT INTO level_users (guild_id, user_id, xp, messages) VALUES (?,?,?,1)
                   ON CONFLICT (guild_id, user_id) DO UPDATE SET
                       xp = xp + excluded.xp, messages = messages + 1
                   RETURNING xp""", (str(guild_id), str(user_id), xp)).fetchone()["xp"]
        return progress(total - xp)[0], progress(total)[0]

    def get_user(self, guild_id, user_id):
        """回傳 {xp, messages, rank}，還沒有經驗就回傳 None。"""
        with self._conn() as conn:
            row = conn.execute(
                """SELECT xp, messages,
                          (SELECT COUNT(*) FROM level_users o WHERE o.guild_id = u.guild_id AND o.xp > u.xp) + 1 AS rank
                   FROM level_users u WHERE guild_id=? AND user_id=?""", (str(guild_id), str(user_id))).fetchone()
        return dict(row) if row else None

    def leaderboard(self, guild_id, limit):
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT user_id, xp FROM level_users WHERE guild_id=? ORDER BY xp DESC, user_id LIMIT ?",
                (str(guild_id), limit))]

    def get_channels(self, guild_id):
        with self._conn() as conn:
            return frozenset(int(r["channel_id"]) for r in conn.execute(
                "SELECT channel_id FROM level_channels WHERE guild_id=?", (str(guild_id),)))

    def set_channels(self, guild_id, channel_ids):
        """整份換成新的清單。"""
        with self._conn() as conn:
            conn.execute("DELETE FROM level_channels WHERE guild_id=?", (str(guild_id),))
            conn.executemany("INSERT INTO level_channels VALUES (?,?)",
                             [(str(guild_id), str(c)) for c in set(channel_ids)])

    def get_notify(self, guild_id):
        """回傳 (要不要通知, 頻道 ID 或 None)；None 代表私訊本人。"""
        with self._conn() as conn:
            row = conn.execute("SELECT notify, notify_channel FROM level_settings WHERE guild_id=?",
                               (str(guild_id),)).fetchone()
        if row is None or not row["notify"]:
            return False, None
        return True, int(row["notify_channel"]) if row["notify_channel"] else None

    def set_notify(self, guild_id, notify, channel_id=None):
        with self._conn() as conn:
            conn.execute("""INSERT INTO level_settings (guild_id, notify, notify_channel) VALUES (?,?,?)
                            ON CONFLICT (guild_id) DO UPDATE SET
                                notify = excluded.notify, notify_channel = excluded.notify_channel""",
                         (str(guild_id), int(notify), str(channel_id) if channel_id else None))
