"""The roster updater compares API rosters with stored teams and applies the differences."""

import logging
import sys
from unittest.mock import MagicMock, patch

import pandas as pd
import psycopg2
import pytest

from nba.scripts.loaders import update_current_rosters as mod


def _updater(verify_only=False):
    with patch.object(mod, "NBAApiWrapper") as api_cls:
        obj = mod.RosterUpdater(verify_only=verify_only)
    api_cls.assert_called_once_with(requests_per_minute=15)
    obj.conn = MagicMock()
    return obj


@pytest.fixture
def updater():
    return _updater()


@pytest.fixture(autouse=True)
def _info_logs(caplog):
    caplog.set_level(logging.INFO)


def _api(rows):
    return pd.DataFrame(rows, columns=["PLAYER_ID", "PLAYER", "TEAM_ABBREV"])


class TestConnection:
    def test_connect_uses_the_players_config(self, updater):
        with patch.object(mod.psycopg2, "connect") as connect:
            updater.connect()
        connect.assert_called_once_with(**mod.DB_CONFIG)
        assert updater.conn is connect.return_value

    def test_connect_failure_is_logged_and_raised(self, updater, caplog):
        with patch.object(mod.psycopg2, "connect", side_effect=psycopg2.OperationalError("x")):
            with pytest.raises(psycopg2.OperationalError):
                updater.connect()
        assert "Database connection failed" in caplog.text

    def test_close(self, updater):
        conn = updater.conn
        updater.close()
        conn.close.assert_called_once_with()

    def test_close_without_connection(self, updater):
        updater.conn = None
        updater.close()


class TestFetchTeamRoster:
    def test_roster_gets_the_team_abbreviation_column(self, updater):
        frame = pd.DataFrame({"PLAYER_ID": [1, 2]})
        with (
            patch.object(mod, "CommonTeamRoster") as roster,
            patch.object(mod.time, "sleep") as sleep,
            patch.object(mod, "current_nba_season", return_value="2025-26"),
        ):
            roster.return_value.get_data_frames.return_value = [frame]
            out = updater.fetch_team_roster(1610612738, "BOS")
        roster.assert_called_once_with(team_id=1610612738, season="2025-26")
        sleep.assert_called_once_with(3)
        assert out["TEAM_ABBREV"].tolist() == ["BOS", "BOS"]

    def test_empty_roster_gives_an_empty_frame(self, updater):
        with patch.object(mod, "CommonTeamRoster") as roster, patch.object(mod.time, "sleep"):
            roster.return_value.get_data_frames.return_value = [pd.DataFrame()]
            assert updater.fetch_team_roster(1, "BOS").empty

    def test_api_error_gives_an_empty_frame_and_a_log(self, updater, caplog):
        with patch.object(mod, "CommonTeamRoster", side_effect=ValueError("bad")):
            with patch.object(mod.time, "sleep"):
                assert updater.fetch_team_roster(1, "BOS").empty
        assert "Failed to fetch roster for BOS" in caplog.text

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_transport_error_gives_an_empty_frame_and_a_log(self, updater, caplog, exc):
        with patch.object(mod, "CommonTeamRoster", side_effect=exc):
            with patch.object(mod.time, "sleep"):
                assert updater.fetch_team_roster(1, "BOS").empty
        assert "Failed to fetch roster for BOS" in caplog.text


class TestFetchAllRosters:
    def test_rosters_are_combined(self, updater):
        updater.api.get_all_teams.return_value = pd.DataFrame(
            {"id": [1, 2, 3], "abbreviation": ["BOS", "MIA", "CHI"]}
        )
        frames = {
            1: pd.DataFrame({"PLAYER_ID": [10], "TEAM_ABBREV": ["BOS"]}),
            2: pd.DataFrame(),
            3: pd.DataFrame({"PLAYER_ID": [30, 31], "TEAM_ABBREV": ["CHI", "CHI"]}),
        }
        updater.fetch_team_roster = MagicMock(side_effect=lambda tid, ab: frames[tid])
        out = updater.fetch_all_rosters()
        assert out["PLAYER_ID"].tolist() == [10, 30, 31]
        assert out.index.tolist() == [0, 1, 2]

    def test_nothing_fetched_gives_an_empty_frame(self, updater):
        updater.api.get_all_teams.return_value = pd.DataFrame({"id": [1], "abbreviation": ["BOS"]})
        updater.fetch_team_roster = MagicMock(return_value=pd.DataFrame())
        assert updater.fetch_all_rosters().empty


