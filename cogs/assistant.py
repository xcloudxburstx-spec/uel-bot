from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from services.assistant import answer_uel_question


class Assistant(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="ask", description="Ask the UEL assistant about current league data")
    async def ask(self, interaction: discord.Interaction, question: str):
        await interaction.response.defer(thinking=True)
        if not self.bot.settings.openai_enabled:
            await interaction.followup.send("The AI assistant is disabled by OPENAI_ENABLED=false.", ephemeral=True)
            return
        try:
            data = await self.bot.website.public_data()
            answer = await answer_uel_question(question, data, self.bot.settings.openai_api_key, self.bot.settings.assistant_model)
            await interaction.followup.send(answer, allowed_mentions=discord.AllowedMentions.none())
        except Exception as exc:
            await interaction.followup.send(f"UEL assistant unavailable: {str(exc)[:500]}", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Assistant(bot))
