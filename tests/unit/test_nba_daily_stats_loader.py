"""
Unit tests for nba.scripts.fetch_daily_stats.

ESPN readers, the player lookup, the clock, sleeping and the database connections are all
replaced; the payloads are small hand-written box scores.
"""

import sys
import types
import urllib.error
from datetime import date, datetime
from unittest.mock import MagicMock, call

import psycopg2
import pytest

from nba.scripts import fetch_daily_stats as fds
from nba.scripts.fetch_daily_stats import NBAStatsUpdater, is_nba_game, parse_player_stats

LABELS = [
    "MIN",
    "FG",
    "3PT",
    "FT",
    "REB",
    "AST",
    "TO",
    "STL",
    "BLK",
    "OREB",
    "DREB",
    "PF",
    "+/-",
    "PTS",
]


def _player(stats=None, name="Jayson Tatum", espn_id="4065648"):
    values = {
        "MIN": "36:12",
        "FG": "10-20",
        "3PT": "3-8",
        "FT": "4-5",
        "REB": "8",
        "AST": "5",
        "TO": "2",
        "STL": "1",
        "BLK": "1",
        "OREB": "1",
        "DREB": "7",
        "PF": "3",
        "+/-": "+7",
        "PTS": "27",
    }
    values.update(stats or {})
    return {
        "athlete": {"id": espn_id, "displayName": name},
        "stats": [values[k] for k in LABELS],
    }


# ---------------------------------------------------------------------------
# parse_player_stats
# ---------------------------------------------------------------------------
def test_parse_full_stat_line():
    """Every column of a normal box-score line is parsed to its integer value."""
    assert parse_player_stats(_player(), LABELS) == {
        "minutes_played": 36,
        "points": 27,
        "rebounds": 8,
        "assists": 5,
        "steals": 1,
        "blocks": 1,
        "turnovers": 2,
        "three_pointers_made": 3,
        "three_pt_attempted": 8,
        "fg_made": 10,
        "fg_attempted": 20,
        "ft_made": 4,
        "ft_attempted": 5,
        "plus_minus": 7,
    }


@pytest.mark.parametrize("minutes", ["--", "", "None", "0", "0:00", "240", "61:00"])
def test_parse_skips_dnp_and_season_totals(minutes):
    """Missing, zero and over-sixty minute lines are not game lines."""
    assert parse_player_stats(_player({"MIN": minutes}), LABELS) is None


def test_parse_plain_number_minutes():
    """Minutes without a colon are read as a number."""
    assert parse_player_stats(_player({"MIN": "22"}), LABELS)["minutes_played"] == 22


def test_parse_non_numeric_minutes_is_none():
    """Unreadable minutes drop the line."""
    assert parse_player_stats(_player({"MIN": "abc"}), LABELS) is None


def test_parse_non_numeric_count_is_none():
    """An unreadable counting stat drops the whole line."""
    assert parse_player_stats(_player({"PTS": "x"}), LABELS) is None


def test_parse_missing_labels_or_stats_is_none():
    """No labels or no stats leaves no minutes, so no line."""
    assert parse_player_stats(_player(), []) is None
    assert parse_player_stats({"stats": []}, LABELS) is None
    assert parse_player_stats({}, LABELS) is None


@pytest.mark.parametrize(
    "fg, expected",
    [
        ("--", (0, 0)),
        ("", (0, 0)),
        ("5", (0, 0)),
        ("a-b", (0, 0)),
        ("1-2-3", (0, 0)),
        ("5-12", (5, 12)),
    ],
)
def test_parse_made_attempted_variants(fg, expected):
    """Malformed made-attempted text gives zeros; a good pair is split."""
    out = parse_player_stats(_player({"FG": fg}), LABELS)
    assert (out["fg_made"], out["fg_attempted"]) == expected


