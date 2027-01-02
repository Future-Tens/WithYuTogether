"""阿瓦隆的規則（不碰 Discord）。一局的狀態只放在記憶體，bot 重啟就結束。"""
import random

MAX_REJECTS = 5  # 同一次任務連續幾次表決沒過，壞人就獲勝
WINS = 3         # 哪一方先拿到幾次任務

# 角色 → (名稱, 是不是好人, 能力)
ROLES = {
    "merlin": ("梅林", True, "你知道壞人是誰，但看不到莫德雷德。不要被刺客發現你是梅林。"),
    "percival": ("派西維爾", True, "你看得到梅林和莫甘娜，但分不出誰是誰。請保護真正的梅林。"),
    "loyal": ("忠臣", True, "你沒有額外資訊，要靠討論和投票找出壞人。"),
    "assassin": ("刺客", False, "好人完成 3 次任務後，你可以刺殺一個人，刺中梅林就由壞人獲勝。"),
    "morgana": ("莫甘娜", False, "派西維爾會同時看到你和梅林，請假裝自己是梅林。"),
    "mordred": ("莫德雷德", False, "梅林看不到你。"),
    "oberon": ("奧伯倫", False, "你和其他壞人互相不知道身分，但梅林看得到你。"),
}

# 人數 → (好人角色, 壞人角色)；好人不足的都是忠臣
_EVIL = {5: ["assassin", "morgana"], 7: ["assassin", "morgana", "oberon"],
         8: ["assassin", "morgana", "mordred"], 10: ["assassin", "morgana", "mordred", "oberon"]}
_EVIL[6], _EVIL[9] = _EVIL[5], _EVIL[8]
# 人數 → 五次任務各派幾人
TEAM_SIZES = {5: (2, 3, 2, 3, 3), 6: (2, 3, 4, 3, 4), 7: (2, 3, 3, 4, 4),
              8: (3, 4, 4, 5, 5), 9: (3, 4, 4, 5, 5), 10: (3, 4, 4, 5, 5)}
MIN_PLAYERS, MAX_PLAYERS = min(TEAM_SIZES), max(TEAM_SIZES)


def roles_for(players):
    evil = _EVIL[players]
    good = ["merlin", "percival"]
    return good + ["loyal"] * (players - len(good) - len(evil)) + evil


def fails_needed(players, quest):
    """第 quest 次任務（從 0 算）要幾張失敗才算失敗。"""
    return 2 if players >= 7 and quest == 3 else 1


class Game:
    """players = {user_id: 顯示名稱}。

    phase：team 隊長選人 → vote 全員表決 → quest 出任務 → … → assassin 刺殺 → over 結束
    """

    def __init__(self, host_id, players, rng=random):
        self.host_id = host_id
        self.players = dict(players)
        self.seats = list(self.players)  # 座位順序，隊長照這個順序輪
        rng.shuffle(self.seats)
        roles = roles_for(len(self.seats))
        rng.shuffle(roles)
        self.roles = dict(zip(self.seats, roles))
        self.leader_index = 0
        self.results = []  # 每次任務成功（True）或失敗（False）
        self.rejects = 0
        self.winner = None  # good / evil
        self.reason = None
        self._new_team()

    # ---------- 查詢 ----------

    @property
    def leader(self):
        return self.seats[self.leader_index]

    @property
    def quest(self):
        """現在是第幾次任務，從 0 算。"""
        return len(self.results)

    @property
    def team_size(self):
        return TEAM_SIZES[len(self.seats)][self.quest]

    @property
    def fails_needed(self):
        return fails_needed(len(self.seats), self.quest)

    def is_good(self, user_id):
        return ROLES[self.roles[user_id]][1]

    def evils(self):
        return [u for u in self.seats if not self.is_good(u)]

    def who(self, *roles):
        return [u for u in self.seats if self.roles[u] in roles]

    def known(self, user_id):
        """這個人一開始看得到誰，照座位順序，不會透露角色。"""
        role = self.roles[user_id]
        if role == "merlin":
            return [u for u in self.evils() if self.roles[u] != "mordred"]
        if role == "percival":
            return self.who("merlin", "morgana")
        if role in ("assassin", "morgana", "mordred"):
            return [u for u in self.evils() if u != user_id and self.roles[u] != "oberon"]
        return []

    def waiting(self):
        """還沒投票或還沒交任務牌的人。"""
        if self.phase == "vote":
            return [u for u in self.seats if u not in self.votes]
        if self.phase == "quest":
            return [u for u in self.team if u not in self.cards]
        return []

    # ---------- 流程 ----------

    def _new_team(self):
        self.phase = "team"
        self.team, self.votes, self.cards = [], {}, {}

    def _next_leader(self):
        self.leader_index = (self.leader_index + 1) % len(self.seats)

    def _end(self, winner, reason):
        self.phase, self.winner, self.reason = "over", winner, reason

    def pick(self, team):
        """隊長挑人，送出表決前可以一直改。"""
        team = set(team)
        if len(team) != self.team_size or not team <= set(self.seats):
            raise ValueError("隊伍人數不對")
        self.team = [u for u in self.seats if u in team]

    def propose(self):
        if len(self.team) != self.team_size:
            raise ValueError("還沒選好隊伍")
        self.phase = "vote"

    def vote(self, user_id, approve):
        """表決（可以改投），回傳是不是所有人都投完了。"""
        self.votes[user_id] = approve
        return len(self.votes) == len(self.seats)

    def settle_vote(self):
        """過半贊成才通過，平手算沒過。回傳有沒有通過。"""
        if 2 * sum(self.votes.values()) > len(self.seats):
            self.phase = "quest"
            self.rejects = 0
            return True
        self.rejects += 1
        if self.rejects >= MAX_REJECTS:
            self._end("evil", f"連續 {MAX_REJECTS} 次表決沒過")
        else:
            self._next_leader()
            self._new_team()
        return False

    def play(self, user_id, success):
        """交任務牌（全部交出前可以改），回傳是不是都交了。好人不能交失敗。"""
        if not success and self.is_good(user_id):
            raise ValueError("好人只能交成功")
        self.cards[user_id] = success
        return len(self.cards) == len(self.team)

    def settle_quest(self):
        """回傳 (任務有沒有成功, 有幾張失敗)。"""
        fails = sum(not c for c in self.cards.values())
        success = fails < self.fails_needed
        self.results.append(success)
        if self.results.count(False) >= WINS:
            self._end("evil", f"{WINS} 次任務失敗")
        elif self.results.count(True) >= WINS:
            self.phase, self.team = "assassin", []
        else:
            self._next_leader()
            self._new_team()
        return success, fails

    def assassinate(self, target):
        """刺殺，回傳有沒有刺中梅林。"""
        hit = self.roles[target] == "merlin"
        self._end("evil" if hit else "good", "刺客刺中了梅林" if hit else f"完成 {WINS} 次任務，刺客沒有刺中梅林")
        return hit
