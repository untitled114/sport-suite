"""
Unit tests for nba.scripts.loaders.load_nba_games_incremental.

The stats API wrapper, the database connection and execute_values are mocked; team-game
frames are small hand-written tables in the shape the league game finder returns.
"""

import logging
import sys
from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg2
import pytest

import nba.scripts.loaders.load_nba_games_incremental as mod


def _team_row(game_id, matchup, abbrev, pts, game_date="2024-01-10", **over):
    row = {
        "GAME_ID": game_id,
        "GAME_DATE": game_date,
        "MATCHUP": matchup,
        "TEAM_ABBREVIATION": abbrev,
        "PTS": pts,
        "FGM": 40,
        "FGA": 85,
        "FG3M": 12,
        "FG3A": 33,
        "FTM": 18,
        "FTA": 22,
        "REB": 45,
        "AST": 25,
        "TOV": 13,
        "SEASON_TYPE": "Regular Season",
    }
    row.update(over)
    return row


def _game_df(game_id="G1", date_="2024-01-10", home_pts=110, away_pts=104):
    return pd.DataFrame(
        [
            _team_row(game_id, "BOS vs. NYK", "BOS", home_pts, date_),
            _team_row(game_id, "NYK @ BOS", "NYK", away_pts, date_),
        ]
    )


# ---------------------------------------------------------------------------
# get_load_start
# ---------------------------------------------------------------------------
def _start_conn(row):
    conn = MagicMock()
    conn.cursor.return_value.fetchone.return_value = row
    return conn


def test_load_start_is_day_before_earliest_unscored_game():
    conn = _start_conn((date(2024, 1, 10), date(2024, 1, 20)))
    assert mod.get_load_start(conn, 2024, today=date(2024, 2, 1)) == "2024-01-09"


def test_load_start_is_latest_scored_game_when_nothing_unscored():
    conn = _start_conn((None, date(2024, 1, 20)))
    assert mod.get_load_start(conn, 2024, today=date(2024, 2, 1)) == "2024-01-20"


def test_load_start_loads_everything_for_empty_season():
    conn = _start_conn((None, None))
    assert mod.get_load_start(conn, 2024, today=date(2024, 2, 1)) == "2000-01-01"


def test_load_start_passes_season_and_today_to_query():
    conn = _start_conn((None, None))
    mod.get_load_start(conn, 2024, today=date(2024, 2, 1))
    cur = conn.cursor.return_value
    assert cur.execute.call_args[0][1] == (2024, date(2024, 2, 1), 2024)
    cur.close.assert_called_once()


def test_load_start_defaults_today_to_current_eastern_date():
    conn = _start_conn((None, None))
    mod.get_load_start(conn, 2024)
    assert isinstance(conn.cursor.return_value.execute.call_args[0][1][1], date)


# ---------------------------------------------------------------------------
# adopt_existing_ids
# ---------------------------------------------------------------------------
def test_adopt_existing_ids_remaps_games_and_team_logs():
    games = [{"game_id": "NEW", "game_date": "2024-01-10", "home_team": "BOS", "away_team": "NYK"}]
    logs = [{"game_id": "NEW"}, {"game_id": "NEW"}, {"game_id": "OTHER"}]
    existing = {(date(2024, 1, 10), "BOS", "NYK"): "PLACEHOLDER"}
    assert mod.adopt_existing_ids(games, logs, existing) == 1
    assert games[0]["game_id"] == "PLACEHOLDER"
    assert [log["game_id"] for log in logs] == ["PLACEHOLDER", "PLACEHOLDER", "OTHER"]


def test_adopt_existing_ids_ignores_unknown_and_identical_ids():
    games = [
        {"game_id": "A", "game_date": "2024-01-10", "home_team": "BOS", "away_team": "NYK"},
        {"game_id": "B", "game_date": "2024-01-10", "home_team": "LAL", "away_team": "DEN"},
    ]
    existing = {(date(2024, 1, 10), "BOS", "NYK"): "A"}
    assert mod.adopt_existing_ids(games, [], existing) == 0
    assert [g["game_id"] for g in games] == ["A", "B"]


# ---------------------------------------------------------------------------
# build_game_rows
# ---------------------------------------------------------------------------
def test_build_game_rows_makes_one_game_and_two_team_logs():
    games, logs = mod.build_game_rows(_game_df(), 2024, "2024-01-01")
    assert len(games) == 1 and len(logs) == 2
    g = games[0]
    assert (g["game_id"], g["season"], g["season_type"]) == ("G1", 2024, "Regular Season")
    assert (g["home_team"], g["away_team"]) == ("BOS", "NYK")
    assert (g["home_score"], g["away_score"]) == (110, 104)
    assert g["game_date"] == pd.Timestamp("2024-01-10")


