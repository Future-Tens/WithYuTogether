"""小鎮的資料表與所有 SQL。每個動作都在一個 BEGIN IMMEDIATE 交易裡完成，避免連點重複領取。"""
import json
import random
import sqlite3
import time
from contextlib import contextmanager

from utils import activity_db
from utils import town_ore_comp
from utils import town_service as svc
from utils.town_service import TownError

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS town_players (
        guild_id TEXT, user_id TEXT, name TEXT,
        gold INTEGER NOT NULL, plot_count INTEGER NOT NULL, pickaxe_lv INTEGER NOT NULL DEFAULT 1,
        last_checkin TEXT, checkin_total INTEGER NOT NULL DEFAULT 0,
        likes INTEGER NOT NULL DEFAULT 0, total_harvest INTEGER NOT NULL DEFAULT 0,
        rare_found INTEGER NOT NULL DEFAULT 0, created_at INTEGER,
        PRIMARY KEY (guild_id, user_id))""",
    """CREATE TABLE IF NOT EXISTS town_plots (
        guild_id TEXT, user_id TEXT, slot INTEGER,
        crop_id TEXT, planted_at INTEGER, ready_at INTEGER,
        mutation TEXT, mutation_alt TEXT, pest_at INTEGER,
        pest_cleared INTEGER NOT NULL DEFAULT 0, watered_by TEXT,
        PRIMARY KEY (guild_id, user_id, slot))""",
    # 只剩 v1.6 礦石補償會讀（town_ore_comp），之後可以跟著刪掉
    """CREATE TABLE IF NOT EXISTS town_mining (
        guild_id TEXT, user_id TEXT, trip_id TEXT, started_at INTEGER, ready_at INTEGER,
        PRIMARY KEY (guild_id, user_id))""",
    """CREATE TABLE IF NOT EXISTS town_inventory (
        guild_id TEXT, user_id TEXT, item_id TEXT, qty INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id, item_id))""",
    """CREATE TABLE IF NOT EXISTS town_social (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, actor_id TEXT, target_id TEXT, action TEXT, day TEXT, created_at INTEGER,
        UNIQUE (guild_id, actor_id, target_id, action, day))""",
    """CREATE TABLE IF NOT EXISTS town_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, user_id TEXT, delta INTEGER, reason TEXT, created_at INTEGER)""",
    "CREATE INDEX IF NOT EXISTS idx_town_ledger_week ON town_ledger (guild_id, created_at)",
    # 任務牆：每個職業各一面，每格保留歷史，最新一筆就是目前的任務。status: open / done / expired
    """CREATE TABLE IF NOT EXISTS town_quests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id TEXT, slot INTEGER, rarity TEXT, requirements TEXT, reward INTEGER,
        created_at INTEGER, expires_at INTEGER, status TEXT NOT NULL DEFAULT 'open',
        completed_by TEXT, completed_at INTEGER)""",
    # 成就用的累計數字（無法從其他表推算的才記在這裡，例如挖礦趟數、彩虹作物數）
    """CREATE TABLE IF NOT EXISTS town_stats (
        guild_id TEXT, user_id TEXT, key TEXT, value INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id, key))""",
    """CREATE TABLE IF NOT EXISTS town_achievements (
        guild_id TEXT, user_id TEXT, achievement_id TEXT, earned_at INTEGER,
        PRIMARY KEY (guild_id, user_id, achievement_id))""",
    # 工坊製作槽：一列 = 一個製作中（或做完還沒領）的槽；品質開始製作時就擲好
    """CREATE TABLE IF NOT EXISTS town_workshop (
        guild_id TEXT, user_id TEXT, slot INTEGER, recipe_id TEXT, quality TEXT,
        started_at INTEGER, ready_at INTEGER, notified INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, slot))""",
    # 兌換碼：每個兌換碼每人只能領一次（不分伺服器），guild_id 是領到哪裡
    """CREATE TABLE IF NOT EXISTS town_code_redemptions (
        code_id TEXT, user_id TEXT, guild_id TEXT, gold INTEGER, created_at INTEGER,
        PRIMARY KEY (code_id, user_id))""",
    # 全服慶典：每種一列，再施放就延後 ends_at
    """CREATE TABLE IF NOT EXISTS town_festivals (
        guild_id TEXT, festival TEXT, ends_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, festival))""",
]

EMPTY_PLOT = dict(crop_id=None, planted_at=None, ready_at=None, mutation=None, mutation_alt=None,
                  pest_at=None, pest_cleared=0, watered_by=None, notified=0, fresh_mult=1)


class TownDB:
    def __init__(self, content, db_path=None):
        self.content = content
        self.activity_guilds = frozenset()  # 活躍系統開放的伺服器 id（字串）；空 = 不給活躍點數
        if db_path is None:
            from utils.db_manager import DatabaseManager
            db_path = DatabaseManager().db_path
        self.db_path = db_path
        with self.tx() as conn:
            for stmt in SCHEMA:
                conn.execute(stmt)
            # 舊資料表補欄位（CREATE TABLE IF NOT EXISTS 不會改既有的表）
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(town_players)")}
            if "title" not in cols:
                conn.execute("ALTER TABLE town_players ADD COLUMN title TEXT")
            plot_cols = {r["name"] for r in conn.execute("PRAGMA table_info(town_plots)")}
            if "tier" not in plot_cols:
                # 田地等級；收成清空田地（EMPTY_PLOT）時不會動到，所以升級是永久的
                conn.execute("ALTER TABLE town_plots ADD COLUMN tier INTEGER NOT NULL DEFAULT 1")
            # 私訊通知：notify = off / each / all（預設關閉）；notify_failed = 私訊失敗被自動關閉，下次開小鎮時提醒
            if "notify" not in cols:
                conn.execute("ALTER TABLE town_players ADD COLUMN notify TEXT NOT NULL DEFAULT 'off'")
            if "notify_failed" not in cols:
                conn.execute("ALTER TABLE town_players ADD COLUMN notify_failed INTEGER NOT NULL DEFAULT 0")
            # 第一次開小鎮時問過要不要開通知了沒；預設 1，欄位加入前的舊玩家不會再被問（新玩家由 ensure_player 寫 0）
            if "notify_asked" not in cols:
                conn.execute("ALTER TABLE town_players ADD COLUMN notify_asked INTEGER NOT NULL DEFAULT 1")
            if "notified" not in plot_cols:
                # 已通知的位元（1 = 成熟、2 = 快過熟），種下新作物時歸零
                conn.execute("ALTER TABLE town_plots ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
            if "fresh_mult" not in plot_cols:
                # 新鮮時間的倍率（螢火蟲之夜種的是 2），種下時決定
                conn.execute("ALTER TABLE town_plots ADD COLUMN fresh_mult INTEGER NOT NULL DEFAULT 1")
            if "workshop_slots" not in cols:
                # 工坊製作槽數；0 = 還沒解鎖工坊
                conn.execute("ALTER TABLE town_players ADD COLUMN workshop_slots INTEGER NOT NULL DEFAULT 0")
            if "home_message" not in cols:
                # 這個玩家目前公開的小鎮訊息；再開 /小鎮 時刪掉舊的，每人只留一則
                conn.execute("ALTER TABLE town_players ADD COLUMN home_channel TEXT")
                conn.execute("ALTER TABLE town_players ADD COLUMN home_message TEXT")
            if "job" not in cols:
                # 職業；NULL = 還沒選，當作農夫。job_changed_at = 上次付費轉職的時間
                conn.execute("ALTER TABLE town_players ADD COLUMN job TEXT")
                conn.execute("ALTER TABLE town_players ADD COLUMN job_changed_at INTEGER")
                conn.execute("""INSERT OR IGNORE INTO town_stats (guild_id, user_id, key, value)
                                SELECT guild_id, user_id, 'harvest_farmer', total_harvest FROM town_players
                                WHERE total_harvest > 0""")
                # 「初代農夫」只在這次升級發給當時所有玩家，之後不再發放
                conn.execute("""INSERT OR IGNORE INTO town_achievements (guild_id, user_id, achievement_id, earned_at)
                                SELECT guild_id, user_id, 'founder', ? FROM town_players""", (int(time.time()),))
            if "job" not in {r["name"] for r in conn.execute("PRAGMA table_info(town_quests)")}:
                conn.execute("ALTER TABLE town_quests ADD COLUMN job TEXT NOT NULL DEFAULT 'farmer'")
                # 寶石首飾停產，還沒完成的相關任務直接換新
                conn.execute("""UPDATE town_quests SET status='expired'
                                WHERE status='open' AND requirements LIKE '%goods:jewelry%'""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_town_quests_job ON town_quests (guild_id, job, slot, id)")
            conn.execute("DROP INDEX IF EXISTS idx_town_quests_slot")
            # 共用礦坑移除：礦石和進行中的行程換成風幣（換完就刪掉，只會發一次）
            town_ore_comp.compensate(conn, self._add_gold, int(time.time()))
            # 起始田數調高後，把舊存檔補到新的起始值（解鎖價格表是從起始田數 +1 開始）
            conn.execute("UPDATE town_players SET plot_count = ? WHERE plot_count < ?",
                         (content.settings["start"]["plots"], content.settings["start"]["plots"]))

    # ---------- 連線 ----------

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def tx(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # ---------- 內部工具 ----------

    @staticmethod
    def _ids(guild_id, user_id):
        return str(guild_id), str(user_id)

    def _player(self, conn, g, u):
        row = conn.execute("SELECT * FROM town_players WHERE guild_id=? AND user_id=?", (g, u)).fetchone()
        if not row:
            raise TownError("這位玩家還沒有開始經營小鎮。輸入 `/小鎮` 開始吧！")
        return dict(row)

    def _add_gold(self, conn, g, u, delta, reason, now):
        if delta == 0:
            return
        conn.execute("UPDATE town_players SET gold = gold + ? WHERE guild_id=? AND user_id=?", (delta, g, u))
        conn.execute("INSERT INTO town_ledger (guild_id, user_id, delta, reason, created_at) VALUES (?,?,?,?,?)",
                     (g, u, delta, reason, now))

    def _spend(self, conn, g, u, cost, reason, now):
        cur = conn.execute("UPDATE town_players SET gold = gold - ? WHERE guild_id=? AND user_id=? AND gold >= ?",
                           (cost, g, u, cost))
        if cur.rowcount != 1:
            gold = self._player(conn, g, u)["gold"]
            raise TownError(f"風幣不夠：需要 {cost} 風幣，你只有 {gold} 風幣。")
        conn.execute("INSERT INTO town_ledger (guild_id, user_id, delta, reason, created_at) VALUES (?,?,?,?,?)",
                     (g, u, -cost, reason, now))

    def _activity(self, conn, g, u, kind, now):
        """只有活躍伺服器才加活躍點數，回傳加了幾點。"""
        if g not in self.activity_guilds or not svc.activity_open(self.content):
            return 0
        return activity_db.add_points(conn, self.content, g, u, kind, now)

    @staticmethod
    def _add_item(conn, g, u, item_id, qty):
        conn.execute("""INSERT INTO town_inventory (guild_id, user_id, item_id, qty) VALUES (?,?,?,?)
                        ON CONFLICT (guild_id, user_id, item_id) DO UPDATE SET qty = qty + excluded.qty""",
                     (g, u, item_id, qty))

    @staticmethod
    def _bump(conn, g, u, key, n=1):
        if n:
            conn.execute("""INSERT INTO town_stats (guild_id, user_id, key, value) VALUES (?,?,?,?)
                            ON CONFLICT (guild_id, user_id, key) DO UPDATE SET value = value + excluded.value""",
                         (g, u, key, n))

    @staticmethod
    def _workshop(conn, g, u):
        return {r["slot"]: dict(r) for r in conn.execute(
            "SELECT * FROM town_workshop WHERE guild_id=? AND user_id=?", (g, u))}

    @staticmethod
    def _take_items(conn, g, u, take):
        """扣掉背包物品 {item_id: qty}（呼叫前要先確認數量夠）。"""
        for item_id, n in take.items():
            conn.execute("UPDATE town_inventory SET qty = qty - ? WHERE guild_id=? AND user_id=? AND item_id=?",
                         (n, g, u, item_id))
        conn.execute("DELETE FROM town_inventory WHERE guild_id=? AND user_id=? AND qty <= 0", (g, u))

    @staticmethod
    def _plots(conn, g, u):
        rows = conn.execute("SELECT * FROM town_plots WHERE guild_id=? AND user_id=? AND crop_id IS NOT NULL",
                            (g, u)).fetchall()
        return {r["slot"]: dict(r) for r in rows}

    @staticmethod
    def _tiers(conn, g, u):
        """{slot: tier}，只列出升級過的田。"""
        return {r["slot"]: r["tier"] for r in conn.execute(
            "SELECT slot, tier FROM town_plots WHERE guild_id=? AND user_id=? AND tier > 1", (g, u))}

    @staticmethod
    def _set_plot(conn, g, u, slot, fields):
        cols = list(fields)
        conn.execute(
            f"""INSERT INTO town_plots (guild_id, user_id, slot, {", ".join(cols)})
                VALUES (?,?,?,{", ".join("?" * len(cols))})
                ON CONFLICT (guild_id, user_id, slot) DO UPDATE SET {", ".join(f"{c}=excluded.{c}" for c in cols)}""",
            (g, u, slot, *fields.values()))

    # ---------- 讀取 ----------

    def player_exists(self, guild_id, user_id):
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            return conn.execute("SELECT 1 FROM town_players WHERE guild_id=? AND user_id=?", (g, u)).fetchone() is not None

    def ensure_player(self, guild_id, user_id, name, now):
        g, u = self._ids(guild_id, user_id)
        start = self.content.settings["start"]
        with self.tx() as conn:
            created = conn.execute(
                """INSERT OR IGNORE INTO town_players (guild_id, user_id, name, gold, plot_count, created_at, notify_asked)
                   VALUES (?,?,?,?,?,?,0)""", (g, u, name, start["gold"], start["plots"], now)).rowcount == 1
            conn.execute("UPDATE town_players SET name=? WHERE guild_id=? AND user_id=?", (name, g, u))
        return created

    def snapshot(self, guild_id, user_id):
        """主畫面需要的所有資料。"""
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            player = self._player(conn, g, u)
            # 礦石補償的金額：選職業之前都顯示在首頁
            comp = 0 if player["job"] else conn.execute(
                "SELECT COALESCE(SUM(delta), 0) FROM town_ledger WHERE guild_id=? AND user_id=? AND reason='ore_comp'",
                (g, u)).fetchone()[0]
            return {"player": player, "plots": self._plots(conn, g, u), "tiers": self._tiers(conn, g, u),
                    "ore_comp": comp, "workshop": self._workshop(conn, g, u)}

    def inventory(self, guild_id, user_id, now=None):
        """背包清單。給 now 時加工品用貿易商今天的收購價計價。"""
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            rows = conn.execute("SELECT item_id, qty FROM town_inventory WHERE guild_id=? AND user_id=? AND qty > 0",
                                (g, u)).fetchall()
        items = []
        for r in rows:
            info = svc.item_info(self.content, r["item_id"])
            if now is not None and r["item_id"].startswith("goods:"):
                info["price"] = svc.goods_price(self.content, g, r["item_id"], now)
            items.append({"item_id": r["item_id"], "qty": r["qty"], **info, "total": info["price"] * r["qty"],
                          "rare": svc.is_rare_item(r["item_id"])})
        items.sort(key=lambda i: -i["total"])
        return items

    def leaderboard(self, guild_id, kind, now, limit=10):
        g = str(guild_id)
        queries = {
            "assets": ("SELECT user_id, name, job, gold AS v FROM town_players WHERE guild_id=? ORDER BY v DESC LIMIT ?", (g, limit)),
            "likes": ("SELECT user_id, name, job, likes AS v FROM town_players WHERE guild_id=? AND likes > 0 ORDER BY v DESC LIMIT ?", (g, limit)),
            "rare": ("SELECT user_id, name, job, rare_found AS v FROM town_players WHERE guild_id=? AND rare_found > 0 ORDER BY v DESC LIMIT ?", (g, limit)),
            "weekly": ("""SELECT l.user_id, p.name, p.job, SUM(l.delta) AS v FROM town_ledger l
                          JOIN town_players p ON p.guild_id = l.guild_id AND p.user_id = l.user_id
                          WHERE l.guild_id=? AND l.delta > 0 AND l.reason NOT IN ('ore_comp', 'code') AND l.created_at >= ?
                          GROUP BY l.user_id ORDER BY v DESC LIMIT ?""", (g, svc.week_start(now), limit)),
            "quests": ("""SELECT q.completed_by AS user_id, p.name, p.job, COUNT(*) AS v FROM town_quests q
                          JOIN town_players p ON p.guild_id = q.guild_id AND p.user_id = q.completed_by
                          WHERE q.guild_id=? AND q.status='done'
                          GROUP BY q.completed_by ORDER BY v DESC LIMIT ?""", (g, limit)),
        }
        sql, args = queries[kind]
        with self.read() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    # ---------- 兌換碼 ----------

    def player_guilds(self, user_id):
        """這個人有小鎮的所有伺服器 id（int），最早開始玩的在前。"""
        with self.read() as conn:
            return [int(r["guild_id"]) for r in conn.execute(
                "SELECT guild_id FROM town_players WHERE user_id=? ORDER BY created_at, guild_id", (str(user_id),))]

    def _check_code(self, conn, u, code_id, now):
        code = self.content.codes.get(code_id)
        if code is None or svc.code_expired(code, now):
            raise TownError("這個兌換碼已經過期了。")
        if conn.execute("SELECT 1 FROM town_code_redemptions WHERE code_id=? AND user_id=?", (code_id, u)).fetchone():
            raise TownError("已經使用的兌換碼")
        return code

    def check_code(self, user_id, code_id, now):
        with self.read() as conn:
            return self._check_code(conn, str(user_id), code_id, now)

    def redeem_code(self, guild_id, user_id, code_id, now):
        """領取兌換碼的獎勵（風幣、物品）；檢查和發放在同一個交易裡，連點也只會領到一次。回傳兌換碼設定。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            code = self._check_code(conn, u, code_id, now)
            self._player(conn, g, u)
            conn.execute("INSERT INTO town_code_redemptions (code_id, user_id, guild_id, gold, created_at) VALUES (?,?,?,?,?)",
                         (code_id, u, g, code.get("gold", 0), now))
            if code.get("gold"):
                self._add_gold(conn, g, u, code["gold"], "code", now)
            for item_id, n in code.get("items", {}).items():
                self._add_item(conn, g, u, item_id, n)
        return code

    # ---------- 簽到 ----------

    def checkin(self, guild_id, user_id, now):
        g, u = self._ids(guild_id, user_id)
        today = svc.day_key(now)
        with self.tx() as conn:
            p = self._player(conn, g, u)
            if p["last_checkin"] == today:
                raise TownError("今天已經簽到過了，明天（台灣時間 00:00 後）再來吧！")
            total = p["checkin_total"] + 1
            daily, milestone = svc.checkin_reward(self.content, total)
            conn.execute("UPDATE town_players SET last_checkin=?, checkin_total=? WHERE guild_id=? AND user_id=?",
                         (today, total, g, u))
            self._add_gold(conn, g, u, daily, "checkin", now)
            self._add_gold(conn, g, u, milestone, "milestone", now)
            activity = self._activity(conn, g, u, "checkin", now)
        return {"total": total, "daily": daily, "milestone": milestone, "activity": activity}

    # ---------- 職業 ----------

    def _words(self, player):
        return svc.words(self.content, svc.player_job(player))

    def choose_job(self, guild_id, user_id, job, now):
        """第一次選職業，免費。已經選過就拒絕（不會變成付費轉職）。選農夫不必清空格子。"""
        g, u = self._ids(guild_id, user_id)
        if job not in self.content.jobs:
            raise TownError("沒有這種職業。")
        with self.tx() as conn:
            p = self._player(conn, g, u)
            if p["job"] is not None:
                raise TownError("你已經選過職業了，要換職業請到「🏛️ 鎮公所」轉職。")
            blockers = svc.job_blockers(self.content, p, self._plots(conn, g, u), now)
            if blockers and job != svc.DEFAULT_JOB:
                raise TownError("現在還不能選這個職業：" + "；".join(blockers) + "。")
            conn.execute("UPDATE town_players SET job=? WHERE guild_id=? AND user_id=?", (job, g, u))
            self._bump(conn, g, u, f"job_{job}")
        return job

    def change_job(self, guild_id, user_id, job, now):
        """付費轉職。格子數量、等級、工具、工坊都不動，只換職業。回傳 {"old", "new", "price"}。"""
        g, u = self._ids(guild_id, user_id)
        if job not in self.content.jobs:
            raise TownError("沒有這種職業。")
        price = self.content.job_change["price"]
        with self.tx() as conn:
            p = self._player(conn, g, u)
            if p["job"] is None:
                raise TownError("你還沒選過職業，第一次免費，請重新打開「🏛️ 鎮公所」。")
            if p["job"] == job:
                raise TownError(f"你已經是{self.content.jobs[job]['name']}了。")
            blockers = svc.job_blockers(self.content, p, self._plots(conn, g, u), now)
            if blockers:
                raise TownError("現在還不能轉職：" + "；".join(blockers) + "。")
            self._spend(conn, g, u, price, "job_change", now)
            conn.execute("UPDATE town_players SET job=?, job_changed_at=? WHERE guild_id=? AND user_id=?", (job, now, g, u))
            self._bump(conn, g, u, "job_changes")
            self._bump(conn, g, u, f"job_{job}")
        return {"old": p["job"], "new": job, "price": price}

    # ---------- 全服慶典 ----------

    @staticmethod
    def _festivals(conn, g, now):
        """進行中的慶典 {id: 結束時間}。"""
        return {r["festival"]: r["ends_at"] for r in conn.execute(
            "SELECT festival, ends_at FROM town_festivals WHERE guild_id=? AND ends_at>?", (g, now))}

    def festivals(self, guild_id, now):
        with self.read() as conn:
            return self._festivals(conn, str(guild_id), now)

    def cast_festival(self, guild_id, user_id, festival, now):
        """花風幣施放慶典；進行中的話往後加天數。回傳 {"ends_at", "extended", "price"}。"""
        g, u = self._ids(guild_id, user_id)
        cfg = self.content.festivals
        if festival not in cfg["festivals"]:
            raise TownError("沒有這種慶典。")
        with self.tx() as conn:
            self._player(conn, g, u)
            cur = self._festivals(conn, g, now).get(festival)
            end = svc.festival_end(self.content, festival, cur, now)
            if end is None:
                raise TownError(f"{cfg['festivals'][festival]['name']}最多累積 {cfg['max_days']} 天，現在還不能再加。")
            price = cfg["festivals"][festival]["price"]
            self._spend(conn, g, u, price, "festival", now)
            conn.execute("""INSERT INTO town_festivals (guild_id, festival, ends_at) VALUES (?,?,?)
                            ON CONFLICT (guild_id, festival) DO UPDATE SET ends_at = excluded.ends_at""", (g, festival, end))
        return {"ends_at": end, "extended": cur is not None, "price": price}

    # ---------- 場地（農田、魚塘、畜欄、礦脈） ----------

    def _check_crop_job(self, player, crop_id):
        if self.content.crop_job[crop_id] != svc.player_job(player):
            raise TownError("這不是你現在職業的東西，請重新輸入 `/小鎮`。")

    def plant(self, guild_id, user_id, slot, crop_id, now, rng=random):
        g, u = self._ids(guild_id, user_id)
        crop = self.content.crops.get(crop_id)
        if not crop:
            raise TownError("沒有這種產物。")
        with self.tx() as conn:
            p = self._player(conn, g, u)
            self._check_crop_job(p, crop_id)
            if not 1 <= slot <= p["plot_count"]:
                raise TownError("這一格還沒解鎖。")
            if slot in self._plots(conn, g, u):
                raise TownError("這一格已經有東西了。")
            self._spend(conn, g, u, crop["seed_price"], "seed", now)
            active = self._festivals(conn, g, now)
            self._set_plot(conn, g, u, slot, {**svc.roll_planting(self.content, crop_id, now, rng, active), "notified": 0})
        return crop

    def plant_all(self, guild_id, user_id, crop_id, now, rng=random):
        """一鍵種植：把所有空地種上同一種作物。風幣不夠時從小號格子開始種到買不起為止。
        回傳 {"crop", "slots": 種下的格子, "skipped": 因風幣不夠沒種的格子, "cost"}。"""
        g, u = self._ids(guild_id, user_id)
        crop = self.content.crops.get(crop_id)
        if not crop:
            raise TownError("沒有這種產物。")
        with self.tx() as conn:
            p = self._player(conn, g, u)
            self._check_crop_job(p, crop_id)
            planted = self._plots(conn, g, u)
            empty = [s for s in range(1, p["plot_count"] + 1) if s not in planted]
            if not empty:
                raise TownError("沒有空的格子了。")
            n = min(len(empty), p["gold"] // crop["seed_price"])
            if n == 0:
                raise TownError(f"風幣不夠：一格{crop['name']}的{self._words(p)['seed']}要 {crop['seed_price']} 風幣，你只有 {p['gold']} 風幣。")
            slots, cost = empty[:n], crop["seed_price"] * n
            self._spend(conn, g, u, cost, "seed", now)
            active = self._festivals(conn, g, now)
            for s in slots:
                self._set_plot(conn, g, u, s, {**svc.roll_planting(self.content, crop_id, now, rng, active), "notified": 0})
        return {"crop": crop, "slots": slots, "skipped": empty[n:], "cost": cost}

    def harvest(self, guild_id, user_id, now, slot=None, rng=random):
        """收成指定格子；slot=None 時收成所有可收的格子。回傳收成清單。"""
        g, u = self._ids(guild_id, user_id)
        results = []
        with self.tx() as conn:
            words = self._words(self._player(conn, g, u))
            plots = self._plots(conn, g, u)
            active = self._festivals(conn, g, now)
            targets = [slot] if slot is not None else sorted(plots)
            for s in targets:
                plot = plots.get(s)
                if not plot:
                    continue
                state, _ = svc.plot_state(self.content, plot, now)
                if state not in (svc.FRESH, svc.OVERRIPE):
                    continue
                items, mut = svc.harvest_result(self.content, plot, now)
                bonus = svc.festival_extra(self.content, active, plot["tier"] or 1, rng)
                if bonus:  # 豐收祭多收的是同樣新鮮度的普通產物
                    pct = items[0][0].split(":")[3]
                    merged = dict(items)
                    normal = f"crop:{plot['crop_id']}:normal:{pct}"
                    merged[normal] = merged.get(normal, 0) + bonus
                    items = list(merged.items())
                self._set_plot(conn, g, u, s, EMPTY_PLOT)
                for item_id, n in items:
                    self._add_item(conn, g, u, item_id, n)
                qty = sum(n for _, n in items)
                conn.execute("""UPDATE town_players SET total_harvest = total_harvest + ?,
                                rare_found = rare_found + ? WHERE guild_id=? AND user_id=?""",
                             (qty, 1 if mut != "normal" else 0, g, u))
                if mut != "normal":
                    self._bump(conn, g, u, f"crop_{mut}")
                job = self.content.crop_job[plot["crop_id"]]
                self._bump(conn, g, u, f"harvest_{job}", qty)
                if job == "miner":  # 沿用移除礦坑前的成就統計
                    self._bump(conn, g, u, "mine_trips")
                    self._bump(conn, g, u, f"ore_{plot['crop_id']}", qty)
                results.append({"slot": s, "items": items, "item_id": items[0][0], "qty": qty, "mutation": mut,
                                "crop_id": plot["crop_id"], "tier": plot["tier"], "festival": bonus})
        if not results:
            raise TownError(f"目前沒有可以{words['harvest']}的{words['product']}。")
        return results

    def clear_withered(self, guild_id, user_id, now):
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            words = self._words(self._player(conn, g, u))
            cleared = [s for s, p in self._plots(conn, g, u).items()
                       if svc.plot_state(self.content, p, now)[0] == svc.WITHERED]
            for s in cleared:
                self._set_plot(conn, g, u, s, EMPTY_PLOT)
        if not cleared:
            raise TownError(f"沒有{words['withered']}的{words['product']}需要清除。")
        return cleared

    def clear_pests(self, guild_id, owner_id, actor_id, now):
        """除掉農場上所有的蟲。訪客幫忙時每隻蟲給獎勵。"""
        g, owner = self._ids(guild_id, owner_id)
        actor = str(actor_id)
        reward = activity = 0
        with self.tx() as conn:
            words = self._words(self._player(conn, g, owner))
            slots = [s for s, p in self._plots(conn, g, owner).items() if svc.has_pest(p, now)]
            if not slots:
                raise TownError(f"這座{words['place']}現在不用{words['pest_fix']}。")
            for s in slots:
                conn.execute("UPDATE town_plots SET pest_cleared=1 WHERE guild_id=? AND user_id=? AND slot=?", (g, owner, s))
            if actor != owner:
                self._player(conn, g, actor)
                reward = self.content.settings["social"]["pest_reward"] * len(slots)
                self._add_gold(conn, g, actor, reward, "pest_reward", now)
                activity = self._activity(conn, g, actor, "help", now)
        return {"slots": slots, "reward": reward, "activity": activity}

    # ---------- 社交 ----------

    def water(self, guild_id, owner_id, actor_id, now):
        """幫別人澆水：所有生產中、還沒澆過的格子一次全部澆完。幫忙的人每天最多 water_daily_cap 次。"""
        g, owner = self._ids(guild_id, owner_id)
        actor = str(actor_id)
        social = self.content.settings["social"]
        today = svc.day_key(now)
        with self.tx() as conn:
            words = self._words(self._player(conn, g, owner))
            self._player(conn, g, actor)
            candidates = [p for p in self._plots(conn, g, owner).values()
                          if p["watered_by"] is None and now < p["ready_at"]]
            if not candidates:
                raise TownError(f"這座{words['place']}目前沒有需要{words['water']}的{words['product']}。")
            used = conn.execute("SELECT COUNT(*) FROM town_social WHERE guild_id=? AND actor_id=? AND action='water' AND day=?",
                                (g, actor, today)).fetchone()[0]
            if used >= social["water_daily_cap"]:
                raise TownError(f"你今天的 {social['water_daily_cap']} 次幫忙已經用完了，明天（台灣時間 00:00 後）再來吧！")
            try:
                conn.execute("INSERT INTO town_social (guild_id, actor_id, target_id, action, day, created_at) VALUES (?,?,?,?,?,?)",
                             (g, actor, owner, "water", today, now))
            except sqlite3.IntegrityError:
                raise TownError("你今天已經幫過這位朋友了。") from None
            for p in candidates:
                saved = int((p["ready_at"] - now) * social["water_speedup"])
                conn.execute("UPDATE town_plots SET watered_by=?, ready_at = ready_at - ? WHERE guild_id=? AND user_id=? AND slot=?",
                             (actor, saved, g, owner, p["slot"]))
            reward = social["water_reward"]  # 只給幫忙的人
            self._add_gold(conn, g, actor, reward, "water_reward", now)
            activity = self._activity(conn, g, actor, "help", now)
        return {"slots": sorted(p["slot"] for p in candidates), "reward": reward,
                "remaining": social["water_daily_cap"] - used - 1, "activity": activity}

    def like(self, guild_id, owner_id, actor_id, now):
        g, owner = self._ids(guild_id, owner_id)
        actor = str(actor_id)
        with self.tx() as conn:
            self._player(conn, g, owner)
            try:
                conn.execute("INSERT INTO town_social (guild_id, actor_id, target_id, action, day, created_at) VALUES (?,?,?,?,?,?)",
                             (g, actor, owner, "like", svc.day_key(now), now))
            except sqlite3.IntegrityError:
                raise TownError("你今天已經幫這座小鎮按過讚了。") from None
            conn.execute("UPDATE town_players SET likes = likes + 1 WHERE guild_id=? AND user_id=?", (g, owner))
            activity = self._activity(conn, g, actor, "like", now)
            return {"likes": self._player(conn, g, owner)["likes"], "activity": activity}

    # ---------- 商店 ----------

    def sell(self, guild_id, user_id, now, item_id=None, common_only=False, kind=None):
        """賣出指定物品的全部數量；item_id=None 時全部賣出。
        common_only：只賣非稀有物品；kind="crop"：只賣產物。
        回傳 {gold, count, kept}，kept 是（同一類中）保留下來的稀有物品件數。"""
        names = {"crop": "產物", None: "物品"}
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            self._player(conn, g, u)
            sql = "SELECT item_id, qty FROM town_inventory WHERE guild_id=? AND user_id=? AND qty > 0"
            args = (g, u)
            if item_id:
                sql += " AND item_id=?"
                args += (item_id,)
            rows = [r for r in conn.execute(sql, args).fetchall() if not r["item_id"].startswith(("goods:", "packet:"))]
            if kind:
                rows = [r for r in rows if r["item_id"].startswith(kind + ":")]
            kept = 0
            if common_only:
                kept = sum(r["qty"] for r in rows if svc.is_rare_item(r["item_id"]))
                rows = [r for r in rows if not svc.is_rare_item(r["item_id"])]
                if not rows:
                    raise TownError(f"沒有普通{names[kind]}可以賣" + ("，只剩稀有的了。" if kept else "。"))
            if not rows:
                raise TownError("背包裡沒有可以賣的東西。")
            total = count = 0
            for r in rows:
                total += svc.item_info(self.content, r["item_id"])["price"] * r["qty"]
                count += r["qty"]
                conn.execute("DELETE FROM town_inventory WHERE guild_id=? AND user_id=? AND item_id=?", (g, u, r["item_id"]))
            self._add_gold(conn, g, u, total, "sell", now)
        return {"gold": total, "count": count, "kept": kept}

    def unlock_plot(self, guild_id, user_id, now):
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            p = self._player(conn, g, u)
            price = svc.next_plot_price(self.content, p["plot_count"])
            if price is None:
                raise TownError("格子已經全部解鎖了。")
            self._spend(conn, g, u, price, "unlock_plot", now)
            conn.execute("UPDATE town_players SET plot_count = plot_count + 1 WHERE guild_id=? AND user_id=?", (g, u))
        return {"plot_count": p["plot_count"] + 1, "price": price}

    def upgrade_plot(self, guild_id, user_id, slot, now):
        """把一塊田升一級（一般 → 中型 → 大型）。需要先解鎖全部田地。"""
        g, u = self._ids(guild_id, user_id)
        need = self.content.settings["plot_tiers"]["require_plots"]
        with self.tx() as conn:
            p = self._player(conn, g, u)
            if p["plot_count"] < need:
                raise TownError(f"要先擁有 {need} 格，才能開始升級。")
            if not 1 <= slot <= p["plot_count"]:
                raise TownError("沒有這一格。")
            row = conn.execute("SELECT tier FROM town_plots WHERE guild_id=? AND user_id=? AND slot=?", (g, u, slot)).fetchone()
            nxt = svc.next_plot_tier(self.content, row["tier"] if row else 1)
            if nxt is None:
                raise TownError(f"第 {slot} 格已經是最高等級了。")
            self._spend(conn, g, u, nxt["price"], "plot_tier", now)
            conn.execute("""INSERT INTO town_plots (guild_id, user_id, slot, tier) VALUES (?,?,?,?)
                            ON CONFLICT (guild_id, user_id, slot) DO UPDATE SET tier = excluded.tier""",
                         (g, u, slot, nxt["tier"]))
        return {"slot": slot, **nxt}

    def upgrade_pickaxe(self, guild_id, user_id, now):
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            p = self._player(conn, g, u)
            nxt = svc.next_pickaxe(self.content, p["pickaxe_lv"])
            if nxt is None:
                raise TownError(f"{self._words(p)['tool']}已經是最高等級了。")
            self._spend(conn, g, u, nxt["price"], "pickaxe", now)
            conn.execute("UPDATE town_players SET pickaxe_lv=? WHERE guild_id=? AND user_id=?", (nxt["level"], g, u))
        return nxt

    # ---------- 工坊 ----------

    def unlock_workshop(self, guild_id, user_id, now):
        g, u = self._ids(guild_id, user_id)
        price = self.content.workshop["unlock_price"]
        with self.tx() as conn:
            if self._player(conn, g, u)["workshop_slots"] > 0:
                raise TownError("工坊已經解鎖了。")
            self._spend(conn, g, u, price, "workshop", now)
            conn.execute("UPDATE town_players SET workshop_slots=1 WHERE guild_id=? AND user_id=?", (g, u))
        return price

    def upgrade_workshop(self, guild_id, user_id, now):
        """加一個製作槽。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            p = self._player(conn, g, u)
            if p["workshop_slots"] == 0:
                raise TownError("要先解鎖工坊。")
            nxt = svc.next_workshop_slot(self.content, p["workshop_slots"])
            if nxt is None:
                raise TownError("製作槽已經是最多了。")
            self._spend(conn, g, u, nxt["price"], "workshop", now)
            conn.execute("UPDATE town_players SET workshop_slots=? WHERE guild_id=? AND user_id=?", (nxt["slot"], g, u))
        return nxt

    def craft(self, guild_id, user_id, recipe_id, now, rng=random):
        """用最小號的空製作槽開始做一份加工品。回傳 {slot, recipe, ready_at, take}。"""
        g, u = self._ids(guild_id, user_id)
        recipe = self.content.workshop["recipes"].get(recipe_id)
        if not recipe:
            raise TownError("沒有這個配方。")
        if recipe.get("retired"):
            raise TownError(f"{recipe['name']}已經停產了。")
        with self.tx() as conn:
            p = self._player(conn, g, u)
            if self.content.recipe_job[recipe_id] != svc.player_job(p):
                raise TownError("這不是你現在職業的配方，請重新打開工坊。")
            if p["workshop_slots"] == 0:
                raise TownError("要先解鎖工坊。")
            if p["pickaxe_lv"] < recipe["min_pickaxe"]:
                raise TownError(f"{recipe['name']}需要 Lv{recipe['min_pickaxe']} {self._words(p)['tool']}才能做，先到商店升級吧！")
            busy = self._workshop(conn, g, u)
            free = [s for s in range(1, p["workshop_slots"] + 1) if s not in busy]
            if not free:
                raise TownError("製作槽都在忙，先等它們做完並領取吧。")
            take, missing = svc.recipe_input_items(self.content, recipe_id, self._inventory_map(conn, g, u))
            if take is None:
                parts = []
                for inp, n in missing:
                    info = svc.input_info(self.content, inp)
                    parts.append(f"{info['emoji']}{info['name']} ×{n}")
                raise TownError("材料不夠，還缺：" + "、".join(parts) + "（有突變的不會被拿去加工）")
            self._take_items(conn, g, u, take)
            slot, ready = free[0], now + int(recipe["hours"] * svc.HOUR)
            conn.execute("""INSERT INTO town_workshop (guild_id, user_id, slot, recipe_id, quality, started_at, ready_at)
                            VALUES (?,?,?,?,?,?,?)""",
                         (g, u, slot, recipe_id, svc.roll_quality(self.content, rng), now, ready))
        return {"slot": slot, "recipe": recipe, "ready_at": ready, "take": take}

    def collect_workshop(self, guild_id, user_id, now):
        """領取所有做好的加工品。回傳 [{slot, recipe_id, quality, item_id}]。"""
        g, u = self._ids(guild_id, user_id)
        out = []
        with self.tx() as conn:
            self._player(conn, g, u)
            for s, row in sorted(self._workshop(conn, g, u).items()):
                if now < row["ready_at"]:
                    continue
                conn.execute("DELETE FROM town_workshop WHERE guild_id=? AND user_id=? AND slot=?", (g, u, s))
                item_id = f"goods:{row['recipe_id']}:{row['quality']}"
                self._add_item(conn, g, u, item_id, 1)
                self._bump(conn, g, u, "craft_total")
                self._bump(conn, g, u, f"made_{row['recipe_id']}")
                if row["quality"] == "perfect":
                    self._bump(conn, g, u, "craft_perfect")
                out.append({"slot": s, "recipe_id": row["recipe_id"], "quality": row["quality"], "item_id": item_id})
        if not out:
            raise TownError("還沒有做好的加工品。")
        return out

    # ---------- 貿易商 ----------

    def _quest_reserve(self, conn, g, job, now):
        """這個職業的任務牆上還開著的任務需要的加工品：{recipe_id: 數量}（多個任務要同一種就加總）。"""
        need = {}
        for q in self._latest_quests(conn, g, job).values():
            if q["status"] != "open" or now >= q["expires_at"]:
                continue
            for r in q["requirements"]:
                if r["match"].startswith("goods:"):
                    rid = r["match"].split(":")[1]
                    need[rid] = need.get(rid, 0) + r["qty"]
        return need

    def quest_reserve(self, guild_id, job, now):
        with self.read() as conn:
            return self._quest_reserve(conn, str(guild_id), job, now)

    def sell_goods(self, guild_id, user_id, now, mode, recipe_id=None, quality="normal"):
        """貿易商收購。mode：
        "one"    — 賣 1 個 recipe_id 的普通品（不保留任務數量，玩家自己指定要賣）
        "all"    — 賣掉 recipe_id 的某個品質全部，但保留任務牆需要的數量
        "rising" — 今天行情高於基準價的加工品，普通品全部賣掉（保留任務數量）
        回傳 {gold, count, kept, sold: {item_id: qty}}。"""
        g, u = self._ids(guild_id, user_id)
        recipes = self.content.workshop["recipes"]
        if recipe_id is not None and recipe_id not in recipes:
            raise TownError("沒有這種加工品。")
        if quality not in self.content.workshop["qualities"]:
            raise TownError("沒有這種品質。")
        with self.tx() as conn:
            p = self._player(conn, g, u)
            inv = self._inventory_map(conn, g, u)
            reserve = self._quest_reserve(conn, g, svc.player_job(p), now)
            sell, kept = {}, 0
            if mode == "one":
                item_id = f"goods:{recipe_id}:normal"
                if inv.get(item_id, 0) < 1:
                    raise TownError("背包裡沒有普通的" + recipes[recipe_id]["name"] + "。")
                sell[item_id] = 1
            else:
                targets = [recipe_id] if mode == "all" else [
                    rid for rid in recipes if svc.market_pct(self.content, g, rid, svc.market_day(now)) > 0]
                q = quality if mode == "all" else "normal"
                for rid in targets:
                    can, keep = svc.goods_sellable(self.content, rid, inv, reserve.get(rid, 0))
                    kept += keep[q]
                    if can[q]:
                        sell[f"goods:{rid}:{q}"] = can[q]
                if not sell:
                    if mode == "rising":
                        raise TownError("今天沒有上漲的普通加工品可以賣" + ("（任務需要的已保留）。" if kept else "。"))
                    raise TownError("沒有可以賣的" + ("（都保留給任務了）。" if kept else "。"))
            total = sum(svc.goods_price(self.content, g, i, now) * n for i, n in sell.items())
            self._take_items(conn, g, u, sell)
            self._add_gold(conn, g, u, total, "sell", now)
        return {"gold": total, "count": sum(sell.values()), "kept": kept, "sold": sell}

    # ---------- 任務牆 ----------

    @staticmethod
    def _quest_row(row):
        q = dict(row)
        q["requirements"] = json.loads(q["requirements"])
        return q

    def _latest_quests(self, conn, g, job):
        rows = conn.execute("""SELECT * FROM town_quests WHERE id IN
                               (SELECT MAX(id) FROM town_quests WHERE guild_id=? AND job=? GROUP BY slot)""",
                            (g, job)).fetchall()
        return {r["slot"]: self._quest_row(r) for r in rows}

    def quest_guilds(self):
        """有小鎮玩家的伺服器，背景排程用來補任務。"""
        with self.read() as conn:
            return [r[0] for r in conn.execute("SELECT DISTINCT guild_id FROM town_players")]

    def refresh_quests(self, guild_id, now, rng=random):
        """補滿每個職業的任務牆：空格、過期的任務、完成且冷卻結束的格子換上新任務。
        只補伺服器裡有人的職業。回傳新出現的任務（含 job）。"""
        g = str(guild_id)
        cooldown = svc.quest_cooldown(self.content)
        new = []
        with self.tx() as conn:
            jobs = [r[0] for r in conn.execute("SELECT DISTINCT COALESCE(job, ?) FROM town_players WHERE guild_id=?",
                                               (svc.DEFAULT_JOB, g))]
            for job in jobs:
                board = self._latest_quests(conn, g, job)
                for slot in range(1, self.content.quests["slots"] + 1):
                    q = board.get(slot)
                    if q and q["status"] == "open" and now >= q["expires_at"]:
                        conn.execute("UPDATE town_quests SET status='expired' WHERE id=?", (q["id"],))
                    elif q and q["status"] == "open":
                        continue
                    elif q and q["status"] == "done" and now < q["completed_at"] + cooldown:
                        continue
                    nq = svc.roll_quest(self.content, job, now, rng)
                    cur = conn.execute("""INSERT INTO town_quests (guild_id, job, slot, rarity, requirements, reward, created_at, expires_at)
                                          VALUES (?,?,?,?,?,?,?,?)""",
                                       (g, job, slot, nq["rarity"], json.dumps(nq["requirements"]), nq["reward"],
                                        nq["created_at"], nq["expires_at"]))
                    new.append({**nq, "id": cur.lastrowid, "job": job, "slot": slot, "status": "open"})
        return new

    def quest_board(self, guild_id, job):
        with self.read() as conn:
            return self._latest_quests(conn, str(guild_id), job)

    @staticmethod
    def _inventory_map(conn, g, u):
        return {r["item_id"]: r["qty"] for r in conn.execute(
            "SELECT item_id, qty FROM town_inventory WHERE guild_id=? AND user_id=? AND qty > 0", (g, u))}

    def inventory_map(self, guild_id, user_id):
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            return self._inventory_map(conn, g, u)

    def deliver_quest(self, guild_id, user_id, quest_id, now):
        """交付任務：先到先得。回傳 {quest, taken, reward}；reward 依實際交出的物品計價。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            p = self._player(conn, g, u)
            row = conn.execute("SELECT * FROM town_quests WHERE id=? AND guild_id=?", (quest_id, g)).fetchone()
            if not row:
                raise TownError("找不到這個任務，請重新整理任務牆。")
            q = self._quest_row(row)
            if q["job"] != svc.player_job(p):
                raise TownError("這是別的職業的任務，請重新打開任務牆。")
            if q["status"] == "done":
                raise TownError(f"手慢了！這個任務已經被 <@{q['completed_by']}> 完成了。")
            if q["status"] == "expired" or now >= q["expires_at"]:
                raise TownError("這個任務已經過期了，請重新整理任務牆。")
            ok, have, take = svc.allocate(self.content, q["requirements"], self._inventory_map(conn, g, u))
            if not ok:
                missing = [f"{svc.requirement_info(self.content, r['match'])['name']} ×{r['qty'] - h}"
                           for r, h in zip(q["requirements"], have) if h < r["qty"]]
                raise TownError("背包裡的東西不夠，還缺：" + "、".join(missing) + f"（{self._words(p)['product']}要 100% 新鮮的才算）")
            self._take_items(conn, g, u, take)
            reward = round(svc.quest_reward(self.content, q, take) * svc.quest_mult(self.content, now))
            conn.execute("UPDATE town_quests SET status='done', completed_by=?, completed_at=?, reward=? WHERE id=?",
                         (u, now, reward, quest_id))
            self._add_gold(conn, g, u, reward, "quest", now)
        return {"quest": q, "taken": take, "reward": reward}

    # ---------- 成就與稱號 ----------

    PLAYER_STATS = ("checkin_total", "likes", "total_harvest", "rare_found", "plot_count", "pickaxe_lv")

    def _stats(self, conn, g, u):
        """成就判斷用的所有統計數字。能從既有資料算出來的就直接算，舊存檔也會算到。"""
        p = self._player(conn, g, u)
        stats = {k: p[k] for k in self.PLAYER_STATS}
        stats.update({r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM town_stats WHERE guild_id=? AND user_id=?", (g, u))})
        rows = conn.execute("""SELECT rarity, COUNT(*) AS n FROM town_quests
                               WHERE guild_id=? AND completed_by=? AND status='done' GROUP BY rarity""", (g, u))
        for r in rows:
            stats[f"quest_{r['rarity']}"] = r["n"]
        stats["quest_total"] = sum(v for k, v in stats.items() if k.startswith("quest_"))
        for key, action in (("water_given", "water"), ("likes_given", "like")):
            stats[key] = conn.execute("SELECT COUNT(*) FROM town_social WHERE guild_id=? AND actor_id=? AND action=?",
                                      (g, u, action)).fetchone()[0]
        stats["pest_helped"] = conn.execute(
            "SELECT COUNT(*) FROM town_ledger WHERE guild_id=? AND user_id=? AND reason='pest_reward'", (g, u)).fetchone()[0]
        for key, tier in (("plots_mid", 2), ("plots_large", 3)):
            stats[key] = conn.execute("SELECT COUNT(*) FROM town_plots WHERE guild_id=? AND user_id=? AND tier >= ?",
                                      (g, u, tier)).fetchone()[0]
        stats["jobs_tried"] = sum(1 for j in self.content.jobs if stats.get(f"job_{j}") or stats.get(f"harvest_{j}"))
        stats["craft_kinds"] = sum(1 for rid in self.content.workshop["recipes"] if stats.get(f"made_{rid}", 0) > 0)
        stats["sell_total"] = conn.execute(
            "SELECT COALESCE(SUM(delta), 0) FROM town_ledger WHERE guild_id=? AND user_id=? AND reason='sell'", (g, u)).fetchone()[0]
        return stats

    def player_stats(self, guild_id, user_id):
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            return self._stats(conn, g, u)

    def check_achievements(self, guild_id, user_id, now):
        """發放新達成的成就，回傳新成就 id 清單。玩家不存在時回傳空清單。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            if not conn.execute("SELECT 1 FROM town_players WHERE guild_id=? AND user_id=?", (g, u)).fetchone():
                return []
            return self._grant_achievements(conn, g, u, now)

    def _grant_achievements(self, conn, g, u, now):
        new = []
        for aid in svc.earned_achievements(self.content, self._stats(conn, g, u)):
            cur = conn.execute("""INSERT OR IGNORE INTO town_achievements (guild_id, user_id, achievement_id, earned_at)
                                  VALUES (?,?,?,?)""", (g, u, aid, now))
            if cur.rowcount == 1:
                new.append(aid)
        return new

    def achievements(self, guild_id, user_id):
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            return {r[0] for r in conn.execute(
                "SELECT achievement_id FROM town_achievements WHERE guild_id=? AND user_id=?", (g, u))}

    # ---------- 私訊通知 ----------

    def _notify_events(self, conn, g, u, mode, now):
        """算出該通知的事件，並把它們標記為已通知（同一個交易內，不會重複發）。"""
        plots = self._plots(conn, g, u)
        ev = svc.notify_events(self.content, mode, plots, now)
        for s, bits in ev["flags"].items():
            conn.execute("UPDATE town_plots SET notified=? WHERE guild_id=? AND user_id=? AND slot=?", (bits, g, u, s))
        ev["plots"] = {s: plots[s] for s in ev["ready"]}
        ev["plots"].update({s: plots[s] for s, _ in ev["warn"]})
        # 工坊：做好且還沒通知過的槽（兩種模式都會通知）
        ev["crafts"] = [dict(r) for r in conn.execute(
            "SELECT * FROM town_workshop WHERE guild_id=? AND user_id=? AND notified=0 AND ready_at<=? ORDER BY slot",
            (g, u, now))]
        if ev["crafts"]:
            conn.execute("UPDATE town_workshop SET notified=1 WHERE guild_id=? AND user_id=? AND notified=0 AND ready_at<=?",
                         (g, u, now))
        return ev

    def cycle_notify(self, guild_id, user_id, now):
        """切換通知模式（關 → 每塊 → 全部 → 關），回傳新模式。
        切換時把現在已經成熟的東西標成已通知，玩家正看著畫面，不用再私訊。"""
        g, u = self._ids(guild_id, user_id)
        modes = svc.NOTIFY_MODES
        with self.tx() as conn:
            mode = self._player(conn, g, u)["notify"]
            new = modes[(modes.index(mode) + 1) % len(modes)] if mode in modes else modes[1]
            conn.execute("UPDATE town_players SET notify=?, notify_failed=0 WHERE guild_id=? AND user_id=?", (new, g, u))
            if new != "off":
                self._notify_events(conn, g, u, "each", now)
        return new

    def answer_notify(self, guild_id, user_id, mode):
        """新玩家回答要不要開通知：直接設成選的模式，並記下已經問過。"""
        g, u = self._ids(guild_id, user_id)
        if mode not in svc.NOTIFY_MODES:
            raise TownError("沒有這種通知模式。")
        with self.tx() as conn:
            if self._player(conn, g, u)["notify_asked"]:
                raise TownError("你已經選過了，之後可以在小鎮首頁按「通知」切換。")
            conn.execute("UPDATE town_players SET notify=?, notify_failed=0, notify_asked=1 WHERE guild_id=? AND user_id=?",
                         (mode, g, u))
        return mode

    def pending_notifications(self, now):
        """背景排程用：所有開了通知的玩家該收到的私訊，並標記為已通知。"""
        out = []
        with self.tx() as conn:
            for p in conn.execute("SELECT guild_id, user_id, notify, job FROM town_players WHERE notify != 'off'").fetchall():
                ev = self._notify_events(conn, p["guild_id"], p["user_id"], p["notify"], now)
                if ev["ready"] or ev["warn"] or ev["crafts"]:
                    out.append({"guild_id": p["guild_id"], "user_id": p["user_id"], "job": svc.player_job(p), **ev})
        return out

    def disable_notify(self, guild_id, user_id):
        """私訊失敗：關掉通知並留下提醒。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            conn.execute("UPDATE town_players SET notify='off', notify_failed=1 WHERE guild_id=? AND user_id=?", (g, u))

    def swap_home_message(self, guild_id, user_id, channel_id, message_id):
        """記下新的小鎮訊息，回傳上一則的 (channel_id, message_id)；沒有或跟新的一樣就回傳 None。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            row = conn.execute("SELECT home_channel, home_message FROM town_players WHERE guild_id=? AND user_id=?",
                               (g, u)).fetchone()
            conn.execute("UPDATE town_players SET home_channel=?, home_message=? WHERE guild_id=? AND user_id=?",
                         (str(channel_id), str(message_id), g, u))
        if row is None or not row["home_message"] or row["home_message"] == str(message_id):
            return None
        return int(row["home_channel"]), int(row["home_message"])

    def home_message(self, guild_id, user_id):
        """最新一則小鎮訊息的 (channel_id, message_id)；沒有就回傳 None。"""
        g, u = self._ids(guild_id, user_id)
        with self.read() as conn:
            row = conn.execute("SELECT home_channel, home_message FROM town_players WHERE guild_id=? AND user_id=?",
                               (g, u)).fetchone()
        return (row["home_channel"], row["home_message"]) if row and row["home_channel"] and row["home_message"] else None

    def remember_home_message(self, guild_id, user_id, channel_id, message_id):
        """玩家按了舊的小鎮訊息、但還沒有紀錄時補記（之後的私訊才有連結）；已經有紀錄就不動。"""
        if self.home_message(guild_id, user_id) is not None:
            return
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            conn.execute("""UPDATE town_players SET home_channel=?, home_message=?
                            WHERE guild_id=? AND user_id=? AND home_message IS NULL""",
                         (str(channel_id), str(message_id), g, u))

    def town_channels(self, guild_id):
        """這個伺服器裡大家開小鎮的頻道 id（int），最多人用的在前。"""
        with self.read() as conn:
            return [int(r["home_channel"]) for r in conn.execute(
                """SELECT home_channel FROM town_players WHERE guild_id=? AND home_channel IS NOT NULL
                   GROUP BY home_channel ORDER BY COUNT(*) DESC, home_channel""", (str(guild_id),))]

    def pop_notify_failed(self, guild_id, user_id):
        """回傳是否有私訊失敗的提醒，並清掉（只提醒一次）。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            return conn.execute("UPDATE town_players SET notify_failed=0 WHERE guild_id=? AND user_id=? AND notify_failed=1",
                                (g, u)).rowcount == 1

    def set_title(self, guild_id, user_id, achievement_id):
        """裝備稱號；achievement_id=None 代表不顯示。"""
        g, u = self._ids(guild_id, user_id)
        with self.tx() as conn:
            self._player(conn, g, u)
            if achievement_id is not None and not conn.execute(
                    "SELECT 1 FROM town_achievements WHERE guild_id=? AND user_id=? AND achievement_id=?",
                    (g, u, achievement_id)).fetchone():
                raise TownError("你還沒有解鎖這個稱號。")
            conn.execute("UPDATE town_players SET title=? WHERE guild_id=? AND user_id=?", (achievement_id, g, u))
