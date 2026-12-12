"""Team season stats combine pace, shooting and home/away scoring into one row per team."""

import logging
import runpy
import sys
from unittest.mock import MagicMock

import psycopg2
import pytest

from nba.scripts.loaders import calculate_team_stats as cts
from nba.sql import named_query


class _Env:
    """Two mocked connections: the games one carries scripted query results."""

    def __init__(self, monkeypatch):
        self.games_conn = MagicMock()
        self.team_conn = MagicMock()
        self.games_cur = self.games_conn.cursor.return_value
        self.execute_values = MagicMock()
        monkeypatch.setattr(
            cts.psycopg2, "connect", MagicMock(side_effect=[self.games_conn, self.team_conn])
        )
        monkeypatch.setattr(cts, "execute_values", self.execute_values)

    def script(self, fetchall, fetchone):
        self.games_cur.fetchall.side_effect = fetchall
        self.games_cur.fetchone.side_effect = fetchone

    def inserted(self):
        return self.execute_values.call_args[0][2]


@pytest.fixture
def env(monkeypatch):
    return _Env(monkeypatch)


PACE_AAA = [("AAA", 82, 100.0, 0.58, 0.5)]
RECORD_AAA = [("AAA", 82, 50, 32)]


def test_full_season_row_for_one_team(env):
    """110 and 105 scored over 40 home and 42 away games give 107.44 offence and 98.98 defence."""
    # Scored: (110*40 + 105*42) / 82 = 8810 / 82 = 107.439; allowed: (100*40 + 98*42) / 82
    # = 8116 / 82 = 98.976; with pace 100.0 those are the ratings; net = 8.463.
    env.script([PACE_AAA, RECORD_AAA], [(40, 110.0, 100.0), (42, 105.0, 98.0)])
    cts.calculate_team_season_stats([2025])
    assert env.inserted() == [
        ("AAA", 2025, 82, 50, 32, 8.46, 0.58, 0.5, 100.0, 107.44, 98.98)
        + (None, None, None, None, None, None)
    ]
    env.team_conn.commit.assert_called_once_with()
    env.games_conn.close.assert_called_once_with()
    env.team_conn.close.assert_called_once_with()


def test_ratings_scale_with_pace(env):
    """The same scoring at pace 50.0 doubles both ratings: 100.0 and 50.0 per 100 possessions."""
    env.script(
        [[("AAA", 10, 50.0, None, None)], [("AAA", 10, 6, 4)]],
        [(5, 50.0, 25.0), (5, 50.0, 25.0)],
    )
    cts.calculate_team_season_stats([2025])
    row = env.inserted()[0]
    assert row[5] == 50.0
    assert row[8:11] == (50.0, 100.0, 50.0)


def test_missing_shooting_figures_stay_empty(env):
    """True shooting and rebounding stay None when the query returns NULL."""
    env.script([[("AAA", 2, 100.0, None, None)], RECORD_AAA], [(1, 100.0, 90.0), (1, 100.0, 90.0)])
    cts.calculate_team_season_stats([2025])
    row = env.inserted()[0]
    assert row[6:8] == (None, None)


def test_shooting_percentages_are_rounded_to_four_places(env):
    """0.583333 becomes 0.5833 and 0.512345 becomes 0.5123."""
    env.script(
        [[("AAA", 2, 100.0, 0.583333, 0.512345)], RECORD_AAA],
        [(1, 100.0, 90.0), (1, 100.0, 90.0)],
    )
    cts.calculate_team_season_stats([2025])
    assert env.inserted()[0][6:8] == (0.5833, 0.5123)


def test_team_without_a_record_gets_no_games_or_wins(env):
    """A team missing from the record query has no games played, wins or losses."""
    env.script([PACE_AAA, []], [(1, 100.0, 90.0), (1, 100.0, 90.0)])
    cts.calculate_team_season_stats([2025])
    assert env.inserted()[0][2:5] == (None, None, None)


def test_home_only_team_uses_just_its_home_average(env):
    """A team with no away games takes its home averages unchanged."""
    env.script([PACE_AAA, RECORD_AAA], [(4, 120.0, 110.0), (0, None, None)])
    cts.calculate_team_season_stats([2025])
    row = env.inserted()[0]
    assert row[9:11] == (120.0, 110.0)
    assert row[5] == 10.0


def test_zero_pace_gives_null_ratings_without_error_when_debug_logging(env, caplog):
    """Pace 0 leaves offensive, defensive and net rating NULL and the debug line still logs."""
    env.script([[("AAA", 10, 0.0, 0.58, 0.5)], RECORD_AAA], [(1, 100.0, 90.0), (1, 100.0, 90.0)])
    with caplog.at_level(logging.DEBUG, logger=cts.logger.name):
        cts.calculate_team_season_stats([2025])
    row = env.inserted()[0]
    assert row[5] is None
    assert row[8:11] == (0.0, None, None)
    assert "AAA: 2 games, Pace=0.0, OffRtg=None, DefRtg=None" in caplog.text


def test_zero_points_scored_stores_a_zero_offensive_rating(env):
    """A team that scored 0 on average has offensive rating 0.0, not NULL; defence 90 / 100 * 100."""
    env.script([PACE_AAA, RECORD_AAA], [(1, 0.0, 90.0), (1, 0.0, 90.0)])
    cts.calculate_team_season_stats([2025])
    row = env.inserted()[0]
    assert row[9:11] == (0.0, 90.0)
    assert row[5] == -90.0


