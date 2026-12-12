"""
Unit tests for nba.scripts.loaders.fetch_nba_current_games.

The NBA endpoints, the database and the clock are replaced; box scores are small frames with
the columns the loader reads.
"""

import sys
from unittest.mock import MagicMock, call

import pandas as pd
import psycopg2
import pytest
import requests

import nba.scripts.loaders.fetch_nba_current_games as fm
from nba.scripts.loaders.fetch_nba_current_games import (
    NBACurrentGameFetcher,
    game_sides,
    minutes_played,
)

NETWORK_ERRORS = [
    OSError("network down"),
    ConnectionResetError("connection reset by peer"),
    requests.ConnectionError("connection aborted"),
]

SIDES = {"BOS": ("LAL", True), "LAL": ("BOS", False)}


def _row(**over):
    row = {
        "PLAYER_ID": 1628369,
        "TEAM_ABBREVIATION": "BOS",
        "MIN": "36:24",
        "PTS": 27,
        "REB": 8,
        "AST": 5,
        "STL": 1,
        "BLK": 2,
        "TO": 3,
        "FG3M": 4,
        "FGM": 10,
        "FGA": 20,
        "FG3A": 9,
        "FTM": 3,
        "FTA": 4,
        "PLUS_MINUS": 7,
    }
    row.update(over)
    return row


def _box(*rows, teams=None):
    return {
        "player_stats": pd.DataFrame(list(rows)),
        "team_stats": teams if teams is not None else pd.DataFrame(),
    }


def _log(player_id=1, game_id="0022500001", **over):
    log = {
        "player_id": player_id,
        "game_id": game_id,
        "game_date": "2026-01-14",
        "season": 2026,
        "team_abbrev": "BOS",
        "opponent_abbrev": "LAL",
        "is_home": True,
        "minutes_played": 36,
        "points": 27,
        "rebounds": 8,
        "assists": 5,
        "steals": 1,
        "blocks": 2,
        "turnovers": 3,
        "three_pointers_made": 4,
        "fg_made": 10,
        "fg_attempted": 20,
        "three_pt_attempted": 9,
        "ft_made": 3,
        "ft_attempted": 4,
        "plus_minus": 7,
    }
    log.update(over)
    return log


@pytest.fixture
def sleeper(monkeypatch):
    """The module's clock replaced so sleeps are recorded, not waited for."""
    sleep = MagicMock()
    monkeypatch.setattr(fm.time, "sleep", sleep)
    return sleep


# ---------------------------------------------------------------------------
# minutes_played and game_sides
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value, expected",
    [
        ("29:53", 29),
        ("29.000000:53", 29),
        ("00:45", 0),
        ("0:00", 0),
        ("48:00", 48),
        (29.9, 29),
        (36, 36),
        (0, 0),
        ("  12:10  ", 12),
        (None, 0),
        (float("nan"), 0),
        ("", 0),
        ("   ", 0),
    ],
)
def test_minutes_played_whole_minutes(value, expected):
    """Every shape of the MIN value gives whole minutes, and missing values give zero."""
    assert minutes_played(value) == expected


def test_minutes_played_unreadable_text_raises():
    """Text that is not a minutes value is an error for the caller to handle."""
    with pytest.raises(ValueError):
        minutes_played("abc:12")


def _finder(*matchups):
    return pd.DataFrame({"MATCHUP": list(matchups)})


def test_game_sides_home_row_gives_both_sides():
    """The home team's row alone names both teams."""
    assert game_sides(_finder("BOS vs. WAS")) == {"BOS": ("WAS", True), "WAS": ("BOS", False)}


def test_game_sides_visitor_row_gives_both_sides():
    """The visitor's row alone names both teams."""
    assert game_sides(_finder("WAS @ BOS")) == {"BOS": ("WAS", True), "WAS": ("BOS", False)}


def test_game_sides_both_rows_agree():
    """The two rows of one game give the same two entries."""
    assert game_sides(_finder("BOS vs. WAS", "WAS @ BOS")) == {
        "BOS": ("WAS", True),
        "WAS": ("BOS", False),
    }


