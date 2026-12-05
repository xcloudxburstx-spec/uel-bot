from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import discord
from discord.ext import commands

from config import Settings
from database import Database
from website_api import WebsiteClient
from services.persistent_scheduler import PersistentScheduler


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


class UELCommandTree(discord.app_commands.CommandTree):
    async def on_error(self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError) -> None:
        original = getattr(error, "original", error)
        logger = logging.getLogger("uel-bot")
        logger.error("Application command failed: %s: %s", type(original).__name__, str(original))
        message = "The command could not be completed. The error has been logged; check the bot service logs or ask an administrator."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            logger.exception("Could not send application-command error response")


class UELBot(commands.Bot):
    def __init__(self, settings: Settings):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(command_prefix=commands.when_mentioned_or("!"), intents=intents, help_command=None, tree_cls=UELCommandTree)
        self.settings = settings
        self.logger = logging.getLogger("uel-bot")
        self.db = Database(settings.database_path)
        self.website = WebsiteClient(settings.website_url, settings.bot_api_token)
        self.website_data: dict = {}
        self.scheduler = PersistentScheduler(self)
        self._scheduler_started = False
        self._website_sync_task: asyncio.Task | None = None


    async def on_command_error(self, context: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        original = getattr(error, "original", error)
        self.logger.error("Prefix command failed: %s: %s", type(original).__name__, str(original))
        try:
            await context.reply("The command could not be completed. The error has been logged; check the bot service logs or ask an administrator.", mention_author=False)
        except discord.HTTPException:
            self.logger.exception("Could not send prefix-command error response")

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.website.start()
        # Persisted admin channels override the environment defaults after first setup.
        admin_channel = await self.db.setting("admin_channel_id")
        review_channel = await self.db.setting("review_channel_id")
        minimum = await self.db.setting("minimum_players_per_team")
        if admin_channel or review_channel or minimum:
            self.settings = Settings(**{
                **self.settings.__dict__,
                "admin_channel_id": int(admin_channel) if admin_channel else self.settings.admin_channel_id,
                "review_channel_id": int(review_channel) if review_channel else self.settings.review_channel_id,
                "minimum_players_per_team": int(minimum) if minimum else self.settings.minimum_players_per_team,
            })
        # Persist configured Coderooms and environment-provided defaults.
        for channel_id in self.settings.coderoom_channel_ids:
            await self.db.execute("INSERT INTO coderooms(channel_id,enabled) VALUES(?,1) ON CONFLICT(channel_id) DO UPDATE SET enabled=1", (str(channel_id),))
        try:
            self.website_data = await self.website.public_data()
            await self.db.sync_website_data(self.website_data)
            self.logger.info("Initial website sync completed (%s teams, %s players)", len(self.website_data.get("teams", [])), len(self.website_data.get("players", [])))
        except Exception as exc:
            self.logger.warning("Initial website sync failed; bot will remain online and can retry with /syncdata: %s", exc)

        for extension in (
            "cogs.scheduling",
            "cogs.matches",
            "cogs.administration",
            "cogs.statistics",
            "cogs.assistant",
        ):
            await self.load_extension(extension)

        # Restore persistent interactive views tied to specific messages.
        for row in await self.db.fetchall("SELECT booking_id,channel_id,attendance_message_id FROM bookings WHERE status='in_progress' AND channel_id IS NOT NULL AND attendance_message_id IS NOT NULL"):
            from cogs.matches import AttendanceView
            try:
                self.add_view(AttendanceView(self, row["booking_id"]), message_id=int(row["attendance_message_id"]))
            except Exception:
                self.logger.exception("Could not restore attendance panel view for %s", row["booking_id"])
        for row in await self.db.fetchall("SELECT result_id,review_message_id FROM pending_results WHERE status IN ('pending','rejected') AND review_message_id IS NOT NULL"):
            from cogs.matches import ResultReviewView
            try:
                self.add_view(ResultReviewView(self, row["result_id"]), message_id=int(row["review_message_id"]))
            except Exception:
                self.logger.exception("Could not restore result review view for %s", row["result_id"])
        for row in await self.db.fetchall("SELECT n.booking_id,n.message_id FROM booking_notifications n JOIN bookings b ON b.booking_id=n.booking_id WHERE b.status='pending'"):
            from cogs.scheduling import BookingDecisionView
            try:
                self.add_view(BookingDecisionView(self, row["booking_id"]), message_id=int(row["message_id"]))
            except Exception:
                self.logger.exception("Could not restore booking approval view for %s", row["booking_id"])

        for row in await self.db.fetchall("SELECT fixture_id,message_id FROM fixture_slot_panels WHERE status='open' AND message_id IS NOT NULL"):
            from cogs.scheduling import FixtureSlotView
            try:
                panel = await self.db.fetchone("SELECT * FROM fixture_slot_panels WHERE fixture_id=?", (row["fixture_id"],))
                fixture = await self.db.fetchone("SELECT * FROM fixtures WHERE fixture_id=?", (row["fixture_id"],))
                options = await self.db.fetchall("SELECT * FROM slot_options WHERE enabled=1 AND slot_number BETWEEN 1 AND 16 ORDER BY slot_number")
                occupied_rows = await self.db.fetchall("SELECT slot_number FROM bookings WHERE status IN ('pending','confirmed','allocating','in_progress','completed') AND fixture_id<>?", (row["fixture_id"],))
                occupied = {int(item["slot_number"]) for item in occupied_rows}
                if panel and fixture:
                    self.add_view(FixtureSlotView(self, row["fixture_id"], options, panel, occupied), message_id=int(row["message_id"]))
            except Exception:
                self.logger.exception("Could not restore fixture slot panel for %s", row["fixture_id"])

        # Register slash commands in the background. A Discord REST rate limit
        # must not hold up the Gateway connection and leave the bot appearing offline.
        asyncio.create_task(self._sync_application_commands(), name="uel-command-sync")

    async def _sync_application_commands(self) -> None:
        try:
            if self.settings.guild_id:
                guild = discord.Object(id=self.settings.guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
            else:
                synced = await self.tree.sync()
            self.logger.info("Application command sync completed (%s commands)", len(synced))
        except Exception:
            self.logger.exception("Application command sync failed")

    async def on_ready(self) -> None:
        if not self._scheduler_started:
            self.scheduler.start()
            self._scheduler_started = True
            self._website_sync_task = asyncio.create_task(self._website_sync_loop(), name="uel-website-sync")
        self.logger.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "unknown")

    async def _website_sync_loop(self) -> None:
        while not self.is_closed():
            await asyncio.sleep(max(120, int(__import__("os").getenv("WEBSITE_SYNC_INTERVAL_SECONDS", "600"))))
            try:
                data = await self.website.public_data()
                await self.db.sync_website_data(data)
                self.website_data = data
            except Exception:
                self.logger.exception("Periodic UEL website sync failed")

    async def close(self) -> None:
        if self._website_sync_task:
            self._website_sync_task.cancel()
            try:
                await self._website_sync_task
            except asyncio.CancelledError:
                pass
        await self.scheduler.stop()
        await self.website.close()
        await self.db.close()
        await super().close()


async def main() -> None:
    settings = Settings.from_env()
    settings.validate_startup()
    bot = UELBot(settings)
    async with bot:
        await bot.start(settings.discord_token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
