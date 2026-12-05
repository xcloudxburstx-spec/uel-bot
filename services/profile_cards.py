from __future__ import annotations

from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw, ImageFont


def make_profile_card(player: dict[str, Any], team_name: str, season_label: str, avatar_bytes: bytes | None = None) -> BytesIO:
    width, height = 1000, 570
    image = Image.new("RGB", (width, height), (14, 17, 24))
    draw = ImageDraw.Draw(image)
    regular = ImageFont.load_default(size=25)
    bold = ImageFont.load_default(size=36)
    draw.rounded_rectangle((25, 25, 975, 545), radius=28, fill=(25, 31, 42), outline=(75, 86, 105), width=2)
    draw.rectangle((27, 27, 973, 38), fill=(222, 228, 238))
    x0, y0 = 65, 78
    if avatar_bytes:
        try:
            avatar = Image.open(BytesIO(avatar_bytes)).convert("RGB").resize((150, 150))
            mask = Image.new("L", (150, 150), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, 150, 150), fill=255)
            image.paste(avatar, (x0, y0), mask)
        except Exception:
            pass
    draw.text((245, 93), str(player.get("display_name", "UEL Player"))[:42], font=bold, fill=(244, 246, 250))
    draw.text((245, 143), f"{team_name}  |  AGGREGATE TOTALS", font=regular, fill=(163, 177, 196))
    stats = player.get("stats") or {}
    labels = [("GOALS", "goals"), ("ASSISTS", "assists"), ("TACKLES", "tackles"), ("SAVES", "saves"), ("MVP", "mvp"), ("MOTM", "motm")]
    for index, (label, key) in enumerate(labels):
        col, row = index % 3, index // 3
        x = 65 + col * 300
        y = 285 + row * 112
        draw.rounded_rectangle((x, y, x + 260, y + 82), radius=14, fill=(35, 43, 57), outline=(79, 91, 111), width=1)
        draw.text((x + 18, y + 13), label, font=regular, fill=(155, 170, 190))
        draw.text((x + 18, y + 39), str(int(stats.get(key, 0) or 0)), font=bold, fill=(248, 249, 252))
    draw.text((65, 505), "UEL OFFICIAL DATA  •  WEBSITE AGGREGATE", font=regular, fill=(130, 145, 165))
    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output