def test_build_game_rows_team_logs_carry_box_stats_and_opponent():
    _, logs = mod.build_game_rows(_game_df(), 2024, "2024-01-01")
    home, away = logs
    assert (home["team_abbrev"], home["opponent"], home["is_home"]) == ("BOS", "NYK", True)
    assert (away["team_abbrev"], away["opponent"], away["is_home"]) == ("NYK", "BOS", False)
    assert home["points"] == 110 and away["points"] == 104
    assert home["fg_made"] == 40 and home["three_pt_attempted"] == 33
    assert home["ft_attempted"] == 22 and home["rebounds"] == 45
    assert home["assists"] == 25 and home["turnovers"] == 13


def test_build_game_rows_skips_games_on_or_before_cutoff():
    games, logs = mod.build_game_rows(_game_df(date_="2024-01-10"), 2024, "2024-01-10")
    assert games == [] and logs == []


def test_build_game_rows_missing_scores_become_none():
    df = _game_df()
    df["PTS"] = [None, None]
    df["FGM"] = [float("nan"), 3]
    games, logs = mod.build_game_rows(df, 2024, "2024-01-01")
    assert games[0]["home_score"] is None and games[0]["away_score"] is None
    assert logs[0]["fg_made"] is None and logs[1]["fg_made"] == 3


def test_build_game_rows_skips_game_missing_one_team(caplog):
    df = _game_df().iloc[:1]
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        games, logs = mod.build_game_rows(df, 2024, "2024-01-01")
    assert games == [] and logs == []
    assert "Skipping G1" in caplog.text


def test_build_game_rows_neutral_site_uses_team_after_the_at_sign():
    df = pd.DataFrame(
        [
            _team_row("N1", "ORL @ MIA", "ORL", 99),
            _team_row("N1", "MIA @ ORL", "MIA", 101),
        ]
    )
    # Both rows read "AWAY @ HOME"; the first row's text names MIA as the designated home team.
    games, _ = mod.build_game_rows(df, 2024, "2024-01-01")
    assert (games[0]["home_team"], games[0]["away_team"]) == ("MIA", "ORL")
    assert (games[0]["home_score"], games[0]["away_score"]) == (101, 99)


def test_build_game_rows_without_season_type_column_gives_none():
    df = _game_df().drop(columns=["SEASON_TYPE"])
    games, _ = mod.build_game_rows(df, 2024, "2024-01-01")
    assert games[0]["season_type"] is None


def test_build_game_rows_does_not_modify_input_frame():
    df = _game_df()
    mod.build_game_rows(df, 2024, "2024-01-01")
    assert df["GAME_DATE"].tolist() == ["2024-01-10", "2024-01-10"]


# ---------------------------------------------------------------------------
# load_games_incremental
# ---------------------------------------------------------------------------
def _frames(by_type):
    """Map season type to a frame; missing types return an empty frame."""

    def fake(season, season_type):
        return by_type.get(season_type, pd.DataFrame())

    return fake


def _load(by_type, existing=(), load_start="2024-01-01", **kw):
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = list(existing)
    api = MagicMock()
    api.get_season_games.side_effect = _frames(by_type)
    with (
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "get_load_start", return_value=load_start) as start,
        patch.object(mod, "NBAApiWrapper", return_value=api),
        patch.object(mod, "execute_values") as ev,
    ):
        result = mod.load_games_incremental(**kw)
    return result, conn, cur, api, ev, start


def test_load_requests_every_season_type_and_inserts_both_tables():
    n, conn, cur, api, ev, start = _load({"Regular Season": _game_df()}, season="2023-24")
    assert n == 1
    assert [c[1]["season_type"] for c in api.get_season_games.call_args_list] == list(
        mod.SEASON_TYPES
    )
    assert start.call_args[0][1] == 2024
    assert ev.call_count == 2
    game_rows = ev.call_args_list[0][0][2]
    assert game_rows == [
        ("G1", pd.Timestamp("2024-01-10"), 2024, "Regular Season", "BOS", "NYK", 110, 104)
    ]
    log_rows = ev.call_args_list[1][0][2]
    assert len(log_rows) == 2 and log_rows[0][:3] == ("BOS", "G1", pd.Timestamp("2024-01-10"))
    conn.commit.assert_called_once()
    conn.close.assert_called_once()


def test_load_upsert_statements_name_their_conflict_keys():
    _, _, _, _, ev, _ = _load({"Regular Season": _game_df()}, season="2023-24")
    games_sql = ev.call_args_list[0][0][1]
    logs_sql = ev.call_args_list[1][0][1]
    assert "ON CONFLICT (game_id)" in games_sql
    assert "home_score = COALESCE(EXCLUDED.home_score, games.home_score)" in games_sql
    assert "ON CONFLICT (team_abbrev, game_id, game_date)" in logs_sql
    assert "points = EXCLUDED.points" in logs_sql and "turnovers = EXCLUDED.turnovers" in logs_sql


