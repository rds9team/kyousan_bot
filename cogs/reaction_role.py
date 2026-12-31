import asyncio
import datetime
import logging
import re
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

import config
from config import JST

logger = logging.getLogger(__name__)

CUSTOM_EMOJI_RE = re.compile(r"<a?:[^:>]+:(\d+)>")
MESSAGE_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)"
)


def emoji_key_from_str(raw: str) -> str:
    """登録時の絵文字文字列をDB保存用キーに正規化する。

    カスタム絵文字 <:name:id> / <a:name:id> はID文字列、
    Unicode絵文字はその文字そのものをキーにする。
    """
    raw = raw.strip()
    m = CUSTOM_EMOJI_RE.fullmatch(raw)
    if m:
        return m.group(1)
    return raw


def emoji_key_from_payload(emoji: discord.PartialEmoji) -> str:
    if emoji.id:
        return str(emoji.id)
    return emoji.name


def parse_deadline(raw: str):
    """'YYYY-MM-DD HH:MM' (JST) をepoch秒に。失敗したらNone。"""
    try:
        dt = datetime.datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return dt.replace(tzinfo=JST).timestamp()


def parse_message_ref(raw: str, default_channel_id: int):
    """メッセージリンクまたはメッセージIDから (channel_id, message_id) を返す。"""
    raw = raw.strip()
    m = MESSAGE_LINK_RE.search(raw)
    if m:
        return int(m.group(2)), int(m.group(3))
    if raw.isdigit():
        return default_channel_id, int(raw)
    return None


class ReactionRoleStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init()

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self):
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reaction_roles (
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    emoji_key TEXT NOT NULL,
                    role_id INTEGER NOT NULL,
                    deadline_ts REAL,
                    created_by INTEGER,
                    created_at REAL,
                    PRIMARY KEY (message_id, emoji_key)
                )
                """
            )

    def add(self, guild_id, channel_id, message_id, emoji_key, role_id,
            deadline_ts=None, created_by=None):
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO reaction_roles "
                "(guild_id, channel_id, message_id, emoji_key, role_id, deadline_ts, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (guild_id, channel_id, message_id, emoji_key, role_id,
                 deadline_ts, created_by,
                 datetime.datetime.now(datetime.timezone.utc).timestamp()),
            )

    def remove(self, message_id, emoji_key) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM reaction_roles WHERE message_id = ? AND emoji_key = ?",
                (message_id, emoji_key),
            )
            return cur.rowcount > 0

    def get(self, message_id, emoji_key):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM reaction_roles WHERE message_id = ? AND emoji_key = ?",
                (message_id, emoji_key),
            ).fetchone()
            return dict(row) if row else None

    def list_all(self, guild_id):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM reaction_roles WHERE guild_id = ? ORDER BY created_at",
                (guild_id,),
            ).fetchall()
            return [dict(r) for r in rows]


def is_admin(interaction: discord.Interaction) -> bool:
    return (
        isinstance(interaction.user, discord.Member)
        and interaction.user.guild_permissions.administrator
    )


class ReactionRoleCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store = ReactionRoleStore(config.DB_PATH)

    # ---- 付与・剥奪の本体 ----
    async def _apply(self, payload: discord.RawReactionActionEvent, add: bool):
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        if payload.guild_id != config.ALLOWED_GUILD_ID:
            return
        key = emoji_key_from_payload(payload.emoji)
        entry = await asyncio.to_thread(self.store.get, payload.message_id, key)
        if not entry:
            return
        if add and entry.get("deadline_ts"):
            now = datetime.datetime.now(datetime.timezone.utc).timestamp()
            if now > entry["deadline_ts"]:
                logger.info("reaction_role: 締切過ぎのため付与しない message=%s", payload.message_id)
                return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        role = guild.get_role(entry["role_id"])
        if role is None:
            logger.warning("reaction_role: ロールが存在しない role_id=%s", entry["role_id"])
            return
        member = payload.member if add else guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except discord.HTTPException:
                logger.warning("reaction_role: メンバー不在 user_id=%s", payload.user_id)
                return
        if member.bot:
            return
        try:
            if add:
                if role not in member.roles:
                    await member.add_roles(role, reason="リアクションロール")
                    logger.info("reaction_role: 付与 user=%s role=%s", member.id, role.id)
            else:
                if role in member.roles:
                    await member.remove_roles(role, reason="リアクションロール解除")
                    logger.info("reaction_role: 剥奪 user=%s role=%s", member.id, role.id)
        except discord.Forbidden:
            logger.warning(
                "reaction_role: 権限不足で%s失敗 user=%s role=%s（ロール階層を確認）",
                "付与" if add else "剥奪", member.id, role.id,
            )
        except discord.HTTPException as e:
            logger.warning("reaction_role: %s失敗 user=%s role=%s: %s",
                           "付与" if add else "剥奪", member.id, role.id, e)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await self._apply(payload, add=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await self._apply(payload, add=False)

    async def backfill(self, guild: discord.Guild, channel_id: int,
                       message_id: int, emoji_key: str, role: discord.Role) -> tuple:
        """既存リアクションへ遡って付与。(付与数, 対象数) を返す。"""
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return (0, 0)
        try:
            message = await channel.fetch_message(message_id)
        except discord.HTTPException:
            return (0, 0)
        granted = 0
        total = 0
        for reaction in message.reactions:
            if emoji_key_from_payload(reaction.emoji) != emoji_key:
                continue
            async for user in reaction.users():
                if user.bot:
                    continue
                total += 1
                member = guild.get_member(user.id)
                if member is None:
                    try:
                        member = await guild.fetch_member(user.id)
                    except discord.HTTPException:
                        continue
                if role in member.roles:
                    continue
                try:
                    await member.add_roles(role, reason="リアクションロール（遡及付与）")
                    granted += 1
                except discord.HTTPException as e:
                    logger.warning("reaction_role: 遡及付与失敗 user=%s: %s", user.id, e)
        return (granted, total)

    # ---- 管理コマンド ----
    group = app_commands.Group(name="reaction_role", description="【管理者専用】リアクションロールを管理します")

    @group.command(name="add", description="【管理者専用】メッセージ＋絵文字にロールを紐付ける")
    @app_commands.describe(
        message="メッセージリンク（またはこのチャンネルのメッセージID）",
        emoji="対象の絵文字（例: 👍）",
        role="付与するロール",
        deadline="締切（任意、例: 2027-01-31 23:59、JST）",
    )
    async def add_cmd(self, interaction: discord.Interaction, message: str,
                      emoji: str, role: discord.Role, deadline: str = None):
        if not is_admin(interaction):
            await interaction.response.send_message("管理者専用コマンドです。", ephemeral=True)
            return
        ref = parse_message_ref(message, interaction.channel_id)
        if ref is None:
            await interaction.response.send_message(
                "メッセージリンクかメッセージIDを指定してください。", ephemeral=True)
            return
        channel_id, message_id = ref
        deadline_ts = None
        if deadline:
            deadline_ts = parse_deadline(deadline)
            if deadline_ts is None:
                await interaction.response.send_message(
                    "締切は `YYYY-MM-DD HH:MM` 形式で指定してください。", ephemeral=True)
                return
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        warnings = []
        me = guild.me
        if me is None or me.top_role <= role:
            warnings.append(
                f"⚠️ botの最上位ロール（{me.top_role.name if me else '不明'}）が"
                f"対象ロール（{role.name}）以下なので、このままでは付与できません。"
                "サーバー設定でbotのロールを対象ロールより上にしてください。")
        if not me.guild_permissions.manage_roles:
            warnings.append("⚠️ botに「ロールの管理」権限がありません。")
        key = emoji_key_from_str(emoji)
        await asyncio.to_thread(
            self.store.add, guild.id, channel_id, message_id, key, role.id,
            deadline_ts, interaction.user.id)
        granted, total = await self.backfill(guild, channel_id, message_id, key, role)
        lines = [
            f"登録しました: メッセージ `{message_id}` ＋ {emoji} → ロール「{role.name}」",
            f"既存リアクションへの遡及付与: {granted}人（対象{total}人）",
        ]
        if deadline:
            lines.append(f"締切: {deadline} (JST)")
        lines.extend(warnings)
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @group.command(name="remove", description="【管理者専用】リアクションロールの登録を解除する")
    @app_commands.describe(message="メッセージリンク（またはメッセージID）", emoji="対象の絵文字")
    async def remove_cmd(self, interaction: discord.Interaction, message: str, emoji: str):
        if not is_admin(interaction):
            await interaction.response.send_message("管理者専用コマンドです。", ephemeral=True)
            return
        ref = parse_message_ref(message, interaction.channel_id)
        if ref is None:
            await interaction.response.send_message(
                "メッセージリンクかメッセージIDを指定してください。", ephemeral=True)
            return
        _, message_id = ref
        removed = await asyncio.to_thread(
            self.store.remove, message_id, emoji_key_from_str(emoji))
        await interaction.response.send_message(
            "登録を解除しました。" if removed else "該当する登録がありません。",
            ephemeral=True)

    @group.command(name="list", description="【管理者専用】リアクションロールの登録一覧")
    async def list_cmd(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("管理者専用コマンドです。", ephemeral=True)
            return
        entries = await asyncio.to_thread(self.store.list_all, interaction.guild_id)
        if not entries:
            await interaction.response.send_message("登録はありません。", ephemeral=True)
            return
        lines = []
        for e in entries:
            role = interaction.guild.get_role(e["role_id"])
            role_name = role.name if role else f"(削除済み {e['role_id']})"
            emoji_disp = e["emoji_key"] if not e["emoji_key"].isdigit() else f"<:emoji:{e['emoji_key']}>"
            line = (f"- <#{e['channel_id']}> メッセージ `{e['message_id']}` "
                    f"＋ {emoji_disp} → {role_name}")
            if e.get("deadline_ts"):
                dt = datetime.datetime.fromtimestamp(e["deadline_ts"], JST)
                line += f"（締切 {dt:%Y-%m-%d %H:%M} JST）"
            lines.append(line)
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(ReactionRoleCog(bot))
