import asyncio
import datetime
import logging
from dataclasses import dataclass

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

import database
from config import JST, RANKING_CHANNEL_ID, ALLOWED_GUILD_ID

logger = logging.getLogger(__name__)

# --- Components V2 Collapsible (type 24) 自前Item ---
# discord.py 2.7.1 は type 24 未対応のため ui.Item を継承して実装する
# (試作: ~/workspace/cv2-prototype-2026-12-26.md)。開閉はクライアント側のみで
# interaction は飛んでこないので、受信側の登録は不要。


@dataclass(frozen=True)
class _FakeType:
    value: int


@dataclass
class CollapsibleItem:
    label: str  # 1〜100字プレーンテキスト (Markdown不可)
    components: list  # 子は type 1/9/10/12/13/14 のみ、入れ子Collapsible不可
    description: str = None
    expanded: bool = False


_ALLOWED_COLLAPSIBLE_CHILD = {1, 9, 10, 12, 13, 14}


class Collapsible(ui.Item):
    def __init__(self, items):
        super().__init__()
        assert 1 <= len(items) <= 10
        for it in items:
            assert 1 <= len(it.label) <= 100
            assert it.components
            for c in it.components:
                assert isinstance(c, ui.Item)
                assert c.to_component_dict()["type"] in _ALLOWED_COLLAPSIBLE_CHILD, c
                c._parent = self
        self.items = items

    @property
    def type(self):
        return _FakeType(24)

    def _is_v2(self):
        return True

    def _has_children(self):
        return True

    @property
    def _total_count(self):
        # collapsible自体 + 内側コンポーネント。item自体は上限に数えない
        n = 1
        for it in self.items:
            for c in it.components:
                n += c._total_count
        return n

    def walk_children(self):
        for it in self.items:
            for c in it.components:
                yield c
                if c._has_children():
                    yield from c.walk_children()

    def _update_view(self, view):
        self._view = view
        for c in self.walk_children():
            c._view = view

    def to_component_dict(self):
        items = []
        for it in self.items:
            d = {"label": it.label, "components": [c.to_component_dict() for c in it.components]}
            if it.description:
                d["description"] = it.description
            if it.expanded:
                d["expanded"] = True
            items.append(d)
        return {"type": 24, "items": items}


def _count_components(payload):
    """40コンポーネント上限・TextDisplay合計4000字の自前チェック。

    ライブラリのカウントは新要素分を数え漏らすため、ペイロードを直接数える。
    """
    n = text = 0

    def rec(x):
        nonlocal n, text
        if isinstance(x, dict):
            if "type" in x:
                n += 1
                if x["type"] == 10:
                    text += len(x.get("content", ""))
            for v in x.values():
                rec(v)
        elif isinstance(x, list):
            for v in x:
                rec(v)

    rec(payload)
    return n, text


# --- ランキング表示 (Components V2・1メッセージ) ---

USER_LIMIT = 30
THREAD_LIMIT = 34
CHUNK = 10  # 1〜10位を展開、11位以降は10位刻みで折りたたみ


def _truncate(name: str, cap: int) -> str:
    name = str(name)
    return name if len(name) <= cap else name[: cap - 1] + "…"


def _ranking_collapsible(lines):
    """lines (順位順の文字列リスト) を10行刻みのCollapsibleにする。先頭だけ展開。"""
    items = []
    for start in range(0, len(lines), CHUNK):
        chunk = lines[start : start + CHUNK]
        items.append(
            CollapsibleItem(
                label=f"{start + 1}位〜{start + len(chunk)}位",
                expanded=(start == 0),
                components=[ui.TextDisplay("\n".join(chunk))],
            )
        )
    return Collapsible(items)


def _build_ranking_view(user_lines, thread_lines, hide_user: bool, header: str = None):
    title = "# 国家労働実績ランキング"
    if header:
        title = f"{header}\n{title}"
    children = [ui.TextDisplay(title)]
    if not hide_user:
        children.append(ui.TextDisplay(f"## 優秀労働者 (Top {USER_LIMIT})"))
        children.append(_ranking_collapsible(user_lines) if user_lines else ui.TextDisplay("データなし"))
    children.append(ui.TextDisplay(f"## 活発なコルホーズ (Top {THREAD_LIMIT})"))
    children.append(_ranking_collapsible(thread_lines) if thread_lines else ui.TextDisplay("データなし"))

    view = ui.LayoutView(timeout=None)  # 開閉はクライアント側、timeout不要
    view.add_item(ui.Container(*children, accent_colour=discord.Color.red()))
    return view