def test_load_tags_rows_with_their_season_type():
    playoff = _game_df("P1", "2024-04-20")
    n, _, _, _, ev, _ = _load({"Regular Season": _game_df(), "Playoffs": playoff}, season="2023-24")
    assert n == 2
    types = {r[0]: r[3] for r in ev.call_args_list[0][0][2]}
    assert types == {"G1": "Regular Season", "P1": "Playoffs"}


def test_load_returns_zero_when_api_has_no_games(caplog):
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        n, conn, _, _, ev, _ = _load({}, season="2023-24")
    assert n == 0
    ev.assert_not_called()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()
    assert "No games found for 2023-24" in caplog.text


def test_load_returns_zero_when_database_is_up_to_date():
    n, _, _, _, ev, _ = _load(
        {"Regular Season": _game_df()}, load_start="2024-01-10", season="2023-24"
    )
    assert n == 0
    ev.assert_not_called()


def test_load_since_overrides_the_derived_start():
    n, _, _, _, ev, _ = _load(
        {"Regular Season": _game_df()},
        load_start="2024-01-10",
        season="2023-24",
        since="2024-01-01",
    )
    assert n == 1
    assert ev.call_count == 2


def test_load_defaults_to_current_season():
    with patch.object(mod, "current_nba_season", return_value="2025-26"):
        _, _, _, api, _, start = _load({}, season=None)
    assert api.get_season_games.call_args[1]["season"] == "2025-26"
    assert start.call_args[0][1] == 2026


def test_load_adopts_stored_placeholder_ids(caplog):
    existing = [(date(2024, 1, 10), "BOS", "NYK", "PLACEHOLDER")]
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        n, _, cur, _, ev, _ = _load({"Regular Season": _game_df()}, existing, season="2023-24")
    assert n == 1
    assert ev.call_args_list[0][0][2][0][0] == "PLACEHOLDER"
    assert {r[1] for r in ev.call_args_list[1][0][2]} == {"PLACEHOLDER"}
    assert "1 games fill rows stored earlier" in caplog.text
    assert cur.execute.call_args[0][1] == ("2024-01-01",)


def test_load_with_only_unusable_games_writes_nothing():
    bad = _game_df().iloc[:1]
    n, conn, _, _, ev, _ = _load({"Regular Season": bad}, season="2023-24")
    assert n == 1
    ev.assert_not_called()
    conn.commit.assert_called_once()


def test_load_rolls_back_and_reraises_on_database_error(caplog):
    conn = MagicMock()
    api = MagicMock()
    api.get_season_games.side_effect = _frames({"Regular Season": _game_df()})
    with (
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "get_load_start", return_value="2024-01-01"),
        patch.object(mod, "NBAApiWrapper", return_value=api),
        patch.object(mod, "execute_values", side_effect=psycopg2.Error("fk")),
        caplog.at_level(logging.ERROR, logger=mod.logger.name),
    ):
        with pytest.raises(psycopg2.Error):
            mod.load_games_incremental("2023-24")
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()
    assert "Error loading games" in caplog.text


@pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
def test_load_rolls_back_and_reraises_on_transport_error(exc, caplog):
    conn = MagicMock()
    api = MagicMock()
    api.get_season_games.side_effect = exc
    with (
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "get_load_start", return_value="2024-01-01"),
        patch.object(mod, "NBAApiWrapper", return_value=api),
        patch.object(mod, "execute_values") as ev,
        caplog.at_level(logging.ERROR, logger=mod.logger.name),
    ):
        with pytest.raises(type(exc)):
            mod.load_games_incremental("2023-24")
    ev.assert_not_called()
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()
    assert "Error loading games" in caplog.text


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def test_main_returns_zero_and_passes_arguments(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2023-24", "--since", "2024-01-01"])
    with patch.object(mod, "load_games_incremental", return_value=3) as load:
        assert mod.main() == 0
    load.assert_called_once_with("2023-24", since="2024-01-01")


def test_main_returns_zero_when_nothing_new(monkeypatch, caplog):
    monkeypatch.setattr(sys, "argv", ["prog"])
    with (
        patch.object(mod, "load_games_incremental", return_value=0) as load,
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        assert mod.main() == 0
    load.assert_called_once_with(None, since=None)
    assert "No new games to load" in caplog.text


def test_main_returns_one_on_loader_error(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog"])
    with patch.object(mod, "load_games_incremental", side_effect=ValueError("bad")):
        assert mod.main() == 1


@pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
def test_main_returns_one_on_transport_error(monkeypatch, caplog, exc):
    monkeypatch.setattr(sys, "argv", ["prog"])
    with (
        patch.object(mod, "load_games_incremental", side_effect=exc),
        caplog.at_level(logging.ERROR, logger=mod.logger.name),
    ):
        assert mod.main() == 1
    assert "Failed:" in caplog.text
