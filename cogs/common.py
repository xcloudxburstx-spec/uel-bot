from __future__ import annotations

import discord
from discord import app_commands


def is_admin(interaction: discord.Interaction) -> bool:
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        return False
    if interaction.user.guild_permissions.administrator or interaction.user.guild_permissions.manage_guild:
        return True
    allowed = set(interaction.client.settings.admin_role_ids)  # type: ignore[attr-defined]
    return any(role.id in allowed for role in interaction.user.roles)


def admin_check():
    async def predicate(interaction: discord.Interaction) -> bool:
        if is_admin(interaction):
            return True
        if not interaction.response.is_done():
            await interaction.response.send_message("You need UEL administrator permissions to use this.", ephemeral=True)
        return False
    return app_commands.check(predicate)


async def is_staff(db, team_id: str, user_id: int) -> bool:
    row = await db.fetchone("SELECT 1 FROM team_staff WHERE team_id=? AND user_id=?", (str(team_id), str(user_id)))
    if row:
        return True
    team = await db.fetchone("SELECT role_id FROM teams WHERE team_id=?", (str(team_id),))
    # Team roles alone do not grant booking authority; manager/assistant IDs must be configured.
    return False


async def managed_teams(db, user_id: int) -> list[dict]:
    rows = await db.fetchall(
        "SELECT t.team_id,t.name,ts.staff_type FROM team_staff ts JOIN teams t ON t.team_id=ts.team_id WHERE ts.user_id=? ORDER BY t.name",
        (str(user_id),),
    )
    return [dict(row) for row in rows]


def get_bot(interaction: discord.Interaction):
    return interaction.client