@pytest.mark.parametrize(
    "raw, expected", [("-12", -12), ("+0", 0), ("3.0", 3), ("N/A", 0), ("", 0)]
)
def test_parse_plus_minus_variants(raw, expected):
    """Plus-minus accepts signs and floats and falls back to zero."""
    assert parse_player_stats(_player({"+/-": raw}), LABELS)["plus_minus"] == expected


def test_parse_plus_minus_alternative_label():
    """A PLUSMINUS label is used when +/- is absent."""
    labels = ["MIN", "PLUSMINUS"]
    player = {"stats": ["30", "-4"]}
    assert parse_player_stats(player, labels)["plus_minus"] == -4


def test_parse_blank_counts_default_to_zero():
    """Empty counting stats count as zero."""
    out = parse_player_stats(_player({"REB": "", "AST": None}), LABELS)
    assert (out["rebounds"], out["assists"]) == (0, 0)


# ---------------------------------------------------------------------------
# is_nba_game
# ---------------------------------------------------------------------------
def test_is_nba_game_rules():
    """Both sides must be league teams."""
    assert is_nba_game("BOS", "LAL")
    assert not is_nba_game("BOS", "WORLD")
    assert not is_nba_game(None, "LAL")


# ---------------------------------------------------------------------------
# connect / close
# ---------------------------------------------------------------------------
def test_connect_opens_both_databases(monkeypatch):
    """connect() opens one connection per configured database."""
    connect = MagicMock(side_effect=["players", "games"])
    monkeypatch.setattr(fds.psycopg2, "connect", connect)
    u = NBAStatsUpdater()
    u.connect()
    assert (u.conn_players, u.conn_games) == ("players", "games")
    assert connect.call_args_list == [call(**fds.DB_PLAYERS), call(**fds.DB_GAMES)]


def test_close_closes_open_connections_only():
    """close() closes whichever connections exist."""
    u = NBAStatsUpdater()
    u.close()
    u.conn_players, u.conn_games = MagicMock(), MagicMock()
    u.close()
    u.conn_players.close.assert_called_once_with()
    u.conn_games.close.assert_called_once_with()


# ---------------------------------------------------------------------------
# ESPN readers
# ---------------------------------------------------------------------------
@pytest.fixture
def espn(monkeypatch):
    """A stand-in for nba.utils.espn_scoreboard."""
    mod = types.ModuleType("nba.utils.espn_scoreboard")
    mod.scoreboard = MagicMock(return_value={"events": [{"id": "1"}, {"id": "2"}]})
    mod.summary = MagicMock(return_value={"boxscore": {}})
    monkeypatch.setitem(sys.modules, "nba.utils.espn_scoreboard", mod)
    return mod


def test_get_games_for_date_uses_compact_date(espn):
    """The scoreboard is asked for YYYYMMDD with the loader's timeout and limit."""
    events = NBAStatsUpdater().get_games_for_date("2026-01-14")
    assert [e["id"] for e in events] == ["1", "2"]
    espn.scoreboard.assert_called_once_with("20260114", timeout=15, limit=50)


def test_get_games_for_date_without_events_key(espn):
    """A document without events gives an empty list."""
    espn.scoreboard.return_value = {}
    assert NBAStatsUpdater().get_games_for_date("2026-01-14") == []


@pytest.mark.parametrize(
    "exc",
    [
        KeyError("x"),
        TypeError("x"),
        ValueError("x"),
        OSError("x"),
        urllib.error.URLError("unreachable"),
        ConnectionResetError("reset"),
    ],
)
def test_get_games_for_date_errors_give_empty_list(espn, exc, caplog):
    """A failing read is logged, recorded and yields no games."""
    espn.scoreboard.side_effect = exc
    u = NBAStatsUpdater()
    with caplog.at_level("ERROR"):
        assert u.get_games_for_date("2026-01-14") == []
    assert "Error fetching games" in caplog.text
    assert u.failed_reads == ["scoreboard 2026-01-14"]


