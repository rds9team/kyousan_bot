"""Discord /award: kyousancraft achievements, ephemeral, genre + paging.

Data: api-gateway keeps the last snapshot per gamertag in
~/services/api-gateway/kyousan-achievements.json (pushed by kyousancraft-sync
every 60s for online players). Definitions ship beside this cog as
achievements_defs.json (generated from achievements-data.js; regenerate when
defs change).
"""
import asyncio
import json
import logging
import os
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

from config import DB_PATH

logger = logging.getLogger(__name__)

DEFS_PATH = os.path.join(os.path.dirname(__file__), "achievements_defs.json")
ACH_PATH = os.path.expanduser("~/services/api-gateway/kyousan-achievements.json")
PAGE_SIZE = 15

with open(DEFS_PATH, encoding="utf-8") as f:
    _data = json.load(f)
GENRES = _data["genres"]  # [[key, label], ...]
DEFS = _data["defs"]


def get_gamertag(discord_id: int):
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        row = conn.execute(
            "SELECT gamertag FROM minecraft_links WHERE discord_id = ? AND status = 'active'",
            (str(discord_id),),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def load_snapshot(gamertag: str):
    try:
        with open(ACH_PATH, encoding="utf-8") as f:
            store = json.load(f)
        entry = store.get(gamertag)
        return entry if isinstance(entry, dict) else None
    except Exception:
        return None


def genre_defs(genre: str):
    return [d for d in DEFS if d["genre"] == genre]


def progress(entry, genre=None):
    unlocked = set(entry.get("unlocked", [])) if entry else set()
    defs = genre_defs(genre) if genre else DEFS
    return sum(1 for d in defs if d["id"] in unlocked), len(defs)


def fmt_cur(value):
    if value is None:
        return "0"
    return str(int(value)) if float(value) == int(value) else str(round(float(value) * 10) / 10)


def page_lines(entry, genre: str, page: int):
    unlocked = set(entry.get("unlocked", [])) if entry else set()
    counters = entry.get("counters", {}) if entry else {}
    defs = genre_defs(genre)
    lines = []
    for d in defs[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        if d["id"] in unlocked:
            lines.append(f"✅ **{d['name']}** — {d['desc']}")
        elif genre == "hidden":
            lines.append("⬛ ？？？ — 条件は秘密")
        else:
            cur = fmt_cur(counters.get(d["counter"]))
            lines.append(f"・ {d['name']}（{cur} / {d['goal']:,}）— {d['desc']}")
    return lines


class AwardView(discord.ui.View):
    def __init__(self, user_id: int, gamertag: str, entry):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.gamertag = gamertag
        self.entry = entry
        self.genre = GENRES[0][0]
        self.page = 0
        options = []
        for key, label in GENRES:
            done, total = progress(entry, key)
            options.append(discord.SelectOption(
                label=f"{label}（{done}/{total}）", value=key,
                default=(key == self.genre)))
        self.select = discord.ui.Select(placeholder="ジャンルを選ぶ", options=options)
        self.select.callback = self.on_genre
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    def embed(self):
        label = dict(GENRES)[self.genre]
        done, total = progress(self.entry, self.genre)
        all_done, all_total = progress(self.entry)
        pages = max(1, (len(genre_defs(self.genre)) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(self.page, pages - 1)
        lines = page_lines(self.entry, self.genre, self.page)
        embed = discord.Embed(
            title=f"実績：{label}",
            description="\n".join(lines) or "（なし）",
        )
        embed.set_footer(
            text=f"{self.gamertag} ・ 全体 {all_done}/{all_total} ・ "
                 f"{label} {done}/{total} ・ {self.page + 1}/{pages}ページ")
        return embed

    async def refresh(self, interaction: discord.Interaction):
        for opt in self.select.options:
            opt.default = opt.value == self.genre
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_genre(self, interaction: discord.Interaction):
        self.genre = self.select.values[0]
        self.page = 0
        await self.refresh(interaction)

    @discord.ui.button(label="◀ 前へ", style=discord.ButtonStyle.secondary)
    async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        await self.refresh(interaction)

    @discord.ui.button(label="次へ ▶", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        pages = max(1, (len(genre_defs(self.genre)) + PAGE_SIZE - 1) // PAGE_SIZE)
        self.page = min(pages - 1, self.page + 1)
        await self.refresh(interaction)


class AwardCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="award", description="kyousancraftの実績を見る（自分だけに表示）")
    async def award(self, interaction: discord.Interaction):
        gamertag = await asyncio.to_thread(get_gamertag, interaction.user.id)
        if not gamertag:
            await interaction.response.send_message(
                "まだマイクラ連携してないみたい。先に `/link` でゲーマータグを連携してね。",
                ephemeral=True)
            return
        entry = await asyncio.to_thread(load_snapshot, gamertag)
        if entry is None:
            await interaction.response.send_message(
                f"`{gamertag}` の実績データがまだ届いてない。kyousancraftに一度入って少し待ってからもう一度試してね"
                "（同期は入室中60秒ごと）。",
                ephemeral=True)
            return
        view = AwardView(interaction.user.id, gamertag, entry)
        await interaction.response.send_message(
            embed=view.embed(), view=view, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(AwardCog(bot))
