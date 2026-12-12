"""The MLB temporal extractor derives season phase, progress and rest features from the date."""

from datetime import date, datetime

import pytest

from mlb.features.extractors.temporal_features import TemporalFeatureExtractor, _parse_date


@pytest.fixture
def extractor():
    return TemporalFeatureExtractor()


def _phase(out):
    return (
        out["season_phase_encoded"],
        out["is_early_season"],
        out["is_mid_season"],
        out["is_late_season"],
        out["is_postseason"],
    )


@pytest.mark.parametrize(
    "value",
    ["2026-06-15", "2026-06-15 19:05:00", date(2026, 6, 15), datetime(2026, 6, 15, 19, 5)],
)
def test_parse_date_accepts_strings_dates_and_datetimes(value):
    """Every supported input becomes the same calendar date."""
    assert _parse_date(value) == date(2026, 6, 15)


def test_defaults_name_exactly_the_declared_features():
    """Defaults and FEATURE_NAMES cover the same twelve features."""
    assert set(TemporalFeatureExtractor.get_defaults()) == set(
        TemporalFeatureExtractor.FEATURE_NAMES
    )
    assert len(TemporalFeatureExtractor.FEATURE_NAMES) == 12
    assert TemporalFeatureExtractor().name == "Temporal"


def test_mid_season_date_in_2026(extractor):
    """15 June 2026 is day 81 of a 185 day season, 29 days before the All-Star Game."""
    out = extractor.extract("Any Player", "2026-06-15")
    assert _phase(out) == (2.0, 0.0, 1.0, 0.0, 0.0)
    assert out["season_pct"] == pytest.approx(81 / 185)
    assert out["month_of_season"] == 6.0
    assert out["day_of_week"] == 0.0
    assert out["days_from_all_star"] == -29.0
    assert out["is_second_half"] == 0.0
    assert set(out) == set(TemporalFeatureExtractor.FEATURE_NAMES)


def test_early_season_phase_in_april(extractor):
    """April is the early phase."""
    out = extractor.extract("Any Player", "2026-04-10")
    assert _phase(out) == (1.0, 1.0, 0.0, 0.0, 0.0)
    assert out["season_pct"] == pytest.approx(15 / 185)


def test_september_is_late_season_until_the_postseason_starts(extractor):
    """The last regular-season days are late; the postseason start date flips to phase 4."""
    assert _phase(extractor.extract("Any Player", "2026-09-10")) == (3.0, 0.0, 0.0, 1.0, 0.0)
    assert _phase(extractor.extract("Any Player", "2026-09-28")) == (3.0, 0.0, 0.0, 1.0, 0.0)
    assert _phase(extractor.extract("Any Player", "2026-09-29")) == (4.0, 0.0, 0.0, 0.0, 1.0)


def test_postseason_progress_is_capped_at_one(extractor):
    """A game after the regular season ends has season progress 1.0."""
    out = extractor.extract("Any Player", "2026-10-05")
    assert _phase(out) == (4.0, 0.0, 0.0, 0.0, 1.0)
    assert out["season_pct"] == 1.0
    assert out["is_second_half"] == 1.0


def test_date_before_opening_day_has_zero_progress(extractor):
    """A date before the season starts clamps progress to 0.0 and is early season."""
    out = extractor.extract("Any Player", "2026-03-01")
    assert out["season_pct"] == 0.0
    assert out["is_early_season"] == 1.0


def test_second_half_starts_the_day_after_the_all_star_game(extractor):
    """The All-Star Game day itself is first half; the next day is second half."""
    on_game = extractor.extract("Any Player", "2026-07-14")
    after = extractor.extract("Any Player", "2026-07-15")
    assert (on_game["days_from_all_star"], on_game["is_second_half"]) == (0.0, 0.0)
    assert (after["days_from_all_star"], after["is_second_half"]) == (1.0, 1.0)


def test_season_without_listed_dates_uses_standard_bounds(extractor):
    """For 2030 the season runs 28 March to 28 September and the break is 15 July."""
    out = extractor.extract("Any Player", "2030-07-16")
    assert out["season_pct"] == pytest.approx(110 / 184)
    assert out["days_from_all_star"] == 1.0
    assert out["is_second_half"] == 1.0
    assert out["day_of_week"] == 1.0


def test_2027_break_is_the_listed_all_star_game_date(extractor):
    """The 2027 All-Star Game is on 13 July, so 14 July is the first day of the second half."""
    on_game = extractor.extract("Any Player", "2027-07-13")
    after = extractor.extract("Any Player", "2027-07-14")
    assert (on_game["days_from_all_star"], on_game["is_second_half"]) == (0.0, 0.0)
    assert (after["days_from_all_star"], after["is_second_half"]) == (1.0, 1.0)


def test_date_and_datetime_inputs_agree_with_strings(extractor):
    """The same day given as string, date or datetime gives the same features."""
    expected = extractor.extract("Any Player", "2026-06-15")
    assert extractor.extract("Any Player", date(2026, 6, 15)) == expected
    assert extractor.extract("Any Player", datetime(2026, 6, 15, 13, 0)) == expected


def test_days_rest_defaults_when_not_given(extractor):
    """Without a rest value, rest is 4 days and not short."""
    out = extractor.extract("Any Player", "2026-06-15")
    assert (out["days_rest"], out["is_short_rest"]) == (4.0, 0.0)
    assert extractor.extract("Any Player", "2026-06-15", days_rest=None)["days_rest"] == 4.0


def test_nan_days_rest_is_ignored(extractor):
    """A NaN rest value leaves the default."""
    out = extractor.extract("Any Player", "2026-06-15", days_rest=float("nan"))
    assert (out["days_rest"], out["is_short_rest"]) == (4.0, 0.0)


@pytest.mark.parametrize(
    "rest, expected_rest, short",
    [(1, 1.0, 1.0), (3, 3.0, 1.0), (4, 4.0, 0.0), (20, 14.0, 0.0), (-2, 0.0, 1.0), (0, 0.0, 1.0)],
)
def test_days_rest_is_clamped_and_flags_short_rest(extractor, rest, expected_rest, short):
    """Rest is limited to 0..14 and three days or fewer counts as short."""
    out = extractor.extract("Any Player", "2026-06-15", days_rest=rest)
    assert out["days_rest"] == expected_rest
    assert out["is_short_rest"] == short
