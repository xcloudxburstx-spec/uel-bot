from __future__ import annotations

import json
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from services.profile_cards import make_profile_card


STAT_KEYS = {
    "goals": "goals", "assists": "assists", "tackles": "tackles",
    "saves": "saves", "mvps": "mvp", "motms": "motm",
}


class Statistics(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _data(self) -> dict[str, Any]:
        if not self.bot.website_data:
            self.bot.website_data = await self.bot.website.public_data()
        return self.bot.website_data

    async def _player_for_member(self, member: discord.abc.User) -> dict[str, Any] | None:
        data = await self._data()
        return next((p for p in data.get("players", []) if str(p.get("discord_id")) == str(member.id)), None)

    @commands.hybrid_command(name="profile", description="Show an official UEL player profile card")
    async def profile(self, ctx: commands.Context, member: discord.Member | None = None):
        member = member or ctx.author
        player = await self._player_for_member(member)
        if not player:
            await ctx.reply("I couldn't find that Discord account in the website's synced player list.", mention_author=False)
            return
        data = await self._data()
        team = next((t for t in data.get("teams", []) if str(t.get("id")) == str(player.get("team_id"))), None)
        team_name = team.get("name", "Free agent") if team else "Free agent"
        avatar_bytes = None
        try:
            avatar_bytes = await member.display_avatar.replace(size=128).read()
        except Exception:
            pass
        card = make_profile_card(player, team_name, str(data.get("season", "UEL Season")), avatar_bytes)
        file = discord.File(card, filename="uel-profile.png")
        await ctx.reply(file=file, mention_author=False)

    @commands.hybrid_command(name="stats", description="Show official aggregate statistics for a player")
    async def stats(self, ctx: commands.Context, member: discord.Member | None = None):
        member = member or ctx.author
        player = await self._player_for_member(member)
        if not player:
            await ctx.reply("Player not found in the synced website data.", mention_author=False)
            return
        stats = player.get("stats", {})
        embed = discord.Embed(title=f"{player.get('display_name', member.display_name)} · UEL Stats", color=0xDDE4EF)
        embed.add_field(name="Goals", value=stats.get("goals", 0), inline=True)
        embed.add_field(name="Assists", value=stats.get("assists", 0), inline=True)
        embed.add_field(name="Tackles", value=stats.get("tackles", 0), inline=True)
        embed.add_field(name="Saves", value=stats.get("saves", 0), inline=True)
        embed.add_field(name="MVPs", value=stats.get("mvp", 0), inline=True)
        embed.add_field(name="MOTMs", value=stats.get("motm", 0), inline=True)
        embed.set_footer(text="Website aggregate stats · season-separated totals are not exposed by the current API")
        await ctx.reply(embed=embed, mention_author=False)

    async def leaderboard(self, ctx: commands.Context, key: str, page: int = 1):
        data = await self._data()
        players = [p for p in data.get("players", []) if p.get("in_guild", True)]
        value_key = STAT_KEYS[key]
        players.sort(key=lambda p: (-int((p.get("stats") or {}).get(value_key, 0) or 0), str(p.get("display_name", "")).casefold()))
        page = max(1, page)
        page_size = 15
        start = (page - 1) * page_size
        selected = players[start:start + page_size]
        if not selected:
            await ctx.reply("No players are available on that leaderboard page.", mention_author=False)
            return
        lines = [f"**{start+i+1:02d}.** {p.get('display_name','Unknown')} — **{int((p.get('stats') or {}).get(value_key,0) or 0)}**" for i, p in enumerate(selected)]
        embed = discord.Embed(title=f"UEL {key.upper()} LEADERBOARD", description="\n".join(lines), color=0xDDE4EF)
        embed.set_footer(text=f"Page {page} · Website aggregate totals")
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="goals", description="Show the UEL goals leaderboard")
    async def goals(self, ctx: commands.Context, page: int = 1):
        await self.leaderboard(ctx, "goals", page)

    @commands.hybrid_command(name="assists", description="Show the UEL assists leaderboard")
    async def assists(self, ctx: commands.Context, page: int = 1):
        await self.leaderboard(ctx, "assists", page)

    @commands.hybrid_command(name="tackles", description="Show the UEL tackles leaderboard")
    async def tackles(self, ctx: commands.Context, page: int = 1):
        await self.leaderboard(ctx, "tackles", page)

    @commands.hybrid_command(name="saves", description="Show the UEL saves leaderboard")
    async def saves(self, ctx: commands.Context, page: int = 1):
        await self.leaderboard(ctx, "saves", page)

    @commands.hybrid_command(name="mvps", description="Show the UEL MVP leaderboard")
    async def mvps(self, ctx: commands.Context, page: int = 1):
        await self.leaderboard(ctx, "mvps", page)

    @commands.hybrid_command(name="motms", description="Show the UEL MOTM leaderboard")
    async def motms(self, ctx: commands.Context, page: int = 1):
        await self.leaderboard(ctx, "motms", page)

    @commands.hybrid_command(name="values", description="Show official UEL player market values when exposed by the website")
    async def values(self, ctx: commands.Context):
        data = await self._data()
        if not any("market_value" in player for player in data.get("players", [])):
            await ctx.reply("The current UEL website public API does not expose an official computed market-value field. I won't calculate or guess values locally. This command will become active when the website exposes that field.", mention_author=False)
            return
        values = sorted((p for p in data.get("players", []) if p.get("market_value") is not None), key=lambda p: -int(p["market_value"]))[:20]
        text = "\n".join(f"{i+1}. {p.get('display_name')} — ${int(p['market_value']):,}" for i, p in enumerate(values)) or "No values available."
        await ctx.reply(text[:1900], mention_author=False)

    @commands.hybrid_command(name="standings", description="Show the official UEL website standings")
    async def standings(self, ctx: commands.Context):
        data = await self._data()
        rows = data.get("standings", [])
        if not rows:
            await ctx.reply("The website has no standings available yet.", mention_author=False)
            return
        lines = []
        for i, team in enumerate(rows[:20], 1):
            lines.append(f"**{i:02d}. {team.get('name','Team')}** — {team.get('pts',0)} pts · GD {team.get('gd',0)} · GF {team.get('gf',0)}")
        embed = discord.Embed(title="UEL OFFICIAL STANDINGS", description="\n".join(lines), color=0xDDE4EF)
        embed.set_footer(text="Loaded from the UEL website")
        await ctx.reply(embed=embed, mention_author=False)

    @commands.hybrid_command(name="totw", description="Show the official UEL Team of the Week")
    async def totw(self, ctx: commands.Context):
        await ctx.reply("Team of the Week rules are not defined in the current website API or master specification, so I won't invent a selection formula. This command is reserved until UEL's TOTW rules are provided.", mention_author=False)


async def setup(bot):
    await bot.add_cog(Statistics(bot))
