import asyncio
import datetime
import logging
import re
import sqlite3
import subprocess

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import JST, ALLOWED_GUILD_ID, ADMIN_USER_ID, DB_PATH

logger = logging.getLogger(__name__)

# 公開日時: 2026-12-16（水）15:00 JST。それまでは誰も連携できない。
OPEN_AT = datetime.datetime(2026, 12, 16, 15, 0, tzinfo=JST)
GAMERTAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ]{2,15}(#[0-9]{1,5})?$")
SSH_KEY = "/home/rds9/.ssh/kyousan-link"
SSH_TARGET = "ubuntu@vps-gateway.sorahost.net"
SSH_PORT = "62560"
LINK_ROLE_ID = 1583805858742280294  # 連携済みロール


def init_link_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS minecraft_links (
                discord_id TEXT PRIMARY KEY,
                gamertag TEXT NOT NULL,
                linked_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                left_at TEXT
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def get_link(discord_id: int):
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        return conn.execute(
            "SELECT gamertag, linked_at, status FROM minecraft_links WHERE discord_id = ?",
            (str(discord_id),),
        ).fetchone()
    finally:
        conn.close()


def get_link_by_tag(gamertag: str):
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        return conn.execute(
            "SELECT discord_id FROM minecraft_links WHERE gamertag = ? AND status = 'active'",
            (gamertag,),
        ).fetchone()
    finally:
        conn.close()


def save_link(discord_id: int, gamertag: str):
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.execute(
            """
            INSERT INTO minecraft_links (discord_id, gamertag, linked_at, status, left_at)
            VALUES (?, ?, ?, 'active', NULL)
            ON CONFLICT(discord_id) DO UPDATE SET
                gamertag = excluded.gamertag,
                linked_at = excluded.linked_at,
                status = 'active',
                left_at = NULL
            """,
            (str(discord_id), gamertag, datetime.datetime.now(JST).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def delete_link(discord_id: int):
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.execute("DELETE FROM minecraft_links WHERE discord_id = ?", (str(discord_id),))
        conn.commit()
    finally:
        conn.close()


def set_link_status(discord_id: int, status: str):
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.execute(
            "UPDATE minecraft_links SET status = ?, left_at = ? WHERE discord_id = ?",
            (status, datetime.datetime.now(JST).isoformat(), str(discord_id)),
        )
        conn.commit()
    finally:
        conn.close()


def list_links():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        return conn.execute(
            "SELECT discord_id, gamertag, status FROM minecraft_links ORDER BY linked_at"
        ).fetchall()
    finally:
        conn.close()


def allowlist_ctl(action: str, gamertag: str) -> bool:
    try:
        result = subprocess.run(
            [
                "ssh", "-i", SSH_KEY, "-p", SSH_PORT,
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", "ConnectTimeout=10",
                SSH_TARGET, f"{action} {gamertag}",
            ],
            capture_output=True, text=True, timeout=30,
        )
        logger.info("allowlist_ctl %s %s -> %s", action, gamertag, result.stdout.strip())
        return result.returncode == 0 and result.stdout.startswith("OK")
    except Exception as e:
        logger.warning("allowlist_ctl failed: %s", e)
        return False


class MinecraftLinkCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        init_link_db()
        self.purge_left_links.start()

    def cog_unload(self):
        self.purge_left_links.cancel()

    def is_open(self) -> bool:
        return datetime.datetime.now(JST) >= OPEN_AT

    async def check_open(self, interaction: discord.Interaction) -> bool:
        if self.is_open():
            return True
        await interaction.response.send_message(
            "マイクラ連携は **12月16日（水）15:00** オープン予定です。もう少し待ってね。",
            ephemeral=True,
        )
        return False

    async def _set_link_role(self, guild, user_id: int, add: bool):
        if guild is None:
            return
        role = guild.get_role(LINK_ROLE_ID)
        if role is None:
            logger.warning("連携ロールが見つからない: %s", LINK_ROLE_ID)
            return
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return
        try:
            if add and role not in member.roles:
                await member.add_roles(role, reason="マイクラ連携")
            elif not add and role in member.roles:
                await member.remove_roles(role, reason="マイクラ連携解除")
        except discord.Forbidden:
            logger.warning("連携ロール付与権限なし (botのロール位置を確認): %s", user_id)

    @commands.Cog.listener()
    async def on_ready(self):
        # Backfill: 既に連携済みの全員にロールを付ける（冪等）。
        guild = self.bot.get_guild(ALLOWED_GUILD_ID)
        if guild is None:
            return
        rows = await asyncio.to_thread(list_links)
        role = guild.get_role(LINK_ROLE_ID)
        have = 0
        for discord_id, _tag, status in rows:
            if status != "active":
                continue
            await self._set_link_role(guild, int(discord_id), True)
            member = guild.get_member(int(discord_id))
            if member is None:
                try:
                    member = await guild.fetch_member(int(discord_id))
                except discord.NotFound:
                    member = None
            if role is not None and member is not None and role in member.roles:
                have += 1
        logger.info("連携ロール backfill 完了: active=%d ロール保持=%d",
                    sum(1 for r in rows if r[2] == "active"), have)

    @app_commands.command(name="link", description="マイクラのゲーマータグを連携してallowlistに登録します")
    @app_commands.describe(gamertag="Xboxのゲーマータグ（例: yuto09268550）")
    async def link(self, interaction: discord.Interaction, gamertag: str):
        if not await self.check_open(interaction):
            return
        tag = " ".join(gamertag.strip().split())
        if not GAMERTAG_RE.match(tag):
            await interaction.response.send_message(
                "ゲーマータグの形式が正しくないみたい。英数字とスペースで入力してね。",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        existing = await asyncio.to_thread(get_link, interaction.user.id)
        if existing and existing[2] == "banned":
            await interaction.followup.send(
                "BANされているため連携できません。", ephemeral=True
            )
            return
        if existing and existing[0] == tag and existing[2] == "active":
            await interaction.followup.send(f"もう `{tag}` で連携済みだよ。", ephemeral=True)
            return
        if existing and existing[2] == "active":
            linked_at = datetime.datetime.fromisoformat(existing[1])
            if datetime.datetime.now(JST) - linked_at < datetime.timedelta(days=1):
                await interaction.followup.send(
                    "タグの変更は1日1回まで。明日また試してね。", ephemeral=True
                )
                return
        owner = await asyncio.to_thread(get_link_by_tag, tag)
        if owner and owner[0] != str(interaction.user.id):
            await interaction.followup.send(
                "そのゲーマータグは既に別の人が登録してる。心当たりがなければ管理者に言ってね。",
                ephemeral=True,
            )
            return
        if existing and existing[2] == "active":
            await asyncio.to_thread(allowlist_ctl, "remove", existing[0])
        ok = await asyncio.to_thread(allowlist_ctl, "add", tag)
        if not ok:
            await interaction.followup.send(
                "サーバー側の登録に失敗した。少し置いて再試行してね。", ephemeral=True
            )
            return
        await asyncio.to_thread(save_link, interaction.user.id, tag)
        await self._set_link_role(interaction.guild, interaction.user.id, True)
        await interaction.followup.send(
            f"`{tag}` を登録したよ。\n"
            "あとはマイクラでゲーマータグ **kyousanmc** にフレンド申請して、"
            "フレンドタブから「kyousancraft」に入ってね。",
            ephemeral=True,
        )

    @app_commands.command(name="unlink", description="マイクラ連携を解除します")
    async def unlink(self, interaction: discord.Interaction):
        if not await self.check_open(interaction):
            return
        existing = await asyncio.to_thread(get_link, interaction.user.id)
        if not existing:
            await interaction.response.send_message("連携してないよ。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await asyncio.to_thread(allowlist_ctl, "remove", existing[0])
        await asyncio.to_thread(delete_link, interaction.user.id)
        await self._set_link_role(interaction.guild, interaction.user.id, False)
        await interaction.followup.send(f"`{existing[0]}` の連携を解除したよ。", ephemeral=True)

    @app_commands.command(name="whoami", description="自分のマイクラ連携状況を確認します")
    async def whoami(self, interaction: discord.Interaction):
        if not await self.check_open(interaction):
            return
        existing = await asyncio.to_thread(get_link, interaction.user.id)
        if not existing:
            await interaction.response.send_message(
                "まだ連携してないよ。`/link ゲーマータグ` で登録してね。", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"連携中: `{existing[0]}`（状態: {existing[2]}）", ephemeral=True
        )

    @app_commands.command(name="link-list", description="【管理者】マイクラ連携一覧")
    async def link_list(self, interaction: discord.Interaction):
        if interaction.user.id != ADMIN_USER_ID:
            await interaction.response.send_message("管理者専用です。", ephemeral=True)
            return
        rows = await asyncio.to_thread(list_links)
        if not rows:
            await interaction.response.send_message("登録なし。", ephemeral=True)
            return
        lines = [f"<@{r[0]}> `{r[1]}` ({r[2]})" for r in rows[:50]]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="link-remove", description="【管理者】指定ユーザーのマイクラ連携を強制解除")
    @app_commands.describe(user="対象ユーザー")
    async def link_remove(self, interaction: discord.Interaction, user: discord.User):
        if interaction.user.id != ADMIN_USER_ID:
            await interaction.response.send_message("管理者専用です。", ephemeral=True)
            return
        existing = await asyncio.to_thread(get_link, user.id)
        if not existing:
            await interaction.response.send_message("その人は連携してないよ。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await asyncio.to_thread(allowlist_ctl, "remove", existing[0])
        await asyncio.to_thread(delete_link, user.id)
        await self._set_link_role(interaction.guild, user.id, False)
        await interaction.followup.send(f"`{existing[0]}` を解除したよ。", ephemeral=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.guild.id != ALLOWED_GUILD_ID:
            return
        existing = await asyncio.to_thread(get_link, member.id)
        if not existing or existing[2] != "active":
            return
        punished = False
        try:
            async for entry in member.guild.audit_logs(limit=5):
                if entry.target and entry.target.id == member.id and entry.action == discord.AuditLogAction.ban:
                    punished = True
                    break
        except discord.Forbidden:
            logger.warning("監査ログ権限なし。自主退出として扱う")
        if punished:
            await asyncio.to_thread(allowlist_ctl, "remove", existing[0])
            await asyncio.to_thread(set_link_status, member.id, "banned")
            logger.info("BAN連動でallowlist削除・ブラックリスト: %s", existing[0])
        else:
            await asyncio.to_thread(set_link_status, member.id, "left")
            logger.info("退出/キック、30日猶予: %s", existing[0])

    @tasks.loop(hours=24)
    async def purge_left_links(self):
        conn = sqlite3.connect(DB_PATH, timeout=30.0)
        try:
            rows = conn.execute(
                "SELECT discord_id, gamertag, left_at FROM minecraft_links WHERE status = 'left'"
            ).fetchall()
        finally:
            conn.close()
        now = datetime.datetime.now(JST)
        for discord_id, gamertag, left_at in rows:
            if left_at and now - datetime.datetime.fromisoformat(left_at) > datetime.timedelta(days=30):
                await asyncio.to_thread(allowlist_ctl, "remove", gamertag)
                await asyncio.to_thread(delete_link, int(discord_id))
                logger.info("猶予切れでallowlist削除: %s", gamertag)


async def setup(bot: commands.Bot):
    await bot.add_cog(MinecraftLinkCog(bot))
