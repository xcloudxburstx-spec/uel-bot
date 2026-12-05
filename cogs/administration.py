from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from database import utc_now
from cogs.common import admin_check
from services.website_sync import sync_website


class Administration(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def team_autocomplete(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall("SELECT team_id,name FROM teams WHERE lower(name) LIKE ? ORDER BY name LIMIT 25", (f"%{current.lower()}%",))
        return [app_commands.Choice(name=r["name"][:100], value=r["team_id"]) for r in rows]

    @app_commands.command(name="syncdata", description="Refresh teams, players, fixtures and current statistics from the UEL website")
    @admin_check()
    async def syncdata(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            summary = await sync_website(self.bot.website, self.bot.db)
            self.bot.website_data = await self.bot.website.public_data()
            await interaction.followup.send(
                "**Website sync completed.**\n"
                f"Teams: {summary['teams']} · Players: {summary['players']} · Fixtures: {summary['fixtures']} · Matches: {summary['matches']}\n"
                f"Website label: {summary['season_label']}\n"
                f"Season-specific stats exposed: {'yes' if summary['season_specific_stats_available'] else 'no'}\n"
                f"Official market values exposed: {'yes' if summary['market_values_available'] else 'no'}",
                ephemeral=True,
            )
        except Exception as exc:
            await interaction.followup.send(f"Website sync failed: {str(exc)[:500]}", ephemeral=True)

    @app_commands.command(name="setupstatus", description="Show required UEL bot configuration")
    @admin_check()
    async def setupstatus(self, interaction: discord.Interaction):
        teams = await self.bot.db.fetchall("SELECT team_id,name,role_id FROM teams ORDER BY name")
        slots = await self.bot.db.fetchall("SELECT slot_number FROM slot_options WHERE enabled=1")
        rooms = await self.bot.db.fetchall("SELECT channel_id FROM coderooms WHERE enabled=1")
        staff = await self.bot.db.fetchone("SELECT COUNT(*) n FROM team_staff")
        embed = discord.Embed(title="UEL BOT SETUP STATUS", color=0xDDE4EF)
        embed.add_field(name="Website", value="Synced" if self.bot.website_data else "Not synced · run /syncdata", inline=True)
        embed.add_field(name="Cached data", value=f"{len(teams)} teams", inline=True)
        embed.add_field(name="Slots", value=f"{len(slots)}/19 configured", inline=True)
        embed.add_field(name="Coderooms", value=str(len(rooms)), inline=True)
        embed.add_field(name="Manager/assistant mappings", value=str(staff["n"]), inline=True)
        embed.add_field(name="Admin channel", value=f"<#{self.bot.settings.admin_channel_id}>" if self.bot.settings.admin_channel_id else "Not set", inline=True)
        embed.add_field(name="Result review channel", value=f"<#{self.bot.settings.review_channel_id}>" if self.bot.settings.review_channel_id else "Not set", inline=True)
        embed.add_field(name="Website result token", value="Configured" if len(self.bot.settings.bot_api_token) >= 32 else "Needs BOT_API_TOKEN", inline=True)
        embed.add_field(name="OCR / AI", value="Enabled" if self.bot.settings.openai_enabled and self.bot.settings.openai_api_key else "Needs OPENAI_API_KEY or enablement", inline=True)
        no_roles = [t["name"] for t in teams if not t["role_id"]]
        if no_roles:
            embed.add_field(name="Teams missing Discord role mappings", value=", ".join(no_roles)[:1000], inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="teams", description="List website team IDs for bot configuration")
    async def teams(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall("SELECT team_id,name,role_id FROM teams ORDER BY name")
        if not rows:
            await interaction.response.send_message("No teams are cached. An administrator must run `/syncdata`.", ephemeral=True)
            return
        text = "\n".join(f"**{r['name']}** · `{r['team_id']}` · role {'configured' if r['role_id'] else 'missing'}" for r in rows)
        await interaction.response.send_message(text[:1900], ephemeral=True)

    @app_commands.command(name="setteamrole", description="Map a website team to its Discord team role")
    @admin_check()
    async def setteamrole(self, interaction: discord.Interaction, team_id: str, role: discord.Role):
        result = await self.bot.db.execute("UPDATE teams SET role_id=? WHERE team_id=?", (str(role.id), team_id))
        if not result:
            await interaction.response.send_message("Team not found. Run `/syncdata` and check `/teams` for its ID.", ephemeral=True)
            return
        await self.bot.db.audit(str(interaction.user.id), "team.role_mapped", {"team_id": team_id, "role_id": role.id})
        await interaction.response.send_message(f"Mapped Discord role {role.mention} to website team `{team_id}`.", ephemeral=True)

    @setteamrole.autocomplete("team_id")
    async def setteamrole_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="setteamstaff", description="Set a team's manager and optional assistant manager")
    @admin_check()
    async def setteamstaff(self, interaction: discord.Interaction, team_id: str, manager: discord.Member, assistant: discord.Member | None = None):
        team = await self.bot.db.fetchone("SELECT name FROM teams WHERE team_id=?", (team_id,))
        if not team:
            await interaction.response.send_message("Team not found. Run `/syncdata` first.", ephemeral=True)
            return
        await self.bot.db.execute("DELETE FROM team_staff WHERE team_id=?", (team_id,))
        await self.bot.db.execute("INSERT INTO team_staff(team_id,user_id,staff_type) VALUES(?,?,'manager')", (team_id, str(manager.id)))
        if assistant:
            await self.bot.db.execute("INSERT OR IGNORE INTO team_staff(team_id,user_id,staff_type) VALUES(?,?,'assistant')", (team_id, str(assistant.id)))
        await self.bot.db.audit(str(interaction.user.id), "team.staff_configured", {"team_id": team_id, "manager_id": manager.id, "assistant_id": assistant.id if assistant else None})
        await interaction.response.send_message(f"Staff updated for **{team['name']}**. Manager: {manager.mention}" + (f" · Assistant: {assistant.mention}" if assistant else ""), ephemeral=True)

    @setteamstaff.autocomplete("team_id")
    async def setteamstaff_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="addteamassistant", description="Add another assistant manager without replacing the manager")
    @admin_check()
    async def addteamassistant(self, interaction: discord.Interaction, team_id: str, assistant: discord.Member):
        team = await self.bot.db.fetchone("SELECT name FROM teams WHERE team_id=?", (team_id,))
        if not team:
            await interaction.response.send_message("Team not found.", ephemeral=True)
            return
        await self.bot.db.execute("INSERT OR IGNORE INTO team_staff(team_id,user_id,staff_type) VALUES(?,?,'assistant')", (team_id, str(assistant.id)))
        await interaction.response.send_message(f"Added {assistant.mention} as an assistant for **{team['name']}**.", ephemeral=True)

    @addteamassistant.autocomplete("team_id")
    async def addteamassistant_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @app_commands.command(name="setcoderooms", description="Set the reusable Coderoom text channels (comma-separated channel IDs)")
    @admin_check()
    async def setcoderooms(self, interaction: discord.Interaction, channel_ids: str):
        ids = []
        for raw in channel_ids.split(","):
            raw = raw.strip().strip("<#>")
            if not raw.isdigit():
                await interaction.response.send_message(f"Invalid channel ID: `{raw}`. Use channel mentions or numeric IDs separated by commas.", ephemeral=True)
                return
            channel = self.bot.get_channel(int(raw))
            if not isinstance(channel, discord.TextChannel):
                await interaction.response.send_message(f"Channel `{raw}` was not found or is not a text channel.", ephemeral=True)
                return
            ids.append(raw)
        if not ids or len(set(ids)) != len(ids):
            await interaction.response.send_message("Provide at least one unique text channel.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE coderooms SET enabled=0")
        for channel_id in ids:
            await self.bot.db.execute("INSERT INTO coderooms(channel_id,enabled) VALUES(?,1) ON CONFLICT(channel_id) DO UPDATE SET enabled=1", (channel_id,))
        await self.bot.db.audit(str(interaction.user.id), "coderooms.configured", {"channel_ids": ids})
        await interaction.response.send_message(f"Configured {len(ids)} Coderoom(s): " + ", ".join(f"<#{c}>" for c in ids), ephemeral=True)

    @app_commands.command(name="setadminchannel", description="Set where the bot sends scheduling/allocation alerts")
    @admin_check()
    async def setadminchannel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await self.bot.db.set_setting("admin_channel_id", str(channel.id), str(interaction.user.id))
        self.bot.settings = self.bot.settings.__class__(**{**self.bot.settings.__dict__, "admin_channel_id": channel.id})
        await interaction.response.send_message(f"Admin alerts will go to {channel.mention}.", ephemeral=True)

    @app_commands.command(name="setreviewchannel", description="Set where submitted screenshots are sent for admin review")
    @admin_check()
    async def setreviewchannel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await self.bot.db.set_setting("review_channel_id", str(channel.id), str(interaction.user.id))
        self.bot.settings = self.bot.settings.__class__(**{**self.bot.settings.__dict__, "review_channel_id": channel.id})
        await interaction.response.send_message(f"Screenshot reviews will be sent to {channel.mention}.", ephemeral=True)

    @app_commands.command(name="setlineupsize", description="Set how many players each team selects for its lineup")
    @admin_check()
    async def setlineupsize(self, interaction: discord.Interaction, count: app_commands.Range[int, 1, 20]):
        await self.bot.db.set_setting("lineup_size", str(count), str(interaction.user.id))
        await interaction.response.send_message(f"Lineup size set to **{count}** players per team.", ephemeral=True)

    @app_commands.command(name="setmatchduration", description="Set the booking overlap window in minutes")
    @admin_check()
    async def setmatchduration(self, interaction: discord.Interaction, minutes: app_commands.Range[int, 15, 480]):
        await self.bot.db.set_setting("match_duration_minutes", str(minutes), str(interaction.user.id))
        await interaction.response.send_message(f"Team overlap protection will reserve **{minutes} minutes** per match.", ephemeral=True)

    @app_commands.command(name="setminattendance", description="Set the minimum attendance confirmations before an alert is raised")
    @admin_check()
    async def setminattendance(self, interaction: discord.Interaction, count: app_commands.Range[int, 0, 20]):
        self.bot.settings = self.bot.settings.__class__(**{**self.bot.settings.__dict__, "minimum_players_per_team": count})
        await self.bot.db.set_setting("minimum_players_per_team", str(count), str(interaction.user.id))
        await interaction.response.send_message(f"Minimum attendance threshold set to {count}. Use 0 to disable automatic short-attendance alerts.", ephemeral=True)

    @app_commands.command(name="forceopen", description="Admin-only: retry Coderoom allocation immediately for a booking")
    @admin_check()
    async def forceopen(self, interaction: discord.Interaction, booking_id: str):
        row = await self.bot.db.fetchone("SELECT * FROM bookings WHERE booking_id LIKE ?", (booking_id.strip() + "%",))
        if not row:
            await interaction.response.send_message("Booking not found.", ephemeral=True)
            return
        if row["status"] not in ("confirmed", "allocating", "room_unavailable"):
            await interaction.response.send_message(f"Cannot allocate a room for status `{row['status']}`.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE bookings SET status='confirmed',allocation_deadline=NULL,next_retry_at=NULL,updated_at=? WHERE booking_id=?", (utc_now(), row["booking_id"]))
        await interaction.response.send_message("Room allocation queued for the next scheduler cycle.", ephemeral=True)

    @app_commands.command(name="auditlog", description="Show the latest UEL bot administrative actions")
    @admin_check()
    async def auditlog(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall("SELECT actor_id,action,details_json,created_at FROM audit_log ORDER BY id DESC LIMIT 15")
        if not rows:
            await interaction.response.send_message("No audit events recorded yet.", ephemeral=True)
            return
        lines = [f"`{r['created_at']}` · <@{r['actor_id'] or '0'}> · **{r['action']}** · `{r['details_json'][:130]}`" for r in rows]
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Administration(bot))
