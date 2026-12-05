from services.result_processor import normalize_name, match_ocr_players, validate_leg, build_website_payload


def test_normalize_name_ignores_punctuation_and_case():
    assert normalize_name("Kiibly_01") == normalize_name("kiibly 01")


def test_match_ocr_players_requires_unambiguous_roster_match():
    roster = [
        {"discord_id": "100", "display_name": "Player One", "username": "p1", "team_id": "A"},
        {"discord_id": "200", "display_name": "Player Two", "username": "p2", "team_id": "B"},
    ]
    found = match_ocr_players([{"name": "player-one", "goals": 1}, {"name": "Unknown", "goals": 0}], roster)
    assert found[0]["discord_id"] == "100"
    assert found[0]["match_status"] == "matched"
    assert found[1]["discord_id"] is None
    assert found[1]["match_status"] == "unmatched"


def test_validate_leg_flags_unmatched_and_noninteger_stats():
    errors = validate_leg({"players": [{"name": "x", "discord_id": None, "goals": None, "assists": 0, "intercepts": 0, "saves": 0}]}, "A", "B")
    assert any("no verified" in e for e in errors)
    assert any("goals must be an integer" in e for e in errors)


def test_build_payload_maps_intercepts_to_tackles_and_ignores_passes():
    roster = [
        {"discord_id": "100", "display_name": "A", "team_id": "A"},
        {"discord_id": "200", "display_name": "B", "team_id": "B"},
        {"discord_id": "300", "display_name": "C", "team_id": "B"},
    ]
    payload = build_website_payload(
        team_a_id="A", team_b_id="B", match_date="2026-12-06T12:00:00+00:00", matchday=1,
        notes="approved", roster=roster,
        approved_legs=[{"leg_number": 1, "players": [
            {"discord_id": "100", "goals": 2, "assists": 1, "passes": 44, "intercepts": 3, "saves": 0},
            {"discord_id": "200", "goals": 1, "assists": 0, "passes": 21, "intercepts": 0, "saves": 2},
        ]}],
    )
    leg = payload["legs"][0]
    assert (leg["score_a"], leg["score_b"]) == (2, 1)
    row = next(x for x in leg["player_stats"] if x["discord_id"] == "100")
    assert row == {"discord_id": "100", "played": True, "goals": 2, "assists": 1, "saves": 0, "tackles": 3}
    absent = next(x for x in leg["player_stats"] if x["discord_id"] == "300")
    assert absent["played"] is False
    assert absent["goals"] == 0


def test_build_payload_rejects_missing_roster_safe_aggregations():
    roster = [{"discord_id": "1", "display_name": "A", "team_id": "A"}]
    payload = build_website_payload(
        team_a_id="A", team_b_id="B", match_date="2026-12-06T12:00:00+00:00", matchday=1,
        notes="x", roster=roster,
        approved_legs=[{"leg_number": 1, "players": [{"discord_id": "1", "goals": 1, "assists": 0, "intercepts": 0, "saves": 0}]}],
    )
    assert len(payload["legs"][0]["player_stats"]) == 1


def test_payload_uses_each_leg_separately_and_does_not_aggregate_in_bot():
    roster = [{"discord_id": "1", "display_name": "A", "team_id": "A"}]
    payload = build_website_payload(
        team_a_id="A", team_b_id="B", match_date="2026-12-06T12:00:00+00:00", matchday=1,
        notes="x", roster=roster,
        approved_legs=[
            {"leg_number": 1, "players": [{"discord_id": "1", "goals": 1, "assists": 0, "intercepts": 0, "saves": 0}]},
            {"leg_number": 2, "players": [{"discord_id": "1", "goals": 2, "assists": 0, "intercepts": 1, "saves": 0}]},
        ],
    )
    assert len(payload["legs"]) == 2
    assert [l["score_a"] for l in payload["legs"]] == [1, 2]


def test_build_payload_rejects_roster_player_outside_selected_teams():
    roster = [{"discord_id": "1", "display_name": "A", "team_id": "OTHER"}]
    try:
        build_website_payload(
            team_a_id="A", team_b_id="B", match_date="2026-12-06T12:00:00+00:00", matchday=1,
            notes="x", roster=roster,
            approved_legs=[{"leg_number": 1, "players": [{"discord_id": "1", "goals": 1, "assists": 0, "intercepts": 0, "saves": 0}]}],
        )
    except ValueError as exc:
        assert "outside" in str(exc)
    else:
        raise AssertionError("The payload builder accepted a player from an unrelated team.")


def test_validate_leg_rejects_boolean_as_statistic():
    errors = validate_leg({"players": [{"name": "x", "discord_id": "1", "goals": True, "assists": 0, "intercepts": 0, "saves": 0}]}, "A", "B")
    assert any("goals must be an integer" in error for error in errors)
