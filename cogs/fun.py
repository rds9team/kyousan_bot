import random
import discord
from discord.ext import commands
from discord import app_commands

class FunCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="omikuji", description="今日の運勢を占います")
    @app_commands.guild_only()
    async def omikuji(self, interaction: discord.Interaction):
        results = [
            ("大吉", "いい日になりそう。やりたいことを進めてみて。", 0xffd700),
            ("中吉", "順調な一日。無理のないペースでいこう。", 0xffa500),
            ("小吉", "小さな良いことがありそう。", 0xadd8e6),
            ("末吉", "焦らずいけば大丈夫。", 0x808080),
            ("凶", "今日は慎重に。無理はしないで。", 0x8b0000),
            ("大凶", "今日はおとなしく過ごすのがおすすめ。", 0x000000),
        ]
        title, desc, color = random.choice(results)
        embed = discord.Embed(title=f"運勢: {title}", description=desc, color=color)
        await interaction.response.send_message(embed=embed)

async def setup(bot: commands.Bot):
    await bot.add_cog(FunCog(bot))
