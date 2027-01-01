"""聊天等級：經驗公式、資料表與 SQL。等級不存資料庫，一律從累積經驗算出來。"""
import sqlite3
from contextlib import contextmanager

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS level_users (
        guild_id TEXT, user_id TEXT,
        xp INTEGER NOT NULL DEFAULT 0,
        messages INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id))""",
    # 升級通知，沒有這一列 = 不通知；notify = 1 且 channel_id 為 NULL = 在玩家聊天的頻道通知
    """CREATE TABLE IF NOT EXISTS level_settings (
        guild_id TEXT PRIMARY KEY,
        notify INTEGER NOT NULL DEFAULT 0,
        channel_id TEXT)""",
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

    def get_settings(self, guild_id):
        """回傳 (要不要通知, 指定頻道 ID 或 None)。"""
        with self._conn() as conn:
            row = conn.execute("SELECT notify, channel_id FROM level_settings WHERE guild_id=?",
                               (str(guild_id),)).fetchone()
        if row is None:
            return False, None
        return bool(row["notify"]), int(row["channel_id"]) if row["channel_id"] else None

    def set_settings(self, guild_id, notify, channel_id):
        with self._conn() as conn:
            conn.execute("""INSERT INTO level_settings (guild_id, notify, channel_id) VALUES (?,?,?)
                            ON CONFLICT (guild_id) DO UPDATE SET
                                notify = excluded.notify, channel_id = excluded.channel_id""",
                         (str(guild_id), int(notify), str(channel_id) if channel_id else None))
