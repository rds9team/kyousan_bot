"""Discord -> マイクラ チャット同期。

#マイクラ鯖 の発言を api-gateway へ渡し、WebSocketでマイクラへ即時配信する。
キューJSONLはフォールバック用に残す。
マイクラ -> Discord は gateway がWebhookで投稿する。
"""
import asyncio
import json
import logging
import os
import threading
import time
import urllib.request

import discord
from discord.ext import commands, tasks

logger = logging.getLogger(__name__)

SYNC_CHANNEL_ID = 1435275150021890100  # マイクラ鯖
ASDFBASE_WEBHOOK_ID = 1583474985769373827  # asdfbase-relay（Discord->マイクラ許可）
ORE_LOG_CHANNEL_ID = 1445029131208360067  # 運営用ログ（yutoのみ閲覧）
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_PATH = os.path.join(BASE, "discord_chat_queue.jsonl")
ORE_QUEUE_PATH = os.path.join(BASE, "ore_log_queue.jsonl")
SECRET_PATH = os.path.expanduser("~/services/api-gateway/.kyousancraft-secret")
GATEWAY_URL = "http://127.0.0.1:8082/kyousancraft/discord-message"
# gateway fallback polling reads only the last 200 lines; keep a margin.
QUEUE_MAX_LINES = 1000
QUEUE_KEEP_LINES = 500
_queue_lock = threading.Lock()


def _post_to_gateway(entry):
    try:
        with open(SECRET_PATH) as f:
            secret = f.read().strip()
    except Exception:
        return
    req = urllib.request.Request(
        GATEWAY_URL,
        data=json.dumps(entry).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception:
        logger.exception("gateway discord-message post failed")


def _append_queue(entry):
    """Append to the fallback queue, trimming old lines so it cannot grow forever."""
    with _queue_lock:
        with open(QUEUE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        with open(QUEUE_PATH, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > QUEUE_MAX_LINES:
            tmp = QUEUE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines[-QUEUE_KEEP_LINES:])
            os.replace(tmp, QUEUE_PATH)


class ChatSync(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.ore_log_loop.start()

    def cog_unload(self):
        self.ore_log_loop.cancel()

    @tasks.loop(seconds=10)
    async def ore_log_loop(self):
        # api-gateway queues ore / ore_alert lines; post them to the ops log.
        try:
            if not os.path.exists(ORE_QUEUE_PATH):
                return
            with open(ORE_QUEUE_PATH, encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if not lines:
                return
            # Clear first so a failed post cannot loop forever; log is best-effort.
            with open(ORE_QUEUE_PATH, "w", encoding="utf-8"):
                pass
            channel = self.bot.get_channel(ORE_LOG_CHANNEL_ID)
            if channel is None:
                channel = await self.bot.fetch_channel(ORE_LOG_CHANNEL_ID)
            for ln in lines[:50]:
                try:
                    content = json.loads(ln).get("content", "")[:1900]
                except Exception:
                    content = ln[:1900]
                if content:
                    await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            logger.exception("ore log post failed")

    @ore_log_loop.before_loop
    async def _before_ore_log_loop(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.channel.id != SYNC_CHANNEL_ID:
            return
        if message.webhook_id == ASDFBASE_WEBHOOK_ID:
            pass  # asdfbase経由は通す
        elif message.author.bot or message.webhook_id:
            return
        content = (message.content or "").strip()
        if not content:
            return
        # Reflect Discord replies in Minecraft as structured fields;
        # the addon formats them with section-sign colors.
        reply = None
        if message.reference is not None:
            ref = message.reference.resolved
            if ref is None and message.reference.message_id:
                try:
                    ref = await message.channel.fetch_message(message.reference.message_id)
                except Exception:
                    ref = None
            if isinstance(ref, discord.Message):
                ref_content = (ref.content or "").strip().replace("\n", " ")
                if ref_content:
                    reply = {
                        "name": ref.author.display_name,
                        "content": ref_content[:50],
                    }
        entry = {
            "id": message.id,
            "name": message.author.display_name,
            "content": content[:200],
            "ts": int(time.time()),
        }
        if reply:
            entry["reply"] = reply
        try:
            await asyncio.to_thread(_append_queue, entry)
        except Exception:
            logger.exception("discord chat queue write failed")
        await asyncio.to_thread(_post_to_gateway, entry)


async def setup(bot: commands.Bot):
    await bot.add_cog(ChatSync(bot))
