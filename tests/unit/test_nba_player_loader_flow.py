"""The NBA player loader builds profile, season and game-log rows from API frames."""

import re
import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import psycopg2
import pytest

from nba.scripts.loaders import load_nba_players as mod
from nba.sql import named_query


@pytest.fixture
def loader():
    """A loader whose API client and connection are mocks."""
    with patch.object(mod, "NBAApiWrapper") as api_cls:
        obj = mod.NBAPlayerLoader()
    api_cls.assert_called_once_with(requests_per_minute=20)
    obj.conn = MagicMock()
    return obj


def _season_row(**over):
    row = {
        "PLAYER_ID": 1,
        "GP": 50,
        "MIN": 30.0,
        "PTS": 24.0,
        "REB": 6.0,
        "AST": 5.0,
        "STL": 1.0,
        "BLK": 0.5,
        "TOV": 2.0,
        "FG_PCT": 0.5,
        "FG3_PCT": 0.4,
        "FT_PCT": 0.8,
        "TS_PCT": 0.6,
        "USG_PCT": 0.28,
    }
    row.update(over)
    return row


def _log_row(**over):
    row = {
        "Game_ID": "0022500001",
        "GAME_DATE": "2025-10-22",
        "MATCHUP": "LAL vs. BOS",
        "TEAM_ABBREVIATION": "LAL",
        "MIN": 34,
        "PTS": 28,
        "REB": 7,
        "AST": 8,
        "STL": 1,
        "BLK": 2,
        "TOV": 3,
        "FG3M": 4,
        "FGM": 10,
        "FGA": 20,
        "PLUS_MINUS": 6,
    }
    row.update(over)
    return row


class TestMergeSeasonMeasures:
    def test_usage_and_true_shooting_come_from_advanced(self):
        base = pd.DataFrame({"PLAYER_ID": [1, 2], "PTS": [20.0, 10.0]})
        adv = pd.DataFrame({"PLAYER_ID": [1], "USG_PCT": [0.3], "TS_PCT": [0.6]})
        out = mod.merge_season_measures(base, adv)
        assert out["PTS"].tolist() == [20.0, 10.0]
        assert out.loc[0, "USG_PCT"] == 0.3
        assert np.isnan(out.loc[1, "USG_PCT"])

    def test_base_columns_of_the_same_name_are_replaced(self):
        base = pd.DataFrame({"PLAYER_ID": [1], "USG_PCT": [0.1]})
        adv = pd.DataFrame({"PLAYER_ID": [1], "USG_PCT": [0.3]})
        assert mod.merge_season_measures(base, adv)["USG_PCT"].tolist() == [0.3]

    def test_empty_base_is_returned_as_is(self):
        base = pd.DataFrame()
        assert mod.merge_season_measures(base, pd.DataFrame({"PLAYER_ID": [1]})) is base

    def test_empty_advanced_or_missing_columns_leave_base_unchanged(self):
        base = pd.DataFrame({"PLAYER_ID": [1], "PTS": [5.0]})
        assert mod.merge_season_measures(base, pd.DataFrame()) is base
        other = pd.DataFrame({"PLAYER_ID": [1], "PIE": [0.1]})
        assert mod.merge_season_measures(base, other) is base


class TestConnection:
    def test_connect_uses_the_players_config(self, loader):
        with patch.object(mod.psycopg2, "connect") as connect:
            loader.connect()
        connect.assert_called_once_with(**mod.DB_CONFIG)
        assert loader.conn is connect.return_value

    def test_connect_failure_is_logged_and_raised(self, loader, caplog):
        with patch.object(mod.psycopg2, "connect", side_effect=psycopg2.OperationalError("down")):
            with pytest.raises(psycopg2.OperationalError):
                loader.connect()
        assert "Database connection failed" in caplog.text

    def test_close_closes_an_open_connection(self, loader):
        conn = loader.conn
        loader.close()
        conn.close.assert_called_once_with()

    def test_close_without_connection_does_nothing(self, loader):
        loader.conn = None
        loader.close()