def test_get_games_for_date_does_not_swallow_database_errors(espn):
    """A database error is not a source read failure and is not caught here."""
    espn.scoreboard.side_effect = psycopg2.Error("db")
    u = NBAStatsUpdater()
    with pytest.raises(psycopg2.Error):
        u.get_games_for_date("2026-01-14")
    assert u.failed_reads == []


def test_successful_reads_leave_failed_reads_empty(espn):
    """A new updater has no failed reads and good reads add none."""
    u = NBAStatsUpdater()
    assert u.failed_reads == []
    u.get_games_for_date("2026-01-14")
    u.get_boxscore("401")
    assert u.failed_reads == []


def test_get_boxscore_returns_summary(espn):
    """The summary for the game id is returned as read."""
    assert NBAStatsUpdater().get_boxscore("401") == {"boxscore": {}}
    espn.summary.assert_called_once_with("401", timeout=15)


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("bad json"),
        KeyError("x"),
        TypeError("x"),
        urllib.error.URLError("unreachable"),
        ConnectionResetError("reset"),
    ],
)
def test_get_boxscore_error_returns_none(espn, exc, caplog):
    """A failing summary read is logged, recorded and returns None."""
    espn.summary.side_effect = exc
    u = NBAStatsUpdater()
    with caplog.at_level("ERROR"):
        assert u.get_boxscore("401") is None
    assert "Error fetching boxscore for game 401" in caplog.text
    assert u.failed_reads == ["box score 401"]


# ---------------------------------------------------------------------------
# map_player_to_db_id
# ---------------------------------------------------------------------------
def test_map_player_builds_lookup_once_and_resolves(monkeypatch):
    """The lookup is created from the players connection once and reused."""
    lookup_cls = MagicMock()
    lookup_cls.return_value.resolve.side_effect = [11, 12]
    monkeypatch.setattr(fds, "PlayerLookup", lookup_cls)
    u = NBAStatsUpdater()
    u.conn_players = "conn"
    assert u.map_player_to_db_id("1", "A B", date(2026, 1, 14)) == 11
    assert u.map_player_to_db_id("2", "C D") == 12
    lookup_cls.assert_called_once_with("conn")
    assert lookup_cls.return_value.resolve.call_args_list == [
        call("A B", date(2026, 1, 14)),
        call("C D", None),
    ]


def test_map_player_unknown_logs_warning(monkeypatch, caplog):
    """An unresolved name is logged with its ESPN id and returns None."""
    monkeypatch.setattr(fds, "PlayerLookup", MagicMock())
    fds.PlayerLookup.return_value.resolve.return_value = None
    u = NBAStatsUpdater()
    with caplog.at_level("WARNING"):
        assert u.map_player_to_db_id("99", "Nobody") is None
    assert "No DB mapping for Nobody (ESPN ID: 99)" in caplog.text


# ---------------------------------------------------------------------------
# load_player_game
# ---------------------------------------------------------------------------
GAME_INFO = {"game_date": "2026-01-14", "team": "BOS", "opponent": "LAL", "is_home": True}


def _updater(player_id=5, existing=None):
    u = NBAStatsUpdater()
    u.conn_players = MagicMock()
    cur = u.conn_players.cursor.return_value
    cur.fetchone.return_value = existing
    u.map_player_to_db_id = MagicMock(return_value=player_id)
    return u, cur


def test_load_inserts_new_row_with_exact_values():
    """A player without a row is inserted in column order and committed."""
    u, cur = _updater()
    assert u.load_player_game(_player(), GAME_INFO, LABELS) is True
    select, insert = cur.execute.call_args_list
    assert select.args[1] == (5, "2026-01-14")
    assert "INSERT INTO player_game_logs" in insert.args[0]
    assert insert.args[1] == (
        5, "2026-01-14_BOS", "2026-01-14", 2026, "BOS", "LAL", True,
        36, 27, 8, 5, 1, 1, 2, 3, 8, 10, 20, 4, 5, 7,
    )  # fmt: skip
    u.conn_players.commit.assert_called_once_with()
    cur.close.assert_called_once_with()
    u.map_player_to_db_id.assert_called_once_with("4065648", "Jayson Tatum", "2026-01-14")


