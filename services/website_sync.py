from __future__ import annotations

from typing import Any

from database import Database
from website_api import WebsiteClient


async def sync_website(client: WebsiteClient, db: Database) -> dict[str, Any]:
    data = await client.public_data()
    required = ("teams", "players", "fixtures", "matches", "standings")
    missing = [key for key in required if key not in data]
    if missing:
        raise ValueError("Website public data is missing: " + ", ".join(missing))
    await db.sync_website_data(data)
    return {
        "teams": len(data.get("teams", [])),
        "players": len(data.get("players", [])),
        "fixtures": len(data.get("fixtures", [])),
        "matches": len(data.get("matches", [])),
        "season_label": data.get("season", "UEL Season"),
        "market_values_available": any("market_value" in p for p in data.get("players", [])),
        "season_specific_stats_available": any("season_stats" in p for p in data.get("players", [])),
    }
