"""Team rolling stats are ten-game averages taken strictly from games before each date."""

import logging
import runpy
import sys
from datetime import date, datetime
from unittest.mock import MagicMock

import psycopg2
import pytest

from nba.scripts.loaders import compute_team_rolling_stats as rolling
from nba.sql import named_query


def _game(team, day, pts, opp, game_date=None):
    return {
        "team_abbrev": team,
        "game_date": game_date or date(2025, 11, day),
        "team_pts": pts,
        "opp_pts": opp,
    }


FIVE = [
    _game("AAA", 1, 100, 90),
    _game("AAA", 3, 110, 100),
    _game("AAA", 5, 90, 100),
    _game("AAA", 7, 120, 110),
    _game("AAA", 9, 105, 105),
]


def test_a_team_needs_three_prior_games_before_a_row_is_written():
    """Five games give rows for the 4th and 5th game only."""
    rows = rolling.compute_rolling_stats(FIVE)
    assert [r[1] for r in rows] == [date(2025, 11, 7), date(2025, 11, 9)]


def test_row_for_the_fourth_game_uses_only_the_first_three():
    """Window (100-90, 110-100, 90-100): averages, 2 wins, pace and ratings by hand."""
    # Possessions per game: 190/2/1.12 = 84.8214, 210/2/1.12 = 93.75, 84.8214 -> mean 87.7976.
    # Offensive: 117.8947, 117.3333, 106.1053 -> 113.7778; defensive: 106.1053, 106.6667,
    # 117.8947 -> 110.2222; net = 3.5556.
    row = rolling.compute_rolling_stats(FIVE)[0]
    assert row == (
        "AAA",
        date(2025, 11, 7),
        10,
        3,
        100.0,
        96.67,
        87.8,
        113.78,
        110.22,
        3.56,
        2,
        1,
        0.6667,
    )


def test_row_for_the_fifth_game_adds_the_fourth_to_the_window():
    """Window of 4 games: 430/4 scored, 400/4 allowed, 3 wins, 1 loss."""
    row = rolling.compute_rolling_stats(FIVE)[1]
    assert row[3] == 4
    assert row[4] == 105.0
    assert row[5] == 100.0
    assert row[10:] == (3, 1, 0.75)
    assert row[7] > row[8]


def test_a_tied_score_counts_as_a_loss():
    """A window game with equal scores is not a win."""
    games = [_game("AAA", d, 100, 100) for d in range(1, 5)]
    row = rolling.compute_rolling_stats(games)[0]
    assert row[10:] == (0, 3, 0.0)
    assert row[9] == 0.0


def test_window_holds_the_ten_most_recent_prior_games():
    """With 12 games the 12th game's window is games 2 to 11 (points 2..11, mean 6.5)."""
    games = [_game("AAA", d, 100 + d, 100) for d in range(1, 13)]
    last = rolling.compute_rolling_stats(games)[-1]
    assert last[1] == date(2025, 11, 12)
    assert last[3] == 10
    assert last[4] == 106.5
    assert last[10:] == (10, 0, 1.0)


def test_start_date_drops_earlier_rows_but_keeps_earlier_games_in_windows():
    """Rows start at the cut-off date, yet the window still reaches back before it."""
    rows = rolling.compute_rolling_stats(FIVE, start_date=date(2025, 11, 9))
    assert [r[1] for r in rows] == [date(2025, 11, 9)]
    assert rows[0][3] == 4


def test_teams_are_computed_separately_and_in_name_order():
    """Rows for team BBB come after AAA and use BBB's own games."""
    games = FIVE + [_game("BBB", d, 80, 70) for d in range(1, 5)]
    rows = rolling.compute_rolling_stats(games)
    assert [r[0] for r in rows] == ["AAA", "AAA", "BBB"]
    assert rows[2][4:6] == (80.0, 70.0)
    assert rows[2][10:] == (3, 0, 1.0)


def test_scoreless_games_leave_pace_and_ratings_empty():
    """Zero total points gives no possessions, so pace and ratings are None."""
    games = [_game("AAA", d, 0, 0) for d in range(1, 5)]
    row = rolling.compute_rolling_stats(games)[0]
    assert row[4:10] == (0.0, 0.0, None, None, None, None)
    assert row[10:] == (0, 3, 0.0)