class TestProfiles:
    def test_profiles_rows_have_only_id_and_name(self, loader):
        loader.api.get_all_players.return_value = pd.DataFrame(
            {"id": [2544, 201939], "full_name": ["Player One", "Player Two"]}
        )
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_player_profiles(active_only=False) == 2
        loader.api.get_all_players.assert_called_once_with(active_only=False)
        _, query, rows = ev.call_args[0]
        assert "ON CONFLICT (player_id) DO NOTHING" in query
        assert rows == [
            (2544, "Player One", None, None, None, None, None),
            (201939, "Player Two", None, None, None, None, None),
        ]
        loader.conn.commit.assert_called_once_with()

    def test_no_players_inserts_nothing(self, loader):
        loader.api.get_all_players.return_value = pd.DataFrame()
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_player_profiles() == 0
        ev.assert_not_called()
        loader.conn.commit.assert_not_called()

    @pytest.mark.parametrize("missing", [None, np.nan, pd.NA])
    def test_a_missing_team_is_stored_as_null(self, loader, missing):
        """However the feed marks a player without a team, the stored team is NULL."""
        loader.api.get_current_season_players.return_value = pd.DataFrame(
            {"id": [8], "full_name": ["Vet Two"], "team_abbrev": [missing]}
        )
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_current_season_profiles("2025-26") == 1
        assert ev.call_args[0][2] == [(8, "Vet Two", None)]

    def test_current_season_profiles_use_the_named_upsert(self, loader):
        loader.api.get_current_season_players.return_value = pd.DataFrame(
            {"id": [7, 8], "full_name": ["Rookie One", "Vet Two"], "team_abbrev": ["BOS", None]}
        )
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_current_season_profiles("2025-26") == 2
        loader.api.get_current_season_players.assert_called_once_with("2025-26")
        _, query, rows = ev.call_args[0]
        assert query == named_query("player_profile_upsert")
        assert rows == [(7, "Rookie One", "BOS"), (8, "Vet Two", None)]
        loader.conn.commit.assert_called_once_with()
        loader.conn.cursor.return_value.close.assert_called_once_with()

    def test_current_season_profiles_empty_list(self, loader):
        loader.api.get_current_season_players.return_value = pd.DataFrame()
        with patch.object(mod, "execute_values") as ev:
            assert loader.load_current_season_profiles("2025-26") == 0
        ev.assert_not_called()


