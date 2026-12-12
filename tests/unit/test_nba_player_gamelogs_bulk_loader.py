"""
Unit tests for nba.scripts.loaders.load_player_gamelogs_bulk.

The stats API wrapper, the database connection and execute_values are mocked; season
tables and game log rows are small hand-written frames.
"""

import logging
import sys
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg2
import pytest

import nba.scripts.loaders.load_player_gamelogs_bulk as mod


def _log(**over):
    row = {
        "Game_ID": "0022300001",
        "GAME_DATE": "2023-10-24",
        "MATCHUP": "LAL @ DEN",
        "MIN": 35,
        "PTS": 20,
        "REB": 5,
        "AST": 7,
        "STL": 1,
        "BLK": 0,
        "TOV": 3,
        "FG3M": 2,
        "FGM": 8,
        "FGA": 15,
        "FG3A": 6,
        "FTM": 2,
        "FTA": 3,
        "PLUS_MINUS": -4,
    }
    row.update(over)
    return row


def _setup(stats, logs, profile_ids=(1,)):
    """Return (api, conn, cur) mocks wired for one season load."""
    api = MagicMock()
    api.get_player_season_stats.return_value = stats
    api.get_player_game_logs.return_value = logs
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = [(i,) for i in profile_ids]
    return api, conn, cur


def _run(api, conn, **kw):
    with (
        patch.object(mod, "NBAApiWrapper", return_value=api),
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "execute_values") as ev,
    ):
        total = mod.load_game_logs_for_season("2023-24", **kw)
    return total, ev


def _stats(rows):
    return pd.DataFrame(rows, columns=["PLAYER_ID", "PLAYER_NAME", "MIN"])


def test_empty_season_stats_returns_zero_and_closes_connection():
    api, conn, cur = _setup(pd.DataFrame(), pd.DataFrame())
    total, ev = _run(api, conn)
    assert total == 0
    ev.assert_not_called()
    conn.close.assert_called_once()


def test_inserts_exact_row_for_away_game():
    api, conn, cur = _setup(_stats([(1, "Ann Lee", 30.0)]), pd.DataFrame([_log()]))
    total, ev = _run(api, conn)
    assert total == 1
    rows = ev.call_args[0][2]
    assert rows == [
        (
            1,
            "0022300001",
            pd.Timestamp("2023-10-24"),
            2024,
            "LAL",
            "DEN",
            False,
            35,
            20,
            5,
            7,
            1,
            0,
            3,
            2,
            8,
            15,
            6,
            2,
            3,
            -4,
        )
    ]
    conn.commit.assert_called_once()


def test_home_game_matchup_is_parsed():
    api, conn, _ = _setup(
        _stats([(1, "Ann Lee", 30.0)]), pd.DataFrame([_log(MATCHUP="LAL vs. BOS")])
    )
    _, ev = _run(api, conn)
    row = ev.call_args[0][2][0]
    assert row[4:7] == ("LAL", "BOS", True)


def test_unrecognised_matchup_gives_no_teams():
    api, conn, _ = _setup(_stats([(1, "Ann Lee", 30.0)]), pd.DataFrame([_log(MATCHUP="LAL BOS")]))
    _, ev = _run(api, conn)
    assert ev.call_args[0][2][0][4:7] == (None, None, False)


def test_missing_minutes_and_plus_minus_default_to_zero():
    api, conn, _ = _setup(
        _stats([(1, "Ann Lee", 30.0)]),
        pd.DataFrame([_log(MIN=None, PLUS_MINUS=None), _log(MIN=" ", Game_ID="2")]),
    )
    _, ev = _run(api, conn)
    rows = ev.call_args[0][2]
    assert rows[0][7] == 0 and rows[0][-1] == 0
    assert rows[1][7] == 0


def test_player_not_in_profile_is_skipped(caplog):
    api, conn, _ = _setup(
        _stats([(1, "Ann Lee", 30.0), (2, "Bo Ray", 20.0)]), pd.DataFrame([_log()])
    )
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        total, ev = _run(api, conn)
    assert total == 1
    api.get_player_game_logs.assert_called_once_with(player_id=1, season="2023-24")
    assert "Skipping Bo Ray (ID=2)" in caplog.text
    assert "Players skipped (not in profile): 1" in caplog.text


def test_players_below_one_minute_per_game_are_dropped():
    api, conn, _ = _setup(_stats([(1, "Ann Lee", 0.5), (2, "Bo Ray", "bad")]), pd.DataFrame())
    _run(api, conn, limit=10)
    api.get_player_game_logs.assert_not_called()


def test_limit_keeps_players_with_highest_minutes():
    stats = _stats([(1, "A", 10.0), (2, "B", 30.0), (3, "C", 20.0)])
    api, conn, _ = _setup(stats, pd.DataFrame(), profile_ids=(1, 2, 3))
    _run(api, conn, limit=2)
    ids = [c[1]["player_id"] for c in api.get_player_game_logs.call_args_list]
    assert ids == [2, 3]


