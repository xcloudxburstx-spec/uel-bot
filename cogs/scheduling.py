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



def slot_panel_embed(fixture, panel, options, occupied):
    embed = discord.Embed(
        title="UEL KICKOFF SLOT SELECTION",
        description=(
            f"**{fixture['team_a_name']} vs {fixture['team_b_name']}**\n"
            f"{fixture['stage'] or 'Fixture'} · Matchday {fixture['round_number'] or 1}"
            + (f" · {fixture['match_date']}" if fixture['match_date'] else "")
        ),
        color=0xDDE4EF,
    )
    a = panel["team_a_slot"]
    b = panel["team_b_slot"]
    embed.add_field(name=fixture["team_a_name"], value=f"Slot {a}" if a else "Not selected", inline=True)
    embed.add_field(name=fixture["team_b_name"], value=f"Slot {b}" if b else "Not selected", inline=True)
    if panel["status"] == "locked" and a == b:
        match = next((r for r in options if int(r["slot_number"]) == int(a)), None)
        when = f"\n{parse_dt(match['starts_at']).strftime('%B %d, %Y · %H:%M UTC')}" if match else ""
        embed.add_field(name="Kickoff locked", value=f"**Slot {a}**{when}", inline=False)
        embed.set_footer(text="Both teams selected the same slot. This kickoff is confirmed.")
    else:
        embed.set_footer(text="Each team's manager/assistant selects a slot. Kickoff locks when both choices match.")
    embed.add_field(name="Kickoff slots", value="\n".join(
        f"Slot {n}" + (" — **booked**" if n in occupied else " — **booked for this match**" if panel["status"] == "locked" and n == a == b else "")
        for n in range(1, 17)
    ), inline=False)
    return embed