class TestSeasonStats:
    def _run(self, loader, base, adv=None, known=(1, 2, 3), season="2023-24"):
        loader.api.get_player_season_stats.side_effect = [
            base,
            adv if adv is not None else pd.DataFrame(),
        ]
        loader.conn.cursor.return_value.fetchall.return_value = [(i,) for i in known]
        with patch.object(mod, "execute_values") as ev:
            count = loader.load_season_stats(season=season)
        return count, ev

    def test_row_values_and_rates_per_100_minutes(self, loader):
        count, ev = self._run(loader, pd.DataFrame([_season_row()]))
        assert count == 1
        assert [c.kwargs for c in loader.api.get_player_season_stats.call_args_list] == [
            {"season": "2023-24", "measure": "Base"},
            {"season": "2023-24", "measure": "Advanced"},
        ]
        row = ev.call_args[0][2][0]
        assert row[:14] == (1, 2024, 50, 30.0, 24.0, 6.0, 5.0, 1.0, 0.5, 2.0, 0.5, 0.4, 0.8, 0.28)
        # true shooting as given, index = (24 + 6 + 5 + 1 + 0.5 - 2) / 30 * 15
        assert row[14] == 0.6
        assert row[15] == pytest.approx(17.25)
        assert row[16:] == pytest.approx((80.0, 20.0, 100 * 5 / 30))
        loader.conn.commit.assert_called_once_with()

    def test_a_reload_updates_every_stored_value(self, loader):
        """On a second load of a season, each inserted column but the key is overwritten."""
        _, ev = self._run(loader, pd.DataFrame([_season_row()]))
        query = ev.call_args[0][1]
        columns = [c.strip() for c in query.split("(", 1)[1].split(")", 1)[0].split(",")]
        updated = set(re.findall(r"(\w+) = EXCLUDED\.\1", query))
        assert updated == set(columns) - {"player_id", "season"}
        assert "per" in updated

    def test_true_shooting_is_computed_when_missing(self, loader):
        base = pd.DataFrame([_season_row(TS_PCT=np.nan, FGA=18.0, FTA=5.0)])
        _, ev = self._run(loader, base)
        # 24 / (2 * (18 + 0.44 * 5)) = 24 / 40.4
        assert ev.call_args[0][2][0][14] == pytest.approx(24 / 40.4)

    def test_true_shooting_stays_empty_without_attempts(self, loader):
        base = pd.DataFrame([_season_row(TS_PCT=np.nan, FGA=0.0, FTA=0.0)])
        _, ev = self._run(loader, base)
        assert ev.call_args[0][2][0][14] is None

    def test_true_shooting_stays_empty_without_attempt_columns(self, loader):
        base = pd.DataFrame([_season_row(TS_PCT=np.nan)])
        _, ev = self._run(loader, base)
        assert ev.call_args[0][2][0][14] is None

    def test_missing_percentages_are_stored_as_null(self, loader):
        base = pd.DataFrame(
            [_season_row(FG_PCT=np.nan, FG3_PCT=np.nan, FT_PCT=np.nan, USG_PCT=np.nan)]
        )
        _, ev = self._run(loader, base)
        row = ev.call_args[0][2][0]
        assert row[10:13] == (None, None, None)
        assert row[13] is None

    def test_zero_minutes_gives_no_rates_or_index(self, loader):
        _, ev = self._run(loader, pd.DataFrame([_season_row(MIN=0.0)]))
        row = ev.call_args[0][2][0]
        assert row[15:] == (None, None, None, None)

    def test_missing_box_columns_default_to_zero(self, loader):
        base = pd.DataFrame([{"PLAYER_ID": 1, "GP": 3, "MIN": 10.0, "PTS": 5.0, "REB": 1.0}])
        _, ev = self._run(loader, base)
        row = ev.call_args[0][2][0]
        assert row[6:10] == (0.0, 0.0, 0.0, 0.0)
        assert row[16] == pytest.approx(50.0)
        assert row[18] is None

    def test_players_without_a_profile_are_skipped(self, loader):
        base = pd.DataFrame([_season_row(PLAYER_ID=1), _season_row(PLAYER_ID=99)])
        count, ev = self._run(loader, base, known=(1,))
        assert count == 1
        assert [r[0] for r in ev.call_args[0][2]] == [1]

    def test_advanced_usage_is_merged_in(self, loader):
        base = pd.DataFrame([_season_row()]).drop(columns=["USG_PCT", "TS_PCT"])
        adv = pd.DataFrame({"PLAYER_ID": [1], "USG_PCT": [0.31], "TS_PCT": [0.62]})
        _, ev = self._run(loader, base, adv)
        row = ev.call_args[0][2][0]
        assert row[13] == 0.31
        assert row[14] == 0.62

    def test_a_malformed_row_is_skipped_and_logged(self, loader, caplog):
        base = pd.DataFrame([_season_row(PLAYER_ID=1, GP="n/a"), _season_row(PLAYER_ID=2)])
        count, ev = self._run(loader, base)
        assert count == 1
        assert ev.call_args[0][2][0][0] == 2
        assert "Skipping player 1" in caplog.text

    def test_no_stats_returns_zero(self, loader):
        count, ev = self._run(loader, pd.DataFrame())
        assert count == 0
        ev.assert_not_called()

    def test_no_valid_rows_returns_zero(self, loader):
        count, ev = self._run(loader, pd.DataFrame([_season_row(PLAYER_ID=99)]), known=(1,))
        assert count == 0
        ev.assert_not_called()
        loader.conn.commit.assert_not_called()

    def test_default_season_is_the_current_one(self, loader):
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            _, ev = self._run(loader, pd.DataFrame([_season_row()]), season=None)
        assert loader.api.get_player_season_stats.call_args_list[0].kwargs["season"] == "2025-26"
        assert ev.call_args[0][2][0][1] == 2026


