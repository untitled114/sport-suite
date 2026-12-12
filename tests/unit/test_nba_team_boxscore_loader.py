"""The team box score loader fills missing team totals from the league API's team game logs."""

import importlib
import runpy
from datetime import date
from unittest.mock import MagicMock

import pandas as pd
import psycopg2
import pytest

MODULE = "nba.scripts.loaders.load_team_boxscores"

BOSTON_ID = 1610612738
DENVER_ID = 1610612743


@pytest.fixture
def loader():
    """The loader module, imported normally."""
    return importlib.import_module(MODULE)


# Boston, game 0022301186
GAME = {
    "Game_ID": "0022301186",
    "FGM": 51,
    "FGA": 89,
    "FG3M": 16,
    "FG3A": 32,
    "FTM": 14,
    "FTA": 21,
    "REB": 48,
    "AST": 29,
    "TOV": 14,
}
GAME_VALUES = (51, 89, 16, 32, 14, 21, 48, 29, 14)
TEAMS = pd.DataFrame(
    {"id": [BOSTON_ID, DENVER_ID], "abbreviation": ["BOS", "DEN"], "city": ["Boston", "Denver"]}
)
LOG = (7, "BOS", "0022301186", date(2024, 1, 15), "DEN", True)


def _team_log(*games):
    """A team game log frame holding the given game rows."""
    return pd.DataFrame(list(games), columns=list(GAME))


class _Env:
    """A patched API wrapper, connection and cursor for one call of main()."""

    def __init__(self, loader, monkeypatch, logs, remaining=0):
        self.api = MagicMock()
        self.api.get_all_teams.return_value = TEAMS
        self.wrapper_class = MagicMock(return_value=self.api)
        monkeypatch.setattr(loader, "NBAApiWrapper", self.wrapper_class)
        self.conn = MagicMock()
        self.cur = self.conn.cursor.return_value
        self.cur.fetchall.return_value = logs
        self.cur.fetchone.return_value = (remaining,)
        monkeypatch.setattr(loader.psycopg2, "connect", MagicMock(return_value=self.conn))

    def updates(self):
        return [c for c in self.cur.execute.call_args_list if "UPDATE" in c[0][0]]


def _run(loader, monkeypatch, logs, api_result=None, remaining=0, api_error=None):
    env = _Env(loader, monkeypatch, logs, remaining)
    if api_error is not None:
        env.api.get_team_game_logs.side_effect = api_error
    else:
        env.api.get_team_game_logs.return_value = api_result
    return env, loader.main()


# ---------------------------------------------------------------------------
# season_type_of
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "game_id, expected",
    [
        ("0022301186", "Regular Season"),
        ("0042300101", "Playoffs"),
        ("0042300407", "Playoffs"),
        ("0012300001", "Regular Season"),
        ("0052300001", "Regular Season"),
    ],
)
def test_season_type_of_follows_the_game_id_prefix(loader, game_id, expected):
    """Only ids starting 004 are playoff games."""
    assert loader.season_type_of(game_id) == expected


# ---------------------------------------------------------------------------
# team_ids
# ---------------------------------------------------------------------------
def test_team_ids_maps_abbreviation_to_integer_id(loader):
    """Each abbreviation maps to the team id as an int."""
    api = MagicMock()
    api.get_all_teams.return_value = TEAMS
    ids = loader.team_ids(api)
    assert ids == {"BOS": BOSTON_ID, "DEN": DENVER_ID}
    assert all(type(value) is int for value in ids.values())


def test_team_ids_converts_numpy_and_string_ids(loader):
    """String ids from the API are turned into ints."""
    api = MagicMock()
    api.get_all_teams.return_value = pd.DataFrame({"id": ["1610612738"], "abbreviation": ["BOS"]})
    assert loader.team_ids(api) == {"BOS": BOSTON_ID}


