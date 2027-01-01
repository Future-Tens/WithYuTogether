"""誰是臥底的規則（不碰 Discord）。一局的狀態只放在記憶體，bot 重啟就結束。"""
import random
from collections import Counter

MIN_PLAYERS = 3
MAX_PLAYERS = 20  # 投票選單最多 25 個選項
EXTRA_ROUNDS = 2  # 投票輪數上限 = 臥底人數 + 這個數字；用完還有臥底在場就算臥底獲勝


def default_undercovers(players):
    """沒指定時的臥底人數。"""
    return 1 if players <= 6 else 2 if players <= 10 else 3


class Game:
    """players = {user_id: 顯示名稱}；pair = [詞, 相近的詞]，哪個給臥底是隨機的。"""

    def __init__(self, host_id, players, pair, undercovers, rng=random):
        if 2 * undercovers >= len(players):
            raise ValueError("臥底人數要少於平民人數")
        self.rng = rng
        self.host_id = host_id
        self.players = dict(players)
        self.word, self.undercover_word = rng.sample(list(pair), 2)
        self.undercovers = set(rng.sample(list(self.players), undercovers))
        self.max_rounds = undercovers + EXTRA_ROUNDS
        self.alive = list(self.players)
        self.round = 0
        self.settled = 0  # 已經結算幾輪投票
        self.votes = {}
        self.voting = False
        self.next_round()

    def word_of(self, user_id):
        return self.undercover_word if user_id in self.undercovers else self.word

    def next_round(self):
        """進入下一輪描述，重新洗發言順序。"""
        self.round += 1
        self.voting = False
        self.votes = {}
        self.rng.shuffle(self.alive)

    def start_vote(self):
        self.voting = True
        self.votes = {}

    def vote(self, voter, target):
        """投票（可以改投），回傳是不是所有人都投完了。"""
        self.votes[voter] = target
        return len(self.votes) == len(self.alive)

    def waiting(self):
        """還沒投票的人。"""
        return [u for u in self.alive if u not in self.votes]

    def settle(self):
        """結算投票，回傳 (出局的人或 None, {user_id: 票數})。平手或沒人投票就沒有人出局。"""
        self.voting = False
        self.settled += 1
        counts = Counter(self.votes.values())
        top = [u for u, n in counts.items() if n == max(counts.values())]
        out = top[0] if len(top) == 1 else None
        if out is not None:
            self.alive.remove(out)
        return out, counts

    def winner(self):
        """"civilian" / "undercover"，還沒分出勝負就是 None。"""
        bad = sum(u in self.undercovers for u in self.alive)
        if bad == 0:
            return "civilian"
        if bad >= len(self.alive) - bad or self.settled >= self.max_rounds:
            return "undercover"
        return None
