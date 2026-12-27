"""掲示板フォーラム -> api-gateway 取り込み (2026-12-22).

web/マイクラ起点の投稿は gateway が bot トークンで直接投稿するため、
ここでは bot 自身の投稿を除外して二重取り込みを防ぐ。
"""
import os
import aiohttp
import discord
from discord.ext import commands

FORUM_ID_PATH = os.path.expanduser("~/services/api-gateway/.kyousan-board-channel")
SECRET_PATH = os.path.expanduser("~/services/api-gateway/.kyousancraft-secret")
INGEST_URL = "http://127.0.0.1:8082/kyousancraft/board/discord-ingest"


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return ""


class BoardSync(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        forum_id = _read(FORUM_ID_PATH)
        parent_id = getattr(message.channel, "parent_id", None)
        if not forum_id or str(parent_id) != forum_id:
            return
        is_starter = message.id == message.channel.id
        payload = {
            "discord_thread_id": str(message.channel.id),
            "discord_message_id": str(message.id),
            "author_id": str(message.author.id),
            "author_name": message.author.display_name,
            "title": message.channel.name if is_starter else None,
            "body": message.content,
            "is_starter": is_starter,
        }
        try:
            async with aiohttp.ClientSession() as s:
                await s.post(INGEST_URL, json=payload,
                             headers={"Authorization": f"Bearer {_read(SECRET_PATH)}"},
                             timeout=aiohttp.ClientTimeout(total=10))
        except Exception:
            pass


async def setup(bot):
    await bot.add_cog(BoardSync(bot))
