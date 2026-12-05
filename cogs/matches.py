from __future__ import annotations

import io
import json
import random
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image

from database import json_dump, utc_now
from cogs.common import admin_check, is_admin, is_staff
from services.ocr import read_match_screenshot
from services.result_processor import match_ocr_players, validate_leg, build_website_payload
from services.persistent_scheduler import parse_dt
from website_api import WebsiteAPIError


def _embed_for_result(row: dict[str, Any], booking: dict[str, Any]) -> discord.Embed:
    players = row.get("players", [])
    lines = []
    for player in players[:35]:
        name = player.get("official_name") or player.get("name") or "Unknown"
        status = "⚠️" if (not player.get("discord_id") or player.get("needs_review")) else "✅"
        goals, assists = player.get("goals"), player.get("assists")
        tackles, saves = player.get("intercepts"), player.get("saves")
        vals = f"G {goals} · A {assists} · T {tackles} · S {saves}"
        lines.append(f"{status} **{name}** — {vals} · OCR {int(float(player.get('confidence',0))*100)}%")
    embed = discord.Embed(
        title=f"UEL RESULT REVIEW · LEG {row['leg_number']}",
        description=f"**{booking.get('team_a_name','Team A')}** vs **{booking.get('team_b_name','Team B')}**\nBooking `{booking['booking_id']}`\n\n" + ("\n".join(lines) if lines else "No player rows extracted."),
        color=0xD8DEE9,
    )
    flags = row.get("notes") or []
    flags.append("Any roster member not matched from this screenshot will be submitted as played=false with zero stats; verify this is correct before approval.")
    errors = validate_leg(row, booking["team_a_id"], booking["team_b_id"])
    if errors:
        flags.extend(errors[:8])
    if flags:
        embed.add_field(name="Needs attention", value="\n".join(f"• {item}" for item in flags[:10])[:1000], inline=False)
    embed.set_footer(text=f"Status: {row.get('status','pending')} · OCR must be reviewed by a UEL administrator")
    return embed


class AttendanceAction(discord.ui.Button):
    def __init__(self, bot, booking_id: str, status: str):
        super().__init__(label="I'm here" if status == "present" else "Can't attend", style=discord.ButtonStyle.success if status == "present" else discord.ButtonStyle.secondary, custom_id=f"uel:attendance:{booking_id}:{status}")
        self.bot = bot
        self.booking_id = booking_id
        self.status = status

    async def callback(self, interaction: discord.Interaction):
        booking = await self.bot.db.fetchone("SELECT * FROM bookings WHERE booking_id=? AND status='in_progress'", (self.booking_id,))
        if not booking:
            await interaction.response.send_message("This match is no longer collecting attendance.", ephemeral=True)
            return
        player = await self.bot.db.fetchone("SELECT team_id FROM players WHERE discord_id=? AND in_guild=1", (str(interaction.user.id),))
        staff = await self.bot.db.fetchone("SELECT team_id,staff_type FROM team_staff WHERE user_id=? AND team_id IN (?,?)", (str(interaction.user.id), booking["team_a_id"], booking["team_b_id"]))
        if not player and not staff:
            await interaction.response.send_message("Only registered players or configured managers/assistants of these teams can confirm attendance.", ephemeral=True)
            return
        team_id = str(staff["team_id"]) if staff else str(player["team_id"])
        attendee_type = str(staff["staff_type"]) if staff else "player"
        if team_id not in (booking["team_a_id"], booking["team_b_id"]):
            await interaction.response.send_message("You are not on either team in this fixture.", ephemeral=True)
            return
        await self.bot.db.execute(
            "INSERT INTO attendance(booking_id,user_id,team_id,attendee_type,status,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(booking_id,user_id) DO UPDATE SET team_id=excluded.team_id,attendee_type=excluded.attendee_type,status=excluded.status,updated_at=excluded.updated_at",
            (self.booking_id, str(interaction.user.id), team_id, attendee_type, self.status, utc_now()),
        )
        rows = await self.bot.db.fetchall("SELECT team_id,attendee_type,status,COUNT(*) AS n FROM attendance WHERE booking_id=? GROUP BY team_id,attendee_type,status", (self.booking_id,))
        counts = {(r["team_id"], r["attendee_type"], r["status"]): r["n"] for r in rows}
        a = await self.bot.db.fetchone("SELECT name FROM teams WHERE team_id=?", (booking["team_a_id"],))
        b = await self.bot.db.fetchone("SELECT name FROM teams WHERE team_id=?", (booking["team_b_id"],))
        embed = discord.Embed(title="UEL ATTENDANCE", description=(
            f"{a['name']}: **{counts.get((booking['team_a_id'],'player','present'),0)} players present** · {counts.get((booking['team_a_id'],'player','absent'),0)} unavailable · **{sum(counts.get((booking['team_a_id'],typ,'present'),0) for typ in ('manager','assistant'))} staff present**\n"
            f"{b['name']}: **{counts.get((booking['team_b_id'],'player','present'),0)} players present** · {counts.get((booking['team_b_id'],'player','absent'),0)} unavailable · **{sum(counts.get((booking['team_b_id'],typ,'present'),0) for typ in ('manager','assistant'))} staff present**"
        ), color=0x9AA8BC)
        await interaction.response.send_message(f"Your status is recorded as **{self.status}**.", ephemeral=True)
        if interaction.message:
            await interaction.message.edit(embed=embed, view=self.view)
        minimum = self.bot.settings.minimum_players_per_team
        if minimum:
            for team_id, team_name in ((booking["team_a_id"], a["name"]), (booking["team_b_id"], b["name"])):
                present = counts.get((team_id, "player", "present"), 0)
                alert_key = f"attendance_alert:{self.booking_id}:{team_id}"
                already_alerted = await self.bot.db.setting(alert_key)
                if present < minimum and not already_alerted:
                    admin_id = self.bot.settings.admin_channel_id
                    channel = self.bot.get_channel(admin_id) if admin_id else None
                    if channel:
                        await channel.send(f"UEL attendance alert: **{team_name}** has {present}/{minimum} player confirmations for booking `{self.booking_id}`. The match is not being cancelled automatically.")
                    await self.bot.db.set_setting(alert_key, "1")
                elif present >= minimum and already_alerted:
                    await self.bot.db.execute("DELETE FROM settings WHERE key=?", (alert_key,))