def test_same_day_games_keep_the_later_row(caplog):
    """Two games on one date produce one row, the one that includes the earlier game."""
    games = [
        _game("AAA", 1, 100, 90),
        _game("AAA", 2, 100, 90),
        _game("AAA", 3, 100, 90),
        _game("AAA", 4, 100, 90),
        _game("AAA", 4, 120, 90),
    ]
    with caplog.at_level(logging.INFO, logger=rolling.logger.name):
        rows = rolling.compute_rolling_stats(games)
    assert [r[1] for r in rows] == [date(2025, 11, 4)]
    assert rows[0][3] == 4
    assert "Deduplicated 2 -> 1 rows" in caplog.text


def test_empty_history_gives_no_rows():
    """No games, no rows."""
    assert rolling.compute_rolling_stats([]) == []


def test_progress_is_logged_every_ten_teams(caplog):
    """Ten teams trigger one progress message."""
    games = [_game(f"T{i:02d}", 1, 100, 90) for i in range(10)]
    with caplog.at_level(logging.INFO, logger=rolling.logger.name):
        rolling.compute_rolling_stats(games)
    assert "Processed 10/10 teams" in caplog.text


def test_history_query_returns_dicts_keyed_by_column_name():
    """Rows from the cursor are zipped with the column names of its description."""
    cursor = MagicMock()
    cursor.description = [("team_abbrev",), ("game_date",), ("team_pts",), ("opp_pts",)]
    cursor.fetchall.return_value = [("AAA", date(2025, 11, 1), 100, 90)]
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    history = rolling.get_team_game_history(conn)
    cursor.execute.assert_called_once_with(named_query("team_games_with_opponent_points"))
    assert history == [
        {"team_abbrev": "AAA", "game_date": date(2025, 11, 1), "team_pts": 100, "opp_pts": 90}
    ]


@pytest.fixture
def team_conn():
    conn = MagicMock()
    conn.autocommit = True
    return conn


def test_upsert_with_no_rows_writes_nothing(team_conn, caplog):
    """An empty list returns 0 and does not touch the connection."""
    with caplog.at_level(logging.WARNING, logger=rolling.logger.name):
        assert rolling.upsert_rolling_stats(team_conn, []) == 0
    team_conn.cursor.assert_not_called()
    assert "No rows to insert" in caplog.text


def test_upsert_sends_batches_of_1000_and_commits(team_conn, monkeypatch):
    """2500 rows go out as 1000, 1000 and 500, then one commit."""
    execute_values = MagicMock()
    monkeypatch.setattr(rolling, "execute_values", execute_values)
    rows = [("AAA", i) for i in range(2500)]
    assert rolling.upsert_rolling_stats(team_conn, rows) == 2500
    sizes = [len(call[0][2]) for call in execute_values.call_args_list]
    assert sizes == [1000, 1000, 500]
    assert execute_values.call_args_list[0][0][1] == named_query("team_rolling_stats_upsert")
    team_conn.commit.assert_called_once_with()
    assert team_conn.autocommit is True


def test_upsert_disables_autocommit_during_the_write(team_conn, monkeypatch):
    """Autocommit is off while rows are written and restored afterwards."""
    seen = []
    monkeypatch.setattr(
        rolling, "execute_values", lambda cur, sql, batch: seen.append(team_conn.autocommit)
    )
    rolling.upsert_rolling_stats(team_conn, [("AAA", 1)])
    assert seen == [False]
    assert team_conn.autocommit is True


def test_upsert_failure_rolls_back_and_restores_autocommit(team_conn, monkeypatch):
    """A failing batch rolls back, re-raises and restores autocommit."""
    monkeypatch.setattr(
        rolling, "execute_values", MagicMock(side_effect=psycopg2.OperationalError("lost"))
    )
    with pytest.raises(psycopg2.OperationalError):
        rolling.upsert_rolling_stats(team_conn, [("AAA", 1)])
    team_conn.rollback.assert_called_once_with()
    team_conn.commit.assert_not_called()
    assert team_conn.autocommit is True


