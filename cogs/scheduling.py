from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from database import utc_now
from cogs.common import admin_check, is_admin, is_staff, managed_teams
from services.persistent_scheduler import parse_dt


class BookingDecisionButton(discord.ui.Button):
    def __init__(self, bot, booking_id: str, accept: bool):
        action = "accept" if accept else "reject"
        super().__init__(label="Accept" if accept else "Reject", style=discord.ButtonStyle.success if accept else discord.ButtonStyle.danger, custom_id=f"uel:booking:{booking_id}:{action}")
        self.bot = bot
        self.booking_id = booking_id
        self.accepting = accept

    async def callback(self, interaction: discord.Interaction):
        row = await self.bot.db.fetchone("SELECT * FROM bookings WHERE booking_id=?", (self.booking_id,))
        if not row or row["status"] != "pending":
            await interaction.response.send_message("This booking request is no longer pending.", ephemeral=True)
            return
        if str(interaction.user.id) == str(row["requested_by"]):
            await interaction.response.send_message("The requester cannot approve their own booking.", ephemeral=True)
            return
        requesting_team = str(row["requesting_team_id"] or "")
        opposing_team = str(row["team_b_id"] if requesting_team == str(row["team_a_id"]) else row["team_a_id"])
        if not await is_staff(self.bot.db, opposing_team, interaction.user.id):
            await interaction.response.send_message("Only a manager or assistant manager of the opposing team can decide this request.", ephemeral=True)
            return
        status = "confirmed" if self.accepting else "rejected"
        changed = await self.bot.db.execute("UPDATE bookings SET status=?,accepted_by=?,updated_at=? WHERE booking_id=? AND status='pending'", (status, str(interaction.user.id), utc_now(), self.booking_id))
        if not changed:
            await interaction.response.send_message("Another manager has already decided this booking request.", ephemeral=True)
            return
        await interaction.response.edit_message(content=f"Booking `{self.booking_id}` **{status.upper()}** by {interaction.user.mention}.", embed=None, view=None)
        await self.bot.db.audit(str(interaction.user.id), f"booking.{status}", {"booking_id": self.booking_id})
        if self.accepting:
            await interaction.followup.send("Confirmed. The bot will open a Coderoom automatically at the scheduled time.", ephemeral=True)


class BookingDecisionView(discord.ui.View):
    def __init__(self, bot, booking_id: str):
        super().__init__(timeout=None)
        self.add_item(BookingDecisionButton(bot, booking_id, True))
        self.add_item(BookingDecisionButton(bot, booking_id, False))


