import discord
from discord.ext import commands
import os
import sys
import json
import asyncio

# `python main.py test` 用 test_token 啟動測試機，資料放在 data/test/；不加參數就是正式機。
# 要在 import 任何 cogs / utils 之前設定，讓它們讀到正確的資料路徑。
MODE = sys.argv[1].lower() if len(sys.argv) > 1 else ""
if MODE not in ("", "test"):
    sys.exit(f"錯誤：不認得的參數「{sys.argv[1]}」。用法：python main.py [test]")
if MODE == "test":
    os.environ["WYT_MODE"] = "test"

class MyBot(commands.Bot):
    def __init__(self):
        # 這裡的 Intents 可以根據需求調整
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        # 確保資料夾存在（測試機的資料在 data/test/）
        os.makedirs(os.path.join('data', 'test') if MODE == "test" else 'data', exist_ok=True)

        # 載入所有 Cog
        for filename in os.listdir('./cogs'):
            if filename.endswith('.py'):
                try:
                    await self.load_extension(f'cogs.{filename[:-3]}')
                    print(f"✅ 已載入模組: {filename}")
                except Exception as e:
                    print(f"❌ 無法載入模組 {filename}: {e}")
        
        # 同步 Slash 指令到 Discord
        await self.tree.sync()
        print(f"🚀 Slash 指令已全球同步完成")

    async def on_ready(self):
        print(f'---')
        print(f'Logged in as {self.user} (ID: {self.user.id})')
        print(f'服務伺服器數量: {len(self.guilds)}')
        print(f'---')

# --- 讀取設定檔並啟動 ---
def run_bot():
    config_path = 'config.json'
    
    if not os.path.exists(config_path):
        print(f"錯誤：找不到 {config_path} 檔案！請參考範例建立。")
        return

    with open(config_path, 'r', encoding='utf-8') as f:
        config = json.load(f)
    
    key = "test_token" if MODE == "test" else "token"
    if not (token := config.get(key)):
        print(f"錯誤：config.json 內的 {key} 為空或未設定。")
        return
    print("🧪 測試機模式：使用 test_token，資料存放在 data/test/" if MODE == "test" else "🏠 正式機模式")

    bot = MyBot()
    bot.remove_command('help') # 移除舊的 help 指令以使用自訂版本
    bot.run(token)

if __name__ == "__main__":
    run_bot()