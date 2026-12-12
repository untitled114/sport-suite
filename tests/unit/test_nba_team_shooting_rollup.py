"""Team shooting totals are filled in by summing the players' box scores for each team game."""

import logging
import runpy
from datetime import date
from unittest.mock import MagicMock

import psycopg2
import pytest

from nba.scripts.loaders import aggregate_team_shooting_from_players as agg
from nba.sql import named_query


class _Env:
    def __init__(self, monkeypatch):
        self.players_conn = MagicMock()
        self.games_conn = MagicMock()
        self.players_cur = self.players_conn.cursor.return_value
        self.games_cur = self.games_conn.cursor.return_value
        self.execute_batch = MagicMock()
        monkeypatch.setattr(
            agg.psycopg2, "connect", MagicMock(side_effect=[self.players_conn, self.games_conn])
        )
        monkeypatch.setattr(agg, "execute_batch", self.execute_batch)


@pytest.fixture
def env(monkeypatch):
    return _Env(monkeypatch)


TOTALS_AAA = (41, 88, 12, 33, 18, 22, 45, 25, 13)
LOGS = [
    (101, "AAA", "0022500001", date(2025, 11, 1)),
    (102, "BBB", "0022500001", date(2025, 11, 1)),
]


def test_nothing_to_fix_stops_after_the_count(env, caplog):
    """When no team game is missing shooting totals no further query runs."""
    env.games_cur.fetchone.return_value = (0,)
    with caplog.at_level(logging.INFO, logger=agg.logger.name):
        agg.aggregate_team_shooting_stats()
    assert env.games_cur.execute.call_count == 1
    assert "All team game logs already have shooting stats!" in caplog.text
    env.players_conn.close.assert_called_once_with()
    env.games_conn.close.assert_called_once_with()


def test_player_sums_become_one_update_per_team_game(env):
    """Each team game gets the nine totals in column order followed by its log id."""
    env.games_cur.fetchone.side_effect = [(2,), (1,)]
    env.games_cur.fetchall.return_value = LOGS
    env.players_cur.fetchone.side_effect = [TOTALS_AAA, None]
    agg.aggregate_team_shooting_stats()
    assert env.execute_batch.call_count == 1
    args, kwargs = env.execute_batch.call_args
    assert args[0] is env.games_cur
    assert "WHERE game_log_id = %s" in args[1]
    assert args[2] == [(41, 88, 12, 33, 18, 22, 45, 25, 13, 101)]
    assert kwargs == {"page_size": 1000}
    env.games_conn.commit.assert_called_once_with()


def test_player_query_gets_team_and_game_date(env):
    """The player box score query is called with (team, game date) for every team game."""
    env.games_cur.fetchone.side_effect = [(2,), (0,)]
    env.games_cur.fetchall.return_value = LOGS
    env.players_cur.fetchone.return_value = TOTALS_AAA
    agg.aggregate_team_shooting_stats()
    calls = env.players_cur.execute.call_args_list
    assert calls[0][0] == (named_query("team_box_from_player_box"), ("AAA", date(2025, 11, 1)))
    assert calls[1][0] == (named_query("team_box_from_player_box"), ("BBB", date(2025, 11, 1)))


def test_all_filled_logs_the_success_message(env, caplog):
    """No remaining gaps logs that every team game now has totals."""
    env.games_cur.fetchone.side_effect = [(1,), (0,)]
    env.games_cur.fetchall.return_value = LOGS[:1]
    env.players_cur.fetchone.return_value = TOTALS_AAA
    with caplog.at_level(logging.INFO, logger=agg.logger.name):
        agg.aggregate_team_shooting_stats()
    assert "Updated 1 team game logs" in caplog.text
    assert "All team game logs now have shooting stats!" in caplog.text


