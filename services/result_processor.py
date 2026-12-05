from __future__ import annotations

import re
from typing import Any


def normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def match_ocr_players(ocr_players: list[dict[str, Any]], roster: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach official Discord IDs to OCR names; ambiguous matches remain flagged."""
    indexes: dict[str, list[dict[str, Any]]] = {}
    for player in roster:
        for field in ("display_name", "username"):
            value = player.get(field)
            if value:
                bucket = indexes.setdefault(normalize_name(str(value)), [])
                if not any(str(existing.get("discord_id")) == str(player.get("discord_id")) for existing in bucket):
                    bucket.append(player)
    result = []
    for extracted in ocr_players:
        name = str(extracted.get("name", "")).strip()
        candidates = indexes.get(normalize_name(name), [])
        if len(candidates) == 1:
            row = dict(extracted)
            row["discord_id"] = str(candidates[0]["discord_id"])
            row["official_name"] = candidates[0]["display_name"]
            row["match_status"] = "matched"
            result.append(row)
            continue
        row = dict(extracted)
        row["discord_id"] = None
        row["official_name"] = None
        row["match_status"] = "ambiguous" if len(candidates) > 1 else "unmatched"
        row["candidate_ids"] = [str(p["discord_id"]) for p in candidates]
        result.append(row)
    return result


def validate_leg(extracted: dict[str, Any], team_a_id: str, team_b_id: str) -> list[str]:
    errors: list[str] = []
    players = extracted.get("players")
    if not isinstance(players, list) or not players:
        return ["OCR did not return a player list."]
    seen: set[str] = set()
    for index, player in enumerate(players, 1):
        if not isinstance(player, dict):
            errors.append(f"Player row {index} is invalid.")
            continue
        pid = str(player.get("discord_id") or "")
        if not pid:
            errors.append(f"Player {player.get('name', index)!r} has no verified website player match.")
        elif pid in seen:
            errors.append(f"Player {player.get('name', pid)!r} appears more than once.")
        seen.add(pid)
        for key in ("goals", "assists", "intercepts", "saves"):
            value = player.get(key, 0)
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 999:
                errors.append(f"{player.get('name', 'A player')}: {key} must be an integer from 0 to 999.")
    return errors


def build_website_payload(
    *,
    team_a_id: str,
    team_b_id: str,
    match_date: str,
    matchday: int,
    notes: str,
    roster: list[dict[str, Any]],
    approved_legs: list[dict[str, Any]],
    fouls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Produce the exact request shape documented by the website's BOT_API.md.

    Website handler expects each active roster member of either team in every leg,
    including non-participants with played=false and zero stats. Intercepts map to
    UEL tackles; passes and the separate SCORE value are deliberately omitted.
    """
    if not (1 <= len(approved_legs) <= 8):
        raise ValueError("The website accepts between 1 and 8 legs per match submission.")
    stats_by_id = {str(p["discord_id"]): p for p in roster}
    team_by_id = {str(p["discord_id"]): str(p.get("team_id") or "") for p in roster}
    if any(team_by_id[pid] not in (team_a_id, team_b_id) for pid in team_by_id):
        raise ValueError("Roster includes a player outside the two selected teams.")
    legs_payload = []
    for leg in sorted(approved_legs, key=lambda item: int(item["leg_number"])):
        mapped: dict[str, dict[str, Any]] = {}
        for player in leg.get("players", []):
            pid = str(player.get("discord_id") or "")
            if not pid:
                continue
            if pid not in stats_by_id:
                raise ValueError(f"Player {pid} is not in the current website roster.")
            if pid in mapped:
                raise ValueError(f"Duplicate player {pid} in leg {leg['leg_number']}.")
            mapped[pid] = player
        entries = []
        score_a = score_b = 0
        for pid, official in stats_by_id.items():
            found = mapped.get(pid)
            if found is None:
                entries.append({"discord_id": pid, "played": False, "goals": 0, "assists": 0, "saves": 0, "tackles": 0})
                continue
            goals = int(found.get("goals", 0))
            assists = int(found.get("assists", 0))
            saves = int(found.get("saves", 0))
            tackles = int(found.get("intercepts", found.get("tackles", 0)))
            if min(goals, assists, saves, tackles) < 0:
                raise ValueError("Player statistics cannot be negative.")
            if team_by_id[pid] == team_a_id:
                score_a += goals
            else:
                score_b += goals
            entries.append({"discord_id": pid, "played": True, "goals": goals, "assists": assists, "saves": saves, "tackles": tackles})
        if not any(item["played"] for item in entries):
            raise ValueError(f"Leg {leg['leg_number']} has no players marked as played.")
        legs_payload.append({"score_a": score_a, "score_b": score_b, "player_stats": entries})
    return {
        "team_a_id": team_a_id,
        "team_b_id": team_b_id,
        "match_date": match_date,
        "matchday": int(matchday),
        "notes": notes[:500],
        "legs": legs_payload,
        "fouls": fouls or [],
    }
