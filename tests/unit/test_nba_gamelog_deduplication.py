"""
Unit tests for nba.scripts.deduplicate_player_gamelogs.

Connections and cursors are mocks; counts and rows are small hand-written values.
"""

import logging
import sys
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

import nba.scripts.deduplicate_player_gamelogs as mod


def _conn(fetchone=None, fetchall=None, rowcount=0):
    """Connection whose cursor context manager yields a configured cursor."""
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = fetchone
    cur.fetchall.return_value = fetchall or []
    cur.rowcount = rowcount
    return conn, cur


def test_analyze_duplicates_logs_totals_and_sample(caplog):
    conn, cur = _conn(
        fetchone=(1000, 990, 10, 1.0), fetchall=[("Ann Lee", "2024-01-05", 2, "45, 2707")]
    )
    with (
        patch.object(mod, "named_query", return_value="SAMPLE_SQL") as nq,
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        mod.analyze_duplicates(conn)
    nq.assert_called_once_with("gamelog_duplicates_worst")
    assert "Total entries: 1,000" in caplog.text
    assert "Unique player-games: 990" in caplog.text
    assert "Duplicates: 10 (1.0%)" in caplog.text
    assert "Ann Lee 2024-01-05: 2 entries, minutes: 45, 2707" in caplog.text
    assert cur.execute.call_args_list[-1][0][0] == "SAMPLE_SQL"


def test_deduplicate_without_duplicates_returns_zero_and_deletes_nothing():
    conn, cur = _conn(fetchone=(0,))
    with patch.object(mod, "named_query", return_value="SQL"):
        assert mod.deduplicate_gamelogs(conn) == 0
    assert cur.execute.call_count == 1
    conn.commit.assert_not_called()


def test_deduplicate_dry_run_reports_count_without_deleting(caplog):
    conn, cur = _conn(fetchone=(7,))
    with (
        patch.object(mod, "named_query", return_value="SQL") as nq,
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        assert mod.deduplicate_gamelogs(conn, dry_run=True) == 7
    nq.assert_called_once_with("gamelog_duplicates_count")
    assert "DRY RUN MODE" in caplog.text
    assert cur.execute.call_count == 1
    conn.commit.assert_not_called()


def test_deduplicate_deletes_and_commits():
    conn, cur = _conn(fetchone=(3,), rowcount=3)
    names = []

    def fake_named(name):
        names.append(name)
        return name.upper()

    with patch.object(mod, "named_query", side_effect=fake_named):
        assert mod.deduplicate_gamelogs(conn) == 3
    assert names == ["gamelog_duplicates_count", "gamelog_duplicates_delete"]
    assert cur.execute.call_args_list[-1][0][0] == "GAMELOG_DUPLICATES_DELETE"
    conn.commit.assert_called_once()


def test_verify_cleanup_true_when_no_duplicates_remain():
    conn, _ = _conn(fetchone=(0,))
    assert mod.verify_cleanup(conn) is True


def test_verify_cleanup_false_and_logged_when_duplicates_remain(caplog):
    conn, _ = _conn(fetchone=(1234,))
    with caplog.at_level(logging.ERROR, logger=mod.logger.name):
        assert mod.verify_cleanup(conn) is False
    assert "Still have 1,234 duplicates" in caplog.text


@pytest.fixture
def args(monkeypatch):
    def _set(*extra):
        monkeypatch.setattr(sys, "argv", ["prog", *extra])

    return _set


def test_main_live_run_analyzes_deduplicates_verifies_and_closes(args):
    args()
    conn = MagicMock()
    with (
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "analyze_duplicates") as analyze,
        patch.object(mod, "deduplicate_gamelogs", return_value=5) as dedup,
        patch.object(mod, "verify_cleanup") as verify,
    ):
        assert mod.main() == 0
    analyze.assert_called_once_with(conn)
    dedup.assert_called_once_with(conn, dry_run=False)
    verify.assert_called_once_with(conn)
    conn.close.assert_called_once()


def test_main_dry_run_never_verifies(args):
    args("--dry-run")
    conn = MagicMock()
    with (
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "analyze_duplicates"),
        patch.object(mod, "deduplicate_gamelogs", return_value=5) as dedup,
        patch.object(mod, "verify_cleanup") as verify,
    ):
        assert mod.main() == 0
    dedup.assert_called_once_with(conn, dry_run=True)
    verify.assert_not_called()


def test_main_skips_verification_when_nothing_deleted(args):
    args()
    with (
        patch.object(mod.psycopg2, "connect", return_value=MagicMock()),
        patch.object(mod, "analyze_duplicates"),
        patch.object(mod, "deduplicate_gamelogs", return_value=0),
        patch.object(mod, "verify_cleanup") as verify,
    ):
        assert mod.main() == 0
    verify.assert_not_called()


def test_main_returns_one_when_database_step_fails(args, caplog):
    args()
    conn = MagicMock()
    with (
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "analyze_duplicates", side_effect=psycopg2.Error("broken")),
        caplog.at_level(logging.ERROR, logger=mod.logger.name),
    ):
        assert mod.main() == 1
    assert "Error: broken" in caplog.text
    conn.close.assert_called_once()


def test_main_returns_one_when_connection_fails(args):
    args()
    with patch.object(mod.psycopg2, "connect", side_effect=psycopg2.OperationalError("refused")):
        assert mod.main() == 1