class _FixedNow(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 15, 12, 0, tzinfo=tz)


@pytest.fixture
def main_env(monkeypatch):
    games_conn, team_conn = MagicMock(), MagicMock()
    team_conn.cursor.return_value.__enter__.return_value.fetchone.side_effect = [
        (7,),
        (date(2025, 11, 7), date(2025, 11, 9)),
        (2,),
    ]
    monkeypatch.setattr(rolling.psycopg2, "connect", MagicMock(side_effect=[games_conn, team_conn]))
    monkeypatch.setattr(rolling, "get_games_db_config", lambda: {"dbname": "games"})
    monkeypatch.setattr(rolling, "get_team_db_config", lambda: {"dbname": "teams"})
    monkeypatch.setattr(rolling, "datetime", _FixedNow)
    monkeypatch.setattr(rolling, "get_team_game_history", MagicMock(return_value=["history"]))
    compute = MagicMock(return_value=[("row",)])
    monkeypatch.setattr(rolling, "compute_rolling_stats", compute)
    upsert = MagicMock(return_value=1)
    monkeypatch.setattr(rolling, "upsert_rolling_stats", upsert)
    return {"games": games_conn, "teams": team_conn, "compute": compute, "upsert": upsert}


def test_main_default_is_a_full_backfill_from_october_2023(main_env, monkeypatch, caplog):
    """No flags start the backfill at 2023-10-01, upsert the rows and log the table summary."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    with caplog.at_level(logging.INFO, logger=rolling.logger.name):
        rolling.main()
    main_env["compute"].assert_called_once_with(["history"], start_date=date(2023, 10, 1))
    main_env["upsert"].assert_called_once_with(main_env["teams"], [("row",)])
    assert "Table summary: 7 rows, 2 teams, dates 2025-11-07 to 2025-11-09" in caplog.text
    assert main_env["games"].autocommit is True
    main_env["games"].close.assert_called_once_with()
    main_env["teams"].close.assert_called_once_with()


def test_main_custom_start_date(main_env, monkeypatch):
    """--start-date is parsed as a calendar date."""
    monkeypatch.setattr(sys, "argv", ["prog", "--start-date", "2025-10-01"])
    rolling.main()
    assert main_env["compute"].call_args[1] == {"start_date": date(2025, 10, 1)}


def test_main_incremental_looks_back_the_given_days(main_env, monkeypatch):
    """--incremental --days 7 on 2026-03-15 starts at 2026-03-08."""
    monkeypatch.setattr(sys, "argv", ["prog", "--incremental", "--days", "7"])
    rolling.main()
    assert main_env["compute"].call_args[1] == {"start_date": date(2026, 3, 8)}


def test_main_incremental_defaults_to_14_days(main_env, monkeypatch):
    """The default look-back is 14 days: 2026-03-01."""
    monkeypatch.setattr(sys, "argv", ["prog", "--incremental"])
    rolling.main()
    assert main_env["compute"].call_args[1] == {"start_date": date(2026, 3, 1)}


def test_main_with_no_rows_skips_the_upsert(main_env, monkeypatch, caplog):
    """When nothing is computed the upsert is not called."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    main_env["compute"].return_value = []
    with caplog.at_level(logging.INFO, logger=rolling.logger.name):
        rolling.main()
    main_env["upsert"].assert_not_called()
    assert "nothing to insert" in caplog.text


def test_main_closes_both_connections_when_a_step_fails(main_env, monkeypatch):
    """A failing computation still closes both connections."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    main_env["compute"].side_effect = ValueError("bad")
    with pytest.raises(ValueError):
        rolling.main()
    main_env["games"].close.assert_called_once_with()
    main_env["teams"].close.assert_called_once_with()


def test_running_the_file_as_a_script_calls_main(monkeypatch):
    """Executing the module as a script reaches main, which connects to the databases."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    monkeypatch.setattr(
        psycopg2, "connect", MagicMock(side_effect=psycopg2.OperationalError("refused"))
    )
    with pytest.raises(psycopg2.OperationalError):
        runpy.run_path(rolling.__file__, run_name="__main__")
