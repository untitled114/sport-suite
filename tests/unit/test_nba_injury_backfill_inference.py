"""
Unit tests for nba.scripts.loaders.backfill_injuries_from_games.

Database connections are replaced by mocks; rows are small hand-written tuples.
"""

import logging
import sys
from datetime import date
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

import nba.scripts.loaders.backfill_injuries_from_games as mod
from nba.scripts.loaders.backfill_injuries_from_games import InjuryBackfiller


def _conn(rows=None, rowcount=1):
    """Mock connection whose cursor returns ``rows`` from fetchall."""
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = rows or []
    cur.rowcount = rowcount
    return conn, cur


@pytest.fixture
def bf():
    return InjuryBackfiller()


def test_init_has_no_connections(bf):
    assert (bf.conn_players, bf.conn_games, bf.conn_intel) == (None, None, None)


def test_connect_opens_three_connections(bf):
    with patch.object(mod.psycopg2, "connect", side_effect=["p", "g", "i"]) as connect:
        bf.connect()
    assert connect.call_count == 3
    assert (bf.conn_players, bf.conn_games, bf.conn_intel) == ("p", "g", "i")


def test_close_closes_every_open_connection(bf):
    bf.conn_players, bf.conn_games, bf.conn_intel = MagicMock(), MagicMock(), MagicMock()
    bf.close()
    bf.conn_players.close.assert_called_once()
    bf.conn_games.close.assert_called_once()
    bf.conn_intel.close.assert_called_once()


def test_close_without_connections_is_noop(bf):
    bf.close()


def test_get_game_dates_returns_first_column_and_passes_range(bf):
    bf.conn_games, cur = _conn([(date(2024, 1, 1),), (date(2024, 1, 2),)])
    out = bf.get_game_dates("2024-01-01", "2024-01-02")
    assert out == [date(2024, 1, 1), date(2024, 1, 2)]
    assert cur.execute.call_args[0][1] == ("2024-01-01", "2024-01-02")
    cur.close.assert_called_once()


def test_get_teams_playing_merges_home_and_away(bf):
    bf.conn_games, cur = _conn([("BOS", "NYK"), ("LAL", "BOS")])
    assert bf.get_teams_playing_on_date(date(2024, 1, 1)) == {"BOS", "NYK", "LAL"}
    assert cur.execute.call_args[0][1] == (date(2024, 1, 1),)


def test_get_active_players_builds_window_and_dict(bf):
    bf.conn_players, cur = _conn([(1, "A One"), (2, "B Two")])
    with patch.object(mod, "named_query", return_value="SQL") as nq:
        out = bf.get_active_players_for_team("BOS", date(2024, 1, 20))
    nq.assert_called_once_with("team_regulars_in_window")
    assert out == {1: "A One", 2: "B Two"}
    assert cur.execute.call_args[0] == (
        "SQL",
        ("BOS", date(2024, 1, 6), date(2024, 1, 20), mod.MIN_GAMES_TO_BE_ACTIVE),
    )


def test_get_active_players_custom_window(bf):
    bf.conn_players, cur = _conn([])
    with patch.object(mod, "named_query", return_value="SQL"):
        bf.get_active_players_for_team("BOS", date(2024, 1, 20), window_days=3)
    assert cur.execute.call_args[0][1][1] == date(2024, 1, 17)


def test_get_players_who_played_returns_set(bf):
    bf.conn_players, cur = _conn([(1,), (2,), (1,)])
    assert bf.get_players_who_played("BOS", date(2024, 1, 1)) == {1, 2}
    assert cur.execute.call_args[0][1] == ("BOS", date(2024, 1, 1))


def test_infer_injuries_marks_active_players_who_did_not_play(bf):
    with (
        patch.object(bf, "get_teams_playing_on_date", return_value={"BOS"}),
        patch.object(bf, "get_active_players_for_team", return_value={1: "A", 2: "B", 3: "C"}),
        patch.object(bf, "get_players_who_played", return_value={1}),
    ):
        out = bf.infer_injuries_for_date(date(2024, 1, 1))
    assert sorted(out) == [(2, "B", "BOS"), (3, "C", "BOS")]


def test_infer_injuries_skips_team_without_active_players(bf):
    with (
        patch.object(bf, "get_teams_playing_on_date", return_value={"BOS"}),
        patch.object(bf, "get_active_players_for_team", return_value={}),
        patch.object(bf, "get_players_who_played") as played,
    ):
        assert bf.infer_injuries_for_date(date(2024, 1, 1)) == []
    played.assert_not_called()


