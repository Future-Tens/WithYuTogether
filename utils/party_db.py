"""揪團的資料表與 SQL。時間一律存 UTC Unix 秒。"""
import sqlite3
from contextlib import contextmanager

# 提早幾秒提醒，由前往後取第一個來得及的；都來不及就不提醒。
# normal：開始前 10 分鐘，不然就開始時；trip（出遊，starts_at 是當天 23:59）：前一天 18:00，不然就當天 08:00
REMIND_BEFORE = {"normal": (600, 0), "trip": (30 * 3600 - 60, 16 * 3600 - 60)}
LATE_LIMIT = 1800     # 機器人斷線太久、開始超過 30 分鐘就不補提醒
MAX_OPEN = 3          # 每人在同一個伺服器同時進行的揪團數
MAX_WAITING = 20      # 候補上限（embed 欄位長度有限）

SCHEMA = [
    # close_at：報名截止時間，揪團等於 starts_at，出遊由發起人填；closed：訊息已更新成截止的樣子
    # status：open 報名中 / started 已開始 / cancelled 已取消
    """CREATE TABLE IF NOT EXISTS parties (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, message_id TEXT,
        host_id TEXT NOT NULL, title TEXT NOT NULL, note TEXT, voice_id TEXT,
        size INTEGER NOT NULL, starts_at INTEGER NOT NULL, remind_at INTEGER,
        reminded INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open',
        kind TEXT NOT NULL DEFAULT 'normal',
        close_at INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0)""",
    # 依 id 排序，前 size 個是正選，後面是候補
    """CREATE TABLE IF NOT EXISTS party_members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        party_id INTEGER NOT NULL, user_id TEXT NOT NULL, UNIQUE (party_id, user_id))""",
]


def remind_time(kind, starts_at, now):
    """提醒時間；揪團至少會在開始時提醒，出遊太晚才發起就是 None。"""
    times = [starts_at - before for before in REMIND_BEFORE[kind]]
    return next((t for t in times if t - now >= 300), starts_at if kind == "normal" else None)


