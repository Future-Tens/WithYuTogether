"""年度回顧要用的紀錄：年初快照、聊天則數、遊戲戰績、塔羅抽牌。語音的紀錄在 voice_db。

這裡只負責記錄，回顧畫面之後再做。日期和時段都用台灣時間（UTC+8），只記數量，不存聊天內容。
"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

TPE = timezone(timedelta(hours=8))

SCHEMA = [
    # 每年第一次執行時，把只有累積值的數字存一份；今年的成長 = 現在（或隔年的快照）- 這份。
    # 沒有快照的人或項目 = 年初還沒有，當成 0
    """CREATE TABLE IF NOT EXISTS recap_snapshots (
        year INTEGER, guild_id TEXT, user_id TEXT, key TEXT, value INTEGER NOT NULL,
        PRIMARY KEY (year, guild_id, user_id, key))""",
    "CREATE TABLE IF NOT EXISTS recap_snapshot_runs (year INTEGER PRIMARY KEY, taken_at INTEGER NOT NULL)",
    """CREATE TABLE IF NOT EXISTS chat_daily (
        guild_id TEXT, user_id TEXT, day TEXT, messages INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, day))""",
    """CREATE TABLE IF NOT EXISTS chat_hours (
        guild_id TEXT, user_id TEXT, month TEXT, hour INTEGER, messages INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, month, hour))""",
    # 不想被統計聊天則數的人
    "CREATE TABLE IF NOT EXISTS chat_optout (guild_id TEXT, user_id TEXT, PRIMARY KEY (guild_id, user_id))",
    # 有分出勝負的局。game = undercover / avalon；detail = 誰是臥底的兩個詞，或阿瓦隆的獲勝原因
    """CREATE TABLE IF NOT EXISTS game_matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT NOT NULL, game TEXT NOT NULL, winner TEXT NOT NULL, detail TEXT, ended_at INTEGER NOT NULL)""",
    # survived：結束時有沒有出局，只有誰是臥底有
    """CREATE TABLE IF NOT EXISTS game_players (
        match_id INTEGER, user_id TEXT, role TEXT NOT NULL, won INTEGER NOT NULL, survived INTEGER,
        PRIMARY KEY (match_id, user_id))""",
    # 在私訊占卜時 guild_id 是 NULL
    """CREATE TABLE IF NOT EXISTS tarot_draws (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL, guild_id TEXT, card_id INTEGER NOT NULL, upright INTEGER NOT NULL,
        topic TEXT, drawn_at INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_tarot_draws ON tarot_draws (user_id, drawn_at)",
]

# 快照的內容：表 → 欄位；另外加上 town_stats 的每一項
SNAPSHOT = {
    "level_users": ("xp", "messages"),
    "town_players": ("gold", "plot_count", "pickaxe_lv", "checkin_total", "likes", "total_harvest", "rare_found"),
}


def local(now):
    return datetime.fromtimestamp(now, TPE)


class RecapDB:
    def __init__(self, db_path=None):
        if db_path is None:
            from utils.db_manager import DatabaseManager
            db_path = DatabaseManager().db_path
        self.db_path = db_path
        with self._tx() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)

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

    # ---------- 年初快照 ----------

    def snapshot(self, now):
        """今年還沒存過就存一份，回傳存了幾筆；已經存過就回傳 None。"""
        year = local(now).year
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM recap_snapshot_runs WHERE year=?", (year,)).fetchone():
                return None
            count = 0
            for table, columns in SNAPSHOT.items():
                for column in columns:
                    count += conn.execute(
                        f"""INSERT INTO recap_snapshots
                            SELECT ?, guild_id, user_id, ?, {column} FROM {table} WHERE {column} != 0""",
                        (year, f"{table}.{column}")).rowcount
            count += conn.execute(
                """INSERT INTO recap_snapshots
                   SELECT ?, guild_id, user_id, 'town_stats.' || key, value FROM town_stats WHERE value != 0""",
                (year,)).rowcount
            conn.execute("INSERT INTO recap_snapshot_runs VALUES (?,?)", (year, now))
            return count

    # ---------- 聊天則數 ----------

    def add_messages(self, counts):
        """counts = {(guild_id, user_id, 日期, 小時): 則數}，日期是 YYYY-MM-DD。"""
        with self._tx() as conn:
            optout = {(r["guild_id"], r["user_id"]) for r in conn.execute("SELECT * FROM chat_optout")}
            rows = [(str(g), str(u), day, hour, n) for (g, u, day, hour), n in counts.items()
                    if (str(g), str(u)) not in optout]
            conn.executemany("""INSERT INTO chat_daily VALUES (?,?,?,?)
                                ON CONFLICT DO UPDATE SET messages = messages + excluded.messages""",
                             [(g, u, day, n) for g, u, day, _, n in rows])
            conn.executemany("""INSERT INTO chat_hours VALUES (?,?,?,?,?)
                                ON CONFLICT DO UPDATE SET messages = messages + excluded.messages""",
                             [(g, u, day[:7], hour, n) for g, u, day, hour, n in rows])

    def is_chat_optout(self, guild_id, user_id):
        with self._tx() as conn:
            return conn.execute("SELECT 1 FROM chat_optout WHERE guild_id=? AND user_id=?",
                                (str(guild_id), str(user_id))).fetchone() is not None

    def chat_opt_out(self, guild_id, user_id):
        """停止統計並刪掉這個人在這個伺服器的聊天則數。"""
        ids = (str(guild_id), str(user_id))
        with self._tx() as conn:
            conn.execute("INSERT OR IGNORE INTO chat_optout VALUES (?,?)", ids)
            conn.execute("DELETE FROM chat_daily WHERE guild_id=? AND user_id=?", ids)
            conn.execute("DELETE FROM chat_hours WHERE guild_id=? AND user_id=?", ids)

    def chat_opt_in(self, guild_id, user_id):
        with self._tx() as conn:
            conn.execute("DELETE FROM chat_optout WHERE guild_id=? AND user_id=?", (str(guild_id), str(user_id)))

    # ---------- 遊戲戰績 ----------

    def add_match(self, guild_id, game, winner, detail, players, now):
        """players = [(user_id, 角色, 有沒有贏, 有沒有活到最後或 None)]。

        記錄失敗只印出來，不能讓遊戲的結果畫面發不出去。"""
        try:
            with self._tx() as conn:
                match_id = conn.execute(
                    "INSERT INTO game_matches (guild_id, game, winner, detail, ended_at) VALUES (?,?,?,?,?)",
                    (str(guild_id), game, winner, detail, now)).lastrowid
                conn.executemany("INSERT INTO game_players VALUES (?,?,?,?,?)",
                                 [(match_id, str(u), role, int(won), None if survived is None else int(survived))
                                  for u, role, won, survived in players])
        except sqlite3.Error as e:
            print(f"❌ 遊戲戰績沒有記到：{e!r}")

    # ---------- 塔羅 ----------

    def drew_today(self, user_id, now):
        midnight = local(now).replace(hour=0, minute=0, second=0, microsecond=0)
        with self._tx() as conn:
            return conn.execute("SELECT 1 FROM tarot_draws WHERE user_id=? AND drawn_at>=?",
                                (str(user_id), int(midnight.timestamp()))).fetchone() is not None

    def add_draw(self, user_id, guild_id, card_id, upright, topic, now):
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO tarot_draws (user_id, guild_id, card_id, upright, topic, drawn_at) VALUES (?,?,?,?,?,?)",
                (str(user_id), str(guild_id) if guild_id else None, card_id, int(upright), topic, now))
