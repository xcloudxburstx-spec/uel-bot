import asyncio

from aiohttp import web

from website_api import WebsiteClient


def test_result_client_sends_bearer_and_idempotency_headers():
    async def run():
        seen = {}

        async def handler(request):
            seen["authorization"] = request.headers.get("Authorization")
            seen["idempotency"] = request.headers.get("Idempotency-Key")
            seen["content_type"] = request.headers.get("Content-Type")
            seen["body"] = await request.json()
            return web.json_response({"ok": True, "match_id": "match-1"})

        app = web.Application()
        app.router.add_post("/api/bot/results", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = WebsiteClient(f"http://127.0.0.1:{port}", "x" * 40)
        try:
            payload = {"team_a_id": "A", "team_b_id": "B", "legs": []}
            result = await client.submit_result(payload, "uelbot:booking-1")
            assert result["ok"] is True
            assert seen["authorization"] == "Bearer " + "x" * 40
            assert seen["idempotency"] == "uelbot:booking-1"
            assert seen["body"] == payload
            assert seen["content_type"].startswith("application/json")
        finally:
            await client.close()
            await runner.cleanup()

    asyncio.run(run())