class AttendanceView(discord.ui.View):
    def __init__(self, bot, booking_id: str):
        super().__init__(timeout=None)
        self.add_item(AttendanceAction(bot, booking_id, "present"))
        self.add_item(AttendanceAction(bot, booking_id, "absent"))


class LineupSelect(discord.ui.Select):
    def __init__(self, bot, booking_id: str, team_id: str, options: list[discord.SelectOption], max_values: int):
        super().__init__(placeholder="Choose the players for your lineup", min_values=max_values, max_values=max_values, options=options, custom_id=f"uel:lineup:{booking_id}:{team_id}")
        self.bot = bot
        self.booking_id = booking_id
        self.team_id = team_id

    async def callback(self, interaction: discord.Interaction):
        booking = await self.bot.db.fetchone("SELECT * FROM bookings WHERE booking_id=? AND status='in_progress'", (self.booking_id,))
        if not booking or self.team_id not in (booking["team_a_id"], booking["team_b_id"]):
            await interaction.response.send_message("This lineup request is no longer valid.", ephemeral=True)
            return
        if not await is_staff(self.bot.db, self.team_id, interaction.user.id):
            await interaction.response.send_message("Only that team's configured manager or assistant can submit its lineup.", ephemeral=True)
            return
        await self.bot.db.execute(
            "INSERT INTO lineups(booking_id,team_id,player_ids_json,submitted_by,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(booking_id,team_id) DO UPDATE SET player_ids_json=excluded.player_ids_json,submitted_by=excluded.submitted_by,updated_at=excluded.updated_at",
            (self.booking_id, self.team_id, json_dump(self.values), str(interaction.user.id), utc_now()),
        )
        await interaction.response.send_message("Lineup saved.", ephemeral=True)
        await self.bot.get_cog("Matches").maybe_announce_code(self.booking_id)


class LineupView(discord.ui.View):
    def __init__(self, bot, booking_id: str, team_id: str, options: list[discord.SelectOption], max_values: int):
        super().__init__(timeout=3600)
        self.add_item(LineupSelect(bot, booking_id, team_id, options, max_values))


class ResultReviewAction(discord.ui.Button):
    def __init__(self, bot, result_id: str, action: str):
        styles = {"approve": discord.ButtonStyle.success, "reject": discord.ButtonStyle.danger}
        labels = {"approve": "Approve leg", "reject": "Reject leg"}
        super().__init__(label=labels[action], style=styles[action], custom_id=f"uel:result:{result_id}:{action}")
        self.bot = bot
        self.result_id = result_id
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("Only UEL administrators can approve or reject result OCR.", ephemeral=True)
            return
        result = await self.bot.db.fetchone("SELECT * FROM pending_results WHERE result_id=?", (self.result_id,))
        if not result or result["status"] not in ("pending", "rejected"):
            await interaction.response.send_message("This result is already reviewed or no longer exists.", ephemeral=True)
            return
        if self.action == "reject":
            await self.bot.db.execute("UPDATE pending_results SET status='rejected',reviewer_id=?,updated_at=? WHERE result_id=?", (str(interaction.user.id), utc_now(), self.result_id))
            await interaction.response.edit_message(content=f"Leg {result['leg_number']} rejected. A new screenshot can be submitted for this leg.", embed=None, view=None)
            return
        await self.bot.db.execute("UPDATE pending_results SET status='approved',reviewer_id=?,updated_at=? WHERE result_id=?", (str(interaction.user.id), utc_now(), self.result_id))
        await interaction.response.edit_message(content=f"Leg {result['leg_number']} approved by {interaction.user.mention}.", view=None)
        await self.bot.get_cog("Matches").try_submit_booking(result["booking_id"])