async def generate_ranking_view(bot: commands.Bot, hide_user: bool = False, header: str = None):
    user_ranks, thread_ranks = await asyncio.to_thread(
        database.fetch_ranking_data, USER_LIMIT, THREAD_LIMIT
    )
    guild = bot.get_guild(ALLOWED_GUILD_ID)

    user_names = []
    if not hide_user:
        for uid, _count in user_ranks:
            user = bot.get_user(uid)
            if not user and guild:
                user = guild.get_member(uid)
            if not user:
                try:
                    user = await bot.fetch_user(uid)
                except Exception:
                    pass
            user_names.append(user.display_name if user else f"同志({uid})")

    # TextDisplay合計4000字上限に収まるまで名前の上限を段階的に縮める。
    # 通常データでは最初の上限 (ユーザー32字・スレッド40字) で収まる。
    for user_cap, thread_cap in ((32, 40), (24, 28), (16, 20), (12, 14)):
        user_lines = [
            f"➡️ {idx}位 {discord.utils.escape_markdown(_truncate(name, user_cap))} : {count:,}"
            for idx, (name, (_uid, count)) in enumerate(zip(user_names, user_ranks), 1)
        ]
        thread_lines = [
            f"➡️ {idx}位 {discord.utils.escape_markdown(_truncate(tname, thread_cap))} : {count:,}"
            for idx, (_tid, tname, count) in enumerate(thread_ranks, 1)
        ]
        view = _build_ranking_view(user_lines, thread_lines, hide_user, header)
        n, text = _count_components(view.to_components())
        if n <= 40 and text <= 4000:
            return view
    raise ValueError(f"ranking payload too large: components={n} text={text}")


class ActivityCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.weekly_ranking_post.start()

    def cog_unload(self):
        self.weekly_ranking_post.cancel()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild or message.guild.id != ALLOWED_GUILD_ID:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        thread_id = message.channel.id if isinstance(message.channel, discord.Thread) else None
        thread_name = message.channel.name if thread_id else None
        await asyncio.to_thread(database.increment_msg_count, message.author.id, thread_id, thread_name)

    @app_commands.command(name="activity_ranking", description="現在のチャット労働実績（ランキング）を表示します")
    @app_commands.guild_only()
    @app_commands.describe(hide_user="Trueにするとユーザーランキングを非表示にし、スレッドのみにします")
    async def activity_ranking(self, interaction: discord.Interaction, hide_user: bool = False):
        await interaction.response.defer()
        view = await generate_ranking_view(self.bot, hide_user=hide_user)
        # CV2メッセージは content/embeds 不可。viewのみ送る (フラグは自動付与)
        await interaction.followup.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="stats", description="あなたの労働実績（総発言数・獲得ポイント・順位）を表示します")
    @app_commands.guild_only()
    async def stats(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        uid = interaction.user.id
        count, rank_str, total_users, pts, pts_rank_str, consecutive = await asyncio.to_thread(database.fetch_user_stats, uid)
        embed = discord.Embed(title="あなたの労働実績", color=discord.Color.red())
        embed.add_field(name="総発言数", value=f"{count} 回 ({rank_str})", inline=False)
        embed.add_field(name="今月のポイント", value=f"{pts} point ({pts_rank_str})", inline=True)
        embed.add_field(name="連続ログイン", value=f"{consecutive} 日", inline=True)
        await interaction.followup.send(embed=embed)

    @tasks.loop(time=datetime.time(hour=20, minute=0, second=0, tzinfo=JST))
    async def weekly_ranking_post(self):
        if datetime.datetime.now(JST).weekday() != 4:
            return
        if not RANKING_CHANNEL_ID:
            return
        channel = self.bot.get_channel(RANKING_CHANNEL_ID)
        if not channel:
            return
        view = await generate_ranking_view(
            self.bot, hide_user=False, header="**【定時連絡】今週の労働・活動実績を配給する。**"
        )
        await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    @weekly_ranking_post.before_loop
    async def before_weekly_ranking_post(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(ActivityCog(bot))
