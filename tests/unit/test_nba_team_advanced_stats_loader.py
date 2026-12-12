"""The team advanced stats loader writes API pace and ratings into team season rows."""

import sys
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg2
import pytest

from nba.scripts.loaders import load_team_advanced_stats as mod

BOS = 1610612738
LAL = 1610612747
STATIC = [{"id": BOS, "abbreviation": "BOS"}, {"id": LAL, "abbreviation": "LAL"}]


def _frame(rows):
    return pd.DataFrame(rows, columns=["TEAM_ID", "PACE", "OFF_RATING", "DEF_RATING", "NET_RATING"])


@pytest.fixture
def env():
    """Patched API, static team list and connection; yields (stats class, connection, cursor)."""
    conn = MagicMock()
    cursor = conn.cursor.return_value
    cursor.rowcount = 1
    with (
        patch.object(mod.static_teams, "get_teams", return_value=STATIC),
        patch.object(mod.leaguedashteamstats, "LeagueDashTeamStats") as stats,
        patch.object(mod.psycopg2, "connect", return_value=conn) as connect,
        patch.object(mod.time, "sleep"),
    ):
        stats.connect = connect
        yield stats, conn, cursor


def _set(stats, frame):
    stats.return_value.get_data_frames.return_value = [frame]


class TestLoad:
    def test_update_parameters_are_rounded(self, env):
        stats, conn, cursor = env
        _set(stats, _frame([(BOS, 99.456, 118.234, 110.111, 8.123)]))
        assert mod.load_team_advanced_stats("2023-24") == 1
        stats.assert_called_once_with(
            season="2023-24", measure_type_detailed_defense="Advanced", per_mode_detailed="PerGame"
        )
        sql, params = cursor.execute.call_args[0]
        assert "UPDATE team_season_stats" in sql
        assert params == (99.46, 118.23, 110.11, 8.12, "BOS", 2024)
        conn.commit.assert_called_once_with()
        cursor.close.assert_called_once_with()
        conn.close.assert_called_once_with()

    def test_zero_ratings_are_stored_as_zero(self, env):
        stats, _, cursor = env
        _set(stats, _frame([(BOS, 100.0, 0, 0, 0.0)]))
        mod.load_team_advanced_stats("2023-24")
        assert cursor.execute.call_args[0][1] == (100.0, 0.0, 0.0, 0.0, "BOS", 2024)

    def test_nan_ratings_become_null_and_zero_is_kept(self, env):
        stats, _, cursor = env
        nan = float("nan")
        _set(stats, _frame([(BOS, 100.0, nan, 0.0, nan)]))
        mod.load_team_advanced_stats("2023-24")
        assert cursor.execute.call_args[0][1] == (100.0, None, 0.0, None, "BOS", 2024)

    def test_nan_pace_row_is_skipped_in_a_float_frame(self, env):
        stats, _, cursor = env
        frame = _frame([(BOS, float("nan"), 110.0, 105.0, 5.0), (LAL, 101.0, 111.0, 106.0, 5.0)])
        assert frame["PACE"].dtype == "float64"
        _set(stats, frame)
        assert mod.load_team_advanced_stats("2023-24") == 1
        assert cursor.execute.call_count == 1
        assert cursor.execute.call_args[0][1][4] == "LAL"

    def test_log_line_with_a_missing_rating_does_not_raise(self, env, caplog):
        stats, _, _ = env
        _set(stats, _frame([(BOS, 100.0, float("nan"), 105.0, 5.0)]))
        with caplog.at_level("INFO"):
            assert mod.load_team_advanced_stats("2023-24") == 1
        assert "BOS: PACE=100.0, OFF=None, DEF=105.0" in caplog.text

    def test_missing_net_rating_becomes_null(self, env):
        stats, _, cursor = env
        frame = pd.DataFrame({"TEAM_ID": [BOS], "PACE": [100.0], "OFF_RATING": [110.0]})
        frame["DEF_RATING"] = [105.0]
        _set(stats, frame)
        mod.load_team_advanced_stats("2023-24")
        assert cursor.execute.call_args[0][1][3] is None

    def test_other_leagues_and_rows_without_pace_are_skipped(self, env):
        stats, _, cursor = env
        frame = pd.DataFrame(
            {
                "TEAM_ID": [1234, BOS, LAL],
                "PACE": [100.0, None, 101.0],
                "OFF_RATING": [110.0, 110.0, 111.0],
                "DEF_RATING": [105.0, 105.0, 106.0],
                "NET_RATING": [5.0, 5.0, 5.0],
            },
            dtype=object,
        )
        _set(stats, frame)
        assert mod.load_team_advanced_stats("2023-24") == 1
        assert cursor.execute.call_count == 1
        assert cursor.execute.call_args[0][1][4] == "LAL"

    def test_teams_without_a_stored_row_are_not_counted(self, env):
        stats, conn, cursor = env
        cursor.rowcount = 0
        _set(stats, _frame([(BOS, 100.0, 110.0, 105.0, 5.0)]))
        assert mod.load_team_advanced_stats("2023-24") == 0
        conn.commit.assert_called_once_with()

    def test_default_season_is_the_current_one(self, env):
        stats, _, cursor = env
        _set(stats, _frame([(BOS, 100.0, 110.0, 105.0, 5.0)]))
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            mod.load_team_advanced_stats()
        assert stats.call_args.kwargs["season"] == "2025-26"
        assert cursor.execute.call_args[0][1][5] == 2026

    def test_empty_api_result_does_not_connect(self, env):
        stats, _, _ = env
        _set(stats, _frame([]))
        assert mod.load_team_advanced_stats("2023-24") == 0
        stats.connect.assert_not_called()

    @pytest.mark.parametrize(
        "exc",
        [
            ValueError("bad payload"),
            KeyError("x"),
            TypeError("x"),
            ConnectionResetError("reset"),
            OSError("unreachable"),
        ],
    )
    def test_api_failure_is_logged_and_raised_without_connecting(self, env, caplog, exc):
        stats, _, _ = env
        stats.side_effect = exc
        with pytest.raises(type(exc)):
            mod.load_team_advanced_stats("2023-24")
        stats.connect.assert_not_called()
        assert "API call failed" in caplog.text

    def test_database_error_rolls_back_and_closes(self, env, caplog):
        stats, conn, cursor = env
        cursor.execute.side_effect = psycopg2.DatabaseError("locked")
        _set(stats, _frame([(BOS, 100.0, 110.0, 105.0, 5.0)]))
        with pytest.raises(psycopg2.DatabaseError):
            mod.load_team_advanced_stats("2023-24")
        conn.rollback.assert_called_once_with()
        conn.commit.assert_not_called()
        cursor.close.assert_called_once_with()
        conn.close.assert_called_once_with()
        assert "Database error" in caplog.text