class ResultReviewView(discord.ui.View):
    def __init__(self, bot, result_id: str):
        super().__init__(timeout=None)
        self.add_item(ResultReviewAction(bot, result_id, "approve"))
        self.add_item(ResultReviewAction(bot, result_id, "reject"))


class Matches(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _booking(self, booking_id: str):
        row = await self.bot.db.fetchone("SELECT b.*,a.name team_a_name,c.name team_b_name FROM bookings b JOIN teams a ON a.team_id=b.team_a_id JOIN teams c ON c.team_id=b.team_b_id WHERE booking_id LIKE ?", (booking_id.strip() + "%",))
        return dict(row) if row else None

    @app_commands.command(name="lineup", description="Open the lineup dropdown for one of your teams")
    @app_commands.choices(team_side=[app_commands.Choice(name="Team A", value="A"), app_commands.Choice(name="Team B", value="B")])
    async def lineup(self, interaction: discord.Interaction, booking_id: str, team_side: str = "A"):
        booking = await self._booking(booking_id)
        if not booking or booking["status"] != "in_progress":
            await interaction.response.send_message("Active booking not found.", ephemeral=True)
            return
        own_teams = [tid for tid in (booking["team_a_id"], booking["team_b_id"]) if await is_staff(self.bot.db, tid, interaction.user.id)]
        if not own_teams:
            await interaction.response.send_message("Only a manager or assistant manager of one of these teams can choose a lineup.", ephemeral=True)
            return
        team_id = own_teams[0] if len(own_teams) == 1 else str(booking["team_a_id"] if team_side == "A" else booking["team_b_id"])
        if team_id not in own_teams:
            await interaction.response.send_message(f"You are not configured as staff for Team {team_side}.", ephemeral=True)
            return
        lineup_size = int(await self.bot.db.setting("lineup_size", str(self.bot.settings.lineup_size)) or "0")
        if lineup_size <= 0:
            await interaction.response.send_message("Lineup size has not been configured. Ask an administrator to run `/setlineupsize` first.", ephemeral=True)
            return
        players = await self.bot.db.fetchall("SELECT discord_id,display_name FROM players WHERE in_guild=1 AND team_id=? ORDER BY display_name COLLATE NOCASE LIMIT 25", (team_id,))
        if len(players) < lineup_size:
            await interaction.response.send_message(f"This team has only {len(players)} synced players; the configured lineup size is {lineup_size}.", ephemeral=True)
            return
        options = [discord.SelectOption(label=str(p["display_name"])[:100], value=str(p["discord_id"])) for p in players]
        await interaction.response.send_message(f"Choose **{lineup_size}** players for {booking['team_a_name'] if team_id == booking['team_a_id'] else booking['team_b_name']}.", view=LineupView(self.bot, booking["booking_id"], team_id, options, min(lineup_size, len(options))), ephemeral=True)

    async def maybe_announce_code(self, booking_id: str):
        booking = await self._booking(booking_id)
        if not booking or not booking.get("channel_id") or booking.get("match_code"):
            return
        if not booking.get("home_team_id"):
            await self._notify_admin(f"Booking `{booking_id}` has both lineups, but its home team is not configured. Use `/sethome` before match-code generation.")
            return
        lineups = await self.bot.db.fetchall("SELECT team_id,player_ids_json FROM lineups WHERE booking_id=?", (booking_id,))
        teams_done = {row["team_id"] for row in lineups}
        if not {booking["team_a_id"], booking["team_b_id"]}.issubset(teams_done):
            return
        rng = random.SystemRandom()
        code = ""
        for _attempt in range(50):
            candidate = f"{rng.randrange(0, 100000):05d}"
            used = await self.bot.db.fetchone("SELECT 1 FROM bookings WHERE match_code=?", (candidate,))
            if not used:
                code = candidate
                break
        if not code:
            await self._notify_admin(f"Could not allocate a unique five-digit match code for `{booking_id}`. Try again later.")
            return
        color_team_id = rng.choice([booking["team_a_id"], booking["team_b_id"]])
        ball_team_id = rng.choice([booking["team_a_id"], booking["team_b_id"]])
        changed = await self.bot.db.execute("UPDATE bookings SET match_code=?,color_team_id=?,ball_team_id=?,updated_at=? WHERE booking_id=? AND match_code IS NULL", (code, color_team_id, ball_team_id, utc_now(), booking_id))
        if not changed:
            return
        channel = self.bot.get_channel(int(booking["channel_id"]))
        if not channel:
            return
        a_color = "BLUE" if color_team_id == booking["team_a_id"] else "RED"
        b_color = "BLUE" if color_team_id == booking["team_b_id"] else "RED"
        a_ball = "BALL" if ball_team_id == booking["team_a_id"] else ""
        b_ball = "BALL" if ball_team_id == booking["team_b_id"] else ""
        embed = discord.Embed(title="UEL MATCH CODE", description=f"**{booking['team_a_name']}**\n{a_color} {('· '+a_ball) if a_ball else ''}\n\n**{booking['team_b_name']}**\n{b_color} {('· '+b_ball) if b_ball else ''}\n\nCODE: `{code}`", color=0xDDE4EF)
        home_name = booking['team_a_name'] if booking['home_team_id'] == booking['team_a_id'] else booking['team_b_name']
        away_name = booking['team_b_name'] if booking['home_team_id'] == booking['team_a_id'] else booking['team_a_name']
        embed.add_field(name="Region selection", value=f"Home · **{home_name}** chooses Region 1.\nAway · **{away_name}** chooses Region 2. Use `/region` and select your team side to record the choice.", inline=False)
        if booking.get("referee_id"):
            embed.add_field(name="Referee", value=f"<@{booking['referee_id']}>", inline=False)
        embed.set_footer(text="BLUE/RED and BALL are randomized independently as a provisional rule; confirm UEL's exact assignment procedure before production use.")
        await channel.send(embed=embed)

    @app_commands.command(name="region", description="Record your team's region choice for this match")
    @app_commands.choices(team_side=[app_commands.Choice(name="Team A", value="A"), app_commands.Choice(name="Team B", value="B")])
    async def region(self, interaction: discord.Interaction, booking_id: str, region_name: str, team_side: str = "A"):
        booking = await self._booking(booking_id)
        if not booking or booking["status"] != "in_progress":
            await interaction.response.send_message("Active booking not found.", ephemeral=True)
            return
        own = [tid for tid in (booking["team_a_id"], booking["team_b_id"]) if await is_staff(self.bot.db, tid, interaction.user.id)]
        team_id = own[0] if len(own) == 1 else str(booking["team_a_id"] if team_side == "A" else booking["team_b_id"])
        if not await is_staff(self.bot.db, team_id, interaction.user.id):
            await interaction.response.send_message(f"Only Team {team_side}'s configured manager or assistant can record its region.", ephemeral=True)
            return
        column = "team_a_region" if team_id == booking["team_a_id"] else "team_b_region"
        await self.bot.db.execute(f"UPDATE bookings SET {column}=?,updated_at=? WHERE booking_id=?", (region_name.strip()[:80], utc_now(), booking["booking_id"]))
        await interaction.response.send_message(f"Region choice saved for {'Team A' if team_id == booking['team_a_id'] else 'Team B'}: **{region_name[:80]}**.", ephemeral=True)

    @app_commands.command(name="submitresult", description="Submit a match screenshot for OCR and administrator review")
    async def submitresult(self, interaction: discord.Interaction, booking_id: str, leg_number: app_commands.Range[int, 1, 8], screenshot: discord.Attachment):
        booking = await self._booking(booking_id)
        if not booking or booking["status"] not in ("in_progress", "completed"):
            await interaction.response.send_message("Active booking not found.", ephemeral=True)
            return
        is_registered_player = await self.bot.db.fetchone("SELECT 1 FROM players WHERE discord_id=? AND in_guild=1 AND team_id IN (?,?)", (str(interaction.user.id), booking["team_a_id"], booking["team_b_id"]))
        allowed = is_admin(interaction) or bool(is_registered_player) or await is_staff(self.bot.db, booking["team_a_id"], interaction.user.id) or await is_staff(self.bot.db, booking["team_b_id"], interaction.user.id)
        if not allowed:
            await interaction.response.send_message("Only match participants' configured managers/assistants or UEL admins can submit results.", ephemeral=True)
            return
        submitted = await self.bot.db.fetchone("SELECT website_match_id FROM submitted_results WHERE booking_id=?", (booking["booking_id"],))
        if submitted:
            await interaction.response.send_message(f"The website has already accepted this match as `{submitted['website_match_id']}`. Corrections must be made through the website's admin desk.", ephemeral=True)
            return
        if leg_number > int(booking["expected_legs"]):
            await interaction.response.send_message(f"This booking expects {booking['expected_legs']} leg(s).", ephemeral=True)
            return
        if not screenshot.content_type or not screenshot.content_type.startswith("image/") or screenshot.size > 12 * 1024 * 1024:
            await interaction.response.send_message("Upload a screenshot image no larger than 12 MB.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw = await screenshot.read()
        try:
            with Image.open(io.BytesIO(raw)) as img:
                output = io.BytesIO()
                img.convert("RGB").save(output, format="PNG")
                png_bytes = output.getvalue()
        except Exception:
            await interaction.followup.send("That attachment could not be opened as an image.", ephemeral=True)
            return
        if not self.bot.settings.openai_enabled:
            await interaction.followup.send("AI features are disabled by OPENAI_ENABLED=false. Enable it to process screenshots.", ephemeral=True)
            return
        try:
            extracted = await read_match_screenshot(png_bytes, self.bot.settings.openai_api_key, self.bot.settings.ocr_model)
        except Exception as exc:
            await interaction.followup.send(f"OCR failed: {str(exc)[:400]}", ephemeral=True)
            return
        roster_rows = await self.bot.db.fetchall("SELECT discord_id,display_name,username,team_id FROM players WHERE in_guild=1 AND team_id IN (?,?)", (booking["team_a_id"], booking["team_b_id"]))
        roster = [dict(r) for r in roster_rows]
        matched = match_ocr_players(extracted["players"], roster)
        for player in matched:
            player["team_id"] = next((str(p["team_id"]) for p in roster if str(p["discord_id"]) == str(player.get("discord_id"))), None)
            # A null cell or low-confidence row is explicitly flagged for human review.
            if any(player.get(key) is None for key in ("goals", "assists", "intercepts", "saves")) or float(player.get("confidence", 0)) < 0.80:
                player["needs_review"] = True
        extracted["players"] = matched
        result_id = str(uuid.uuid4())
        now = utc_now()
        await self.bot.db.execute(
            "INSERT INTO pending_results(result_id,booking_id,leg_number,submitter_id,source_message_id,image_url,extracted_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'pending',?,?) ON CONFLICT(booking_id,leg_number) DO UPDATE SET result_id=excluded.result_id,submitter_id=excluded.submitter_id,source_message_id=excluded.source_message_id,image_url=excluded.image_url,extracted_json=excluded.extracted_json,status='pending',reviewer_id=NULL,review_message_id=NULL,updated_at=excluded.updated_at",
            (result_id, booking["booking_id"], leg_number, str(interaction.user.id), str(interaction.id), screenshot.url, json_dump(extracted), now, now),
        )
        review_id = self.bot.settings.review_channel_id or self.bot.settings.admin_channel_id
        review_channel = self.bot.get_channel(review_id) if review_id else None
        if review_channel is None and isinstance(interaction.channel, discord.TextChannel):
            review_channel = interaction.channel
        if review_channel is None:
            await interaction.followup.send("OCR extracted the screenshot, but I could not find a review channel. Configure RESULT_REVIEW_CHANNEL_ID and resubmit the screenshot.", ephemeral=True)
            return
        embed = _embed_for_result({**extracted, "leg_number": leg_number, "status": "pending"}, booking)
        embed.add_field(name="Screenshot", value=f"[Open submitted image]({screenshot.url})", inline=False)
        message = await review_channel.send(embed=embed, view=ResultReviewView(self.bot, result_id))
        await self.bot.db.execute("UPDATE pending_results SET review_message_id=? WHERE result_id=?", (str(message.id), result_id))
        self.bot.add_view(ResultReviewView(self.bot, result_id))
        await interaction.followup.send(f"Screenshot processed and sent for administrator review. Result ID: `{result_id}`. It has **not** been published to the website.", ephemeral=True)

    @app_commands.command(name="correctresult", description="Replace an OCR leg's extracted player rows with corrected JSON")
    @admin_check()
    async def correctresult(self, interaction: discord.Interaction, result_id: str, corrected_json: str):
        row = await self.bot.db.fetchone("SELECT * FROM pending_results WHERE result_id LIKE ?", (result_id.strip() + "%",))
        if not row or row["status"] not in ("pending", "rejected", "approved"):
            await interaction.response.send_message("Pending/rejected/approved result not found.", ephemeral=True)
            return
        try:
            parsed = json.loads(corrected_json)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("players"), list):
                raise ValueError("JSON must be an object containing a players array.")
        except Exception as exc:
            await interaction.response.send_message(f"Invalid JSON: {str(exc)[:300]}", ephemeral=True)
            return
        booking = await self._booking(row["booking_id"])
        submitted = await self.bot.db.fetchone("SELECT website_match_id FROM submitted_results WHERE booking_id=?", (row["booking_id"],))
        if submitted:
            await interaction.response.send_message("This match was already submitted to the website. Make official corrections through the website's admin desk instead.", ephemeral=True)
            return
        roster = [dict(r) for r in await self.bot.db.fetchall("SELECT discord_id,display_name,username,team_id FROM players WHERE in_guild=1 AND team_id IN (?,?)", (booking["team_a_id"], booking["team_b_id"]))]
        # Accept discord_id or exact/normalized official name; never accept an unknown ID.
        for player in parsed["players"]:
            if not isinstance(player, dict):
                await interaction.response.send_message("Every entry in the players array must be a JSON object.", ephemeral=True)
                return
            pid = str(player.get("discord_id") or "")
            official = next((p for p in roster if str(p["discord_id"]) == pid), None)
            if not official:
                match = next((p for p in roster if str(p["display_name"]).casefold() == str(player.get("name", "")).casefold()), None)
                official = match
            if not official:
                await interaction.response.send_message(f"Player `{player.get('name','?')}` is not an active member of either website roster.", ephemeral=True)
                return
            player["discord_id"] = str(official["discord_id"])
            player["official_name"] = official["display_name"]
            player["team_id"] = official["team_id"]
            for key in ("goals", "assists", "intercepts", "saves"):
                if not isinstance(player.get(key), int) or not 0 <= player[key] <= 999:
                    await interaction.response.send_message(f"{key} for {player['official_name']} must be an integer from 0 to 999.", ephemeral=True)
                    return
        await self.bot.db.execute("UPDATE pending_results SET extracted_json=?,status='pending',reviewer_id=NULL,updated_at=? WHERE result_id=?", (json_dump(parsed), utc_now(), row["result_id"]))
        await interaction.response.send_message("OCR rows corrected. The result is back in pending review; approve it only after checking the values.", ephemeral=True)
        if row["review_message_id"]:
            channel = self.bot.get_channel(self.bot.settings.review_channel_id or self.bot.settings.admin_channel_id or 0)
            if channel:
                try:
                    msg = await channel.fetch_message(int(row["review_message_id"]))
                    await msg.edit(embed=_embed_for_result({**parsed, "leg_number": row["leg_number"], "status": "pending"}, booking), view=ResultReviewView(self.bot, row["result_id"]))
                except Exception:
                    pass

    @app_commands.command(name="addfoul", description="Attach an approved foul deduction to a pending match result")
    @admin_check()
    async def addfoul(self, interaction: discord.Interaction, result_id: str, team_id: str, deduction: app_commands.Range[int, 1, 999], description: str):
        result = await self.bot.db.fetchone("SELECT * FROM pending_results WHERE result_id LIKE ?", (result_id.strip() + "%",))
        if not result:
            await interaction.response.send_message("Pending result not found.", ephemeral=True)
            return
        if not description.strip():
            await interaction.response.send_message("A foul description is required.", ephemeral=True)
            return
        booking = await self._booking(result["booking_id"])
        submitted = await self.bot.db.fetchone("SELECT website_match_id FROM submitted_results WHERE booking_id=?", (result["booking_id"],))
        if submitted:
            await interaction.response.send_message("This match was already submitted to the website. Make foul corrections through the website's admin desk instead.", ephemeral=True)
            return
        if not booking or team_id not in (booking["team_a_id"], booking["team_b_id"]):
            await interaction.response.send_message("Choose one of the two teams in this fixture.", ephemeral=True)
            return
        await self.bot.db.execute("INSERT OR REPLACE INTO result_fouls(result_id,team_id,description,deduction) VALUES(?,?,?,?)", (result["result_id"], team_id, description[:200], deduction))
        await interaction.response.send_message("Foul deduction saved. It will be included when all required legs are approved.", ephemeral=True)

    async def try_submit_booking(self, booking_id: str):
        booking = await self._booking(booking_id)
        if not booking:
            return
        already = await self.bot.db.fetchone("SELECT website_match_id FROM submitted_results WHERE booking_id=?", (booking_id,))
        if already:
            return
        legs = await self.bot.db.fetchall("SELECT * FROM pending_results WHERE booking_id=? AND status='approved' ORDER BY leg_number", (booking_id,))
        if len(legs) < int(booking["expected_legs"]):
            return
        if {int(row["leg_number"]) for row in legs} != set(range(1, int(booking["expected_legs"]) + 1)):
            return
        roster_rows = await self.bot.db.fetchall("SELECT discord_id,display_name,team_id FROM players WHERE in_guild=1 AND team_id IN (?,?) ORDER BY display_name COLLATE NOCASE", (booking["team_a_id"], booking["team_b_id"]))
        roster = [dict(row) for row in roster_rows]
        approved = []
        foul_entries = []
        for row in legs:
            data = json.loads(row["extracted_json"])
            errors = validate_leg(data, booking["team_a_id"], booking["team_b_id"])
            if errors:
                self.bot.logger.warning("Approved OCR leg contains validation errors: %s", errors)
                await self._notify_admin(f"Booking `{booking_id}` was approved but failed pre-submission checks: {errors[0]}")
                return
            approved.append({"leg_number": int(row["leg_number"]), "players": data["players"]})
            foul_rows = await self.bot.db.fetchall("SELECT team_id,description,deduction FROM result_fouls WHERE result_id=?", (row["result_id"],))
            foul_entries.extend({"team_id": f["team_id"], "description": f["description"], "deduction": int(f["deduction"])} for f in foul_rows)
        try:
            payload = build_website_payload(
                team_a_id=booking["team_a_id"], team_b_id=booking["team_b_id"],
                match_date=booking["starts_at"], matchday=int(booking["matchday"]),
                notes=f"Approved by UEL Discord bot. Booking {booking_id}",
                roster=roster, approved_legs=approved, fouls=foul_entries,
            )
        except Exception as exc:
            await self._notify_admin(f"Could not build website payload for `{booking_id}`: {str(exc)[:300]}")
            return
        # One request is necessary because the website endpoint creates one match and
        # accepts its individual legs in a single `legs` array.
        idempotency_key = "uelbot:" + booking_id
        try:
            response = await self.bot.website.submit_result(payload, idempotency_key)
        except WebsiteAPIError as exc:
            await self._notify_admin(f"Website rejected UEL result for `{booking_id}` (HTTP {exc.status or 'network'}): {str(exc)[:350]}")
            return
        await self.bot.db.execute("INSERT OR IGNORE INTO submitted_results(booking_id,idempotency_key,website_match_id,response_json,submitted_at) VALUES(?,?,?,?,?)", (booking_id, idempotency_key, str(response.get("match_id") or ""), json_dump(response), utc_now()))
        await self.bot.db.execute("UPDATE bookings SET status='completed',updated_at=? WHERE booking_id=?", (utc_now(), booking_id))
        await self.bot.db.audit(None, "result.website_submitted", {"booking_id": booking_id, "match_id": response.get("match_id"), "duplicate": response.get("duplicate", False)})
        await self._notify_admin(f"UEL result for `{booking_id}` was confirmed by the website. Match ID: `{response.get('match_id')}` · score {response.get('score_a')}–{response.get('score_b')}.")
        if booking.get("channel_id"):
            channel = self.bot.get_channel(int(booking["channel_id"]))
            if channel:
                await channel.send(f"✅ The website confirmed the official result submission for booking `{booking_id}`. Match ID: `{response.get('match_id')}`.")
        # Refresh current official website data after successful result submission.
        try:
            data = await self.bot.website.public_data()
            self.bot.website_data = data
            from services.nickname_sync import sync_market_value_nicknames
            if self.bot.settings.guild_id:
                value_result = await sync_market_value_nicknames(self.bot, data, self.bot.settings.guild_id)
                if not value_result.get("available"):
                    self.bot.logger.info("Market-value nickname sync skipped: website does not expose official values")
        except Exception:
            self.bot.logger.exception("Post-result website refresh failed")

    async def _notify_admin(self, content: str):
        channel_id = self.bot.settings.admin_channel_id
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel:
            await channel.send(content[:1900], allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="sethome", description="Set which fixture team is home, controlling region selection order")
    @app_commands.choices(team_side=[app_commands.Choice(name="Team A", value="A"), app_commands.Choice(name="Team B", value="B")])
    @admin_check()
    async def sethome(self, interaction: discord.Interaction, booking_id: str, team_side: str):
        booking = await self._booking(booking_id)
        if not booking or booking["status"] != "in_progress":
            await interaction.response.send_message("In-progress booking not found.", ephemeral=True)
            return
        home_id = booking["team_a_id"] if team_side == "A" else booking["team_b_id"]
        await self.bot.db.execute("UPDATE bookings SET home_team_id=?,updated_at=? WHERE booking_id=?", (home_id, utc_now(), booking["booking_id"]))
        await interaction.response.send_message(f"Home team set to **{booking['team_a_name'] if team_side == 'A' else booking['team_b_name']}**. If both lineups are already saved, the match code will now be generated.", ephemeral=True)
        await self.maybe_announce_code(booking["booking_id"])

    @app_commands.command(name="setreferee", description="Assign an optional referee to the match")
    @admin_check()
    async def setreferee(self, interaction: discord.Interaction, booking_id: str, referee: discord.Member):
        booking = await self._booking(booking_id)
        if not booking:
            await interaction.response.send_message("Booking not found.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE bookings SET referee_id=?,updated_at=? WHERE booking_id=?", (str(referee.id), utc_now(), booking["booking_id"]))
        await interaction.response.send_message(f"Referee assigned: {referee.mention}.", ephemeral=True)

    @app_commands.command(name="delaymatch", description="Admin: delay an upcoming match or extend an active preparation window")
    @admin_check()
    async def delaymatch(self, interaction: discord.Interaction, booking_id: str, minutes: app_commands.Range[int, 1, 180], reason: str = "Attendance delay"):
        booking = await self._booking(booking_id)
        if not booking or booking["status"] not in ("pending", "confirmed", "allocating", "in_progress"):
            await interaction.response.send_message("An active booking is required.", ephemeral=True)
            return
        if booking["status"] in ("pending", "confirmed", "allocating"):
            new_time = parse_dt(booking["starts_at"]) + timedelta(minutes=minutes)
            await self.bot.db.execute("UPDATE bookings SET starts_at=?,next_retry_at=NULL,updated_at=? WHERE booking_id=?", (new_time.isoformat(timespec="seconds"), utc_now(), booking["booking_id"]))
            message = f"Scheduled time moved by {minutes} minutes to <t:{int(new_time.timestamp())}:F>."
        else:
            await self.bot.db.execute("UPDATE bookings SET preparation_delay_minutes=preparation_delay_minutes+?,updated_at=? WHERE booking_id=?", (minutes, utc_now(), booking["booking_id"]))
            message = f"Preparation delay of {minutes} minutes recorded; the attendance panel remains open."
            channel = self.bot.get_channel(int(booking["channel_id"])) if booking.get("channel_id") else None
            if channel:
                await channel.send(f"⏱️ **UEL match delay:** {minutes} minutes. Reason: {reason[:150]}. Please remain in the room.")
        await self.bot.db.audit(str(interaction.user.id), "match.delayed", {"booking_id": booking["booking_id"], "minutes": minutes, "reason": reason[:150]})
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(name="retryresult", description="Retry the website submission for a fully approved match")
    @admin_check()
    async def retryresult(self, interaction: discord.Interaction, booking_id: str):
        booking = await self._booking(booking_id)
        if not booking:
            await interaction.response.send_message("Booking not found.", ephemeral=True)
            return
        existing = await self.bot.db.fetchone("SELECT website_match_id FROM submitted_results WHERE booking_id=?", (booking["booking_id"],))
        if existing:
            await interaction.response.send_message(f"This booking already has a website match ID: `{existing['website_match_id']}`.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.try_submit_booking(booking["booking_id"])
        result = await self.bot.db.fetchone("SELECT website_match_id FROM submitted_results WHERE booking_id=?", (booking["booking_id"],))
        if result:
            await interaction.followup.send(f"Website confirmed match `{result['website_match_id']}`.", ephemeral=True)
        else:
            await interaction.followup.send("The website has not confirmed the submission. Check the admin alert channel for the response, then fix the issue and retry.", ephemeral=True)

    @app_commands.command(name="pendingresults", description="List screenshots waiting for review")
    @admin_check()
    async def pendingresults(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall("SELECT p.result_id,p.leg_number,p.status,p.booking_id,a.name team_a,c.name team_b FROM pending_results p JOIN bookings b ON b.booking_id=p.booking_id JOIN teams a ON a.team_id=b.team_a_id JOIN teams c ON c.team_id=b.team_b_id WHERE p.status IN ('pending','approved','rejected') ORDER BY p.created_at DESC LIMIT 20")
        if not rows:
            await interaction.response.send_message("No screenshot results are currently awaiting review.", ephemeral=True)
            return
        lines = [f"`{r['result_id'][:8]}` · Leg {r['leg_number']} · {r['team_a']} vs {r['team_b']} · **{r['status']}**" for r in rows]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="setexpectedlegs", description="Set how many screenshot legs this match expects")
    @admin_check()
    async def setexpectedlegs(self, interaction: discord.Interaction, booking_id: str, count: app_commands.Range[int, 1, 8]):
        booking = await self._booking(booking_id)
        if not booking or booking["status"] not in ("in_progress",):
            await interaction.response.send_message("An in-progress booking is required.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE bookings SET expected_legs=?,updated_at=? WHERE booking_id=?", (count, utc_now(), booking["booking_id"]))
        await interaction.response.send_message(f"Booking expects {count} leg(s).", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Matches(bot))