class TestGameLogs:
    def _run(self, loader, logs, season="2023-24"):
        loader.api.get_player_game_logs.return_value = logs
        with patch.object(mod, "execute_values") as ev:
            count = loader.load_player_game_logs(2544, season)
        return count, ev

    def test_home_game_row(self, loader):
        count, ev = self._run(loader, pd.DataFrame([_log_row()]))
        assert count == 1
        loader.api.get_player_game_logs.assert_called_once_with(player_id=2544, season="2023-24")
        assert ev.call_args[0][2] == [
            (
                2544,
                "0022500001",
                pd.Timestamp("2025-10-22"),
                2024,
                "LAL",
                "BOS",
                True,
                34,
                28,
                7,
                8,
                1,
                2,
                3,
                4,
                10,
                20,
                6,
            )
        ]
        loader.conn.commit.assert_called_once_with()

    def test_away_game_has_the_other_side_as_opponent(self, loader):
        _, ev = self._run(loader, pd.DataFrame([_log_row(MATCHUP="LAL @ GSW")]))
        row = ev.call_args[0][2][0]
        assert row[5] == "GSW"
        assert row[6] is False

    def test_unparsable_matchup_has_no_opponent(self, loader):
        _, ev = self._run(loader, pd.DataFrame([_log_row(MATCHUP="")]))
        row = ev.call_args[0][2][0]
        assert row[5] is None
        assert row[6] is False

    def test_missing_minutes_and_plus_minus_become_zero(self, loader):
        logs = pd.DataFrame([_log_row(MIN=np.nan, PLUS_MINUS=np.nan)])
        _, ev = self._run(loader, logs)
        row = ev.call_args[0][2][0]
        assert row[7] == 0
        assert row[17] == 0

    def test_empty_minutes_string_becomes_zero(self, loader):
        _, ev = self._run(loader, pd.DataFrame([_log_row(MIN="")]))
        assert ev.call_args[0][2][0][7] == 0

    def test_malformed_game_is_skipped_and_logged(self, loader, caplog):
        logs = pd.DataFrame([_log_row(PTS="x"), _log_row(Game_ID="0022500002")])
        count, ev = self._run(loader, logs)
        assert count == 1
        assert ev.call_args[0][2][0][1] == "0022500002"
        assert "Skipping game 0022500001" in caplog.text

    def test_no_logs_returns_zero(self, loader):
        count, ev = self._run(loader, pd.DataFrame())
        assert count == 0
        ev.assert_not_called()

    def test_all_rows_malformed_returns_zero(self, loader):
        count, ev = self._run(loader, pd.DataFrame([_log_row(PTS="x")]))
        assert count == 0
        ev.assert_not_called()

    def test_default_season_is_the_current_one(self, loader):
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            _, ev = self._run(loader, pd.DataFrame([_log_row()]), season=None)
        assert loader.api.get_player_game_logs.call_args.kwargs["season"] == "2025-26"
        assert ev.call_args[0][2][0][3] == 2026


