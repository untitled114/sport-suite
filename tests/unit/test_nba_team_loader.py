"""The NBA team loader builds team and season rows from the API frames."""

import sys
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg2
import pytest

from nba.scripts.loaders import load_nba_teams as mod

BOS = 1610612738
LAL = 1610612747


@pytest.fixture
def loader():
    with patch.object(mod, "NBAApiWrapper") as api_cls:
        obj = mod.NBATeamLoader()
    api_cls.assert_called_once_with(requests_per_minute=15)
    obj.conn = MagicMock()
    return obj


def _teams():
    return pd.DataFrame(
        {
            "id": [BOS, LAL],
            "abbreviation": ["BOS", "LAL"],
            "full_name": ["Boston Celtics", "Los Angeles Lakers"],
        }
    )


class TestConnection:
    def test_connect_uses_the_team_config(self, loader):
        with patch.object(mod.psycopg2, "connect") as connect:
            loader.connect()
        connect.assert_called_once_with(**mod.DB_CONFIG)
        assert loader.conn is connect.return_value

    def test_connect_failure_is_logged_and_raised(self, loader, caplog):
        with patch.object(mod.psycopg2, "connect", side_effect=psycopg2.OperationalError("x")):
            with pytest.raises(psycopg2.OperationalError):
                loader.connect()
        assert "Database connection failed" in caplog.text

    def test_close(self, loader):
        conn = loader.conn
        loader.close()
        conn.close.assert_called_once_with()

    def test_close_without_connection(self, loader):
        loader.conn = None
        loader.close()


class TestLoadTeams:
    def test_rows_carry_the_conference(self, loader):
        loader.api.get_all_teams.return_value = _teams()
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_teams() == 2
        _, query, rows = ev.call_args[0]
        assert "ON CONFLICT (team_id)" in query
        assert rows == [
            (BOS, "BOS", "Boston Celtics", "East", None),
            (LAL, "LAL", "Los Angeles Lakers", "West", None),
        ]
        loader.conn.commit.assert_called_once_with()

    def test_no_teams_inserts_nothing(self, loader):
        loader.api.get_all_teams.return_value = pd.DataFrame()
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_teams() == 0
        ev.assert_not_called()


class TestLoadTeamSeasonStats:
    def _logs(self, pace):
        return pd.DataFrame({"PACE": pace})

    def test_pace_is_the_average_of_the_game_logs(self, loader):
        loader.api.get_all_teams.return_value = _teams()
        loader.api.get_team_game_logs.side_effect = [
            self._logs([98.0, 100.0, 102.0]),
            self._logs([101.0, 103.0]),
        ]
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_team_season_stats("2023-24") == 2
        assert [c.args for c in loader.api.get_team_game_logs.call_args_list] == [
            (BOS,),
            (LAL,),
        ]
        assert loader.api.get_team_game_logs.call_args.kwargs == {"season": "2023-24"}
        rows = ev.call_args[0][2]
        assert rows[0] == ("BOS", 2024, 100.0) + (None,) * 8
        assert rows[1] == ("LAL", 2024, 102.0) + (None,) * 8
        loader.conn.commit.assert_called_once_with()

    def test_missing_pace_column_stores_null(self, loader):
        loader.api.get_all_teams.return_value = _teams().iloc[:1]
        loader.api.get_team_game_logs.return_value = pd.DataFrame({"GAME_ID": ["1"]})
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_team_season_stats("2023-24") == 1
        assert ev.call_args[0][2][0][2] is None

    def test_team_without_logs_is_skipped(self, loader, caplog):
        loader.api.get_all_teams.return_value = _teams()
        loader.api.get_team_game_logs.side_effect = [pd.DataFrame(), self._logs([100.0])]
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_team_season_stats("2023-24") == 1
        assert [r[0] for r in ev.call_args[0][2]] == ["LAL"]
        assert "No game logs for BOS" in caplog.text

    def test_failing_team_is_skipped_and_logged(self, loader, caplog):
        loader.api.get_all_teams.return_value = _teams()
        loader.api.get_team_game_logs.side_effect = [KeyError("x"), self._logs([100.0])]
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_team_season_stats("2023-24") == 1
        assert [r[0] for r in ev.call_args[0][2]] == ["LAL"]
        assert "Failed to load stats for BOS" in caplog.text

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_transport_failure_for_a_team_is_skipped_and_logged(self, loader, caplog, exc):
        loader.api.get_all_teams.return_value = _teams()
        loader.api.get_team_game_logs.side_effect = [exc, self._logs([100.0])]
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_team_season_stats("2023-24") == 1
        assert [r[0] for r in ev.call_args[0][2]] == ["LAL"]
        assert "Failed to load stats for BOS" in caplog.text

    def test_nothing_valid_returns_zero(self, loader):
        loader.api.get_all_teams.return_value = _teams()
        loader.api.get_team_game_logs.return_value = pd.DataFrame()
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_team_season_stats("2023-24") == 0
        ev.assert_not_called()
        loader.conn.commit.assert_not_called()

    def test_no_teams_returns_zero(self, loader):
        loader.api.get_all_teams.return_value = pd.DataFrame()
        assert loader.load_team_season_stats("2023-24") == 0
        loader.api.get_team_game_logs.assert_not_called()

    def test_default_season_is_the_current_one(self, loader):
        loader.api.get_all_teams.return_value = _teams().iloc[:1]
        loader.api.get_team_game_logs.return_value = self._logs([100.0])
        with (
            patch.object(mod, "current_nba_season", return_value="2025-26"),
            patch.object(mod, "execute_values") as ev,
        ):
            loader.load_team_season_stats()
        assert loader.api.get_team_game_logs.call_args.kwargs == {"season": "2025-26"}
        assert ev.call_args[0][2][0][1] == 2026


class TestMain:
    @pytest.fixture
    def fake(self):
        with patch.object(mod, "NBATeamLoader") as cls:
            yield cls.return_value

    def _main(self, *argv):
        with patch.object(sys, "argv", ["load_nba_teams.py", *argv]):
            mod.main()

    def test_teams_then_each_season(self, fake):
        self._main("--season", "2022-23", "2023-24")
        fake.load_teams.assert_called_once_with()
        assert [c.kwargs for c in fake.load_team_season_stats.call_args_list] == [
            {"season": "2022-23"},
            {"season": "2023-24"},
        ]
        fake.close.assert_called_once_with()

    def test_default_season_is_the_current_one(self, fake):
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            self._main()
        fake.load_team_season_stats.assert_called_once_with(season="2025-26")

    def test_errors_are_raised_and_the_connection_closed(self, fake):
        fake.load_teams.side_effect = ValueError("boom")
        with pytest.raises(ValueError):
            self._main()
        fake.close.assert_called_once_with()

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_transport_errors_are_logged_raised_and_the_connection_closed(self, fake, caplog, exc):
        fake.load_teams.side_effect = exc
        with pytest.raises(type(exc)):
            self._main()
        assert "Loading failed" in caplog.text
        fake.close.assert_called_once_with()