def test_game_sides_ignores_missing_and_unrecognised_matchups():
    """Missing and unrecognised MATCHUP texts add nothing; a usable row still counts."""
    rows = _finder(None, float("nan"), "BOS", "", "WAS @ BOS")
    assert game_sides(rows) == {"BOS": ("WAS", True), "WAS": ("BOS", False)}


def test_game_sides_without_usable_rows_is_empty():
    """No usable MATCHUP text means no sides at all."""
    assert game_sides(_finder(None, "BOS")) == {}
    assert game_sides(pd.DataFrame({"MATCHUP": []})) == {}


# ---------------------------------------------------------------------------
# construction and connection
# ---------------------------------------------------------------------------
def test_init_uses_fifteen_requests_a_minute_and_empty_state():
    """The wrapper is limited to 15 calls a minute and nothing is collected yet."""
    f = NBACurrentGameFetcher()
    assert f.api.requests_per_minute == 15
    assert f.conn is None and f.player_logs == []
    assert f.games_processed == set() and f.games_failed == set()


def test_connect_uses_players_config(monkeypatch):
    """connect() opens a connection with the module's database settings."""
    connect = MagicMock(return_value="conn")
    monkeypatch.setattr(fm.psycopg2, "connect", connect)
    f = NBACurrentGameFetcher()
    f.connect()
    assert f.conn == "conn"
    connect.assert_called_once_with(**fm.DB_CONFIG)


def test_connect_failure_is_logged_and_raised(monkeypatch, caplog):
    """A failed connection is logged and re-raised."""
    monkeypatch.setattr(
        fm.psycopg2, "connect", MagicMock(side_effect=psycopg2.OperationalError("no"))
    )
    with caplog.at_level("ERROR"):
        with pytest.raises(psycopg2.OperationalError):
            NBACurrentGameFetcher().connect()
    assert "Database connection failed" in caplog.text


def test_close_only_when_connected():
    """close() is safe with no connection and closes an open one."""
    f = NBACurrentGameFetcher()
    f.close()
    f.conn = MagicMock()
    f.close()
    f.conn.close.assert_called_once_with()


# ---------------------------------------------------------------------------
# fetch_current_season_games
# ---------------------------------------------------------------------------
def test_fetch_games_pauses_then_queries_season(monkeypatch, sleeper, caplog):
    """A two second pause precedes the finder call, which gets the season arguments."""
    df = pd.DataFrame({"GAME_ID": ["a", "a", "b"]})
    finder = MagicMock()
    finder.return_value.get_data_frames.return_value = [df]
    monkeypatch.setattr(fm, "LeagueGameFinder", finder)
    with caplog.at_level("INFO"):
        out = NBACurrentGameFetcher().fetch_current_season_games("2025-26")
    assert out is df
    sleeper.assert_called_once_with(2)
    finder.assert_called_once_with(
        season_nullable="2025-26", season_type_nullable="Regular Season", league_id_nullable="00"
    )
    assert "Found 3 game records" in caplog.text
    assert "Unique games: 2" in caplog.text


def test_fetch_games_defaults_to_current_season(monkeypatch, sleeper):
    """Without a season the current season label is used."""
    finder = MagicMock()
    finder.return_value.get_data_frames.return_value = [pd.DataFrame({"GAME_ID": ["a"]})]
    monkeypatch.setattr(fm, "LeagueGameFinder", finder)
    monkeypatch.setattr(fm, "current_nba_season", lambda: "2031-32")
    NBACurrentGameFetcher().fetch_current_season_games()
    assert finder.call_args.kwargs["season_nullable"] == "2031-32"


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_fetch_games_network_failure_is_logged_and_raised(monkeypatch, sleeper, caplog, error):
    """A failed read is logged and re-raised, never turned into an empty season."""
    monkeypatch.setattr(fm, "LeagueGameFinder", MagicMock(side_effect=error))
    with caplog.at_level("ERROR"):
        with pytest.raises(type(error)):
            NBACurrentGameFetcher().fetch_current_season_games("2025-26")
    assert "Failed to fetch games" in caplog.text