class TestCurrentDbRosters:
    def test_rows_map_to_team_and_name(self, updater):
        cursor = updater.conn.cursor.return_value
        cursor.fetchall.return_value = [(1, "BOS", "Player One"), (2, "MIA", "Player Two")]
        assert updater.get_current_db_rosters() == {
            1: {"team": "BOS", "name": "Player One"},
            2: {"team": "MIA", "name": "Player Two"},
        }
        assert "team_abbrev IS NOT NULL" in cursor.execute.call_args[0][0]


class TestIdentifyChanges:
    def test_update_new_removed_and_unchanged(self, updater):
        api = _api(
            [
                (1, "Same Name", "BOS"),
                (2, "Moved Player", "NYK"),
                (3, "Fresh Player", "CHI"),
            ]
        )
        db = {
            1: {"team": "BOS", "name": "Same Name"},
            2: {"team": "MIA", "name": "Stored Name"},
            4: {"team": "LAL", "name": "Gone Player"},
        }
        assert updater.identify_changes(api, db) == [
            {
                "type": "UPDATE",
                "player_id": 2,
                "name": "Stored Name",
                "old_team": "MIA",
                "new_team": "NYK",
            },
            {
                "type": "NEW",
                "player_id": 3,
                "name": "Fresh Player",
                "old_team": None,
                "new_team": "CHI",
            },
            {
                "type": "REMOVED",
                "player_id": 4,
                "name": "Gone Player",
                "old_team": "LAL",
                "new_team": None,
            },
        ]

    def test_missing_name_column_defaults_to_unknown(self, updater):
        api = pd.DataFrame({"PLAYER_ID": [5], "TEAM_ABBREV": ["BOS"]})
        out = updater.identify_changes(api, {})
        assert out[0]["name"] == "Unknown"

    def test_no_differences(self, updater):
        api = _api([(1, "A", "BOS")])
        assert updater.identify_changes(api, {1: {"team": "BOS", "name": "A"}}) == []


class TestApplyChanges:
    CHANGES = [
        {"type": "UPDATE", "player_id": 2, "name": "B", "old_team": "MIA", "new_team": "NYK"},
        {"type": "REMOVED", "player_id": 4, "name": "D", "old_team": "LAL", "new_team": None},
        {"type": "NEW", "player_id": 3, "name": "C", "old_team": None, "new_team": "CHI"},
        {"type": "NEW", "player_id": 9, "name": "Z", "old_team": None, "new_team": "CHI"},
    ]

    def test_statements_and_commit(self, updater, caplog):
        cursor = updater.conn.cursor.return_value
        type(cursor).rowcount = property(lambda self, it=iter([1, 0]): next(it))
        updater.apply_changes(self.CHANGES)
        calls = [c.args for c in cursor.execute.call_args_list]
        assert [c[1] for c in calls] == [("NYK", 2), (4,), ("CHI", 3), ("CHI", 9)]
        assert "SET team_abbrev = NULL" in calls[1][0]
        updater.conn.commit.assert_called_once_with()
        updater.conn.rollback.assert_not_called()
        assert "Updates: 1" in caplog.text
        assert "New: 1" in caplog.text
        assert "Removed: 1" in caplog.text
        assert "Total: 4" in caplog.text

    def test_verify_mode_rolls_back(self, caplog):
        updater = _updater(verify_only=True)
        updater.apply_changes(self.CHANGES[:1])
        updater.conn.commit.assert_not_called()
        updater.conn.rollback.assert_called_once_with()
        assert "VERIFY MODE - No changes committed" in caplog.text

    def test_no_changes_touch_nothing(self, updater):
        updater.apply_changes([])
        updater.conn.cursor.assert_not_called()
        updater.conn.commit.assert_not_called()


