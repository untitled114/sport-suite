"""
Unit tests for nba.scripts.game_start_times.

The scoreboard payloads are small hand-written events; the database cursor is a mock that
records the SQL parameters.
"""

import dataclasses
from datetime import date, datetime, timezone
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from nba.scripts.game_start_times import GameStart, fill_start_times, scoreboard_starts

EST = ZoneInfo("America/New_York")


def _event(when="2026-01-15T00:30Z", away="LAL", home="BOS", event_id="401", neutral=False):
    return {
        "id": event_id,
        "date": when,
        "competitions": [
            {
                "neutralSite": neutral,
                "competitors": [
                    {"homeAway": "home", "team": {"abbreviation": home}},
                    {"homeAway": "away", "team": {"abbreviation": away}},
                ],
            }
        ],
    }


def _start(away="LAL", home="BOS", hour=19):
    return GameStart(
        away=away,
        home=home,
        start_time=datetime(2026, 1, 14, hour, 30, tzinfo=EST),
        espn_id="401",
        neutral_site=False,
    )


def _conn(counts, rowcounts=None):
    """A connection whose cursor answers each count query from ``counts`` in order."""
    cur = MagicMock()
    cur.fetchone.side_effect = [(c,) for c in counts]
    rows = iter(rowcounts or [])

    def _execute(sql, params=None):
        if sql.startswith("UPDATE"):
            cur.rowcount = next(rows)

    cur.execute.side_effect = _execute
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


# ---------------------------------------------------------------------------
# scoreboard_starts
# ---------------------------------------------------------------------------
def test_scoreboard_start_is_converted_to_eastern_time():
    """A UTC event date becomes an aware Eastern start, a day earlier for a late tip."""
    (g,) = scoreboard_starts([_event("2026-01-15T00:30Z")])
    assert g.start_time == datetime(2026, 1, 14, 19, 30, tzinfo=EST)
    assert g.start_time.utcoffset().total_seconds() == -5 * 3600
    assert g.start_time == datetime(2026, 1, 15, 0, 30, tzinfo=timezone.utc)


def test_scoreboard_start_fields_and_summer_offset():
    """Teams, id and neutral flag are carried; a July date uses the daylight offset."""
    (g,) = scoreboard_starts([_event("2026-07-10T23:00Z", neutral=True, event_id=77)])
    assert (g.away, g.home, g.espn_id, g.neutral_site) == ("LAL", "BOS", "77", True)
    assert g.start_time.hour == 19
    assert g.start_time.utcoffset().total_seconds() == -4 * 3600


def test_scoreboard_teams_are_normalized():
    """ESPN's short abbreviations are mapped to the NBA ones."""
    (g,) = scoreboard_starts([_event(away="GS", home="NY")])
    assert (g.away, g.home) == ("GSW", "NYK")


def test_scoreboard_neutral_site_defaults_false():
    """A competition without the neutralSite key is not neutral."""
    event = _event()
    del event["competitions"][0]["neutralSite"]
    assert scoreboard_starts([event])[0].neutral_site is False


def test_scoreboard_missing_id_gives_empty_string():
    """An event without an id gets an empty ESPN id."""
    event = _event()
    del event["id"]
    assert scoreboard_starts([event])[0].espn_id == ""


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e.pop("date"),
        lambda e: e.update(date=""),
        lambda e: e.update(competitions=[]),
        lambda e: e.pop("competitions"),
        lambda e: e["competitions"][0]["competitors"].pop(0),
        lambda e: e["competitions"][0]["competitors"].pop(1),
        lambda e: e["competitions"][0]["competitors"][0]["team"].update(abbreviation=""),
        lambda e: e["competitions"][0].update(competitors=[]),
    ],
)
def test_scoreboard_unusable_events_are_left_out(mutate):
    """Events without a time, competition or both sides are dropped."""
    event = _event()
    mutate(event)
    assert scoreboard_starts([event]) == []


def test_scoreboard_keeps_good_events_around_bad_ones():
    """Order is kept and only the usable events remain."""
    bad = _event()
    bad.pop("date")
    out = scoreboard_starts([_event(event_id="1"), bad, _event(event_id="3", away="MIA")])
    assert [g.espn_id for g in out] == ["1", "3"]
    assert out[1].away == "MIA"


def test_scoreboard_accepts_a_generator():
    """Any iterable of events is accepted."""
    assert len(scoreboard_starts(e for e in [_event(), _event()])) == 2


def test_scoreboard_empty():
    """No events gives an empty list."""
    assert scoreboard_starts([]) == []


# ---------------------------------------------------------------------------
# fill_start_times
# ---------------------------------------------------------------------------
def test_fill_updates_matching_row_with_both_orientations():
    """The update names the date and both home/away orders, and the count is returned."""
    conn, cur = _conn([1], [1])
    s = _start()
    filled, unmatched = fill_start_times(conn, date(2026, 1, 14), [s])
    assert (filled, unmatched) == (1, [])
    select, update = cur.execute.call_args_list
    assert "SELECT count(*)" in select.args[0]
    assert select.args[1] == (date(2026, 1, 14), ("BOS", "LAL"), ("LAL", "BOS"))
    assert "start_time IS NULL" in update.args[0]
    assert update.args[1] == (s.start_time, date(2026, 1, 14), ("BOS", "LAL"), ("LAL", "BOS"))


def test_fill_reports_unmatched_and_skips_update():
    """A start with no games row is returned and never updated."""
    conn, cur = _conn([0])
    s = _start()
    assert fill_start_times(conn, date(2026, 1, 14), [s]) == (0, [s])
    assert cur.execute.call_count == 1


def test_fill_counts_only_rows_actually_changed():
    """A row that already has a start time counts as matched but not filled."""
    conn, cur = _conn([1, 1, 0], [1, 0])
    a, b, c = _start("LAL", "BOS"), _start("MIA", "NYK"), _start("DEN", "UTA")
    filled, unmatched = fill_start_times(conn, date(2026, 1, 14), [a, b, c])
    assert filled == 1
    assert unmatched == [c]


def test_fill_does_not_commit():
    """The caller owns the transaction."""
    conn, _ = _conn([1], [1])
    fill_start_times(conn, date(2026, 1, 14), [_start()])
    conn.commit.assert_not_called()


def test_fill_with_no_starts():
    """Nothing to fill returns zero and no statements."""
    conn, cur = _conn([])
    assert fill_start_times(conn, date(2026, 1, 14), []) == (0, [])
    cur.execute.assert_not_called()


def test_gamestart_is_immutable():
    """GameStart is a frozen dataclass."""
    with pytest.raises(dataclasses.FrozenInstanceError):
        _start().home = "MIA"