class Scheduling(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._booking_lock = asyncio.Lock()

    async def fixture_autocomplete(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall("SELECT fixture_id,team_a_name,team_b_name,stage,round_number FROM fixtures WHERE lower(team_a_name||' '||team_b_name) LIKE ? OR fixture_id LIKE ? ORDER BY round_number LIMIT 25", (f"%{current.lower()}%", f"%{current}%"))
        return [app_commands.Choice(name=f"{r['team_a_name']} vs {r['team_b_name']} · {r['stage']} {r['round_number']}"[:100], value=r["fixture_id"]) for r in rows]

    async def slot_autocomplete(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall("SELECT slot_number,label,starts_at FROM slot_options WHERE enabled=1 ORDER BY starts_at LIMIT 25")
        return [app_commands.Choice(name=f"Slot {r['slot_number']} · {r['label']} · {parse_dt(r['starts_at']).strftime('%d %b %H:%M UTC')}"[:100], value=r["slot_number"]) for r in rows]

    @app_commands.command(name="slot", description="Request an agreed UEL fixture timeslot")
    @app_commands.choices(team_side=[app_commands.Choice(name="Team A", value="A"), app_commands.Choice(name="Team B", value="B")])
    @app_commands.describe(fixture_id="Choose the website fixture", slot_number="Choose one of the configured 19 slots", team_side="Which side you are booking for (required if you manage both teams)")
    async def slot(self, interaction: discord.Interaction, fixture_id: str, slot_number: int, team_side: str = "A"):
        if interaction.guild is None:
            await interaction.response.send_message("Run `/slot` from inside the UEL server.", ephemeral=True)
            return
        managed = await managed_teams(self.bot.db, interaction.user.id)
        if not managed:
            await interaction.response.send_message("You are not configured as a UEL manager or assistant manager. Ask an administrator to configure your team access.", ephemeral=True)
            return
        fixture = await self.bot.db.fetchone("SELECT * FROM fixtures WHERE fixture_id=?", (fixture_id,))
        if not fixture:
            await interaction.response.send_message("Fixture not found. Run `/syncdata` or check the fixture selection.", ephemeral=True)
            return
        staff_team_ids = {t["team_id"] for t in managed}
        side_ids = {str(fixture["team_a_id"]), str(fixture["team_b_id"])}
        valid = staff_team_ids & side_ids
        if not valid:
            await interaction.response.send_message("You are not a manager or assistant manager of either team in this fixture.", ephemeral=True)
            return
        selected_team_id = next(iter(valid)) if len(valid) == 1 else str(fixture["team_a_id"] if team_side == "A" else fixture["team_b_id"])
        if selected_team_id not in valid:
            await interaction.response.send_message(f"You are not configured as staff for Team {team_side} in this fixture.", ephemeral=True)
            return
        own_team_id = selected_team_id
        async with self._booking_lock:
            slot = await self.bot.db.fetchone("SELECT * FROM slot_options WHERE slot_number=? AND enabled=1", (slot_number,))
            if not slot:
                await interaction.response.send_message("That slot is not configured. Ask an administrator to set it with `/setslot`.", ephemeral=True)
                return
            start = parse_dt(slot["starts_at"])
            now = datetime.now(timezone.utc)
            if start <= now:
                await interaction.response.send_message("That slot has already started. Choose a future slot.", ephemeral=True)
                return
            duration = int(await self.bot.db.setting("match_duration_minutes", "120") or "120")
            end = start + timedelta(minutes=max(15, duration))
            active = await self.bot.db.fetchall("SELECT * FROM bookings WHERE status IN ('pending','confirmed','allocating','in_progress')")
            for existing in active:
                if not ({str(fixture["team_a_id"]), str(fixture["team_b_id"])} & {str(existing["team_a_id"]), str(existing["team_b_id"])}):
                    continue
                other_start = parse_dt(existing["starts_at"])
                other_end = other_start + timedelta(minutes=max(15, duration))
                if start < other_end and other_start < end:
                    await interaction.response.send_message("That team already has an overlapping booking. Choose another slot or ask an administrator to resolve the conflict.", ephemeral=True)
                    return
            # Only one active booking per fixture.
            duplicate = await self.bot.db.fetchone("SELECT booking_id FROM bookings WHERE fixture_id=? AND status IN ('pending','confirmed','allocating','in_progress','completed')", (fixture_id,))
            if duplicate:
                await interaction.response.send_message(f"This fixture already has an active booking: `{duplicate['booking_id']}`.", ephemeral=True)
                return
            booking_id = str(uuid.uuid4())
            opposite_id = str(fixture["team_b_id"] if own_team_id == str(fixture["team_a_id"]) else fixture["team_a_id"])
            await self.bot.db.execute(
                "INSERT INTO bookings(booking_id,fixture_id,team_a_id,team_b_id,slot_number,starts_at,requested_by,requesting_team_id,status,expected_legs,matchday,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (booking_id, fixture_id, fixture["team_a_id"], fixture["team_b_id"], slot_number, start.isoformat(timespec="seconds"), str(interaction.user.id), own_team_id, "pending", self.bot.settings.expected_legs, int(fixture["round_number"] or 1), utc_now(), utc_now()),
            )
        opponent_staff = await self.bot.db.fetchall("SELECT user_id FROM team_staff WHERE team_id=?", (opposite_id,))
        embed = discord.Embed(title="UEL SLOT REQUEST", description=f"**{fixture['team_a_name']}** vs **{fixture['team_b_name']}**", color=0xDDE4EF)
        embed.add_field(name="Requested slot", value=f"Slot {slot_number} · <t:{int(start.timestamp())}:F>\n<t:{int(start.timestamp())}:R>", inline=False)
        embed.add_field(name="Fixture", value=f"`{fixture_id}`", inline=False)
        embed.set_footer(text=f"Booking ID: {booking_id}")
        view = BookingDecisionView(self.bot, booking_id)
        delivered = 0
        for staff in opponent_staff:
            try:
                member = await interaction.guild.fetch_member(int(staff["user_id"]))
                dm_message = await member.send(embed=embed, view=BookingDecisionView(self.bot, booking_id))
                await self.bot.db.execute("INSERT OR IGNORE INTO booking_notifications(booking_id,user_id,channel_id,message_id) VALUES(?,?,?,?)", (booking_id, str(staff["user_id"]), str(dm_message.channel.id), str(dm_message.id)))
                delivered += 1
            except (discord.Forbidden, discord.NotFound, discord.HTTPException, ValueError):
                continue
        await interaction.response.send_message(f"Booking request created. Opposing managers notified: {delivered}. The booking remains pending until accepted. ID: `{booking_id}`", ephemeral=True)
        await self.bot.db.audit(str(interaction.user.id), "booking.requested", {"booking_id": booking_id, "fixture_id": fixture_id, "slot_number": slot_number})
        if delivered == 0 and self.bot.settings.admin_channel_id:
            channel = self.bot.get_channel(self.bot.settings.admin_channel_id)
            if channel:
                await channel.send(f"Could not DM opposing managers for booking `{booking_id}`. Ask them to enable DMs or handle it manually.")

    @slot.autocomplete("fixture_id")
    async def fixture_autocomplete_hook(self, interaction: discord.Interaction, current: str):
        return await self.fixture_autocomplete(interaction, current)

    @slot.autocomplete("slot_number")
    async def slot_autocomplete_hook(self, interaction: discord.Interaction, current: str):
        return await self.slot_autocomplete(interaction, current)

    @app_commands.command(name="slots", description="Show configured slots and upcoming bookings")
    async def slots(self, interaction: discord.Interaction):
        options = await self.bot.db.fetchall("SELECT * FROM slot_options WHERE enabled=1 ORDER BY starts_at")
        bookings = await self.bot.db.fetchall("SELECT b.booking_id,b.slot_number,b.starts_at,b.status,a.name team_a_name,c.name team_b_name FROM bookings b JOIN teams a ON a.team_id=b.team_a_id JOIN teams c ON c.team_id=b.team_b_id WHERE b.status IN ('pending','confirmed','allocating','in_progress') ORDER BY b.starts_at LIMIT 20")
        embed = discord.Embed(title="UEL SLOT BOARD", color=0xDDE4EF)
        if options:
            embed.add_field(name="Configured slots", value="\n".join(f"**{r['slot_number']:02d}.** {r['label']} · <t:{int(parse_dt(r['starts_at']).timestamp())}:f>" for r in options[:19]), inline=False)
        else:
            embed.description = "No slots have been configured yet. An administrator must add the 19 slot times."
        if bookings:
            embed.add_field(name="Active bookings", value="\n".join(f"`{r['booking_id'][:8]}` · {r['team_a_name']} vs {r['team_b_name']} · Slot {r['slot_number']} · **{r['status']}**" for r in bookings), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="slotcancel", description="Cancel one of your team's pending or confirmed bookings")
    async def slotcancel(self, interaction: discord.Interaction, booking_id: str):
        row = await self.bot.db.fetchone("SELECT * FROM bookings WHERE booking_id LIKE ?", (booking_id.strip() + "%",))
        if not row:
            await interaction.response.send_message("Booking not found.", ephemeral=True)
            return
        authorized = is_admin(interaction) or await is_staff(self.bot.db, row["team_a_id"], interaction.user.id) or await is_staff(self.bot.db, row["team_b_id"], interaction.user.id)
        if not authorized:
            await interaction.response.send_message("Only either team's configured manager/assistant or a server administrator can cancel this booking.", ephemeral=True)
            return
        if row["status"] not in ("pending", "confirmed"):
            await interaction.response.send_message(f"This booking cannot be cancelled from its current state: `{row['status']}`.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE bookings SET status='cancelled',updated_at=? WHERE booking_id=?", (utc_now(), row["booking_id"]))
        await interaction.response.send_message(f"Booking `{row['booking_id']}` cancelled.", ephemeral=True)
        await self.bot.db.audit(str(interaction.user.id), "booking.cancelled", {"booking_id": row["booking_id"]})

    @app_commands.command(name="setslot", description="Configure one of the 19 UEL slot dates/times (ISO-8601 with timezone)")
    @admin_check()
    async def setslot(self, interaction: discord.Interaction, slot_number: app_commands.Range[int, 1, 19], starts_at: str, label: str = "UEL slot"):
        try:
            parsed = parse_dt(starts_at)
        except Exception:
            await interaction.response.send_message("Use an ISO-8601 date/time including a timezone, e.g. `2026-12-12T19:00:00+06:00`.", ephemeral=True)
            return
        if parsed <= datetime.now(timezone.utc):
            await interaction.response.send_message("Slot time must be in the future.", ephemeral=True)
            return
        await self.bot.db.execute(
            "INSERT INTO slot_options(slot_number,label,starts_at,enabled,updated_by,updated_at) VALUES(?,?,?,1,?,?) ON CONFLICT(slot_number) DO UPDATE SET label=excluded.label,starts_at=excluded.starts_at,enabled=1,updated_by=excluded.updated_by,updated_at=excluded.updated_at",
            (slot_number, label[:60], parsed.isoformat(timespec="seconds"), str(interaction.user.id), utc_now()),
        )
        await self.bot.db.audit(str(interaction.user.id), "slot.configured", {"slot_number": slot_number, "starts_at": parsed.isoformat()})
        await interaction.response.send_message(f"Slot {slot_number} configured for <t:{int(parsed.timestamp())}:F>.", ephemeral=True)

    @app_commands.command(name="disable_slot", description="Disable a configured slot")
    @admin_check()
    async def disable_slot(self, interaction: discord.Interaction, slot_number: app_commands.Range[int, 1, 19]):
        await self.bot.db.execute("UPDATE slot_options SET enabled=0,updated_at=? WHERE slot_number=?", (utc_now(), slot_number))
        await interaction.response.send_message(f"Slot {slot_number} disabled.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Scheduling(bot))