def test_load_updates_existing_row():
    """A player with a row for that date is updated, keyed on player and date."""
    u, cur = _updater(existing=(5,))
    assert u.load_player_game(_player(), GAME_INFO, LABELS) is True
    update = cur.execute.call_args_list[1]
    assert "UPDATE player_game_logs" in update.args[0]
    assert update.args[1][:3] == ("2026-01-14_BOS", 2026, "BOS")
    assert update.args[1][-2:] == (5, "2026-01-14")
    assert len(update.args[1]) == 21
    u.conn_players.commit.assert_called_once_with()


def test_load_season_follows_game_date():
    """An October game belongs to the season ending the next year."""
    u, cur = _updater()
    info = dict(GAME_INFO, game_date=date(2025, 10, 29))
    u.load_player_game(_player(), info, LABELS)
    assert cur.execute.call_args_list[1].args[1][3] == 2026


def test_load_unmapped_player_writes_nothing():
    """An unknown player is skipped before any SQL runs."""
    u, cur = _updater(player_id=None)
    assert u.load_player_game(_player(), GAME_INFO, LABELS) is False
    u.conn_players.cursor.assert_not_called()


def test_load_dnp_writes_nothing():
    """A did-not-play line is skipped before any SQL runs."""
    u, cur = _updater()
    assert u.load_player_game(_player({"MIN": "--"}), GAME_INFO, LABELS) is False
    u.conn_players.cursor.assert_not_called()


def test_load_missing_athlete_block_uses_defaults():
    """A line without athlete info asks the lookup with None and an empty name."""
    u, cur = _updater(player_id=None)
    u.load_player_game({"stats": []}, GAME_INFO, LABELS)
    u.map_player_to_db_id.assert_called_once_with(None, "", "2026-01-14")


# ---------------------------------------------------------------------------
# record_start_times
# ---------------------------------------------------------------------------
def _scoreboard_event():
    return {
        "id": "401",
        "date": "2026-01-15T00:30Z",
        "competitions": [
            {
                "competitors": [
                    {"homeAway": "home", "team": {"abbreviation": "BOS"}},
                    {"homeAway": "away", "team": {"abbreviation": "LAL"}},
                ]
            }
        ],
    }


def test_record_start_times_commits_and_logs(monkeypatch, caplog):
    """Filled rows are committed and logged; unmatched games are warned about."""
    u = NBAStatsUpdater()
    u.conn_games = MagicMock()
    unmatched = [types.SimpleNamespace(away="LAL", home="BOS", espn_id="401")]
    fill = MagicMock(return_value=(2, unmatched))
    monkeypatch.setattr(fds, "fill_start_times", fill)
    with caplog.at_level("INFO"):
        u.record_start_times(date(2026, 1, 14), [_scoreboard_event()])
    (conn, day, starts), _ = fill.call_args
    assert conn is u.conn_games and day == date(2026, 1, 14)
    assert [(s.away, s.home) for s in starts] == [("LAL", "BOS")]
    u.conn_games.commit.assert_called_once_with()
    assert "start_time filled for 2 game(s) on 2026-01-14" in caplog.text
    assert "no games row for LAL @ BOS on 2026-01-14 (ESPN 401)" in caplog.text


def test_record_start_times_nothing_filled_is_quiet(monkeypatch, caplog):
    """No filled rows and no unmatched games logs nothing."""
    u = NBAStatsUpdater()
    u.conn_games = MagicMock()
    monkeypatch.setattr(fds, "fill_start_times", MagicMock(return_value=(0, [])))
    with caplog.at_level("INFO"):
        u.record_start_times(date(2026, 1, 14), [])
    assert "start_time filled" not in caplog.text
    u.conn_games.commit.assert_called_once_with()


