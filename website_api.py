from __future__ import annotations

import asyncio
from typing import Any

import aiohttp


class WebsiteAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class WebsiteClient:
    def __init__(self, base_url: str, bot_token: str, timeout: int = 25):
        self.base_url = base_url.rstrip("/")
        self.bot_token = bot_token
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout, headers={"User-Agent": "UEL-Discord-Bot/1.0"})

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        await self.start()
        assert self._session
        url = self.base_url + path
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                async with self._session.request(method, url, **kwargs) as response:
                    body = await response.text()
                    try:
                        data = await response.json(content_type=None)
                    except Exception:
                        data = {"error": body[:500]}
                    if response.status >= 500 and attempt < 2:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    if response.status >= 400:
                        raise WebsiteAPIError(str(data.get("error", f"Website returned HTTP {response.status}")), response.status)
                    if not isinstance(data, dict):
                        raise WebsiteAPIError("Website returned an unexpected response format.")
                    return data
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
        raise WebsiteAPIError(f"Could not reach UEL website ({type(last_error).__name__ if last_error else 'unknown error'}).")

    async def public_data(self) -> dict[str, Any]:
        return await self._request("GET", "/api/public/data")

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/api/health")

    async def submit_result(self, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        if len(self.bot_token) < 32:
            raise WebsiteAPIError("BOT_API_TOKEN is missing or shorter than 32 characters.")
        return await self._request(
            "POST",
            "/api/bot/results",
            json=payload,
            headers={
                "Authorization": f"Bearer {self.bot_token}",
                "Idempotency-Key": idempotency_key,
                "Content-Type": "application/json",
            },
        )
