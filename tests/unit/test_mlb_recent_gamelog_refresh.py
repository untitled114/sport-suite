"""
Unit tests for mlb.scripts.loaders.update_recent_gamelogs.

HTTP and the per-player loaders are mocked; schedule and boxscore payloads are small
hand-written shapes carrying only ids and appearance counters.
"""

import logging
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import requests

import mlb.scripts.loaders.update_recent_gamelogs as mod


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    return r


def _game(pk, state="Final"):
    return {"gamePk": pk, "status": {"abstractGameState": state}}


def _player(pid, bf=None, pa=None):
    stats = {}
    if bf is not None:
        stats["pitching"] = {"battersFaced": bf}
    if pa is not None:
        stats["batting"] = {"plateAppearances": pa}
    return {"person": {"id": pid}, "stats": stats}


def _box(home, away=()):
    def side(players):
        return {"players": {f"ID{i}": p for i, p in enumerate(players)}}

    return {"teams": {"home": side(home), "away": side(away)}}


# ---------------------------------------------------------------------------
# _get_json
# ---------------------------------------------------------------------------
def test_get_json_returns_payload_and_sends_accept_header():
    with patch.object(mod.requests, "get", return_value=_resp({"a": 1})) as get:
        assert mod._get_json("http://example.test/x", timeout=5) == {"a": 1}
    get.assert_called_once_with(
        "http://example.test/x", timeout=5, headers={"Accept": "application/json"}
    )


def test_get_json_returns_none_on_request_error(caplog):
    with (
        patch.object(mod.requests, "get", side_effect=requests.ConnectionError("down")),
        caplog.at_level(logging.WARNING, logger=mod.logger.name),
    ):
        assert mod._get_json("http://example.test/x") is None
    assert "statsapi request failed" in caplog.text


def test_get_json_returns_none_on_bad_status_or_json():
    bad_status = _resp({})
    bad_status.raise_for_status.side_effect = requests.HTTPError("500")
    bad_json = MagicMock()
    bad_json.json.side_effect = ValueError("not json")
    with patch.object(mod.requests, "get", side_effect=[bad_status, bad_json]):
        assert mod._get_json("u") is None
        assert mod._get_json("u") is None


# ---------------------------------------------------------------------------
# game_pks
# ---------------------------------------------------------------------------
def test_game_pks_keeps_only_final_games_across_dates():
    payload = {
        "dates": [
            {"games": [_game(1), _game(2, "Live"), _game(3, "Preview")]},
            {"games": [_game(4), {"gamePk": 5}, {"gamePk": 6, "status": "Final"}, {"status": {}}]},
        ]
    }
    with patch.object(mod, "_get_json", return_value=payload) as get:
        assert mod.game_pks("2024-07-01", "2024-07-02") == [1, 4]
    assert get.call_args[0][0] == (
        f"{mod.STATSAPI}/schedule?sportId=1&startDate=2024-07-01&endDate=2024-07-02"
    )


def test_game_pks_coerces_ids_to_int():
    with patch.object(mod, "_get_json", return_value={"dates": [{"games": [_game("77")]}]}):
        assert mod.game_pks("a", "b") == [77]


@pytest.mark.parametrize("payload", [None, {}, {"dates": []}])
def test_game_pks_empty_or_failed_response(payload):
    with patch.object(mod, "_get_json", return_value=payload):
        assert mod.game_pks("a", "b") == []


# ---------------------------------------------------------------------------
# players_in_game
# ---------------------------------------------------------------------------
def test_players_in_game_splits_roles_by_what_they_did():
    box = _box(
        home=[_player(10, bf=12), _player(11, pa=4), _player(12, bf=0, pa=0)],
        away=[_player(20, bf=3, pa=2), _player(21, pa=1)],
    )
    with patch.object(mod, "_get_json", return_value=box) as get:
        pitchers, batters = mod.players_in_game(999)
    assert get.call_args[0][0] == f"{mod.STATSAPI}/game/999/boxscore"
    assert pitchers == {10, 20}
    assert batters == {11, 20, 21}