def test_fetch_games_missing_game_id_is_logged_and_raised(monkeypatch, sleeper, caplog):
    """A response without GAME_ID is logged and re-raised as a KeyError."""
    finder = MagicMock()
    finder.return_value.get_data_frames.return_value = [pd.DataFrame({"X": [1]})]
    monkeypatch.setattr(fm, "LeagueGameFinder", finder)
    with caplog.at_level("ERROR"):
        with pytest.raises(KeyError):
            NBACurrentGameFetcher().fetch_current_season_games("2025-26")
    assert "Failed to fetch games" in caplog.text


@pytest.mark.parametrize("error", [ValueError("bad payload"), TypeError("bad type")])
def test_fetch_games_data_errors_are_raised(monkeypatch, sleeper, error):
    """Malformed payloads are re-raised too."""
    finder = MagicMock()
    finder.return_value.get_data_frames.side_effect = error
    monkeypatch.setattr(fm, "LeagueGameFinder", finder)
    with pytest.raises(type(error)):
        NBACurrentGameFetcher().fetch_current_season_games("2025-26")


# ---------------------------------------------------------------------------
# fetch_box_score
# ---------------------------------------------------------------------------
def test_fetch_box_score_splits_frames(monkeypatch, sleeper):
    """The two returned frames become player and team stats after a two second pause."""
    players, teams = pd.DataFrame({"p": [1]}), pd.DataFrame({"t": [1]})
    box = MagicMock()
    box.return_value.get_data_frames.return_value = [players, teams]
    monkeypatch.setattr(fm, "BoxScoreTraditionalV2", box)
    out = NBACurrentGameFetcher().fetch_box_score("0022500001")
    assert out["player_stats"] is players and out["team_stats"] is teams
    box.assert_called_once_with(game_id="0022500001")
    sleeper.assert_called_once_with(2)


@pytest.mark.parametrize("n_frames", [0, 1])
def test_fetch_box_score_short_responses(monkeypatch, sleeper, n_frames):
    """Missing frames are replaced by empty ones."""
    frames = [pd.DataFrame({"p": [1]})][:n_frames]
    box = MagicMock()
    box.return_value.get_data_frames.return_value = frames
    monkeypatch.setattr(fm, "BoxScoreTraditionalV2", box)
    out = NBACurrentGameFetcher().fetch_box_score("g")
    assert out["player_stats"].empty is (n_frames == 0)
    assert out["team_stats"].empty


@pytest.mark.parametrize(
    "error", NETWORK_ERRORS + [ValueError("bad"), KeyError("k"), TypeError("t")]
)
def test_fetch_box_score_error_returns_empty_frames_and_records_game(
    monkeypatch, sleeper, caplog, error
):
    """A failed read gives two empty frames, a warning and a note of the game id."""
    monkeypatch.setattr(fm, "BoxScoreTraditionalV2", MagicMock(side_effect=error))
    f = NBACurrentGameFetcher()
    with caplog.at_level("WARNING"):
        out = f.fetch_box_score("0022301186")
    assert out["player_stats"].empty and out["team_stats"].empty
    assert "Failed to fetch box score" in caplog.text
    assert f.games_failed == {"0022301186"}


def test_fetch_box_score_success_records_no_failure(monkeypatch, sleeper):
    """A box score that was read leaves games_failed empty."""
    box = MagicMock()
    box.return_value.get_data_frames.return_value = [pd.DataFrame({"p": [1]})]
    monkeypatch.setattr(fm, "BoxScoreTraditionalV2", box)
    f = NBACurrentGameFetcher()
    f.fetch_box_score("g")
    assert f.games_failed == set()


# ---------------------------------------------------------------------------
# parse_box_score
# ---------------------------------------------------------------------------
def _parse(*rows, sides=None, season=2026, box=None):
    return NBACurrentGameFetcher().parse_box_score(
        box if box is not None else _box(*rows),
        "G1",
        "2026-01-14",
        season,
        SIDES if sides is None else sides,
    )


