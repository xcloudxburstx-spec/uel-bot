import asyncio
from database import Database


def test_database_initializes_and_persists_settings(tmp_path):
    async def run():
        db = Database(str(tmp_path / "test.sqlite3"))
        await db.connect()
        await db.set_setting("test", "value")
        assert await db.setting("test") == "value"
        columns = {row[1] for row in await db.fetchall("PRAGMA table_info(bookings)")}
        assert "room_open_message_id" in columns
        assert "attendance_message_id" in columns
        await db.close()
    asyncio.run(run())