class TestMain:
    def _main(self, *argv):
        with patch.object(sys, "argv", ["load_team_advanced_stats.py", *argv]):
            return mod.main()

    def test_season_argument_is_passed_and_success_returns_zero(self):
        with patch.object(mod, "load_team_advanced_stats", return_value=30) as load:
            assert self._main("--season", "2025-26") == 0
        load.assert_called_once_with("2025-26")

    def test_default_season_is_left_to_the_loader(self):
        with patch.object(mod, "load_team_advanced_stats", return_value=1) as load:
            self._main()
        load.assert_called_once_with(None)

    def test_no_updates_warns_but_returns_zero(self, caplog):
        with patch.object(mod, "load_team_advanced_stats", return_value=0):
            assert self._main() == 0
        assert "No teams updated" in caplog.text

    def test_failure_returns_one(self, caplog):
        with patch.object(mod, "load_team_advanced_stats", side_effect=KeyError("x")):
            assert self._main() == 1
        assert "Failed:" in caplog.text

    @pytest.mark.parametrize(
        "exc", [ConnectionResetError("reset"), OSError("unreachable"), psycopg2.Error("db")]
    )
    def test_transport_and_database_failures_return_one(self, caplog, exc):
        with patch.object(mod, "load_team_advanced_stats", side_effect=exc):
            assert self._main() == 1
        assert "Failed:" in caplog.text

    def test_transport_failure_in_the_api_call_makes_main_return_one(self, env):
        stats, _, _ = env
        stats.side_effect = ConnectionResetError("reset")
        assert self._main("--season", "2023-24") == 1
        stats.connect.assert_not_called()

    def test_empty_api_result_returns_zero(self, env, caplog):
        stats, _, _ = env
        _set(stats, _frame([]))
        assert self._main("--season", "2023-24") == 0
        assert "No teams updated" in caplog.text
