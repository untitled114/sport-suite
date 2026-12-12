"""MLB season helpers: start-year seasons, exact season bounds, the settle window and date input."""

from datetime import date, datetime

import pytest

from mlb.utils import season_helpers as sh


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2025-01-10", 2024),
        ("2025-02-28", 2024),
        ("2025-03-01", 2025),
        ("2025-04-15", 2025),
        ("2025-10-20", 2025),
        ("2025-12-31", 2025),
        (date(2026, 2, 1), 2025),
        (date(2026, 3, 26), 2026),
        (datetime(2026, 9, 27, 21, 5), 2026),
        ("2026-09-27T19:05:00", 2026),
    ],
)
def test_date_to_season_uses_the_start_year(value, expected):
    """March onward is that year's season; January and February belong to the one before."""
    assert sh.date_to_season(value) == expected


def test_season_to_date_range():
    """The approximate span runs from March 20 to November 5 of the season year."""
    assert sh.season_to_date_range(2026) == (date(2026, 3, 20), date(2026, 11, 5))


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2025-07-04", False),
        ("2025-09-30", False),
        ("2025-10-01", True),
        ("2025-10-15", True),
        ("2025-11-03", True),
        ("2025-12-01", False),
        (date(2025, 10, 31), True),
    ],
)
def test_is_postseason_is_october_and_november(value, expected):
    """Only October and November dates count as postseason."""
    assert sh.is_postseason(value) is expected


@pytest.mark.parametrize(
    "season, expected",
    [
        (2024, (date(2024, 3, 28), date(2024, 9, 29))),
        (2025, (date(2025, 3, 27), date(2025, 9, 28))),
        (2026, (date(2026, 3, 26), date(2026, 9, 27))),
        (2027, (date(2027, 3, 25), date(2027, 9, 26))),
        (2023, None),
        (2030, None),
    ],
)
def test_regular_season_bounds(season, expected):
    """Known seasons give (opening day, last day); unknown seasons give None."""
    assert sh.regular_season_bounds(season) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-03-25", False),
        ("2026-03-26", True),
        ("2026-07-04", True),
        ("2026-09-27", True),
        ("2026-09-28", False),
        ("2026-10-15", False),
        ("2026-01-10", False),
        (datetime(2025, 3, 27, 19, 0), True),
        (date(2025, 9, 29), False),
    ],
)
def test_is_regular_season_known_years_use_exact_bounds(value, expected):
    """Within a season in the table, only dates from opening day to the last day count."""
    assert sh.is_regular_season(value) is expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2030-02-28", False),
        ("2030-03-01", True),
        ("2030-09-30", True),
        ("2030-10-01", False),
        ("2023-07-04", True),
    ],
)
def test_is_regular_season_unknown_years_fall_back_to_months(value, expected):
    """Outside the table, March through September count as regular season."""
    assert sh.is_regular_season(value) is expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-09-28", True),
        (date(2026, 9, 28), True),
        ("2026-09-27", False),
        ("2026-09-29", False),
        ("2025-09-29", True),
        ("2030-09-28", False),
    ],
)
def test_closing_day_is_the_day_after_the_last_game(value, expected):
    """The closing day is exactly one day after the last regular-season day."""
    assert sh.is_season_closing_day(value) is expected


def test_settle_days_value():
    """Validation keeps running for five days after the last game."""
    assert sh.VALIDATION_SETTLE_DAYS == 5


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-03-25", False),
        ("2026-03-26", True),
        ("2026-09-27", True),
        ("2026-09-28", True),
        ("2026-10-02", True),
        ("2026-10-03", False),
        ("2026-12-01", False),
        ("2030-10-01", False),
        ("2030-07-01", True),
    ],
)
def test_open_window(value, expected):
    """The window is open through the season and five days after its last game."""
    assert sh.validation_open(value) is expected


def test_today_et_reads_new_york_time(monkeypatch):
    """today_et gives the New York calendar date, not the UTC one."""

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert str(tz) == "America/New_York"
            return datetime(2026, 4, 1, 23, 30, tzinfo=tz)

    monkeypatch.setattr(sh, "datetime", FakeDatetime)
    assert sh.today_et() == date(2026, 4, 1)


@pytest.mark.parametrize(
    "value",
    ["2026-04-01", "2026-04-01T13:45:00", date(2026, 4, 1), datetime(2026, 4, 1, 13, 45)],
)
def test_coerce_date_accepts_strings_dates_and_datetimes(value):
    """Every supported input becomes the same plain date."""
    result = sh._coerce_date(value)
    assert result == date(2026, 4, 1)
    assert type(result) is date


@pytest.mark.parametrize("bad", [20260401, None, 1.5])
def test_coerce_date_rejects_other_types(bad):
    """Other types raise TypeError naming the type."""
    with pytest.raises(TypeError, match="Unsupported date type"):
        sh._coerce_date(bad)


def test_coerce_date_rejects_malformed_string():
    """A string that is not YYYY-MM-DD raises ValueError."""
    with pytest.raises(ValueError):
        sh._coerce_date("04/01/2026")