class TeamSlotSelect(discord.ui.Select):
    def __init__(self, bot, fixture_id: str, side: str, options: list, current: int | None, occupied: set[int]):
        self.bot = bot
        self.fixture_id = fixture_id
        self.side = side
        choices = []
        for row in options:
            number = int(row["slot_number"])
            if number < 1 or number > 16:
                continue
            if number in occupied and number != current:
                continue
            label = f"Slot {number}"
            if number == current:
                label += " · your current choice"
            choices.append(discord.SelectOption(label=label[:100], value=str(number), default=(number == current)))
        if not choices:
            choices = [discord.SelectOption(label="No available slots", value="0")]
        super().__init__(
            placeholder=f"Choose {('Team A' if side == 'A' else 'Team B')}'s kickoff slot",
            min_values=1, max_values=1, options=choices[:25],
            custom_id=f"uel:fixture-slot:{fixture_id}:{side}",
            disabled=not choices,
        )

    async def callback(self, interaction: discord.Interaction):
        fixture = await self.bot.db.fetchone("SELECT * FROM fixtures WHERE fixture_id=?", (self.fixture_id,))
        panel = await self.bot.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (self.fixture_id,))
        if not fixture or not panel or panel["status"] != "open":
            await interaction.response.send_message("This fixture's slot selection is no longer open.", ephemeral=True)
            return
        team_id = str(fixture["team_a_id"] if self.side == "A" else fixture["team_b_id"])
        if not await is_staff(self.bot.db, team_id, interaction.user.id):
            await interaction.response.send_message("Only that team's configured manager or assistant manager can choose its slot.", ephemeral=True)
            return

        chosen = int(self.values[0])
        async with self.bot.fixture_slot_lock:
            panel = await self.bot.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (self.fixture_id,))
            if not panel or panel["status"] != "open":
                await interaction.response.send_message("This fixture's slot selection has already closed.", ephemeral=True)
                return
            option = await self.bot.db.fetchone("SELECT * FROM slot_options WHERE slot_number=? AND enabled=1", (chosen,))
            if not option or chosen > 16:
                await interaction.response.send_message("That kickoff slot is not configured.", ephemeral=True)
                return
            now = datetime.now(timezone.utc)
            if parse_dt(option["starts_at"]) <= now:
                await interaction.response.send_message("That slot has already started. Choose a future slot.", ephemeral=True)
                return
            occupied_rows = await self.bot.db.fetchall(
                "SELECT slot_number FROM bookings WHERE status IN ('pending','confirmed','allocating','in_progress','completed')"
            )
            occupied = {int(row["slot_number"]) for row in occupied_rows}
            if chosen in occupied:
                await interaction.response.send_message("That slot is already booked for another fixture.", ephemeral=True)
                return
            column = "team_a_slot" if self.side == "A" else "team_b_slot"
            await self.bot.db.execute(
                f"UPDATE fixture_slot_panels SET {column}=?,updated_at=? WHERE fixture_id=? AND status='open'",
                (chosen, utc_now(), self.fixture_id),
            )
            panel = await self.bot.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (self.fixture_id,))
            if panel["team_a_slot"] and panel["team_a_slot"] == panel["team_b_slot"]:
                slot_row = await self.bot.db.fetchone("SELECT * FROM slot_options WHERE slot_number=? AND enabled=1", (chosen,))
                duration = int(await self.bot.db.setting("match_duration_minutes", "120") or "120")
                start = parse_dt(slot_row["starts_at"])
                end = start + timedelta(minutes=max(15, duration))
                active = await self.bot.db.fetchall("SELECT * FROM bookings WHERE status IN ('pending','confirmed','allocating','in_progress')")
                for existing in active:
                    if not ({str(fixture["team_a_id"]), str(fixture["team_b_id"])} & {str(existing["team_a_id"]), str(existing["team_b_id"])}):
                        continue
                    other_start = parse_dt(existing["starts_at"])
                    other_end = other_start + timedelta(minutes=max(15, duration))
                    if start < other_end and other_start < end:
                        await self.bot.db.execute(f"UPDATE fixture_slot_panels SET {column}=NULL,updated_at=? WHERE fixture_id=?", (utc_now(), self.fixture_id))
                        await interaction.response.send_message("One of these teams already has an overlapping match booking. The selection was not locked.", ephemeral=True)
                        return
                booking_id = str(uuid.uuid4())
                await self.bot.db.execute(
                    "INSERT INTO bookings(booking_id,fixture_id,team_a_id,team_b_id,slot_number,starts_at,requested_by,requesting_team_id,status,expected_legs,matchday,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (booking_id, self.fixture_id, fixture["team_a_id"], fixture["team_b_id"], chosen, start.isoformat(timespec="seconds"), str(interaction.user.id), team_id, "confirmed", self.bot.settings.expected_legs, int(fixture["round_number"] or 1), utc_now(), utc_now()),
                )
                await self.bot.db.execute(
                    "UPDATE fixture_slot_panels SET status='locked',booking_id=?,updated_at=? WHERE fixture_id=?",
                    (booking_id, utc_now(), self.fixture_id),
                )
                await self.bot.db.audit(str(interaction.user.id), "booking.slot_locked", {"booking_id": booking_id, "fixture_id": self.fixture_id, "slot_number": chosen})
            panel = await self.bot.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (self.fixture_id,))
            options = await self.bot.db.fetchall("SELECT * FROM slot_options WHERE enabled=1 ORDER BY slot_number")
            occupied_rows = await self.bot.db.fetchall(
                "SELECT slot_number FROM bookings WHERE status IN ('pending','confirmed','allocating','in_progress','completed') AND fixture_id<>?",
                (self.fixture_id,),
            )
            occupied = {int(row["slot_number"]) for row in occupied_rows}
            embed = slot_panel_embed(fixture, panel, options, occupied)
            view = FixtureSlotView(self.bot, self.fixture_id, options, panel, occupied) if panel["status"] == "open" else None
            await interaction.response.edit_message(embed=embed, view=view)
            if panel["status"] == "locked":
                await interaction.followup.send(f"**Kickoff locked: Slot {chosen}.** Both teams selected the same slot.", ephemeral=False)


class FixtureSlotView(discord.ui.View):
    def __init__(self, bot, fixture_id: str, options: list, panel, occupied: set[int]):
        super().__init__(timeout=None)
        self.add_item(TeamSlotSelect(bot, fixture_id, "A", options, panel["team_a_slot"], occupied))
        self.add_item(TeamSlotSelect(bot, fixture_id, "B", options, panel["team_b_slot"], occupied))


