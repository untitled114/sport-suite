"""
Unit tests for nba.scripts.backfill_plus_minus.

The HTTP session and database connections are mocked; payloads are small hand-written
scoreboard and boxscore shapes.
"""

import logging
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

import nba.scripts.backfill_plus_minus as mod


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    return r


def _boxscore(athletes, labels=("MIN", "+/-")):
    return {
        "boxscore": {"players": [{"statistics": [{"labels": list(labels), "athletes": athletes}]}]}
    }


def _athlete(name, stats):
    return {"athlete": {"displayName": name}, "stats": stats}


def _event(game_id, status="STATUS_FINAL"):
    return {"id": game_id, "competitions": [{"status": {"type": {"name": status}}}]}


@pytest.fixture
def session():
    with patch.object(mod, "session") as s:
        yield s


@pytest.fixture(autouse=True)
def no_sleep():
    with patch.object(mod.time, "sleep") as sl:
        yield sl


# ---------------------------------------------------------------------------
# get_null_dates
# ---------------------------------------------------------------------------
def test_get_null_dates_returns_dates_and_closes():
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [(date(2024, 1, 1),), (date(2024, 1, 2),)]
    with patch.object(mod.psycopg2, "connect", return_value=conn):
        assert mod.get_null_dates() == [date(2024, 1, 1), date(2024, 1, 2)]
    assert "plus_minus IS NULL" in cur.execute.call_args[0][0]
    conn.close.assert_called_once()


# ---------------------------------------------------------------------------
# fetch_boxscore_pm
# ---------------------------------------------------------------------------
def test_fetch_boxscore_pm_maps_lowercase_names_to_ints(session):
    session.get.return_value = _resp(
        _boxscore([_athlete("Ann Lee", ["30", "+7"]), _athlete("Bo Ray", ["12", "-3.0"])])
    )
    assert mod.fetch_boxscore_pm("401") == {"ann lee": 7, "bo ray": -3}
    args, kwargs = session.get.call_args
    assert args[0] == mod.ESPN_BOXSCORE_URL
    assert kwargs["params"] == {"event": "401"}


def test_fetch_boxscore_pm_uses_plusminus_label_fallback(session):
    session.get.return_value = _resp(
        _boxscore([_athlete("Ann Lee", ["30", "5"])], labels=("MIN", "PLUSMINUS"))
    )
    assert mod.fetch_boxscore_pm("401") == {"ann lee": 5}


def test_fetch_boxscore_pm_skips_unparseable_missing_and_nameless(session):
    session.get.return_value = _resp(
        _boxscore(
            [
                _athlete("Ann Lee", ["30", "--"]),
                _athlete("Bo Ray", ["12"]),
                _athlete("", ["10", "4"]),
                {"athlete": {"displayName": "Cy Day"}, "stats": []},
            ]
        )
    )
    assert mod.fetch_boxscore_pm("401") == {}


def test_fetch_boxscore_pm_request_error_returns_empty(session, caplog):
    session.get.side_effect = RuntimeError("timeout")
    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        assert mod.fetch_boxscore_pm("401") == {}
    assert "Failed to fetch boxscore 401" in caplog.text


def test_fetch_boxscore_pm_http_error_returns_empty(session):
    resp = _resp({})
    resp.raise_for_status.side_effect = RuntimeError("500")
    session.get.return_value = resp
    assert mod.fetch_boxscore_pm("401") == {}


def test_fetch_boxscore_pm_without_boxscore_returns_empty(session):
    session.get.return_value = _resp({})
    assert mod.fetch_boxscore_pm("401") == {}


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def _db(null_rows):
    """Connection mock whose cursor context returns ``null_rows`` from fetchall."""
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = null_rows
    return conn, cur


def test_main_with_no_null_dates_stops_early(caplog):
    with (
        patch.object(mod, "get_null_dates", return_value=[]),
        patch.object(mod.psycopg2, "connect") as connect,
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        mod.main()
    connect.assert_not_called()
    assert "nothing to backfill" in caplog.text


def test_main_updates_matching_rows_only(session):
    conn, cur = _db([(10, "Ann Lee"), (11, "Unknown Guy")])
    session.get.side_effect = [
        _resp({"events": [_event("g1"), _event("g2", "STATUS_SCHEDULED")]}),
    ]
    with (
        patch.object(mod, "get_null_dates", return_value=[date(2024, 1, 5)]),
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "fetch_boxscore_pm", return_value={"ann lee": 9}) as fetch,
    ):
        mod.main()
    fetch.assert_called_once_with("g1")
    first_call = session.get.call_args_list[0]
    assert first_call[1]["params"] == {"dates": "20240105", "limit": 50}
    updates = [c for c in cur.execute.call_args_list if c[0][0].startswith("UPDATE")]
    assert len(updates) == 1
    assert updates[0][0][1] == (9, 10, "2024-01-05")
    conn.commit.assert_called_once()
    conn.close.assert_called_once()


def test_main_formats_non_date_values_as_text(session):
    conn, cur = _db([])
    session.get.return_value = _resp({"events": []})
    with (
        patch.object(mod, "get_null_dates", return_value=["2024-02-03"]),
        patch.object(mod.psycopg2, "connect", return_value=conn),
    ):
        mod.main()
    assert session.get.call_args[1]["params"]["dates"] == "20240203"


def test_main_skips_date_when_scoreboard_fails(session, caplog):
    conn, cur = _db([])
    session.get.side_effect = RuntimeError("down")
    with (
        patch.object(mod, "get_null_dates", return_value=[date(2024, 1, 5)]),
        patch.object(mod.psycopg2, "connect", return_value=conn),
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        mod.main()
    assert "Failed to fetch scoreboard for 2024-01-05" in caplog.text
    cur.execute.assert_not_called()
    conn.commit.assert_not_called()


def test_main_skips_date_without_plus_minus_data(session, caplog):
    conn, cur = _db([])
    session.get.return_value = _resp({"events": [_event("g1")]})
    with (
        patch.object(mod, "get_null_dates", return_value=[date(2024, 1, 5)]),
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "fetch_boxscore_pm", return_value={}),
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        mod.main()
    assert "2024-01-05: no PM data found" in caplog.text
    cur.execute.assert_not_called()


def test_main_reports_totals(session, caplog):
    conn, cur = _db([(10, "Ann Lee")])
    session.get.return_value = _resp({"events": [_event("g1")]})
    with (
        patch.object(mod, "get_null_dates", return_value=[date(2024, 1, 5), date(2024, 1, 6)]),
        patch.object(mod.psycopg2, "connect", return_value=conn),
        patch.object(mod, "fetch_boxscore_pm", return_value={"ann lee": 2}),
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        mod.main()
    assert "updated 1/1 rows (1 PM values from ESPN)" in caplog.text
    assert "Done: 2 rows backfilled across 2 dates" in caplog.text