class PartyDB:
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
        """檢查和寫入在同一個交易裡，兩個人同時按也不會超收。"""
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
    def _load(conn, party_id):
        row = conn.execute("SELECT * FROM parties WHERE id=?", (party_id,)).fetchone()
        if row is None:
            return None
        users = [int(r["user_id"]) for r in conn.execute(
            "SELECT user_id FROM party_members WHERE party_id=? ORDER BY id", (party_id,))]
        return {**dict(row), "members": users[:row["size"]], "waiting": users[row["size"]:]}

    def get(self, party_id):
        with self._tx() as conn:
            return self._load(conn, party_id)

    def create(self, guild_id, channel_id, host_id, title, size, starts_at, now, kind="normal", note=None,
               close_at=None):
        """回傳新的揪團；已經開太多團就回傳 None。"""
        with self._tx() as conn:
            n = conn.execute("SELECT COUNT(*) FROM parties WHERE guild_id=? AND host_id=? AND status='open'",
                             (str(guild_id), str(host_id))).fetchone()[0]
            if n >= MAX_OPEN:
                return None
            party_id = conn.execute(
                """INSERT INTO parties (guild_id, channel_id, host_id, title, size, starts_at, remind_at,
                                        kind, note, close_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (str(guild_id), str(channel_id), str(host_id), title, size, starts_at, remind_time(kind, starts_at, now), kind, note or None,
                 close_at or starts_at)).lastrowid
            conn.execute("INSERT INTO party_members (party_id, user_id) VALUES (?,?)", (party_id, str(host_id)))
            return self._load(conn, party_id)

    def set_message(self, party_id, message_id):
        with self._tx() as conn:
            conn.execute("UPDATE parties SET message_id=? WHERE id=?", (str(message_id), party_id))

    def edit(self, party_id, title, size, starts_at, now, note=None, close_at=None):
        """note=None 代表不改備註，空字串是清掉。
        回傳 (改之前, 改之後)；已經截止就回傳 None。改時間會重新提醒，改人數會重新分正選和候補。"""
        with self._tx() as conn:
            before = self._load(conn, party_id)
            if before is None or before["status"] != "open" or before["starts_at"] <= now:
                return None
            close_at = close_at or starts_at
            conn.execute("UPDATE parties SET title=?, size=?, close_at=?, closed=? WHERE id=?",
                         (title, size, close_at, int(close_at <= now), party_id))
            if note is not None:
                conn.execute("UPDATE parties SET note=? WHERE id=?", (note or None, party_id))
            if starts_at != before["starts_at"]:
                conn.execute("UPDATE parties SET starts_at=?, remind_at=?, reminded=0 WHERE id=?",
                             (starts_at, remind_time(before["kind"], starts_at, now), party_id))
            return before, self._load(conn, party_id)

    def set_detail(self, party_id, voice_id, note, now):
        """補充語音頻道和備註，回傳揪團；已經截止就回傳 None。"""
        with self._tx() as conn:
            done = conn.execute("UPDATE parties SET voice_id=?, note=? WHERE id=? AND status='open' AND starts_at>?",
                                (str(voice_id) if voice_id else None, note or None, party_id, now)).rowcount
            return self._load(conn, party_id) if done else None

    def join(self, party_id, user_id, now):
        """回傳 (結果, 揪團)；結果為 joined / waiting / already / full / closed。"""
        with self._tx() as conn:
            party = self._load(conn, party_id)
            if party is None or party["status"] != "open" or party["close_at"] <= now:
                return "closed", party
            if user_id in party["members"] + party["waiting"]:
                return "already", party
            if len(party["waiting"]) >= MAX_WAITING:
                return "full", party
            conn.execute("INSERT INTO party_members (party_id, user_id) VALUES (?,?)", (party_id, str(user_id)))
            party = self._load(conn, party_id)
            return ("joined" if user_id in party["members"] else "waiting"), party

    def leave(self, party_id, user_id, now):
        """回傳 (結果, 揪團, 遞補上來的人)；結果為 left / host / absent / closed。"""
        with self._tx() as conn:
            before = self._load(conn, party_id)
            if before is None or before["status"] != "open" or before["starts_at"] <= now:
                return "closed", before, None
            if str(user_id) == before["host_id"]:
                return "host", before, None
            if user_id not in before["members"] + before["waiting"]:
                return "absent", before, None
            conn.execute("DELETE FROM party_members WHERE party_id=? AND user_id=?", (party_id, str(user_id)))
            after = self._load(conn, party_id)
            promoted = next((u for u in after["members"] if u not in before["members"]), None)
            return "left", after, promoted

    def cancel(self, party_id, now):
        """取消成功回傳揪團，已經開始或取消過就回傳 None。"""
        with self._tx() as conn:
            done = conn.execute("UPDATE parties SET status='cancelled' WHERE id=? AND status='open' AND starts_at>?",
                                (party_id, now)).rowcount
            return self._load(conn, party_id) if done else None

    def cancel_by_message(self, message_ids):
        with self._tx() as conn:
            conn.executemany("UPDATE parties SET status='cancelled' WHERE message_id=? AND status='open'",
                             [(str(m),) for m in message_ids])

    def open_parties(self, guild_id, now):
        with self._tx() as conn:
            return [self._load(conn, r["id"]) for r in conn.execute(
                "SELECT id FROM parties WHERE guild_id=? AND status='open' AND close_at>? ORDER BY starts_at, id",
                (str(guild_id), now)).fetchall()]

    def tick(self, now):
        """回傳 (要提醒的, 剛截止或剛開始的)，並在同一個交易裡標記，所以不會重複提醒。"""
        with self._tx() as conn:
            remind = [r["id"] for r in conn.execute(
                "SELECT id FROM parties WHERE status='open' AND reminded=0 AND remind_at<=?", (now,))]
            changed = [r["id"] for r in conn.execute(
                "SELECT id FROM parties WHERE status='open' AND (starts_at<=? OR closed=0 AND close_at<=?)", (now, now))]
            conn.executemany("UPDATE parties SET closed=1 WHERE id=?", [(i,) for i in changed])
            started = [r["id"] for r in conn.execute(
                "SELECT id FROM parties WHERE status='open' AND starts_at<=?", (now,))]
            conn.executemany("UPDATE parties SET reminded=1 WHERE id=?", [(i,) for i in remind])
            conn.executemany("UPDATE parties SET status='started' WHERE id=?", [(i,) for i in started])
            remind = [self._load(conn, i) for i in remind]
            return ([p for p in remind if now - p["starts_at"] < LATE_LIMIT],
                    [self._load(conn, i) for i in changed])