def test_parse_home_player_exact_log():
    """A home player's row becomes the full log with the opponent from the sides."""
    (log,) = _parse(_row())
    assert log == {
        "player_id": 1628369,
        "game_id": "G1",
        "game_date": "2026-01-14",
        "season": 2026,
        "team_abbrev": "BOS",
        "opponent_abbrev": "LAL",
        "is_home": True,
        "minutes_played": 36,
        "points": 27,
        "rebounds": 8,
        "assists": 5,
        "steals": 1,
        "blocks": 2,
        "turnovers": 3,
        "three_pointers_made": 4,
        "fg_made": 10,
        "fg_attempted": 20,
        "three_pt_attempted": 9,
        "ft_made": 3,
        "ft_attempted": 4,
        "plus_minus": 7,
    }


def test_parse_away_player_and_season_argument():
    """A visitor gets is_home False, the home team as opponent and the given season."""
    (log,) = _parse(_row(TEAM_ABBREVIATION="LAL"), season=2024)
    assert (log["is_home"], log["opponent_abbrev"], log["season"]) == (False, "BOS", 2024)


def test_parse_minutes_text_gives_whole_minutes():
    """Minutes such as "29:53" are stored as 29, whatever form the value takes."""
    out = _parse(
        _row(PLAYER_ID=1, MIN="29:53"),
        _row(PLAYER_ID=2, MIN="29.000000:53"),
        _row(PLAYER_ID=3, MIN=29.9),
    )
    assert [r["minutes_played"] for r in out] == [29, 29, 29]


def test_parse_team_missing_from_sides_is_skipped_with_warning(caplog):
    """A player whose team is not in sides is skipped with a warning; others are kept."""
    with caplog.at_level("WARNING"):
        out = _parse(_row(PLAYER_ID=1, TEAM_ABBREVIATION="MIA"), _row(PLAYER_ID=2))
    assert [r["player_id"] for r in out] == [2]
    assert "No matchup known for MIA" in caplog.text


def test_parse_empty_sides_skips_every_row():
    """Without any known sides no row can be given an opponent."""
    assert _parse(_row(PLAYER_ID=1), _row(PLAYER_ID=2), sides={}) == []


@pytest.mark.parametrize("minutes", [None, float("nan"), "", "0:00", "00:45", 0, 0.4])
def test_parse_skips_players_who_did_not_play(minutes):
    """Missing, zero and under-a-minute rows are dropped."""
    out = _parse(_row(MIN=minutes), _row())
    assert [r["minutes_played"] for r in out] == [36]


def test_parse_zero_minute_player_of_unknown_team_gives_no_warning(caplog):
    """A player who did not play is dropped before the team is looked up."""
    with caplog.at_level("WARNING"):
        out = _parse(_row(MIN=None, TEAM_ABBREVIATION="MIA"))
    assert out == [] and "No matchup known" not in caplog.text


def test_parse_missing_numbers_become_zero():
    """A missing stat value is stored as zero."""
    row = _row(PTS=None, REB=float("nan"), PLUS_MINUS=None, FTA=float("nan"))
    (log,) = _parse(row)
    assert (log["points"], log["rebounds"], log["plus_minus"], log["ft_attempted"]) == (0, 0, 0, 0)


def test_parse_bad_row_is_skipped_with_warning(caplog):
    """A row with an unreadable value is skipped, others kept."""
    with caplog.at_level("WARNING"):
        out = _parse(_row(MIN="abc"), _row(PLAYER_ID=2), _row(PLAYER_ID=3))
    assert [r["player_id"] for r in out] == [2, 3]
    assert "Failed to parse player" in caplog.text


def test_parse_row_with_wrong_type_is_skipped_with_warning(caplog):
    """A row whose player id is missing is skipped with a warning, others kept."""
    with caplog.at_level("WARNING"):
        out = _parse(_row(PLAYER_ID=None), _row(PLAYER_ID=2))
    assert [r["player_id"] for r in out] == [2]
    assert "Failed to parse player" in caplog.text


def test_parse_missing_column_skips_every_row():
    """A frame without a required column yields no logs."""
    frame = pd.DataFrame([_row()]).drop(columns=["FG3M"])
    assert _parse(box={"player_stats": frame, "team_stats": pd.DataFrame()}) == []