def test_players_in_game_ignores_players_without_id_and_null_counters():
    box = _box(
        home=[
            {"person": {}, "stats": {"pitching": {"battersFaced": 5}}},
            {"stats": {"batting": {"plateAppearances": 3}}},
            {"person": {"id": 30}, "stats": {"pitching": {"battersFaced": None}}},
            {"person": {"id": 31}},
        ]
    )
    with patch.object(mod, "_get_json", return_value=box):
        assert mod.players_in_game(1) == (set(), set())


def test_players_in_game_missing_teams_is_empty():
    with patch.object(mod, "_get_json", return_value={"teams": {"home": {}}}):
        assert mod.players_in_game(1) == (set(), set())


def test_players_in_game_failed_fetch_is_empty():
    with patch.object(mod, "_get_json", return_value=None):
        assert mod.players_in_game(1) == (set(), set())


# ---------------------------------------------------------------------------
# update_range
# ---------------------------------------------------------------------------
def test_update_range_refreshes_each_player_once_in_sorted_order():
    boxes = {1: ({5, 3}, {7}), 2: ({3}, {7, 8})}
    with (
        patch.object(mod, "game_pks", return_value=[1, 2]),
        patch.object(mod, "players_in_game", side_effect=lambda pk: boxes[pk]),
        patch.object(mod, "load_pitcher_gamelogs", return_value=2) as lp,
        patch.object(mod, "load_batter_gamelogs", return_value=3) as lb,
    ):
        counts = mod.update_range("2024-07-01", "2024-07-02")
    assert counts == {"games": 2, "pitchers": 4, "batters": 6, "errors": 0}
    assert [c[1]["player_id"] for c in lp.call_args_list] == [3, 5]
    assert [c[1]["player_id"] for c in lb.call_args_list] == [7, 8]
    assert lp.call_args[0] == ([2024],)


def test_update_range_season_override():
    with (
        patch.object(mod, "game_pks", return_value=[1]),
        patch.object(mod, "players_in_game", return_value=({3}, set())),
        patch.object(mod, "load_pitcher_gamelogs", return_value=1) as lp,
        patch.object(mod, "load_batter_gamelogs"),
    ):
        mod.update_range("2024-12-31", "2025-01-01", season=2024)
    assert lp.call_args[0] == ([2024],)


def test_update_range_counts_errors_and_keeps_going(caplog):
    with (
        patch.object(mod, "game_pks", return_value=[1]),
        patch.object(mod, "players_in_game", return_value=({1, 2}, {3, 4})),
        patch.object(mod, "load_pitcher_gamelogs", side_effect=[RuntimeError("x"), 5]),
        patch.object(mod, "load_batter_gamelogs", side_effect=[6, ValueError("y")]),
        caplog.at_level(logging.WARNING, logger=mod.logger.name),
    ):
        counts = mod.update_range("2024-07-01", "2024-07-01")
    assert counts == {"games": 1, "pitchers": 5, "batters": 6, "errors": 2}
    assert "pitcher 1 refresh failed" in caplog.text
    assert "batter 4 refresh failed" in caplog.text


def test_update_range_no_games_loads_nothing():
    with (
        patch.object(mod, "game_pks", return_value=[]),
        patch.object(mod, "load_pitcher_gamelogs") as lp,
        patch.object(mod, "load_batter_gamelogs") as lb,
    ):
        counts = mod.update_range("2024-07-01", "2024-07-01")
    assert counts == {"games": 0, "pitchers": 0, "batters": 0, "errors": 0}
    lp.assert_not_called()
    lb.assert_not_called()


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def test_main_passes_explicit_dates_and_returns_zero():
    with patch.object(mod, "update_range", return_value={"games": 0}) as update:
        assert mod.main(["--start", "2024-07-01", "--end", "2024-07-03"]) == 0
    update.assert_called_once_with("2024-07-01", "2024-07-03")


def test_main_defaults_to_yesterday_and_today_in_eastern_time():
    fixed = datetime(2024, 7, 4, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    with (
        patch.object(mod, "datetime") as dt,
        patch.object(mod, "update_range", return_value={}) as update,
    ):
        dt.now.return_value = fixed
        assert mod.main([]) == 0
    dt.now.assert_called_once_with(mod.EST)
    update.assert_called_once_with("2024-07-03", "2024-07-04")
