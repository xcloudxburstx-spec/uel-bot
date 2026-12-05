from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import discord

from database import utc_now


def parse_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class PersistentScheduler:
    """DB-driven scheduler. Pending work is derived from SQLite on every poll.

    This is intentionally not an in-memory timer: confirmed bookings remain in the
    database and are reconsidered after every reconnect or Railway restart.
    """
    def __init__(self, bot):
        self.bot = bot
        self._task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="uel-persistent-scheduler")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stopping:
            try:
                await self.process_due_bookings()
                await self.expire_pending_requests()
            except Exception:
                self.bot.logger.exception("Persistent scheduler cycle failed")
            await asyncio.sleep(self.bot.settings.scheduler_poll_seconds)

    async def expire_pending_requests(self) -> None:
        now = utc_now()
        rows = await self.bot.db.fetchall("SELECT booking_id FROM bookings WHERE status='pending' AND starts_at<=?", (now,))
        for row in rows:
            await self.bot.db.execute("UPDATE bookings SET status='expired',updated_at=? WHERE booking_id=? AND status='pending'", (now, row["booking_id"]))

    async def process_due_bookings(self) -> None:
        now = utc_now()
        rows = await self.bot.db.fetchall(
            "SELECT * FROM bookings WHERE status IN ('confirmed','allocating') AND starts_at<=? AND (next_retry_at IS NULL OR next_retry_at<=?) ORDER BY starts_at",
            (now, now),
        )
        for row in rows:
            await self.allocate_room(dict(row))

    async def _notify_admin(self, text: str) -> None:
        channel_id = self.bot.settings.admin_channel_id
        if not channel_id:
            return
        channel = self.bot.get_channel(channel_id)
        if channel:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())

    async def allocate_room(self, booking: dict) -> None:
        db = self.bot.db
        booking_id = str(booking["booking_id"])
        now_dt = datetime.now(timezone.utc)
        now = utc_now()

        # Re-read to avoid acting on a stale scheduler snapshot (e.g. after a
        # manual admin action or another scheduler cycle).
        fresh = await db.fetchone("SELECT * FROM bookings WHERE booking_id=?", (booking_id,))
        if not fresh or fresh["status"] not in ("confirmed", "allocating"):
            return
        booking = dict(fresh)

        if booking["status"] == "confirmed":
            deadline = (now_dt + timedelta(seconds=self.bot.settings.room_retry_window_seconds)).isoformat(timespec="seconds")
            await db.execute(
                "UPDATE bookings SET status='allocating',allocation_started_at=?,allocation_deadline=?,updated_at=? WHERE booking_id=? AND status='confirmed'",
                (now, deadline, now, booking_id),
            )
            booking["allocation_deadline"] = deadline
            booking["status"] = "allocating"

        team_a = await db.fetchone("SELECT * FROM teams WHERE team_id=?", (booking["team_a_id"],))
        team_b = await db.fetchone("SELECT * FROM teams WHERE team_id=?", (booking["team_b_id"],))
        if not team_a or not team_b:
            await self._notify_admin(f"UEL booking `{booking_id}` cannot open: one of its teams is missing from the website cache.")
            await self._schedule_retry(booking_id, now_dt)
            return

        # A selected room is a reservation while status='allocating'. On a
        # transient Discord/API failure, retry the same room instead of
        # leaking the reservation and creating duplicate room messages.
        selected_channel_id = str(booking.get("channel_id") or "")
        if selected_channel_id:
            room_candidates = [{"channel_id": selected_channel_id}]
        else:
            rooms = await db.fetchall("SELECT channel_id FROM coderooms WHERE enabled=1 ORDER BY last_allocated_at IS NOT NULL,last_allocated_at")
            active = await db.fetchall(
                "SELECT channel_id FROM bookings WHERE booking_id<>? AND status IN ('allocating','in_progress','room_unavailable') AND channel_id IS NOT NULL",
                (booking_id,),
            )
            active_ids = {str(row["channel_id"]) for row in active}
            room_candidates = [room for room in rooms if str(room["channel_id"]) not in active_ids]

        for room in room_candidates:
            channel_id = int(room["channel_id"])
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
            if not isinstance(channel, discord.TextChannel):
                if selected_channel_id:
                    await db.execute("UPDATE bookings SET channel_id=NULL,room_open_message_id=NULL,attendance_message_id=NULL,updated_at=? WHERE booking_id=? AND status='allocating'", (utc_now(), booking_id))
                continue
            try:
                # Message threshold applies only to unreserved rooms. A reserved
                # room may already contain the bot's intro/panel from a prior try.
                if not selected_channel_id:
                    message_count = 0
                    async for _message in channel.history(limit=self.bot.settings.room_message_threshold):
                        message_count += 1
                        if message_count >= self.bot.settings.room_message_threshold:
                            break
                    if message_count >= self.bot.settings.room_message_threshold:
                        continue

                if not selected_channel_id:
                    # Reserve before editing permissions so another booking
                    # cannot pick the same room during subsequent polling.
                    changed = await db.execute(
                        "UPDATE bookings SET channel_id=?,updated_at=? WHERE booking_id=? AND status='allocating' AND channel_id IS NULL",
                        (str(channel_id), utc_now(), booking_id),
                    )
                    if not changed:
                        current = await db.fetchone("SELECT channel_id,status FROM bookings WHERE booking_id=?", (booking_id,))
                        if not current or current["status"] != "allocating" or str(current["channel_id"] or "") != str(channel_id):
                            return
                    selected_channel_id = str(channel_id)

                overwrites = dict(channel.overwrites)
                default_role = channel.guild.default_role
                overwrites[default_role] = discord.PermissionOverwrite(view_channel=False, send_messages=False, read_message_history=False)
                # The bot must retain access after @everyone is hidden; otherwise
                # it could configure the room successfully and then lock itself out.
                bot_member = channel.guild.me or (channel.guild.get_member(self.bot.user.id) if self.bot.user else None)
                if bot_member is None and self.bot.user:
                    try:
                        bot_member = await channel.guild.fetch_member(self.bot.user.id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        bot_member = None
                if bot_member is not None:
                    overwrites[bot_member] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, embed_links=True, attach_files=True)
                all_team_roles = await db.fetchall("SELECT role_id FROM teams WHERE role_id IS NOT NULL")
                active_role_ids = {str(team["role_id"]) for team in (team_a, team_b) if team["role_id"]}
                for row in all_team_roles:
                    role = channel.guild.get_role(int(row["role_id"]))
                    if role and str(role.id) not in active_role_ids:
                        overwrites[role] = discord.PermissionOverwrite(view_channel=False, send_messages=False, read_message_history=False)
                for team in (team_a, team_b):
                    if not team["role_id"]:
                        raise RuntimeError(f"Discord role ID is not configured for {team['name']}.")
                    role = channel.guild.get_role(int(team["role_id"]))
                    if not role:
                        raise RuntimeError(f"Discord role for {team['name']} was not found.")
                    overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True)
                await channel.edit(overwrites=overwrites, reason=f"UEL match booking {booking_id}")

                # Record each message ID immediately. A retry after a network
                # interruption then resumes without posting duplicate panels.
                current = await db.fetchone("SELECT room_open_message_id,attendance_message_id FROM bookings WHERE booking_id=?", (booking_id,))
                if not current["room_open_message_id"]:
                    embed = discord.Embed(title="UEL MATCH ROOM OPEN", description=f"**{team_a['name']}** vs **{team_b['name']}**", color=0xDDE4EF)
                    embed.add_field(name="Scheduled", value=f"<t:{int(parse_dt(booking['starts_at']).timestamp())}:F>", inline=False)
                    embed.add_field(name="Fixture", value=f"`{booking['fixture_id']}`", inline=True)
                    embed.add_field(name="Preparation", value="Confirm attendance, then submit team lineups.", inline=True)
                    intro = await channel.send(embed=embed)
                    await db.execute("UPDATE bookings SET room_open_message_id=?,updated_at=? WHERE booking_id=?", (str(intro.id), utc_now(), booking_id))

                current = await db.fetchone("SELECT attendance_message_id FROM bookings WHERE booking_id=?", (booking_id,))
                if not current["attendance_message_id"]:
                    from cogs.matches import AttendanceView
                    roster = await db.fetchall("SELECT discord_id,display_name,team_id FROM players WHERE in_guild=1 AND team_id IN (?,?) ORDER BY display_name COLLATE NOCASE", (booking["team_a_id"], booking["team_b_id"]))
                    panel = discord.Embed(title="UEL ATTENDANCE", description="Players and configured team staff: use the buttons to confirm your availability.", color=0x9AA8BC)
                    for team_id, name in ((booking["team_a_id"], team_a["name"]), (booking["team_b_id"], team_b["name"])):
                        names = [r["display_name"] for r in roster if r["team_id"] == team_id]
                        panel.add_field(name=name, value="\n".join(names[:20]) or "No synced players", inline=True)
                    message = await channel.send(embed=panel, view=AttendanceView(self.bot, booking_id))
                    await db.execute("UPDATE bookings SET attendance_message_id=?,updated_at=? WHERE booking_id=?", (str(message.id), utc_now(), booking_id))
                    current = {"attendance_message_id": str(message.id)}
                # This also restores the persistent callback view after a restart
                # that happened between saving the panel ID and status transition.
                try:
                    self.bot.add_view(AttendanceView(self.bot, booking_id), message_id=int(current["attendance_message_id"]))
                except Exception:
                    self.bot.logger.exception("Could not register attendance view for booking %s", booking_id)

                await db.execute("UPDATE bookings SET status='in_progress',channel_id=?,next_retry_at=NULL,updated_at=? WHERE booking_id=? AND status='allocating'", (str(channel_id), utc_now(), booking_id))
                await db.execute("UPDATE coderooms SET last_allocated_at=? WHERE channel_id=?", (utc_now(), str(channel_id)))
                await db.execute("DELETE FROM settings WHERE key=?", (f"room_wait_alerted:{booking_id}",))
                await self._notify_admin(f"UEL booking `{booking_id}` opened in {channel.mention}.")
                return
            except discord.Forbidden:
                await self._notify_admin(f"I do not have permission to allocate Coderoom <#{channel_id}>. Check channel/role permissions.")
                # A permission failure is room-specific; release and try the
                # next configured room during this allocation attempt.
                await db.execute("UPDATE bookings SET channel_id=NULL,room_open_message_id=NULL,attendance_message_id=NULL,updated_at=? WHERE booking_id=? AND status='allocating'", (utc_now(), booking_id))
                selected_channel_id = ""
                continue
            except Exception as exc:
                self.bot.logger.exception("Coderoom allocation failed for booking %s", booking_id)
                await self._notify_admin(f"Coderoom setup failed for `{booking_id}`; I'll retry the reserved room: {str(exc)[:250]}")
                await self._schedule_retry(booking_id, now_dt)
                return

        deadline = booking.get("allocation_deadline")
        if deadline and now_dt >= parse_dt(deadline):
            await db.execute("UPDATE bookings SET status='room_unavailable',next_retry_at=NULL,updated_at=? WHERE booking_id=? AND status='allocating'", (utc_now(), booking_id))
            await self._notify_admin(f"No Coderoom became available for UEL booking `{booking_id}` within the retry window. The booking was not cancelled; allocate a room manually.")
        else:
            await self._schedule_retry(booking_id, now_dt)
            alert_key = f"room_wait_alerted:{booking_id}"
            already_alerted = await db.setting(alert_key)
            if not already_alerted:
                await self._notify_admin(f"All configured UEL Coderooms are currently full. I'll retry booking `{booking_id}` automatically.")
                await db.set_setting(alert_key, "1")

    async def _schedule_retry(self, booking_id: str, now_dt: datetime) -> None:
        retry_at = (now_dt + timedelta(seconds=self.bot.settings.room_retry_seconds)).isoformat(timespec="seconds")
        await self.bot.db.execute("UPDATE bookings SET next_retry_at=?,updated_at=? WHERE booking_id=? AND status='allocating'", (retry_at, utc_now(), booking_id))