def test_record_start_times_database_error_rolls_back(monkeypatch, caplog):
    """A database error is rolled back and logged, never raised."""
    u = NBAStatsUpdater()
    u.conn_games = MagicMock()
    monkeypatch.setattr(fds, "fill_start_times", MagicMock(side_effect=psycopg2.Error("down")))
    with caplog.at_level("WARNING"):
        u.record_start_times(date(2026, 1, 14), [])
    u.conn_games.rollback.assert_called_once_with()
    u.conn_games.commit.assert_not_called()
    assert "start_time not recorded for 2026-01-14" in caplog.text


# ---------------------------------------------------------------------------
# process_game
# ---------------------------------------------------------------------------
def _game_event(status="STATUS_FINAL", home="BOS", away="LAL", competitors=None):
    comp = {
        "status": {"type": {"name": status}},
        "competitors": (
            competitors
            if competitors is not None
            else [
                {"homeAway": "home", "team": {"abbreviation": home}},
                {"homeAway": "away", "team": {"abbreviation": away}},
            ]
        ),
    }
    return {"id": "401", "competitions": [comp]}


def _box(*teams):
    return {"boxscore": {"players": list(teams)}}


def _team(abbrev, athletes, labels=("MIN",)):
    return {
        "team": {"abbreviation": abbrev},
        "statistics": [{"labels": list(labels), "athletes": athletes}],
    }


@pytest.fixture
def sleeper(monkeypatch):
    """The patched clock used for rate limiting."""
    sleep = MagicMock()
    monkeypatch.setattr(fds.time, "sleep", sleep)
    return sleep


def _processor(box):
    u = NBAStatsUpdater()
    u.get_boxscore = MagicMock(return_value=box)
    u.load_player_game = MagicMock(return_value=True)
    return u


@pytest.mark.parametrize(
    "event",
    [
        {"id": "1"},
        {"id": "1", "competitions": []},
        _game_event(status="STATUS_IN_PROGRESS"),
        _game_event(status="STATUS_SCHEDULED"),
        _game_event(competitors=[{"homeAway": "home", "team": {"abbreviation": "BOS"}}]),
        _game_event(
            competitors=[
                {"homeAway": "home", "team": {"abbreviation": "BOS"}},
                {"homeAway": "home", "team": {"abbreviation": "LAL"}},
            ]
        ),
        _game_event(home="STARS", away="STRIPES"),
    ],
)
def test_process_game_skips_unusable_events(event, sleeper):
    """Unfinished, malformed and non-league games never fetch a box score."""
    u = _processor(_box())
    u.process_game(event, "2026-01-14")
    u.get_boxscore.assert_not_called()
    sleeper.assert_not_called()


def test_process_game_missing_status_is_skipped(sleeper):
    """A competition without a status is not final."""
    event = _game_event()
    del event["competitions"][0]["status"]
    u = _processor(_box())
    u.process_game(event, "2026-01-14")
    u.get_boxscore.assert_not_called()


def test_process_game_without_boxscore_does_not_sleep(sleeper):
    """When the box score cannot be read there is no pause and no loading."""
    u = _processor(None)
    u.process_game(_game_event(), "2026-01-14")
    u.get_boxscore.assert_called_once_with("401")
    sleeper.assert_not_called()
    u.load_player_game.assert_not_called()


def test_process_game_pauses_half_a_second_after_boxscore(sleeper):
    """One half-second pause follows each fetched box score."""
    u = _processor(_box())
    u.process_game(_game_event(), "2026-01-14")
    sleeper.assert_called_once_with(0.5)


