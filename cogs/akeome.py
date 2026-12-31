"""Akeome fastest-race cog (staging copy, updated 2026-12-30).

Production runs the 2026-12-21 version of this cog (md5-matched, bot
restarted 2026-12-26), which already has:
- valid window 0:00:00.000-0:00:59.999 JST (0:01:00.000 excluded)
- flying starts (23:59 JST) get a visible no-entry reaction
- 00:01:10 automatic result post, skipped on days with no records

2026-12-30 self-review fixes staged here (not yet in production):
- CRITICAL found in prod: bot_config race_channel is unset, so the
  00:01:10 result post silently returns and never posts. Immediate
  no-restart fix: yuto runs /setting action:set_race_channel in the
  race channel. This staging version also falls back to the channel
  of the latest record, so an unset race_channel no longer kills the
  announcement.
- result announcement catch-up: if the bot was down at 00:01:10, post
  on startup when still within the same morning (dedupe via
  bot_config akeome_announced_<date>).
- reaction path captures the timestamp before fetching the message
  (fetch latency could push a 23:59:59 reaction into the valid window
  or a 0:00:59 reaction out of it).
- reaction path requires the allowed guild (DM reactions passed the
  guild check when race_channel was unset).
- duplicate flying posts still get the flying mark (record stays the
  first one; the mark is per-message).
- display names are markdown-escaped in embeds.

Deploy: replace cogs/akeome.py on the VPS and restart the kyousan bot
(yuto explicit GO only; Minecraft server restart is separate and not
needed for this).
"""
import asyncio
import datetime
import logging
import discord
from discord.ext import commands, tasks
from discord import app_commands
import database
from config import JST, AKEOME_STAMP_ID, NUMBER_EMOJIS, ALLOWED_GUILD_ID

logger = logging.getLogger(__name__)

AKEOME_KEYWORDS = ("あけおめ", "明けおめ", "あけましておめでとう", "明けましておめでとう")


def judge_akeome_time(dt_jst: datetime.datetime):
    """JST時刻からあけおめ判定を行う。(date_str, ms, is_flying) または None を返す。"""
    today_00 = datetime.datetime.combine(dt_jst.date(), datetime.time.min, tzinfo=JST)
    tomorrow_00 = today_00 + datetime.timedelta(days=1)
    if dt_jst.hour == 23 and dt_jst.minute == 59:
        return tomorrow_00.strftime("%Y-%m-%d"), (dt_jst - tomorrow_00).total_seconds() * 1000, 1
    sec_diff = (dt_jst - today_00).total_seconds()
    if dt_jst.hour == 0 and 0.0 <= sec_diff < 60.0:
        return today_00.strftime("%Y-%m-%d"), sec_diff * 1000, 0
    return None


class AkeomeCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._announce_lock = asyncio.Lock()
        if AKEOME_STAMP_ID is None:
            logger.warning("AKEOME_STAMP_ID が未設定のためスタンプ検知は無効です。メッセージ検知のみ有効です。")
        self.announce_daily_akeome.start()

    def cog_unload(self):
        self.announce_daily_akeome.cancel()

    async def _resolve_display_name(self, uid: int) -> str:
        user = self.bot.get_user(uid)
        if not user:
            try:
                user = await self.bot.fetch_user(uid)
            except Exception:
                return f"ユーザー({uid})"
        return discord.utils.escape_markdown(user.display_name) if user else f"ユーザー({uid})"

    async def _mark_flying(self, message: discord.Message):
        # Visible flying-start mark; result post still lists them.
        try:
            await message.add_reaction("\U0001F6AB")  # no-entry sign
        except discord.HTTPException as e:
            logger.warning("フライング表示のリアクション追加に失敗しました: %s", e)

    async def _record_and_announce(self, user_id: int, dt_jst: datetime.datetime, message: discord.Message):
        judged = judge_akeome_time(dt_jst)
        if judged is None:
            logger.info("あけおめ検知: 時間外のため記録しません (user=%s, time=%s)", user_id, dt_jst.isoformat())
            return
        date_str, ms, is_flying = judged
        is_saved = await asyncio.to_thread(database.save_akeome_record, user_id, date_str, ms, is_flying)
        if not is_saved:
            logger.info("あけおめ検知: 既に記録済みのためスキップ (user=%s, date=%s)", user_id, date_str)
            if is_flying:
                # Record stays the first post, but mark every flying post.
                await self._mark_flying(message)
            return
        logger.info("あけおめ記録: user=%s date=%s ms=%.3f flying=%s", user_id, date_str, ms, is_flying)
        # Remember where the race happened so the result post still
        # works when race_channel was never configured.
        try:
            await asyncio.to_thread(
                database.set_config, "akeome_last_channel", message.channel.id)
        except Exception as e:
            logger.warning("あけおめ受付チャンネルの記録に失敗しました: %s", e)
        if is_flying:
            await self._mark_flying(message)
            return
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await self.announce_akeome_rank(message, user, date_str)
        except discord.HTTPException as e:
            logger.warning("あけおめランク通知の処理中にエラーが発生しました: %s", e)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        if message.guild is None or message.guild.id != ALLOWED_GUILD_ID:
            return
        if not any(k in message.content for k in AKEOME_KEYWORDS):
            return
        race_channel_id = await asyncio.to_thread(database.get_race_channel_id)
        if race_channel_id and message.channel.id != race_channel_id:
            logger.info("あけおめ検知: 受付チャンネル外のため記録しません (channel=%s)", message.channel.id)
            return
        dt_jst = message.created_at.astimezone(JST)
        await self._record_and_announce(message.author.id, dt_jst, message)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        # Capture first: fetching the message below can take long enough
        # to cross the 0:00:00 / 0:01:00 boundary.
        now_jst = datetime.datetime.now(JST)
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        if payload.member and payload.member.bot:
            return

        if payload.guild_id != ALLOWED_GUILD_ID:
            return

        if AKEOME_STAMP_ID is None:
            return

        emoji_id = payload.emoji.id
        if emoji_id != AKEOME_STAMP_ID:
            logger.info("あけおめ検知: スタンプ不一致のため記録しません (got=%s, expected=%s)", emoji_id, AKEOME_STAMP_ID)
            return

        race_channel_id = await asyncio.to_thread(database.get_race_channel_id)
        if race_channel_id and payload.channel_id != race_channel_id:
            logger.info("あけおめ検知: 受付チャンネル外のため記録しません (channel=%s)", payload.channel_id)
            return

        channel = self.bot.get_channel(payload.channel_id)
        if not channel:
            try:
                channel = await self.bot.fetch_channel(payload.channel_id)
            except discord.HTTPException:
                return
        try:
            msg = await channel.fetch_message(payload.message_id)
        except discord.HTTPException as e:
            logger.warning("あけおめ対象メッセージの取得に失敗しました: %s", e)
            return

        await self._record_and_announce(payload.user_id, now_jst, msg)

    async def announce_akeome_rank(self, message: discord.Message, user: discord.User, date_str: str):
        rank = await asyncio.to_thread(database.get_akeome_today_rank, user.id, date_str)
        if not rank or rank <= 0:
            return

        if 1 <= rank <= 9:
            try:
                await message.add_reaction(NUMBER_EMOJIS[rank - 1])
            except discord.HTTPException as e:
                logger.warning("リアクションの追加に失敗しました: %s", e)
        else:
            try:
                await message.channel.send(f"{user.mention} **{rank}位！**")
            except discord.HTTPException as e:
                logger.warning("ランクメッセージの送信に失敗しました: %s", e)

    @app_commands.command(name="akeome_ranking", description="今月のあけおめ最速ランキングを表示します")
    @app_commands.guild_only()
    async def akeome_ranking(self, interaction: discord.Interaction):
        await interaction.response.defer()
        now = datetime.datetime.now(JST)
        prefix = now.strftime("%Y-%m-")
        rankings = await asyncio.to_thread(database.fetch_monthly_akeome_rank, prefix)
        if not rankings:
            return await interaction.followup.send("今月の記録はまだありません。")

        embed = discord.Embed(title=f"月間最速ランキング ({now.strftime('%Y-%m')})", color=discord.Color.dark_red())
        desc_lines = []
        for idx, (uid, best_ms) in enumerate(rankings, 1):
            try:
                u = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                u_name = discord.utils.escape_markdown(u.display_name) if u else f"ユーザー({uid})"
            except Exception:
                u_name = f"ユーザー({uid})"
            desc_lines.append(f"[{idx}位] {u_name} : +{best_ms:.3f} ms\n")

        embed.description = "".join(desc_lines)
        await interaction.followup.send(embed=embed)

    async def _announce_result(self, today_str: str):
        async with self._announce_lock:
            done = await asyncio.to_thread(
                database.get_config, f"akeome_announced_{today_str}")
            if done:
                return
            success_records, flying_records = await asyncio.to_thread(
                database.fetch_daily_akeome_data, today_str)
            if not success_records and not flying_records:
                return  # no race today; do not post an empty result
            race_channel_id = await asyncio.to_thread(database.get_race_channel_id)
            if not race_channel_id:
                # Fallback: channel where the latest record was posted.
                last = await asyncio.to_thread(
                    database.get_config, "akeome_last_channel")
                race_channel_id = int(last) if last else None
            if not race_channel_id:
                logger.warning("あけおめ結果発表: 受付チャンネル未設定のため投稿できません")
                return
            channel = self.bot.get_channel(race_channel_id)
            if not channel:
                try:
                    channel = await self.bot.fetch_channel(race_channel_id)
                except discord.HTTPException as e:
                    logger.warning("あけおめ結果発表: チャンネル取得失敗: %s", e)
                    return
            await self._send_result_embed(channel, today_str, success_records, flying_records)
            await asyncio.to_thread(
                database.set_config, f"akeome_announced_{today_str}", "1")

    async def _send_result_embed(self, channel, today_str, success_records, flying_records):
        embed = discord.Embed(title=f"あけおめ計測結果 ({today_str})", color=discord.Color.red())

        s_lines = []
        for idx, (uid, ms) in enumerate(success_records, 1):
            name = await self._resolve_display_name(uid)
            s_lines.append(f"{idx}位: {name} ( +{ms:.3f} ms )\n")

        f_lines = []
        for uid, ms in flying_records:
            name = await self._resolve_display_name(uid)
            f_lines.append(f"{name} ( {ms:.3f} ms )\n")

        def add_chunked_field(name_prefix: str, lines: list[str], empty_text: str = None):
            if not lines:
                if empty_text:
                    embed.add_field(name=name_prefix, value=empty_text, inline=False)
                return
            chunk = ""
            part = 1
            for line in lines:
                if len(chunk) + len(line) > 1000 and chunk:
                    field_name = f"{name_prefix} (その{part})" if part > 1 else name_prefix
                    embed.add_field(name=field_name, value=chunk, inline=False)
                    chunk = line
                    part += 1
                else:
                    chunk += line
            if chunk:
                field_name = f"{name_prefix} (その{part})" if part > 1 else name_prefix
                embed.add_field(name=field_name, value=chunk, inline=False)

        add_chunked_field("成功者 (最速順)", s_lines, empty_text="データなし")
        add_chunked_field("フライング", f_lines)
        await channel.send(embed=embed)

    @tasks.loop(time=datetime.time(hour=0, minute=1, second=10, tzinfo=JST))
    async def announce_daily_akeome(self):
        today_str = datetime.datetime.now(JST).strftime("%Y-%m-%d")
        await self._announce_result(today_str)

    @announce_daily_akeome.before_loop
    async def before_announce_daily_akeome(self):
        await self.bot.wait_until_ready()
        # Catch-up: bot was down at 00:01:10. Post late the same morning
        # instead of losing the result; dedupe marker prevents doubles.
        now = datetime.datetime.now(JST)
        announce_at = datetime.datetime.combine(
            now.date(), datetime.time(0, 1, 10), tzinfo=JST)
        if announce_at <= now < announce_at + datetime.timedelta(hours=6):
            await self._announce_result(now.strftime("%Y-%m-%d"))

async def setup(bot: commands.Bot):
    await bot.add_cog(AkeomeCog(bot))