def test_team_ids_of_an_empty_team_list_is_empty(loader):
    """No teams gives an empty mapping."""
    api = MagicMock()
    api.get_all_teams.return_value = pd.DataFrame({"id": [], "abbreviation": []})
    assert loader.team_ids(api) == {}


# ---------------------------------------------------------------------------
# box_score_values
# ---------------------------------------------------------------------------
def test_box_score_values_returns_nine_ints_in_column_order(loader):
    """The matching game's totals come back in STAT_COLUMNS order as plain ints."""
    other = dict(GAME, Game_ID="0022301187", FGM=40)
    values = loader.box_score_values(_team_log(other, GAME), "0022301186")
    assert values == GAME_VALUES
    assert all(type(value) is int for value in values)
    assert len(values) == len(loader.STAT_COLUMNS) == 9


def test_box_score_values_follow_the_stat_columns_mapping(loader):
    """Each value is read from the API column named in STAT_COLUMNS."""
    row = {"Game_ID": "g"}
    row.update({api_column: index for index, (_, api_column) in enumerate(loader.STAT_COLUMNS)})
    frame = pd.DataFrame([row])
    assert loader.box_score_values(frame, "g") == tuple(range(9))


def test_box_score_values_uses_the_first_of_duplicate_rows(loader):
    """When a game appears twice the first row wins."""
    duplicate = dict(GAME, FGM=1)
    assert loader.box_score_values(_team_log(GAME, duplicate), "0022301186")[0] == 51


def test_box_score_values_of_an_empty_frame_is_none(loader):
    """An empty game log has no values."""
    assert loader.box_score_values(pd.DataFrame(), "0022301186") is None
    assert loader.box_score_values(_team_log(), "0022301186") is None


def test_box_score_values_of_a_missing_game_is_none(loader):
    """A game absent from the log has no values."""
    assert loader.box_score_values(_team_log(GAME), "0022309999") is None


def test_box_score_values_with_a_missing_stat_column_raises(loader):
    """A log without one of the stat columns is a KeyError, not a partial result."""
    frame = _team_log(GAME).drop(columns=["TOV"])
    with pytest.raises(KeyError):
        loader.box_score_values(frame, "0022301186")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def test_matching_game_updates_the_team_row_with_nine_totals(loader, monkeypatch, capsys):
    """Totals come from the API game with the same id, in column order, then the log id."""
    env, code = _run(loader, monkeypatch, [LOG], _team_log(dict(GAME, Game_ID="other"), GAME))
    assert code == 0
    (update,) = env.updates()
    sql, params = update[0]
    assert params == (*GAME_VALUES, 7)
    for column, _ in loader.STAT_COLUMNS:
        assert f"{column} = %s" in sql
    assert sql.count("%s") == 10
    assert "WHERE game_log_id = %s" in sql
    env.conn.commit.assert_called_once_with()
    env.conn.rollback.assert_not_called()
    out = capsys.readouterr().out
    assert "OK 51/89 FG, 48 REB, 29 AST" in out
    assert "Updated 1/1 team game logs" in out


def test_wrapper_is_created_with_a_15_per_minute_limit(loader, monkeypatch):
    """The API wrapper is rate limited to 15 requests per minute."""
    env, _ = _run(loader, monkeypatch, [])
    env.wrapper_class.assert_called_once_with(requests_per_minute=15)


def test_nothing_to_load_returns_early(loader, monkeypatch, capsys):
    """With no incomplete team games the API is never queried and the connection closes."""
    env, code = _run(loader, monkeypatch, [])
    assert code == 0
    env.api.get_all_teams.assert_not_called()
    env.api.get_team_game_logs.assert_not_called()
    assert env.updates() == []
    env.cur.close.assert_called_once_with()
    env.conn.close.assert_called_once_with()
    out = capsys.readouterr().out
    assert "Found 0 team game logs needing box score data" in out
    assert "All team game logs already have box score data!" in out