class TestRun:
    def test_changes_are_applied_and_kept(self, updater):
        changes = [
            {"type": "UPDATE", "player_id": 2, "name": "B", "old_team": "MIA", "new_team": "NYK"},
            {"type": "REMOVED", "player_id": 4, "name": "D", "old_team": "LAL", "new_team": None},
        ]
        updater.fetch_all_rosters = MagicMock(return_value=_api([(2, "B", "NYK")]))
        updater.get_current_db_rosters = MagicMock(return_value={"x": 1})
        updater.identify_changes = MagicMock(return_value=changes)
        updater.apply_changes = MagicMock()
        updater.run()
        updater.identify_changes.assert_called_once()
        updater.apply_changes.assert_called_once_with(changes)
        assert updater.changes == changes

    def test_verify_mode_says_so(self, caplog):
        updater = _updater(verify_only=True)
        updater.fetch_all_rosters = MagicMock(return_value=_api([(2, "B", "NYK")]))
        updater.get_current_db_rosters = MagicMock(return_value={})
        updater.identify_changes = MagicMock(return_value=[{"type": "NEW"}])
        updater.apply_changes = MagicMock()
        updater.run()
        assert "Run without --verify to apply changes" in caplog.text

    def test_up_to_date_rosters_apply_nothing(self, updater, caplog):
        updater.fetch_all_rosters = MagicMock(return_value=_api([(1, "A", "BOS")]))
        updater.get_current_db_rosters = MagicMock(return_value={})
        updater.identify_changes = MagicMock(return_value=[])
        updater.apply_changes = MagicMock()
        updater.run()
        updater.apply_changes.assert_not_called()
        assert "All rosters are up to date" in caplog.text

    def test_empty_api_result_stops_before_the_database(self, updater):
        updater.fetch_all_rosters = MagicMock(return_value=pd.DataFrame())
        updater.get_current_db_rosters = MagicMock()
        updater.run()
        updater.get_current_db_rosters.assert_not_called()

    def test_errors_roll_back_and_are_raised(self, updater):
        updater.fetch_all_rosters = MagicMock(side_effect=KeyError("PLAYER_ID"))
        with pytest.raises(KeyError):
            updater.run()
        updater.conn.rollback.assert_called_once_with()

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_transport_errors_are_logged_rolled_back_and_raised(self, updater, caplog, exc):
        updater.fetch_all_rosters = MagicMock(side_effect=exc)
        with pytest.raises(type(exc)):
            updater.run()
        updater.conn.rollback.assert_called_once_with()
        assert "Roster update failed" in caplog.text

    def test_errors_without_connection_are_raised(self, updater):
        updater.conn = None
        updater.fetch_all_rosters = MagicMock(side_effect=ValueError("x"))
        with pytest.raises(ValueError):
            updater.run()


class TestVerifySpecificPlayers:
    def test_found_and_missing_players(self, updater, caplog):
        cursor = updater.conn.cursor.return_value
        cursor.fetchall.side_effect = [[(1, "Player One", "BOS")], []]
        updater.verify_specific_players(["One", "Nobody"])
        params = [c.args[1] for c in cursor.execute.call_args_list]
        assert params == [("%One%",), ("%Nobody%",)]
        assert "Player One: BOS" in caplog.text
        assert "Nobody: NOT FOUND" in caplog.text


class TestMain:
    @pytest.fixture
    def fake(self):
        with patch.object(mod, "RosterUpdater") as cls:
            yield cls

    def _main(self, *argv):
        with patch.object(sys, "argv", ["update_current_rosters.py", *argv]):
            mod.main()

    def test_default_runs_the_full_update(self, fake):
        self._main()
        fake.assert_called_once_with(verify_only=False)
        fake.return_value.run.assert_called_once_with()
        fake.return_value.close.assert_called_once_with()

    def test_verify_flag_is_passed(self, fake):
        self._main("--verify")
        fake.assert_called_once_with(verify_only=True)

    def test_check_players_skips_the_update(self, fake):
        self._main("--check-players", "Player One", "Player Two")
        fake.return_value.verify_specific_players.assert_called_once_with(
            ["Player One", "Player Two"]
        )
        fake.return_value.run.assert_not_called()

    def test_errors_are_raised_and_the_connection_closed(self, fake):
        fake.return_value.run.side_effect = KeyError("x")
        with pytest.raises(KeyError):
            self._main()
        fake.return_value.close.assert_called_once_with()

    @pytest.mark.parametrize("exc", [OSError("unreachable"), ConnectionResetError("reset")])
    def test_transport_errors_are_logged_raised_and_the_connection_closed(self, fake, caplog, exc):
        fake.return_value.run.side_effect = exc
        with pytest.raises(type(exc)):
            self._main()
        assert "Update failed" in caplog.text
        fake.return_value.close.assert_called_once_with()
