"""執行模式：`python main.py test` 會設定 WYT_MODE=test。

測試模式的執行資料（資料庫、提醒、塔羅紀錄）放在 data/test/，不會動到正式機的資料；
遊戲內容（data/town/*.json、data/tarot_cards.json）兩邊共用。
"""
import os


def is_test():
    return os.environ.get("WYT_MODE") == "test"


def data_path(filename):
    """執行時會寫入的資料檔路徑。"""
    folder = os.path.join("data", "test") if is_test() else "data"
    return os.path.join(folder, filename)