def test_selection_query_asks_for_rows_without_totals(loader, monkeypatch):
    """Every row whose field goal total is missing is selected, oldest first, in one pass."""
    env, _ = _run(loader, monkeypatch, [])
    sql = env.cur.execute.call_args_list[0][0][0]
    assert "fg_made IS NULL" in sql
    assert "ORDER BY game_date, game_id" in sql
    assert "LIMIT" not in sql


def test_team_game_log_is_requested_with_id_season_and_type(loader, monkeypatch):
    """A January 2024 game of Boston asks for the 2023-24 regular season of team 1610612738."""
    env, _ = _run(loader, monkeypatch, [LOG], _team_log(GAME))
    env.api.get_team_game_logs.assert_called_once_with(BOSTON_ID, "2023-24", "Regular Season")


def test_a_playoff_game_asks_for_the_playoff_log(loader, monkeypatch):
    """Game ids starting 004 request the Playoffs season type of the season the date is in."""
    log = (9, "DEN", "0042300101", date(2024, 4, 20), "BOS", False)
    env, _ = _run(loader, monkeypatch, [log], _team_log(dict(GAME, Game_ID="0042300101")))
    env.api.get_team_game_logs.assert_called_once_with(DENVER_ID, "2023-24", "Playoffs")


def test_an_october_game_belongs_to_the_season_starting_that_year(loader, monkeypatch):
    """A game in late October 2024 is in the 2024-25 season."""
    log = (3, "BOS", "0022400061", date(2024, 10, 25), "DEN", True)
    env, _ = _run(loader, monkeypatch, [log], _team_log(dict(GAME, Game_ID="0022400061")))
    env.api.get_team_game_logs.assert_called_once_with(BOSTON_ID, "2024-25", "Regular Season")


def test_unknown_team_is_skipped(loader, monkeypatch, capsys):
    """A team the API does not know is skipped without any API log request."""
    log = (5, "XXX", "0022301186", date(2024, 1, 15), "DEN", True)
    env, code = _run(loader, monkeypatch, [log], _team_log(GAME))
    assert code == 0
    env.api.get_team_game_logs.assert_not_called()
    assert env.updates() == []
    env.conn.commit.assert_not_called()
    out = capsys.readouterr().out
    assert "Team not known to the API" in out
    assert "Updated 0/1 team game logs" in out


def test_game_missing_from_the_team_log_is_skipped(loader, monkeypatch, capsys):
    """When no game of the log has the same id the row is left alone."""
    env, _ = _run(loader, monkeypatch, [LOG], _team_log(dict(GAME, Game_ID="0022309999")))
    assert env.updates() == []
    env.conn.commit.assert_not_called()
    out = capsys.readouterr().out
    assert "Game not found in logs" in out
    assert "Updated 0/1 team game logs" in out


def test_empty_team_log_is_skipped(loader, monkeypatch, capsys):
    """An empty log from the API leaves the row alone."""
    env, _ = _run(loader, monkeypatch, [LOG], pd.DataFrame())
    assert env.updates() == []
    assert "Game not found in logs" in capsys.readouterr().out


def test_every_row_is_updated_with_its_own_values(loader, monkeypatch, capsys):
    """Two rows of two teams are written with their own totals and log ids."""
    second = (8, "DEN", "0022301187", date(2024, 1, 15), "BOS", False)
    denver = dict(GAME, Game_ID="0022301187", FGM=44, FGA=90, REB=40)
    env = _Env(loader, monkeypatch, [LOG, second])
    env.api.get_team_game_logs.side_effect = [_team_log(GAME), _team_log(denver)]
    assert loader.main() == 0
    assert [c[0][1] for c in env.updates()] == [
        (*GAME_VALUES, 7),
        (44, 90, 16, 32, 14, 21, 40, 29, 14, 8),
    ]
    assert env.conn.commit.call_count == 2
    assert "Updated 2/2 team game logs" in capsys.readouterr().out