def test_zero_points_allowed_stores_a_zero_defensive_rating(env):
    """A team that allowed 0 on average has defensive rating 0.0, not NULL."""
    env.script([PACE_AAA, RECORD_AAA], [(1, 100.0, 0.0), (1, 100.0, 0.0)])
    cts.calculate_team_season_stats([2025])
    row = env.inserted()[0]
    assert row[9:11] == (100.0, 0.0)
    assert row[5] == 100.0


def test_team_with_no_scored_games_is_skipped(env, caplog):
    """No finished home or away games means no row, and the season logs a warning."""
    env.script([PACE_AAA, RECORD_AAA], [(0, None, None), (0, None, None)])
    with caplog.at_level(logging.WARNING, logger=cts.logger.name):
        cts.calculate_team_season_stats([2025])
    env.execute_values.assert_not_called()
    assert "No games found for AAA in 2025" in caplog.text
    assert "No team stats calculated for 2025" in caplog.text


def test_season_without_teams_is_skipped(env, caplog):
    """No pace rows for a season means a warning and no team queries."""
    env.script([[], []], [])
    with caplog.at_level(logging.WARNING, logger=cts.logger.name):
        cts.calculate_team_season_stats([2019])
    assert "No teams found for season 2019" in caplog.text
    env.execute_values.assert_not_called()
    assert env.games_cur.execute.call_count == 2


def test_queries_receive_the_season_and_team(env):
    """Pace and record take the season; the scoring queries take (team, season)."""
    env.script([PACE_AAA, RECORD_AAA], [(1, 100.0, 90.0), (1, 100.0, 90.0)])
    cts.calculate_team_season_stats([2025])
    calls = env.games_cur.execute.call_args_list
    assert calls[0][0] == (named_query("team_season_pace_and_shooting"), (2025,))
    assert calls[1][0] == (named_query("team_season_record"), (2025, 2025))
    assert calls[2][0][1] == ("AAA", 2025)
    assert "g.home_team = %s" in calls[2][0][0]
    assert calls[3][0][1] == ("AAA", 2025)
    assert "g.away_team = %s" in calls[3][0][0]
    assert cts.REGULAR_SEASON in calls[2][0][0]


def test_each_season_is_written_separately(env):
    """Two seasons produce two inserts, each with its own season number."""
    env.script(
        [PACE_AAA, RECORD_AAA, PACE_AAA, RECORD_AAA],
        [(1, 100.0, 90.0), (1, 100.0, 90.0)] * 2,
    )
    cts.calculate_team_season_stats([2024, 2025])
    seasons = [call[0][2][0][1] for call in env.execute_values.call_args_list]
    assert seasons == [2024, 2025]


def test_insert_statement_updates_existing_team_seasons(env):
    """The write is an upsert on (team_abbrev, season) covering the computed columns."""
    env.script([PACE_AAA, RECORD_AAA], [(1, 100.0, 90.0), (1, 100.0, 90.0)])
    cts.calculate_team_season_stats([2025])
    sql = env.execute_values.call_args[0][1]
    assert "ON CONFLICT (team_abbrev, season)" in sql
    assert "net_rating = EXCLUDED.net_rating" in sql
    assert "pace = EXCLUDED.pace" in sql


def test_database_error_is_logged_raised_and_connections_closed(env, caplog):
    """A failing query is logged, re-raised, and both connections are closed."""
    env.games_cur.execute.side_effect = psycopg2.OperationalError("lost")
    with caplog.at_level(logging.ERROR, logger=cts.logger.name):
        with pytest.raises(psycopg2.OperationalError):
            cts.calculate_team_season_stats([2025])
    assert "Error calculating team stats: lost" in caplog.text
    env.games_conn.close.assert_called_once_with()
    env.team_conn.close.assert_called_once_with()
    env.team_conn.commit.assert_not_called()


def test_default_seasons_run_from_2020_to_the_current_season(monkeypatch):
    """With the current season 2024 the defaults are 2020 to 2024."""
    monkeypatch.setattr("nba.utils.season.current_season", lambda: 2024)
    assert cts._default_seasons() == [2020, 2021, 2022, 2023, 2024]


def test_main_passes_the_requested_seasons(monkeypatch):
    """--season 2023 2024 is passed on as the list [2023, 2024]."""
    calculate = MagicMock()
    monkeypatch.setattr(cts, "calculate_team_season_stats", calculate)
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2023", "2024"])
    cts.main()
    calculate.assert_called_once_with([2023, 2024])


def test_main_defaults_to_all_seasons(monkeypatch):
    """Without --season the default range is used."""
    calculate = MagicMock()
    monkeypatch.setattr(cts, "calculate_team_season_stats", calculate)
    monkeypatch.setattr(cts, "_default_seasons", lambda: [2025, 2026])
    monkeypatch.setattr(sys, "argv", ["prog"])
    cts.main()
    calculate.assert_called_once_with([2025, 2026])


def test_running_the_file_as_a_script_calls_main(monkeypatch):
    """Executing the module as a script reaches the calculation, which connects first."""
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2025"])
    monkeypatch.setattr(
        psycopg2, "connect", MagicMock(side_effect=psycopg2.OperationalError("refused"))
    )
    with pytest.raises(psycopg2.OperationalError):
        runpy.run_path(cts.__file__, run_name="__main__")
