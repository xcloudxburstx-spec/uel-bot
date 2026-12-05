from __future__ import annotations

from typing import Any


async def sync_market_value_nicknames(bot: Any, website_data: dict[str, Any], guild_id: int) -> dict[str, int | bool]:
    """Only write nicknames when the website explicitly returns market_value.

    The currently inspected /api/public/data response does not include that field,
    so this deliberately refuses to derive values from stat rates.
    """
    players = website_data.get("players", [])
    if not any("market_value" in player for player in players):
        return {"available": False, "updated": 0, "failed": 0}
    guild = bot.get_guild(guild_id)
    if guild is None:
        return {"available": True, "updated": 0, "failed": len(players)}
    updated = failed = 0
    for player in players:
        raw_value = player.get("market_value")
        discord_id = str(player.get("discord_id", ""))
        if raw_value is None or not discord_id.isdigit():
            continue
        try:
            member = guild.get_member(int(discord_id)) or await guild.fetch_member(int(discord_id))
            base_name = str(player.get("display_name") or member.display_name)
            suffix = f" | ${int(raw_value):,}"
            nickname = (base_name[:max(1, 32 - len(suffix))] + suffix)[:32]
            if member.nick != nickname:
                await member.edit(nick=nickname, reason="Sync official UEL market value")
                updated += 1
        except Exception:
            failed += 1
    return {"available": True, "updated": updated, "failed": failed}
