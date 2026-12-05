from __future__ import annotations

import json
import sqlite3
import asyncio
from datetime import datetime, timezone
from typing import Any


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    color TEXT DEFAULT '#AEB7C2',
    role_id TEXT,
    synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS players (
    discord_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    username TEXT,
    avatar_url TEXT,
    team_id TEXT,
    in_guild INTEGER NOT NULL DEFAULT 1,
    stats_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_players_team ON players(team_id);
CREATE TABLE IF NOT EXISTS fixtures (
    fixture_id TEXT PRIMARY KEY,
    team_a_id TEXT NOT NULL,
    team_b_id TEXT NOT NULL,
    team_a_name TEXT NOT NULL,
    team_b_name TEXT NOT NULL,
    stage TEXT,
    round_number INTEGER,
    group_name TEXT,
    match_date TEXT,
    status TEXT,
    raw_json TEXT NOT NULL,
    synced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_staff (
    team_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    staff_type TEXT NOT NULL CHECK(staff_type IN ('manager','assistant')),
    PRIMARY KEY(team_id,user_id)
);
CREATE TABLE IF NOT EXISTS slot_options (
    slot_number INTEGER PRIMARY KEY CHECK(slot_number BETWEEN 1 AND 19),
    label TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coderooms (
    channel_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_allocated_at TEXT
);
CREATE TABLE IF NOT EXISTS fixture_slot_panels (
    fixture_id TEXT PRIMARY KEY,
    team_a_slot INTEGER,
    team_b_slot INTEGER,
    channel_id TEXT NOT NULL,
    message_id TEXT,
    created_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    booking_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
    booking_id TEXT PRIMARY KEY,
    fixture_id TEXT NOT NULL,
    team_a_id TEXT NOT NULL,
    team_b_id TEXT NOT NULL,
    slot_number INTEGER NOT NULL,
    starts_at TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    requesting_team_id TEXT,
    accepted_by TEXT,
    status TEXT NOT NULL,
    channel_id TEXT,
    request_message_id TEXT,
    request_channel_id TEXT,
    attendance_message_id TEXT,
    room_open_message_id TEXT,
    home_team_id TEXT,
    referee_id TEXT,
    preparation_delay_minutes INTEGER NOT NULL DEFAULT 0,
    match_code TEXT,
    color_team_id TEXT,
    ball_team_id TEXT,
    team_a_region TEXT,
    team_b_region TEXT,
    allocation_started_at TEXT,
    allocation_deadline TEXT,
    next_retry_at TEXT,
    expected_legs INTEGER NOT NULL DEFAULT 2,
    matchday INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_due ON bookings(status,starts_at,next_retry_at);
CREATE TABLE IF NOT EXISTS booking_notifications (
    booking_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY(booking_id,user_id,message_id)
);
CREATE TABLE IF NOT EXISTS attendance (
    booking_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    team_id TEXT,
    attendee_type TEXT NOT NULL DEFAULT 'player',
    status TEXT NOT NULL CHECK(status IN ('present','absent')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(booking_id,user_id)
);
CREATE TABLE IF NOT EXISTS lineups (
    booking_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    player_ids_json TEXT NOT NULL,
    submitted_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(booking_id,team_id)
);
CREATE TABLE IF NOT EXISTS pending_results (
    result_id TEXT PRIMARY KEY,
    booking_id TEXT NOT NULL,
    leg_number INTEGER NOT NULL,
    submitter_id TEXT NOT NULL,
    source_message_id TEXT,
    image_url TEXT,
    extracted_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewer_id TEXT,
    review_message_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(booking_id,leg_number)
);
CREATE TABLE IF NOT EXISTS result_fouls (
    result_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    description TEXT NOT NULL,
    deduction INTEGER NOT NULL,
    PRIMARY KEY(result_id,team_id,description)
);
CREATE TABLE IF NOT EXISTS submitted_results (
    booking_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    website_match_id TEXT,
    response_json TEXT NOT NULL,
    submitted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id TEXT,
    action TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Database:
    """Small async-facing SQLite repository using Python's built-in sqlite3.

    The bot has a single event loop and a modest write volume. Every DB operation
    is serialized through one lock; no third-party SQLite driver is required.
    """
    def __init__(self, path: str):
        self.path = path
        self.conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(bookings)").fetchall()}
        if "requesting_team_id" not in columns:
            self.conn.execute("ALTER TABLE bookings ADD COLUMN requesting_team_id TEXT")
        for name, declaration in (
            ("room_open_message_id", "TEXT"),
            ("attendance_message_id", "TEXT"),
            ("home_team_id", "TEXT"),
            ("referee_id", "TEXT"),
            ("preparation_delay_minutes", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                self.conn.execute(f"ALTER TABLE bookings ADD COLUMN {name} {declaration}")
        attendance_columns = {row[1] for row in self.conn.execute("PRAGMA table_info(attendance)").fetchall()}
        if "attendee_type" not in attendance_columns:
            self.conn.execute("ALTER TABLE attendance ADD COLUMN attendee_type TEXT NOT NULL DEFAULT 'player'")
        self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            self.conn.close()
            self.conn = None

    def _db(self) -> sqlite3.Connection:
        if not self.conn:
            raise RuntimeError("Database is not connected")
        return self.conn

    async def execute(self, sql: str, params: tuple = ()) -> int:
        async with self._lock:
            cur = self._db().execute(sql, params)
            self._db().commit()
            return cur.rowcount

    async def insert(self, sql: str, params: tuple = ()) -> int:
        async with self._lock:
            cur = self._db().execute(sql, params)
            self._db().commit()
            return int(cur.lastrowid or 0)

    async def fetchone(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        async with self._lock:
            return self._db().execute(sql, params).fetchone()

    async def fetchall(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        async with self._lock:
            return self._db().execute(sql, params).fetchall()

    async def setting(self, key: str, default: str | None = None) -> str | None:
        row = await self.fetchone("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str, actor_id: str | None = None) -> None:
        await self.execute(
            "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (key, value, utc_now()),
        )
        await self.audit(actor_id, "setting.updated", {"key": key, "value": value})

    async def audit(self, actor_id: str | None, action: str, details: dict[str, Any]) -> None:
        await self.insert(
            "INSERT INTO audit_log(actor_id,action,details_json,created_at) VALUES(?,?,?,?)",
            (actor_id, action, json_dump(details), utc_now()),
        )

    async def sync_website_data(self, payload: dict[str, Any]) -> None:
        now = utc_now()
        async with self._lock:
            db = self._db()
            try:
                db.execute("BEGIN")
                # Public data contains only in-guild players; mark cached players absent
                # until refreshed so stale Discord memberships are not submitted as roster.
                db.execute("UPDATE players SET in_guild=0")
                for team in payload.get("teams", []):
                    db.execute(
                        "INSERT INTO teams(team_id,name,color,role_id,synced_at) VALUES(?,?,?,?,?) ON CONFLICT(team_id) DO UPDATE SET name=excluded.name,color=excluded.color,role_id=COALESCE(excluded.role_id,teams.role_id),synced_at=excluded.synced_at",
                        (str(team["id"]), team.get("name", "Unknown"), team.get("color", "#AEB7C2"), None, now),
                    )
                for player in payload.get("players", []):
                    db.execute(
                        "INSERT INTO players(discord_id,display_name,username,avatar_url,team_id,in_guild,stats_json,synced_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(discord_id) DO UPDATE SET display_name=excluded.display_name,username=excluded.username,avatar_url=excluded.avatar_url,team_id=excluded.team_id,in_guild=excluded.in_guild,stats_json=excluded.stats_json,synced_at=excluded.synced_at",
                        (str(player["discord_id"]), player.get("display_name") or player.get("username") or str(player["discord_id"]), player.get("username"), player.get("avatar_url"), str(player.get("team_id") or "") or None, int(bool(player.get("in_guild", True))), json_dump(player.get("stats") or {}), now),
                    )
                for fixture in payload.get("fixtures", []):
                    db.execute(
                        "INSERT INTO fixtures(fixture_id,team_a_id,team_b_id,team_a_name,team_b_name,stage,round_number,group_name,match_date,status,raw_json,synced_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(fixture_id) DO UPDATE SET team_a_id=excluded.team_a_id,team_b_id=excluded.team_b_id,team_a_name=excluded.team_a_name,team_b_name=excluded.team_b_name,stage=excluded.stage,round_number=excluded.round_number,group_name=excluded.group_name,match_date=excluded.match_date,status=excluded.status,raw_json=excluded.raw_json,synced_at=excluded.synced_at",
                        (str(fixture["id"]), str(fixture["team_a_id"]), str(fixture["team_b_id"]), fixture.get("team_a_name", "Team A"), fixture.get("team_b_name", "Team B"), fixture.get("stage"), int(fixture.get("round_number") or 1), fixture.get("group_name"), fixture.get("match_date"), fixture.get("status"), json_dump(fixture), now),
                    )
                db.commit()
            except Exception:
                db.rollback()
                raise