def test_process_game_sets_home_and_opponent(caplog, sleeper):
    """Each team's players get their own team, the opponent and the home flag."""
    p1, p2, p3 = {"n": 1}, {"n": 2}, {"n": 3}
    u = _processor(_box(_team("BOS", [p1, p2]), _team("LAL", [p3])))
    with caplog.at_level("INFO"):
        u.process_game(_game_event(), "2026-01-14")
    infos = [c.args[1] for c in u.load_player_game.call_args_list]
    assert infos == [
        {"game_date": "2026-01-14", "team": "BOS", "opponent": "LAL", "is_home": True},
        {"game_date": "2026-01-14", "team": "BOS", "opponent": "LAL", "is_home": True},
        {"game_date": "2026-01-14", "team": "LAL", "opponent": "BOS", "is_home": False},
    ]
    assert u.load_player_game.call_args_list[0].args[2] == ["MIN"]
    assert "Loaded: 3 players" in caplog.text


def test_process_game_counts_only_loaded_players(caplog, sleeper):
    """Skipped players are not counted in the loaded total."""
    u = _processor(_box(_team("BOS", [{}, {}, {}])))
    u.load_player_game.side_effect = [True, False, True]
    with caplog.at_level("INFO"):
        u.process_game(_game_event(), "2026-01-14")
    assert "Loaded: 2 players" in caplog.text


def test_process_game_normalizes_team_names(sleeper):
    """ESPN short abbreviations are normalized for both the game and the box score."""
    event = _game_event(home="GS", away="NY")
    u = _processor(_box(_team("GS", [{}]), _team("NY", [{}])))
    u.process_game(event, "2026-01-14")
    teams = [(c.args[1]["team"], c.args[1]["opponent"]) for c in u.load_player_game.call_args_list]
    assert teams == [("GSW", "NYK"), ("NYK", "GSW")]


def test_process_game_box_without_players(caplog, sleeper):
    """A box score without players loads nothing."""
    u = _processor({"boxscore": {}})
    with caplog.at_level("INFO"):
        u.process_game(_game_event(), "2026-01-14")
    u.load_player_game.assert_not_called()
    assert "Loaded: 0 players" in caplog.text


# ---------------------------------------------------------------------------
# run / main
# ---------------------------------------------------------------------------
class _FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 15, 9, 0, tzinfo=tz)


@pytest.fixture
def clock(monkeypatch):
    """The module's datetime pinned to 2026-01-15 09:00 Eastern."""
    monkeypatch.setattr(fds, "datetime", _FixedDateTime)


def _run_updater():
    u = NBAStatsUpdater()
    u.connect = MagicMock()
    u.close = MagicMock()
    u.get_games_for_date = MagicMock(return_value=[{"id": "a"}, {"id": "b"}])
    u.record_start_times = MagicMock()
    u.process_game = MagicMock()
    return u


def test_run_walks_consecutive_days_and_today(clock, caplog):
    """Each day is fetched, its starts recorded, games processed, then today is added."""
    u = _run_updater()
    with caplog.at_level("INFO"):
        u.run("2026-01-13", days=2)
    assert [c.args[0] for c in u.get_games_for_date.call_args_list] == [
        "2026-01-13",
        "2026-01-14",
        "2026-01-15",
    ]
    assert [c.args[0] for c in u.record_start_times.call_args_list] == [
        date(2026, 1, 13),
        date(2026, 1, 14),
        date(2026, 1, 15),
    ]
    assert [c.args[1] for c in u.process_game.call_args_list] == ["2026-01-13"] * 2 + [
        "2026-01-14"
    ] * 2
    assert "COMPLETE - Processed 4 games" in caplog.text
    u.connect.assert_called_once_with()
    u.close.assert_called_once_with()


def test_run_returns_no_failures_on_a_clean_run(clock, caplog):
    """A run where every read succeeded returns an empty list and logs no failure."""
    u = _run_updater()
    with caplog.at_level("ERROR"):
        assert u.run("2026-01-15") == []
    assert "source read(s) failed" not in caplog.text


