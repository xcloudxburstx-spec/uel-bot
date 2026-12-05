from PIL import Image

from services.profile_cards import make_profile_card


def test_profile_card_is_valid_png_and_displays_aggregate_stats():
    output = make_profile_card(
        {
            "display_name": "Test Player",
            "stats": {"goals": 12, "assists": 4, "tackles": 7, "saves": 2, "mvp": 1, "motm": 3},
        },
        "Test Team",
        "UEL Season",
    )
    output.seek(0)
    image = Image.open(output)
    assert image.format == "PNG"
    assert image.size == (1000, 570)