def test_parse_empty_box_score(caplog):
    """An empty player table gives no logs and a warning."""
    with caplog.at_level("WARNING"):
        out = _parse()
    assert out == []
    assert "No player stats in box score" in caplog.text


# ---------------------------------------------------------------------------
# insert_game_logs
# ---------------------------------------------------------------------------
def _db(valid_ids):
    f = NBACurrentGameFetcher()
    f.conn = MagicMock()
    cur = f.conn.cursor.return_value
    cur.fetchall.return_value = [(i,) for i in valid_ids]
    return f, cur


def test_insert_nothing_to_insert(caplog):
    """An empty list returns zero without touching the database."""
    f, cur = _db([])
    with caplog.at_level("WARNING"):
        assert f.insert_game_logs([]) == 0
    f.conn.cursor.assert_not_called()
    assert "No game logs to insert" in caplog.text


def test_insert_keeps_known_players_in_column_order(monkeypatch, caplog):
    """Known players are upserted in the table's column order; unknown ones are skipped."""
    ev = MagicMock()
    monkeypatch.setattr(fm, "execute_values", ev)
    f, cur = _db([1, 2])
    with caplog.at_level("WARNING"):
        n = f.insert_game_logs([_log(1), _log(99), _log(2, points=11)])
    assert n == 2
    (cursor, query, data), _ = ev.call_args
    assert cursor is cur
    assert "ON CONFLICT (player_id, game_id, game_date)" in query
    assert data[0] == (
        1, "0022500001", "2026-01-14", 2026, "BOS", "LAL", True,
        36, 27, 8, 5, 1, 2, 3, 4, 10, 20, 9, 3, 4, 7,
    )  # fmt: skip
    assert data[1][0] == 2 and data[1][8] == 11
    assert len(data) == 2
    f.conn.commit.assert_called_once_with()
    assert "Skipped 1 players not in database" in caplog.text
    cur.execute.assert_called_once_with("SELECT player_id FROM player_profile")


def test_insert_all_unknown_players_returns_zero(monkeypatch, caplog):
    """When every player is unknown nothing is written or committed."""
    ev = MagicMock()
    monkeypatch.setattr(fm, "execute_values", ev)
    f, _ = _db([5])
    with caplog.at_level("WARNING"):
        assert f.insert_game_logs([_log(1), _log(2)]) == 0
    ev.assert_not_called()
    f.conn.commit.assert_not_called()
    assert "Skipped 2 players not in database" in caplog.text


def test_insert_all_known_has_no_skip_warning(monkeypatch, caplog):
    """No skip message is logged when every player is known."""
    monkeypatch.setattr(fm, "execute_values", MagicMock())
    f, _ = _db([1])
    with caplog.at_level("WARNING"):
        assert f.insert_game_logs([_log(1)]) == 1
    assert "Skipped" not in caplog.text


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------
def _games_frame():
    return pd.DataFrame(
        {
            "GAME_ID": ["G1", "G1", "G2"],
            "GAME_DATE": ["2026-01-13", "2026-01-13", "2026-01-14T00:00:00"],
            "TEAM_ABBREVIATION": ["BOS", "LAL", "MIA"],
            "MATCHUP": ["BOS vs. LAL", "LAL @ BOS", "MIA @ NYK"],
        }
    )


def _run_fetcher(games=None, logs_by_game=None):
    f = NBACurrentGameFetcher()
    f.fetch_current_season_games = MagicMock(
        return_value=_games_frame() if games is None else games
    )
    f.fetch_box_score = MagicMock(side_effect=lambda gid: {"game": gid})
    logs = logs_by_game or {"G1": [_log(1, "G1")], "G2": [_log(2, "G2")]}
    f.parse_box_score = MagicMock(
        side_effect=lambda box, gid, date, season, sides: logs.get(gid, [])
    )
    f.insert_game_logs = MagicMock(return_value=2)
    return f


