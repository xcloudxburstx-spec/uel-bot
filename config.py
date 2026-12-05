from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


# Load a local .env file for desktop development; Railway provides env vars directly.
load_dotenv()


def _optional_id(value: str, name: str) -> int | None:
    value = value.strip()
    # Ignore untouched template values such as YOUR_ADMIN_CHANNEL_ID.
    if not value or value.startswith("YOUR_") or value in {"CHANGE_ME", "YOUR_CHANNEL_ID"}:
        return None
    if not value.isdigit():
        raise ValueError(f"{name} must be a numeric Discord channel ID, got {value!r}")
    return int(value)


def _optional_discord_id(value: str) -> int | None:
    """Parse an optional Discord ID; ignore untouched template placeholders."""
    value = value.strip()
    if not value or value.startswith("YOUR_"):
        return None
    if not value.isdigit():
        raise ValueError(f"Expected a numeric Discord ID, got {value!r}")
    return int(value)


def _ids(value: str) -> tuple[int, ...]:
    result = []
    for part in value.split(","):
        part = part.strip()
        if part:
            if part.startswith("YOUR_"):
                continue
            if not part.isdigit():
                raise ValueError(f"Expected comma-separated Discord IDs, got {part!r}")
            result.append(int(part))
    return tuple(result)


@dataclass(frozen=True)
class Settings:
    discord_token: str
    guild_id: int | None
    website_url: str
    bot_api_token: str
    database_path: str
    data_dir: str
    admin_role_ids: tuple[int, ...]
    admin_channel_id: int | None
    review_channel_id: int | None
    coderoom_channel_ids: tuple[int, ...]
    ocr_model: str
    assistant_model: str
    expected_legs: int
    room_message_threshold: int
    room_retry_seconds: int
    room_retry_window_seconds: int
    minimum_players_per_team: int
    lineup_size: int
    scheduler_poll_seconds: int
    timezone: str
    openai_api_key: str
    openai_enabled: bool

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = os.getenv("DATA_DIR", "./data")
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        db_path = os.getenv("DATABASE_PATH", str(Path(data_dir) / "uel_bot.sqlite3"))
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        guild = os.getenv("DISCORD_GUILD_ID", "").strip()
        admin_channel = os.getenv("ADMIN_CHANNEL_ID", "").strip()
        review_channel = os.getenv("RESULT_REVIEW_CHANNEL_ID", "").strip()
        expected_legs = int(os.getenv("EXPECTED_LEGS", "2"))
        if not 1 <= expected_legs <= 8:
            raise ValueError("EXPECTED_LEGS must be between 1 and 8")
        return cls(
            discord_token=os.getenv("DISCORD_TOKEN", "").strip(),
            guild_id=_optional_discord_id(guild),
            website_url=os.getenv("WEBSITE_URL", "https://uel-league-control-production.up.railway.app").rstrip("/"),
            bot_api_token=os.getenv("BOT_API_TOKEN", "").strip(),
            database_path=db_path,
            data_dir=data_dir,
            admin_role_ids=_ids(os.getenv("ADMIN_ROLE_IDS", "")),
            admin_channel_id=_optional_id(admin_channel, "ADMIN_CHANNEL_ID"),
            review_channel_id=_optional_id(review_channel, "RESULT_REVIEW_CHANNEL_ID"),
            coderoom_channel_ids=_ids(os.getenv("CODEROOM_CHANNEL_IDS", "")),
            ocr_model=os.getenv("OCR_MODEL", "gpt-4o-mini"),
            assistant_model=os.getenv("ASSISTANT_MODEL", "gpt-4o-mini"),
            expected_legs=expected_legs,
            room_message_threshold=max(1, int(os.getenv("ROOM_MESSAGE_THRESHOLD", "50"))),
            room_retry_seconds=max(30, int(os.getenv("ROOM_RETRY_SECONDS", "300"))),
            room_retry_window_seconds=max(60, int(os.getenv("ROOM_RETRY_WINDOW_SECONDS", "3600"))),
            minimum_players_per_team=max(0, int(os.getenv("MINIMUM_PLAYERS_PER_TEAM", "0"))),
            lineup_size=max(0, int(os.getenv("LINEUP_SIZE", "0"))),
            scheduler_poll_seconds=max(10, int(os.getenv("SCHEDULER_POLL_SECONDS", "20"))),
            timezone=os.getenv("DEFAULT_TIMEZONE", "Asia/Dhaka"),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_enabled=os.getenv("OPENAI_ENABLED", "true").lower() == "true",
        )

    def validate_startup(self) -> None:
        if not self.discord_token:
            raise RuntimeError("DISCORD_TOKEN is required")
        if not self.website_url.startswith("https://") and "localhost" not in self.website_url:
            raise RuntimeError("WEBSITE_URL must use HTTPS outside local development")