def test_without_minutes_column_takes_head_of_frame():
    stats = pd.DataFrame({"PLAYER_ID": [1, 2], "PLAYER_NAME": ["A", "B"]})
    api, conn, _ = _setup(stats, pd.DataFrame(), profile_ids=(1, 2))
    _run(api, conn, limit=1)
    assert api.get_player_game_logs.call_count == 1
    assert api.get_player_game_logs.call_args[1]["player_id"] == 1


def test_player_with_no_game_logs_is_not_inserted(caplog):
    api, conn, _ = _setup(_stats([(1, "Ann Lee", 30.0)]), pd.DataFrame())
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        total, ev = _run(api, conn)
    assert total == 0
    ev.assert_not_called()
    assert "No game logs found" in caplog.text


def test_unparseable_row_is_skipped_and_good_rows_kept(caplog):
    logs = pd.DataFrame([_log(PTS="n/a"), _log(Game_ID="2")])
    api, conn, _ = _setup(_stats([(1, "Ann Lee", 30.0)]), logs)
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        total, ev = _run(api, conn)
    assert total == 1
    assert [r[1] for r in ev.call_args[0][2]] == ["2"]
    assert "Skipping game log row" in caplog.text


def test_all_rows_invalid_means_nothing_inserted(caplog):
    api, conn, _ = _setup(_stats([(1, "Ann Lee", 30.0)]), pd.DataFrame([_log(PTS="n/a")]))
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        total, ev = _run(api, conn)
    assert total == 0
    ev.assert_not_called()
    assert "No valid game logs to insert" in caplog.text


def test_insert_failure_rolls_back_and_continues(caplog):
    stats = _stats([(1, "A", 30.0), (2, "B", 20.0)])
    api, conn, _ = _setup(stats, pd.DataFrame([_log()]), profile_ids=(1, 2))
    with (
        patch.object(mod, "NBAApiWrapper", return_value=api),
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "execute_values", side_effect=[psycopg2.Error("fk"), None]),
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        total = mod.load_game_logs_for_season("2023-24")
    assert total == 1
    conn.rollback.assert_called_once()
    assert "Insert failed" in caplog.text
    assert "Players failed: 1" in caplog.text


def test_api_failure_for_one_player_counts_as_failed(caplog):
    stats = _stats([(1, "A", 30.0), (2, "B", 20.0)])
    api, conn, _ = _setup(stats, pd.DataFrame([_log()]), profile_ids=(1, 2))
    api.get_player_game_logs.side_effect = [ValueError("bad payload"), pd.DataFrame([_log()])]
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        total, _ = _run(api, conn)
    assert total == 1
    assert "Failed to load player 1" in caplog.text


@pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
def test_transport_failure_for_one_player_counts_as_failed(exc, caplog):
    stats = _stats([(1, "A", 30.0), (2, "B", 20.0)])
    api, conn, _ = _setup(stats, pd.DataFrame([_log()]), profile_ids=(1, 2))
    api.get_player_game_logs.side_effect = [exc, pd.DataFrame([_log()])]
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        total, ev = _run(api, conn)
    assert total == 1
    assert ev.call_count == 1
    assert "Failed to load player 1" in caplog.text
    assert "Players failed: 1" in caplog.text
    conn.close.assert_called_once()


def test_connection_closed_when_stats_fetch_raises():
    api, conn, _ = _setup(pd.DataFrame(), pd.DataFrame())
    api.get_player_season_stats.side_effect = RuntimeError("api down")
    with pytest.raises(RuntimeError):
        _run(api, conn)
    conn.close.assert_called_once()


def test_upsert_statement_targets_game_log_key():
    api, conn, _ = _setup(_stats([(1, "A", 30.0)]), pd.DataFrame([_log()]))
    _, ev = _run(api, conn)
    sql = ev.call_args[0][1]
    assert "ON CONFLICT (player_id, game_id, game_date)" in sql
    assert "plus_minus = EXCLUDED.plus_minus" in sql


def test_main_loads_each_requested_season(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2022-23", "2023-24"])
    with patch.object(mod, "load_game_logs_for_season") as load:
        mod.main()
    assert [c[0][0] for c in load.call_args_list] == ["2022-23", "2023-24"]
    assert load.call_args[1] == {"min_minutes": 100, "limit": 600}


def test_main_defaults_to_current_season(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog"])
    with (
        patch.object(mod, "current_nba_season", return_value="2025-26"),
        patch.object(mod, "load_game_logs_for_season") as load,
    ):
        mod.main()
    assert load.call_args[0][0] == "2025-26"


def test_main_logs_and_reraises_database_errors(monkeypatch, caplog):
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2023-24"])
    with (
        patch.object(mod, "load_game_logs_for_season", side_effect=ValueError("bad")),
        caplog.at_level(logging.ERROR, logger=mod.logger.name),
    ):
        with pytest.raises(ValueError):
            mod.main()
    assert "Loading failed: bad" in caplog.text


@pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
def test_main_logs_and_reraises_transport_errors(monkeypatch, caplog, exc):
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2023-24"])
    with (
        patch.object(mod, "load_game_logs_for_season", side_effect=exc),
        caplog.at_level(logging.ERROR, logger=mod.logger.name),
    ):
        with pytest.raises(type(exc)):
            mod.main()
    assert "Loading failed:" in caplog.text