def test_games_without_player_data_are_counted_and_warned(env, caplog):
    """A team game with no player rows is skipped and the remaining count is reported."""
    env.games_cur.fetchone.side_effect = [(2,), (1,)]
    env.games_cur.fetchall.return_value = LOGS
    env.players_cur.fetchone.side_effect = [TOTALS_AAA, None]
    with caplog.at_level(logging.WARNING, logger=agg.logger.name):
        agg.aggregate_team_shooting_stats()
    assert "No player data for BBB in game 0022500001 on 2025-11-01" in caplog.text
    assert "Failed to find player data for 1 team game logs" in caplog.text
    assert "1 team game logs still missing shooting stats" in caplog.text


def test_a_row_of_nulls_counts_as_no_data(env):
    """An aggregate whose first total is NULL is treated as missing."""
    env.games_cur.fetchone.side_effect = [(1,), (1,)]
    env.games_cur.fetchall.return_value = LOGS[:1]
    env.players_cur.fetchone.return_value = (None,) * 9
    agg.aggregate_team_shooting_stats()
    env.execute_batch.assert_not_called()
    env.games_conn.commit.assert_not_called()


def test_only_the_first_ten_failures_are_logged_individually(env, caplog):
    """Twelve failed games give ten individual warnings and one failure total of twelve."""
    logs = [(i, "AAA", f"00225{i:05d}", date(2025, 11, 1)) for i in range(12)]
    env.games_cur.fetchone.side_effect = [(12,), (12,)]
    env.games_cur.fetchall.return_value = logs
    env.players_cur.fetchone.return_value = None
    with caplog.at_level(logging.WARNING, logger=agg.logger.name):
        agg.aggregate_team_shooting_stats()
    assert caplog.text.count("No player data for") == 10
    assert "Failed to find player data for 12 team game logs" in caplog.text


def test_progress_is_logged_every_500_games(env, caplog):
    """A run of 500 team games logs 'Progress: 500/500 (100%)'."""
    logs = [(i, "AAA", "0022500001", date(2025, 11, 1)) for i in range(500)]
    env.games_cur.fetchone.side_effect = [(500,), (0,)]
    env.games_cur.fetchall.return_value = logs
    env.players_cur.fetchone.return_value = TOTALS_AAA
    with caplog.at_level(logging.INFO, logger=agg.logger.name):
        agg.aggregate_team_shooting_stats()
    assert "Progress: 500/500 (100%)" in caplog.text
    assert len(env.execute_batch.call_args[0][2]) == 500


def test_database_error_rolls_back_and_closes(env, caplog):
    """A failing update is logged, rolled back, re-raised, and both connections close."""
    env.games_cur.fetchone.side_effect = [(1,)]
    env.games_cur.fetchall.return_value = LOGS[:1]
    env.players_cur.fetchone.return_value = TOTALS_AAA
    env.execute_batch.side_effect = psycopg2.OperationalError("lost")
    with caplog.at_level(logging.ERROR, logger=agg.logger.name):
        with pytest.raises(psycopg2.OperationalError):
            agg.aggregate_team_shooting_stats()
    env.games_conn.rollback.assert_called_once_with()
    env.games_conn.commit.assert_not_called()
    assert "Error: lost" in caplog.text
    env.players_conn.close.assert_called_once_with()
    env.games_conn.close.assert_called_once_with()


def test_main_runs_the_aggregation(monkeypatch, caplog):
    """main announces the run, aggregates once, and says it is done."""
    aggregate = MagicMock()
    monkeypatch.setattr(agg, "aggregate_team_shooting_stats", aggregate)
    with caplog.at_level(logging.INFO, logger=agg.logger.name):
        agg.main()
    aggregate.assert_called_once_with()
    assert "AGGREGATING TEAM SHOOTING STATS FROM PLAYER GAME LOGS" in caplog.text
    assert "Done!" in caplog.text


def test_running_the_file_as_a_script_calls_main(monkeypatch):
    """Executing the module as a script connects to the databases first."""
    monkeypatch.setattr(
        psycopg2, "connect", MagicMock(side_effect=psycopg2.OperationalError("refused"))
    )
    with pytest.raises(psycopg2.OperationalError):
        runpy.run_path(agg.__file__, run_name="__main__")