def test_run_records_failed_scoreboard_and_still_processes_other_days(clock, espn, sleeper, caplog):
    """A transport failure on one day is returned while the next day's games are processed."""
    espn.scoreboard.side_effect = [
        urllib.error.URLError("unreachable"),
        {"events": [{"id": "a"}]},
        {"events": []},
    ]
    u = _run_updater()
    u.get_games_for_date = NBAStatsUpdater.get_games_for_date.__get__(u)
    with caplog.at_level("ERROR"):
        failed = u.run("2026-01-13", days=2)
    assert failed == ["scoreboard 2026-01-13"]
    assert [c.args[0] for c in u.record_start_times.call_args_list] == [
        date(2026, 1, 13),
        date(2026, 1, 14),
        date(2026, 1, 15),
    ]
    assert u.record_start_times.call_args_list[0].args[1] == []
    u.process_game.assert_called_once_with({"id": "a"}, "2026-01-14")
    u.close.assert_called_once_with()
    assert "1 source read(s) failed: scoreboard 2026-01-13" in caplog.text


def test_failed_box_score_is_recorded_and_other_games_are_processed(espn, sleeper, caplog):
    """One game whose box score cannot be read does not stop the next game from loading."""
    second = dict(_game_event(), id="402")
    espn.summary.side_effect = [ConnectionResetError("reset"), _box(_team("BOS", [{"n": 1}]))]
    u = NBAStatsUpdater()
    u.load_player_game = MagicMock(return_value=True)
    with caplog.at_level("ERROR"):
        u.process_game(_game_event(), "2026-01-14")
        u.process_game(second, "2026-01-14")
    assert u.failed_reads == ["box score 401"]
    u.load_player_game.assert_called_once()
    assert [c.args[0] for c in espn.summary.call_args_list] == ["401", "402"]


def test_run_does_not_refetch_today_when_already_covered(clock):
    """When today is in the range its scoreboard is read once only."""
    u = _run_updater()
    u.run("2026-01-15")
    assert u.get_games_for_date.call_count == 1
    assert u.record_start_times.call_count == 1
    assert u.process_game.call_count == 2


def test_main_defaults_to_yesterday(clock, monkeypatch):
    """With no arguments the previous Eastern day is loaded for one day."""
    updater = MagicMock()
    monkeypatch.setattr(fds, "NBAStatsUpdater", MagicMock(return_value=updater))
    monkeypatch.setattr(sys, "argv", ["fetch_daily_stats.py"])
    fds.main()
    updater.run.assert_called_once_with("2026-01-14", 1)


def test_main_returns_zero_on_a_clean_run(clock, monkeypatch):
    """No failed reads gives exit status 0."""
    updater = MagicMock()
    updater.run.return_value = []
    monkeypatch.setattr(fds, "NBAStatsUpdater", MagicMock(return_value=updater))
    monkeypatch.setattr(sys, "argv", ["x"])
    assert fds.main() == 0


def test_main_returns_one_when_reads_failed(monkeypatch):
    """Any failed read gives exit status 1."""
    updater = MagicMock()
    updater.run.return_value = ["scoreboard 2026-01-14"]
    monkeypatch.setattr(fds, "NBAStatsUpdater", MagicMock(return_value=updater))
    monkeypatch.setattr(sys, "argv", ["x"])
    assert fds.main() == 1


def test_main_uses_date_and_days(monkeypatch):
    """--date and --days are passed straight to run."""
    updater = MagicMock()
    monkeypatch.setattr(fds, "NBAStatsUpdater", MagicMock(return_value=updater))
    monkeypatch.setattr(sys, "argv", ["x", "--date", "2025-10-29", "--days", "3"])
    fds.main()
    updater.run.assert_called_once_with("2025-10-29", 3)


def test_main_rejects_non_integer_days(monkeypatch):
    """A non-numeric --days exits with the argparse usage code."""
    monkeypatch.setattr(sys, "argv", ["x", "--days", "many"])
    with pytest.raises(SystemExit) as exc:
        fds.main()
    assert exc.value.code == 2