def test_run_collects_logs_for_each_unique_game(caplog):
    """Each unique game's box score is fetched and parsed with its formatted date."""
    f = _run_fetcher()
    f.run(season="2025-26")
    assert f.fetch_box_score.call_args_list == [call("G1"), call("G2")]
    assert f.parse_box_score.call_args_list == [
        call(
            {"game": "G1"}, "G1", "2026-01-13", 2026, {"BOS": ("LAL", True), "LAL": ("BOS", False)}
        ),
        call(
            {"game": "G2"}, "G2", "2026-01-14", 2026, {"NYK": ("MIA", True), "MIA": ("NYK", False)}
        ),
    ]
    assert [row["player_id"] for row in f.player_logs] == [1, 2]
    assert f.games_processed == {"G1", "G2"}
    f.insert_game_logs.assert_not_called()


def test_run_without_insert_says_so(caplog):
    """Without the insert flag the run ends with the dry-run message."""
    f = _run_fetcher()
    with caplog.at_level("INFO"):
        f.run(season="2025-26")
    assert "use --insert to save to database" in caplog.text


def test_run_with_insert_writes_collected_logs():
    """With insert the collected logs are passed to insert_game_logs."""
    f = _run_fetcher()
    f.run(season="2025-26", insert=True)
    f.insert_game_logs.assert_called_once_with(f.player_logs)
    assert len(f.player_logs) == 2


def test_run_games_with_no_logs_are_not_counted():
    """A game that parses to nothing is not marked processed."""
    f = _run_fetcher(logs_by_game={"G1": [_log(1, "G1")], "G2": []})
    f.run(season="2025-26", insert=True)
    assert f.games_processed == {"G1"}


def test_run_insert_with_no_logs_does_nothing(caplog):
    """With no collected logs insert is not called and no dry-run message is shown."""
    f = _run_fetcher(logs_by_game={"G1": [], "G2": []})
    with caplog.at_level("INFO"):
        f.run(season="2025-26", insert=True)
    f.insert_game_logs.assert_not_called()
    assert "use --insert" not in caplog.text


def test_run_no_games_returns_early(caplog):
    """An empty season stops before any box score is fetched."""
    f = _run_fetcher(games=pd.DataFrame())
    with caplog.at_level("WARNING"):
        f.run(season="2025-26")
    f.fetch_box_score.assert_not_called()
    assert "No games found" in caplog.text


def test_run_defaults_season(monkeypatch):
    """The current season label is fetched when none is given."""
    monkeypatch.setattr(fm, "current_nba_season", lambda: "2031-32")
    f = _run_fetcher(games=pd.DataFrame())
    f.run()
    f.fetch_current_season_games.assert_called_once_with("2031-32")


def test_run_passes_season_end_year_from_label():
    """The season label 2024-25 reaches the parser as 2025."""
    f = _run_fetcher()
    f.run(season="2024-25")
    assert {c.args[3] for c in f.parse_box_score.call_args_list} == {2025}


def test_run_season_year_is_computed_from_the_default_season(monkeypatch):
    """With no season given the end year comes from the current season label."""
    monkeypatch.setattr(fm, "current_nba_season", lambda: "2031-32")
    f = _run_fetcher()
    f.run()
    assert {c.args[3] for c in f.parse_box_score.call_args_list} == {2032}


def test_run_summary_reports_box_scores_not_read(sleeper, monkeypatch, caplog):
    """A game whose box score cannot be read is counted in the summary and the run goes on."""
    box = MagicMock()
    box.return_value.get_data_frames.side_effect = [
        ConnectionResetError("reset"),
        [pd.DataFrame([_row(TEAM_ABBREVIATION="MIA")])],
    ]
    monkeypatch.setattr(fm, "BoxScoreTraditionalV2", box)
    f = NBACurrentGameFetcher()
    f.fetch_current_season_games = MagicMock(return_value=_games_frame())
    with caplog.at_level("INFO"):
        f.run(season="2025-26")
    assert f.games_failed == {"G1"}
    assert f.games_processed == {"G2"}
    assert [r["team_abbrev"] for r in f.player_logs] == ["MIA"]
    assert [r["opponent_abbrev"] for r in f.player_logs] == ["NYK"]
    assert "Box scores not read: 1" in caplog.text