class Scheduling(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._booking_lock = asyncio.Lock()
        self.bot.fixture_slot_lock = asyncio.Lock()

    async def fixture_autocomplete(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall("SELECT fixture_id,team_a_name,team_b_name,stage,round_number FROM fixtures WHERE lower(team_a_name||' '||team_b_name) LIKE ? OR fixture_id LIKE ? ORDER BY round_number LIMIT 25", (f"%{current.lower()}%", f"%{current}%"))
        return [app_commands.Choice(name=f"{r['team_a_name']} vs {r['team_b_name']} · {r['stage']} {r['round_number']}"[:100], value=r["fixture_id"]) for r in rows]

    async def slot_autocomplete(self, interaction: discord.Interaction, current: str):
        rows = await self.bot.db.fetchall("SELECT slot_number,label,starts_at FROM slot_options WHERE enabled=1 ORDER BY starts_at LIMIT 25")
        return [app_commands.Choice(name=f"Slot {r['slot_number']} · {r['label']} · {parse_dt(r['starts_at']).strftime('%d %b %H:%M UTC')}"[:100], value=r["slot_number"]) for r in rows]


    @app_commands.command(name="slot", description="Post a fixture slot picker for both teams")
    @app_commands.describe(fixture_id="Choose the website fixture")
    async def slot(self, interaction: discord.Interaction, fixture_id: str):
        if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("Run `/slot` in a server text channel.", ephemeral=True)
            return
        managed = await managed_teams(self.bot.db, interaction.user.id)
        fixture = await self.bot.db.fetchone("SELECT * FROM fixtures WHERE fixture_id=?", (fixture_id,))
        if not fixture:
            await interaction.response.send_message("Fixture not found. Run `/syncdata` first.", ephemeral=True)
            return
        allowed = {str(t["team_id"]) for t in managed}
        if not ({str(fixture["team_a_id"]), str(fixture["team_b_id"])} & allowed) and not is_admin(interaction):
            await interaction.response.send_message("Only a manager/assistant of either team, or a UEL administrator, can open this slot picker.", ephemeral=True)
            return
        configured = await self.bot.db.fetchall("SELECT * FROM slot_options WHERE enabled=1 AND slot_number BETWEEN 1 AND 16 ORDER BY slot_number")
        if not configured:
            await interaction.response.send_message("No kickoff slots are configured. An administrator must configure slots 1–16 with `/setslot`.", ephemeral=True)
            return
        existing = await self.bot.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (fixture_id,))
        if existing and existing["status"] == "locked":
            await interaction.response.send_message("This fixture already has a locked kickoff.", ephemeral=True)
            return
        if existing and existing["status"] == "open":
            await interaction.response.send_message("This fixture already has an open slot picker.", ephemeral=True)
            return
        await self.bot.db.execute(
            "INSERT INTO fixture_slot_panels(fixture_id,channel_id,created_by,status,created_at,updated_at) VALUES(?,?,?,'open',?,?) ON CONFLICT(fixture_id) DO UPDATE SET team_a_slot=NULL,team_b_slot=NULL,channel_id=excluded.channel_id,message_id=NULL,created_by=excluded.created_by,status='open',booking_id=NULL,updated_at=excluded.updated_at",
            (fixture_id, str(interaction.channel.id), str(interaction.user.id), utc_now(), utc_now()),
        )
        panel = await self.bot.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (fixture_id,))
        occupied_rows = await self.bot.db.fetchall("SELECT slot_number FROM bookings WHERE status IN ('pending','confirmed','allocating','in_progress','completed')")
        occupied = {int(row["slot_number"]) for row in occupied_rows}
        embed = slot_panel_embed(fixture, panel, configured, occupied)
        await interaction.response.send_message(embed=embed, view=FixtureSlotView(self.bot, fixture_id, configured, panel, occupied))
        message = await interaction.original_response()
        await self.bot.db.execute("UPDATE fixture_slot_panels SET message_id=?,updated_at=? WHERE fixture_id=?", (str(message.id), utc_now(), fixture_id))
        await self.bot.db.audit(str(interaction.user.id), "fixture.slot_panel_created", {"fixture_id": fixture_id, "channel_id": interaction.channel.id})

    @slot.autocomplete("fixture_id")
    async def fixture_autocomplete_hook(self, interaction: discord.Interaction, current: str):
        return await self.fixture_autocomplete(interaction, current)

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

    @app_commands.command(name="setslot", description="Configure one of the 16 UEL kickoff slots (ISO-8601 with timezone)")
    @admin_check()
    async def setslot(self, interaction: discord.Interaction, slot_number: app_commands.Range[int, 1, 16], starts_at: str, label: str = "UEL slot"):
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
    async def disable_slot(self, interaction: discord.Interaction, slot_number: app_commands.Range[int, 1, 16]):
        await self.bot.db.execute("UPDATE slot_options SET enabled=0,updated_at=? WHERE slot_number=?", (utc_now(), slot_number))
        await interaction.response.send_message(f"Slot {slot_number} disabled.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Scheduling(bot))