def test_database_error_rolls_back_and_the_next_game_is_still_processed(
    loader, monkeypatch, capsys
):
    """A failed update is rolled back and reported; the second game is still written."""
    second = (8, "DEN", "0022301187", date(2024, 1, 15), "BOS", False)
    env = _Env(loader, monkeypatch, [LOG, second])
    env.api.get_team_game_logs.side_effect = [
        _team_log(GAME),
        _team_log(dict(GAME, Game_ID="0022301187")),
    ]
    updates = []

    def execute(sql, params=None):
        if "UPDATE" in sql:
            updates.append(params)
            if len(updates) == 1:
                raise psycopg2.OperationalError("lost")

    env.cur.execute.side_effect = execute
    assert loader.main() == 0
    env.conn.rollback.assert_called_once_with()
    env.conn.commit.assert_called_once_with()
    assert [params[-1] for params in updates] == [7, 8]
    out = capsys.readouterr().out
    assert "Error: lost" in out
    assert "Updated 1/2 team game logs" in out


@pytest.mark.parametrize(
    "error",
    [
        OSError("connection reset"),
        ConnectionResetError("reset by peer"),
        KeyError("Game_ID"),
        TypeError("bad"),
        ValueError("bad"),
    ],
)
def test_api_errors_are_reported_per_game(loader, monkeypatch, capsys, error):
    """Transport, key, type and value errors are printed, rolled back and do not stop the run."""
    env, code = _run(loader, monkeypatch, [LOG], api_error=error)
    assert code == 0
    env.conn.rollback.assert_called_once_with()
    env.conn.commit.assert_not_called()
    assert "Error:" in capsys.readouterr().out


def test_an_error_on_one_row_does_not_stop_the_next(loader, monkeypatch, capsys):
    """After a transport failure on the first row the second row is still loaded."""
    second = (8, "DEN", "0022301187", date(2024, 1, 15), "BOS", False)
    env = _Env(loader, monkeypatch, [LOG, second])
    env.api.get_team_game_logs.side_effect = [
        OSError("timed out"),
        _team_log(dict(GAME, Game_ID="0022301187")),
    ]
    loader.main()
    env.conn.rollback.assert_called_once_with()
    (update,) = env.updates()
    assert update[0][1] == (*GAME_VALUES, 8)
    out = capsys.readouterr().out
    assert "Error: timed out" in out
    assert "Updated 1/2 team game logs" in out


def test_an_error_that_is_not_expected_stops_the_run(loader, monkeypatch):
    """An error outside the handled kinds is not swallowed."""
    with pytest.raises(RuntimeError):
        _run(loader, monkeypatch, [LOG], api_error=RuntimeError("bug"))


def test_remaining_count_is_reported_and_connection_closed(loader, monkeypatch, capsys):
    """The closing message shows how many team games still lack totals."""
    env, code = _run(loader, monkeypatch, [LOG], _team_log(GAME), remaining=42)
    assert code == 0
    assert "WARNING 42 team game logs still need box score data" in capsys.readouterr().out
    assert "COUNT(*)" in env.cur.execute.call_args_list[-1][0][0]
    env.cur.close.assert_called_once_with()
    env.conn.close.assert_called_once_with()


def test_no_warning_when_nothing_remains(loader, monkeypatch, capsys):
    """With every team game filled, the closing warning is not printed."""
    _, code = _run(loader, monkeypatch, [LOG], _team_log(GAME), remaining=0)
    assert code == 0
    assert "still need box score data" not in capsys.readouterr().out


def test_running_the_file_as_a_script_exits_with_the_return_code(monkeypatch):
    """Executing the module as a script exits with the status main returns."""
    conn = MagicMock()
    conn.cursor.return_value.fetchall.return_value = []
    monkeypatch.setattr(psycopg2, "connect", MagicMock(return_value=conn))
    module_path = importlib.import_module(MODULE).__file__
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(module_path, run_name="__main__")
    assert exit_info.value.code == 0