def test_run_summary_has_no_failure_line_when_all_boxes_read(caplog):
    """Without failed reads the summary does not mention box scores not read."""
    f = _run_fetcher()
    with caplog.at_level("INFO"):
        f.run(season="2025-26")
    assert "Box scores not read" not in caplog.text
    assert "Games processed: 2" in caplog.text


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_run_season_read_failure_rolls_back_and_raises(caplog, error):
    """A failed season read is not an empty season: it is logged, rolled back and raised."""
    f = _run_fetcher()
    f.conn = MagicMock()
    f.fetch_current_season_games.side_effect = error
    with caplog.at_level("ERROR"):
        with pytest.raises(type(error)):
            f.run(season="2025-26")
    f.conn.rollback.assert_called_once_with()
    f.fetch_box_score.assert_not_called()
    assert "Fetch failed" in caplog.text


def test_run_database_error_rolls_back_and_raises():
    """A database error during insert rolls the connection back and is re-raised."""
    f = _run_fetcher()
    f.conn = MagicMock()
    f.insert_game_logs.side_effect = psycopg2.OperationalError("lost")
    with pytest.raises(psycopg2.OperationalError):
        f.run(season="2025-26", insert=True)
    f.conn.rollback.assert_called_once_with()


def test_run_error_rolls_back_and_raises(caplog):
    """A data error rolls the connection back and is re-raised."""
    f = _run_fetcher()
    f.conn = MagicMock()
    f.fetch_box_score.side_effect = KeyError("bad")
    with caplog.at_level("ERROR"):
        with pytest.raises(KeyError):
            f.run(season="2025-26")
    f.conn.rollback.assert_called_once_with()
    assert "Fetch failed" in caplog.text


def test_run_error_without_connection_still_raises():
    """With no open connection the error is raised without a rollback attempt."""
    f = _run_fetcher()
    f.fetch_box_score.side_effect = ValueError("bad")
    with pytest.raises(ValueError):
        f.run(season="2025-26")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def _patch_fetcher(monkeypatch):
    fetcher = MagicMock()
    monkeypatch.setattr(fm, "NBACurrentGameFetcher", MagicMock(return_value=fetcher))
    return fetcher


def test_main_defaults(monkeypatch):
    """No arguments connects, runs without insert and closes."""
    fetcher = _patch_fetcher(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["x"])
    fm.main()
    fetcher.connect.assert_called_once_with()
    fetcher.run.assert_called_once_with(season=None, insert=False)
    fetcher.close.assert_called_once_with()


def test_main_passes_season_and_insert(monkeypatch):
    """--season and --insert are passed to run."""
    fetcher = _patch_fetcher(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["x", "--season", "2024-25", "--insert"])
    fm.main()
    fetcher.run.assert_called_once_with(season="2024-25", insert=True)


def test_main_closes_and_raises_on_failure(monkeypatch, caplog):
    """A failure is logged and re-raised, and the connection is still closed."""
    fetcher = _patch_fetcher(monkeypatch)
    fetcher.run.side_effect = ValueError("boom")
    monkeypatch.setattr(sys, "argv", ["x"])
    with caplog.at_level("ERROR"):
        with pytest.raises(ValueError):
            fm.main()
    fetcher.close.assert_called_once_with()
    assert "Failed: boom" in caplog.text


@pytest.mark.parametrize("error", NETWORK_ERRORS)
def test_main_network_failure_is_logged_raised_and_closes(monkeypatch, caplog, error):
    """A network failure from run is logged, re-raised and the connection is closed."""
    fetcher = _patch_fetcher(monkeypatch)
    fetcher.run.side_effect = error
    monkeypatch.setattr(sys, "argv", ["x"])
    with caplog.at_level("ERROR"):
        with pytest.raises(type(error)):
            fm.main()
    fetcher.close.assert_called_once_with()
    assert "Failed:" in caplog.text


def test_main_connection_failure_still_closes(monkeypatch):
    """A failed connect still reaches close()."""
    fetcher = _patch_fetcher(monkeypatch)
    fetcher.connect.side_effect = psycopg2.OperationalError("down")
    monkeypatch.setattr(sys, "argv", ["x"])
    with pytest.raises(psycopg2.OperationalError):
        fm.main()
    fetcher.run.assert_not_called()
    fetcher.close.assert_called_once_with()
