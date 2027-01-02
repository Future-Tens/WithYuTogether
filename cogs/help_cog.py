import discord
from discord import app_commands
from discord.ext import commands

class HelpCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="幫助", description="顯示機器人功能列表")
    async def help_command(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🤖 機器人指令說明",
            description="這裡是目前可用的功能清單：",
            color=discord.Color.green()
        )
        embed.add_field(name="🏡 小鎮", value="`/小鎮` 打開你的小鎮（之後都用按鈕操作）\n`/小鎮 成員:@朋友` 拜訪朋友的小鎮\n`/小鎮說明` 玩法指南網頁\n私訊機器人兌換碼，可以領取小鎮獎勵", inline=False)
        embed.add_field(name="💬 聊天等級", value="在管理員設定的頻道聊天，就能拿經驗、升級\n`/等級` 查看等級和經驗\n`/等級排行` 伺服器排行榜\n`/聊天隱私` 停止或恢復統計自己的聊天則數\n`/設定等級頻道` 選擇哪些頻道計算經驗，沒設定就不算 (管理員)\n`/設定等級` 升級通知：私訊本人或發在這個頻道，預設關閉 (管理員)", inline=False)
        embed.add_field(name="📌 群友名言集", value="對訊息按右鍵 →「應用程式」→「收藏名言」\n`/名言` 隨機抽一句（可指定成員）\n`/名言排行` 誰最常被收藏\n`/設定名言` 每天自動貼一句 (管理員)", inline=False)
        embed.add_field(name="🎙️ 語音陪伴榜", value="`/語音排行` 誰掛最久、誰跟誰最常一起\n`/語音紀錄` 查看時數和最常一起的人\n`/語音隱私` 停止或恢復記錄自己", inline=False)
        embed.add_field(name="📣 揪團", value="`/揪團` 填表單發起活動，大家按按鈕報名，額滿可以排候補，開始前會私訊提醒\n`/出遊` 揪大家出遊，可以設定截止報名時間，前一天 18:00 私訊提醒\n`/揪團列表` 查看還在報名的揪團", inline=False)
        embed.add_field(name="🕵️ 誰是臥底", value="進入語音頻道後輸入 `/誰是臥底`，機器人會把詞私訊給頻道裡的每個人（至少 3 人）", inline=False)
        embed.add_field(name="🏰 阿瓦隆", value="進入語音頻道後輸入 `/阿瓦隆`，5～10 人\n`/阿瓦隆說明` 查看規則和角色", inline=False)
        embed.add_field(name="⏰ 提醒", value="`/提醒列表` 查看所有提醒，按提醒訊息的「私訊提醒我」就會收到私訊\n`/設定提醒` 填表單，提醒會發在輸入指令的頻道 (管理員)\n`/刪除提醒` 用編號或標題刪除 (管理員)", inline=False)
        embed.add_field(name="📢 公告設定 (管理員)", value="`/設定公告 頻道:#頻道` 指定機器人發公告的頻道（小鎮傳說任務、彩虹產物等）\n`/設定公告` 查看或取消目前的設定", inline=False)
        embed.add_field(name="🔮 命理功能", value="`/塔羅占卜` (每日一次)\n`/星座運勢` (選單查詢)", inline=False)
        embed.add_field(name="🍱 隨機抽餐", value="`/午餐推薦`、`/晚餐推薦`", inline=False)
        embed.set_footer(text="如有問題請聯絡管理員")
        
        await interaction.response.send_message(embed=embed)

async def setup(bot):
    await bot.add_cog(HelpCog(bot))