from __future__ import annotations

import json
from typing import Any

from openai import AsyncOpenAI


async def answer_uel_question(question: str, data: dict[str, Any], api_key: str, model: str) -> str:
    if not api_key:
        raise RuntimeError("The AI helper is not enabled yet. Add OPENAI_API_KEY to the bot's Railway variables.")
    safe_context = {
        "season_label": data.get("season", "UEL Season"),
        "teams": data.get("teams", []),
        "players": data.get("players", []),
        "fixtures": data.get("fixtures", []),
        "standings": data.get("standings", []),
        "matches": data.get("matches", [])[-40:],
    }
    # Keep prompt bounded while providing current official information only.
    context_text = json.dumps(safe_context, ensure_ascii=False)[:45000]
    client = AsyncOpenAI(api_key=api_key)
    response = await client.chat.completions.create(
        model=model,
        temperature=0.1,
        max_tokens=500,
        messages=[
            {"role": "system", "content": "You are the UEL league assistant. Answer only from the supplied current website data and the question. Never invent teams, statistics, fixtures, seasons, market values or rules. If the data does not contain the answer, say that it is not available in the website data. The website currently exposes aggregate player stats and may not expose season-separated stats or computed market values; explain that limitation when relevant. Be concise."},
            {"role": "user", "content": f"CURRENT WEBSITE DATA:\n{context_text}\n\nQUESTION:\n{question[:1000]}"},
        ],
    )
    return (response.choices[0].message.content or "I couldn't find an answer in the current website data.").strip()[:1800]