def test_insert_injuries_empty_returns_zero(bf):
    assert bf.insert_injuries(date(2024, 1, 1), []) == 0


def test_insert_injuries_dry_run_truncates_log_and_writes_nothing(bf, caplog):
    bf.conn_intel, cur = _conn()
    injuries = [(i, f"P{i}", "BOS") for i in range(7)]
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        n = bf.insert_injuries(date(2024, 1, 1), injuries, dry_run=True)
    assert n == 7
    cur.execute.assert_not_called()
    assert "... and 2 more" in caplog.text
    assert "P4 (BOS)" in caplog.text and "P5 (BOS)" not in caplog.text


def test_insert_injuries_dry_run_short_list_has_no_tail(bf, caplog):
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        bf.insert_injuries(date(2024, 1, 1), [(1, "P1", "BOS")], dry_run=True)
    assert "more" not in caplog.text


def test_insert_injuries_inserts_and_commits(bf):
    bf.conn_intel, cur = _conn(rowcount=1)
    n = bf.insert_injuries(date(2024, 1, 1), [(1, "A", "BOS"), (2, "B", "NYK")])
    assert n == 2
    assert [c[0][1] for c in cur.execute.call_args_list] == [
        (1, date(2024, 1, 1)),
        (2, date(2024, 1, 1)),
    ]
    bf.conn_intel.commit.assert_called_once()
    cur.close.assert_called_once()


def test_insert_injuries_counts_only_new_rows(bf):
    bf.conn_intel, cur = _conn(rowcount=0)
    assert bf.insert_injuries(date(2024, 1, 1), [(1, "A", "BOS")]) == 0


def test_insert_injuries_skips_failed_row_and_keeps_going(bf):
    bf.conn_intel, cur = _conn(rowcount=1)
    cur.execute.side_effect = [psycopg2.Error("boom"), None]
    n = bf.insert_injuries(date(2024, 1, 1), [(1, "A", "BOS"), (2, "B", "BOS")])
    assert n == 1
    bf.conn_intel.commit.assert_called_once()


def test_backfill_processes_dates_and_always_closes(bf):
    dates = [date(2024, 1, 1), date(2024, 1, 2)]
    with (
        patch.object(bf, "connect") as connect,
        patch.object(bf, "close") as close,
        patch.object(bf, "get_game_dates", return_value=dates),
        patch.object(bf, "infer_injuries_for_date", return_value=[(1, "A", "BOS")]) as infer,
        patch.object(bf, "insert_injuries") as insert,
    ):
        bf.backfill("2024-01-01", "2024-01-02", dry_run=True)
    connect.assert_called_once()
    close.assert_called_once()
    assert infer.call_count == 2
    insert.assert_any_call(dates[0], [(1, "A", "BOS")], True)


def test_backfill_logs_progress_every_fifty_dates(bf, caplog):
    dates = [date(2024, 1, 1)] * 50
    with (
        patch.object(bf, "connect"),
        patch.object(bf, "close"),
        patch.object(bf, "get_game_dates", return_value=dates),
        patch.object(bf, "infer_injuries_for_date", return_value=[(1, "A", "BOS")]),
        patch.object(bf, "insert_injuries"),
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        bf.backfill("2024-01-01", "2024-03-01")
    assert "Processed 50/50 dates, 50 injuries found" in caplog.text
    assert "Average per game day: 1.0" in caplog.text


def test_backfill_closes_when_a_step_fails(bf):
    with (
        patch.object(bf, "connect"),
        patch.object(bf, "close") as close,
        patch.object(bf, "get_game_dates", side_effect=RuntimeError("db down")),
    ):
        with pytest.raises(RuntimeError):
            bf.backfill("2024-01-01", "2024-01-02")
    close.assert_called_once()


def test_main_passes_cli_arguments(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["prog", "--start", "2024-01-01", "--end", "2024-02-01", "--dry-run"]
    )
    with patch.object(mod, "InjuryBackfiller") as cls:
        mod.main()
    cls.return_value.backfill.assert_called_once_with("2024-01-01", "2024-02-01", True)


def test_main_defaults_to_live_mode(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "--start", "2024-01-01", "--end", "2024-02-01"])
    with patch.object(mod, "InjuryBackfiller") as cls:
        mod.main()
    cls.return_value.backfill.assert_called_once_with("2024-01-01", "2024-02-01", False)


def test_main_requires_start_and_end(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "--start", "2024-01-01"])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