class TestSampleGameLogs:
    def test_loads_logs_for_the_players_with_most_minutes(self, loader):
        loader.api.get_player_season_stats.return_value = pd.DataFrame(
            {"PLAYER_ID": [1, 2, 3], "MIN": [20.0, 35.0, 30.0]}
        )
        loader.load_player_game_logs = MagicMock(side_effect=[10, 5])
        assert loader.load_sample_game_logs("2023-24", sample_size=2) == 15
        assert [c.args for c in loader.load_player_game_logs.call_args_list] == [
            (2, "2023-24"),
            (3, "2023-24"),
        ]

    def test_a_failing_player_is_skipped(self, loader, caplog):
        loader.api.get_player_season_stats.return_value = pd.DataFrame(
            {"PLAYER_ID": [1, 2], "MIN": [30.0, 20.0]}
        )
        loader.load_player_game_logs = MagicMock(side_effect=[ValueError("bad"), 7])
        assert loader.load_sample_game_logs("2023-24", sample_size=2) == 7
        assert "Failed to load logs for player 1" in caplog.text

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_a_transport_failure_for_one_player_is_logged_and_skipped(self, loader, caplog, exc):
        loader.api.get_player_season_stats.return_value = pd.DataFrame(
            {"PLAYER_ID": [1, 2], "MIN": [30.0, 20.0]}
        )
        loader.api.get_player_game_logs.side_effect = [exc, pd.DataFrame()]
        assert loader.load_sample_game_logs("2023-24", sample_size=2) == 0
        assert loader.api.get_player_game_logs.call_count == 2
        assert "Failed to load logs for player 1" in caplog.text

    def test_no_stats_returns_zero(self, loader):
        loader.api.get_player_season_stats.return_value = pd.DataFrame()
        loader.load_player_game_logs = MagicMock()
        assert loader.load_sample_game_logs("2023-24") == 0
        loader.load_player_game_logs.assert_not_called()

    def test_default_season_is_the_current_one(self, loader):
        loader.api.get_player_season_stats.return_value = pd.DataFrame()
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            loader.load_sample_game_logs()
        loader.api.get_player_season_stats.assert_called_once_with(season="2025-26")


class TestMain:
    @pytest.fixture
    def fake(self):
        with patch.object(mod, "NBAPlayerLoader") as cls:
            yield cls.return_value

    def _main(self, *argv):
        with patch.object(sys, "argv", ["load_nba_players.py", *argv]):
            mod.main()

    def test_profiles_only_loads_current_season_profiles_and_stops(self, fake):
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            self._main("--profiles-only")
        fake.load_current_season_profiles.assert_called_once_with("2025-26")
        fake.load_player_profiles.assert_not_called()
        fake.close.assert_called_once_with()

    def test_season_stats_only_loops_over_the_seasons(self, fake):
        self._main("--season-stats-only", "--season", "2022-23", "2023-24")
        assert [c.kwargs for c in fake.load_season_stats.call_args_list] == [
            {"season": "2022-23"},
            {"season": "2023-24"},
        ]
        fake.load_player_profiles.assert_not_called()

    def test_season_stats_only_defaults_to_the_current_season(self, fake):
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            self._main("--season-stats-only")
        fake.load_season_stats.assert_called_once_with(season="2025-26")

    def test_default_run_samples_game_logs(self, fake):
        self._main("--season", "2023-24", "--sample-size", "3")
        fake.load_player_profiles.assert_called_once_with(active_only=True)
        fake.load_season_stats.assert_called_once_with(season="2023-24")
        fake.load_sample_game_logs.assert_called_once_with("2023-24", 3)

    def test_player_id_loads_that_players_logs(self, fake):
        self._main("--season", "2023-24", "--player-id", "2544")
        fake.load_player_game_logs.assert_called_once_with(2544, "2023-24")
        fake.load_sample_game_logs.assert_not_called()

    def test_full_is_refused_with_a_warning(self, fake, caplog):
        self._main("--season", "2023-24", "--full")
        assert "--full is not supported" in caplog.text
        fake.load_sample_game_logs.assert_not_called()

    def test_default_season_is_the_current_one(self, fake):
        with patch.object(mod, "current_nba_season", return_value="2025-26"):
            self._main()
        fake.load_season_stats.assert_called_once_with(season="2025-26")

    def test_errors_are_raised_and_the_connection_closed(self, fake):
        fake.load_player_profiles.side_effect = ValueError("boom")
        with pytest.raises(ValueError):
            self._main()
        fake.close.assert_called_once_with()

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_a_transport_failure_is_logged_raised_and_the_connection_closed(
        self, fake, caplog, exc
    ):
        fake.load_player_profiles.side_effect = exc
        with pytest.raises(type(exc)):
            self._main()
        assert "Loading failed" in caplog.text
        fake.close.assert_called_once_with()
