from __future__ import annotations

import base64
import json
from typing import Any

from openai import AsyncOpenAI


PROMPT = """Read the attached Unmatched EGO game match-statistics screenshot.
Return JSON only with this exact shape:
{"players":[{"name":"exact visible player name","goals":0,"assists":0,"passes":0,"intercepts":0,"saves":0,"confidence":0.0}],"notes":[]}

The five stat columns are in this exact order: Goals, Assists, Passes, Intercepts, Saves.
Read only those five columns. Do NOT read the large separate SCORE number beneath each player's name.
Do not shift columns if one value is unclear. Use null for an unreadable numeric value and add a note.
Do not invent players or values. Confidence is 0.0 to 1.0 for each row. Include every visible player once.
"""


class OCRUnavailable(RuntimeError):
    pass


async def read_match_screenshot(image: bytes, api_key: str, model: str = "gpt-4o-mini") -> dict[str, Any]:
    if not api_key:
        raise OCRUnavailable("OPENAI_API_KEY is not configured. Add it before screenshot OCR can run.")
    client = AsyncOpenAI(api_key=api_key)
    encoded = base64.b64encode(image).decode("ascii")
    response = await client.chat.completions.create(
        model=model,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "You are a careful OCR data extractor. Never guess missing values."},
            {"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}", "detail": "high"}},
            ]},
        ],
    )
    content = response.choices[0].message.content or "{}"
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise OCRUnavailable("OCR provider returned invalid JSON.") from exc
    players = data.get("players")
    if not isinstance(players, list):
        raise OCRUnavailable("OCR provider did not return a player list.")
    normalized = []
    for item in players:
        if not isinstance(item, dict):
            continue
        row = {"name": str(item.get("name") or "").strip()}
        for key in ("goals", "assists", "passes", "intercepts", "saves"):
            value = item.get(key)
            row[key] = int(value) if isinstance(value, (int, float)) and int(value) == value and 0 <= int(value) <= 999 else None
        confidence = item.get("confidence", 0)
        row["confidence"] = max(0.0, min(1.0, float(confidence))) if isinstance(confidence, (int, float)) else 0.0
        normalized.append(row)
    data["players"] = normalized
    data["notes"] = [str(note)[:250] for note in data.get("notes", [])[:10]]
    return data
