"""NBA season helpers: names by end year, October rollover, bounds and the opener lookup."""

from datetime import date, datetime
from unittest.mock import MagicMock

import pytest

from nba.utils import season as s


@pytest.mark.parametrize(
    "value, expected",
    [
        (date(2025, 9, 30), 2025),
        (date(2025, 10, 1), 2026),
        (date(2025, 12, 31), 2026),
        (date(2026, 1, 1), 2026),
        (date(2026, 6, 20), 2026),
        (datetime(2025, 10, 1, 0, 0), 2026),
        (datetime(2025, 9, 30, 23, 59), 2025),
        ("2025-10-01", 2026),
        ("2025-09-30", 2025),
        ("2026-03-05T19:30:00", 2026),
        ("2026-03-05 19:30:00+00:00", 2026),
    ],
)
def test_season_for_date_boundaries(value, expected):
    """October 1 starts the next end-year season; September 30 ends the current one."""
    assert s.season_for_date(value) == expected


@pytest.mark.parametrize("bad", [20251001, None, 2025.5])
def test_season_for_date_rejects_other_types(bad):
    """Anything that is not a date, datetime or string raises TypeError."""
    with pytest.raises(TypeError, match="not a date"):
        s.season_for_date(bad)


def test_malformed_date_string_raises_value_error():
    """A string that is not YYYY-MM-DD raises ValueError."""
    with pytest.raises(ValueError):
        s.season_for_date("10/01/2025")


@pytest.mark.parametrize(
    "season, expected",
    [("2026-27", 2027), ("2025-26", 2026), ("1999-00", 2000), (2027, 2027)],
)
def test_season_end_year(season, expected):
    """A label gives its end year and an int is returned unchanged."""
    assert s.season_end_year(season) == expected


@pytest.mark.parametrize(
    "end_year, label",
    [(2026, "2025-26"), (2027, "2026-27"), (2000, "1999-00"), (2010, "2009-10")],
)
def test_season_label(end_year, label):
    """The label is the start year, a dash and two digits of the end year."""
    assert s.season_label(end_year) == label


def test_label_and_end_year_round_trip():
    """season_end_year inverts season_label for every year in a range."""
    for year in range(1990, 2040):
        assert s.season_end_year(s.season_label(year)) == year


@pytest.mark.parametrize(
    "today, expected",
    [(date(2026, 9, 30), 2026), (date(2026, 10, 1), 2027)],
)
def test_current_season_from_a_given_day(today, expected):
    """current_season uses the day it is given."""
    assert s.current_season(today) == expected


def test_current_season_defaults_to_today_in_new_york(monkeypatch):
    """With no day given it reads the current date in the New York zone."""

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is s.EST
            return datetime(2026, 11, 2, 1, 0, tzinfo=tz)

    monkeypatch.setattr(s, "datetime", FakeDatetime)
    assert s.current_season() == 2027


@pytest.mark.parametrize(
    "end_year, first, last",
    [(2026, date(2025, 10, 1), date(2026, 9, 30)), (2027, date(2026, 10, 1), date(2027, 9, 30))],
)
def test_season_bounds(end_year, first, last):
    """A season spans October 1 of the start year to September 30 of the end year."""
    assert s.season_bounds(end_year) == (first, last)


def test_current_and_previous_nba_season_strings():
    """The strings nba_api expects, for days either side of the October rollover."""
    assert s.current_nba_season(date(2026, 9, 30)) == "2025-26"
    assert s.current_nba_season(date(2026, 10, 1)) == "2026-27"
    assert s.previous_nba_season(date(2026, 9, 30)) == "2024-25"
    assert s.previous_nba_season(date(2026, 10, 1)) == "2025-26"


def _conn(row):
    cursor = MagicMock()
    cursor.fetchone.return_value = row
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    return conn, cursor


def test_season_start_returns_first_regular_season_date():
    """The opener is the first Regular Season game date found for that season."""
    conn, cursor = _conn((date(2025, 10, 21), 1230, 0))
    assert s.season_start(2026, conn) == date(2025, 10, 21)
    sql, params = cursor.execute.call_args[0]
    assert "games.games" in sql and "'Regular Season'" in sql
    assert params == (2026,)


def test_season_start_without_regular_season_game_raises_with_counts():
    """No Regular Season game raises LookupError naming the row counts."""
    conn, _ = _conn((None, 12, 4))
    with pytest.raises(LookupError) as err:
        s.season_start(2031, conn)
    assert str(err.value) == (
        "games.games has no Regular Season game for season 2031 (12 rows, 4 with no season_type)"
    )
