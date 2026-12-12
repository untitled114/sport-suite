"""The MLB pitcher extractor turns recent starts into rolling strikeout and workload features."""

import math
from datetime import date

import pandas as pd
import pytest

from mlb.features.extractors.pitcher_features import PitcherFeatureExtractor, _ema


def _starts():
    """Three starts, most recent first."""
    return [
        {"game_date": "2026-06-10", "strikeouts": 8, "innings_pitched": 6.0,
         "batters_faced": 24, "pitches": 95},
        {"game_date": "2026-06-05", "strikeouts": 4, "innings_pitched": 5.0,
         "batters_faced": 20, "pitches": 85},
        {"game_date": "2026-05-31", "strikeouts": 6, "innings_pitched": 7.0,
         "batters_faced": 26, "pitches": 100},
    ]  # fmt: skip


@pytest.fixture
def extractor():
    return PitcherFeatureExtractor(conn=object())


def test_ema_folds_most_recent_first_with_alpha_point_four():
    """[8, 4, 6] folds to 8, then 6.4, then 6.24."""
    assert _ema([8, 4, 6]) == pytest.approx(6.24)


def test_ema_ignores_missing_values_and_handles_empty():
    """None and NaN are skipped and nothing valid gives 0."""
    assert _ema([None, 5.0, float("nan"), 0.0]) == pytest.approx(3.0)
    assert _ema([None]) == 0.0


def test_feature_names_match_the_defaults(extractor):
    """Defaults and FEATURE_NAMES list the same features."""
    assert set(PitcherFeatureExtractor.get_defaults()) == set(PitcherFeatureExtractor.FEATURE_NAMES)
    assert extractor.name == "PitcherFeatures"


def test_features_from_three_starts(extractor):
    """EMAs, L10 rate stats, spread and rest are the values worked by hand."""
    out = extractor.extract_from_games(_starts(), date(2026, 6, 16))
    assert out["pitcher_ema_strikeouts_L5"] == pytest.approx(6.24)
    assert out["pitcher_ema_strikeouts_L10"] == pytest.approx(6.24)
    assert out["pitcher_ema_strikeouts_L15"] == pytest.approx(6.24)
    assert out["pitcher_ema_innings_L5"] == pytest.approx(6.16)
    assert out["pitcher_ema_innings_L10"] == pytest.approx(6.16)
    assert out["pitcher_ema_batters_faced_L10"] == pytest.approx(23.84)
    assert out["pitcher_ema_pitches_L10"] == pytest.approx(94.6)
    assert out["pitcher_k_per_9_L10"] == pytest.approx(9.0)
    assert out["pitcher_k_per_bf_L10"] == pytest.approx(18 / 70)
    assert out["pitcher_k_per_pitch_L10"] == pytest.approx(18 / 280)
    assert out["pitcher_strikeouts_std_L10"] == pytest.approx(math.sqrt(8 / 3))
    assert out["pitcher_strikeouts_trend_ratio"] == pytest.approx(1.0)
    assert out["pitcher_innings_trend_ratio"] == pytest.approx(1.0)
    assert out["pitcher_last_start_strikeouts"] == 8.0
    assert out["pitcher_last_start_innings"] == 6.0
    assert out["pitcher_days_rest"] == 6.0
    assert out["pitcher_games_sample"] == 3.0
    assert set(out) == set(PitcherFeatureExtractor.FEATURE_NAMES)


def test_strikeout_trend_compares_five_start_and_fifteen_start_averages(extractor):
    """One 10 strikeout start then six zero starts gives 1.296 / 0.46656."""
    games = [
        {"game_date": "2026-06-10", "strikeouts": 10, "innings_pitched": 6.0,
         "batters_faced": 24, "pitches": 90}
    ] + [
        {"game_date": f"2026-06-0{d}", "strikeouts": 0, "innings_pitched": 6.0,
         "batters_faced": 24, "pitches": 90}
        for d in range(9, 3, -1)
    ]  # fmt: skip
    out = extractor.extract_from_games(games, "2026-06-11")
    assert out["pitcher_ema_strikeouts_L5"] == pytest.approx(1.296)
    assert out["pitcher_ema_strikeouts_L15"] == pytest.approx(0.46656)
    assert out["pitcher_strikeouts_trend_ratio"] == pytest.approx(1 / 0.36)
    assert out["pitcher_innings_trend_ratio"] == pytest.approx(1.0)


def test_zero_workload_keeps_the_default_rates(extractor):
    """Without innings, batters faced or pitches the rate stats stay at their defaults."""
    games = [
        {"game_date": "2026-06-10", "strikeouts": 0, "innings_pitched": 0,
         "batters_faced": 0, "pitches": 0},
        {"game_date": "2026-06-05", "strikeouts": 0, "innings_pitched": 0,
         "batters_faced": 0, "pitches": 0},
    ]  # fmt: skip
    out = extractor.extract_from_games(games, "2026-06-11")
    assert out["pitcher_k_per_9_L10"] == 8.0
    assert out["pitcher_k_per_bf_L10"] == 0.22
    assert out["pitcher_k_per_pitch_L10"] == 0.05
    assert out["pitcher_strikeouts_trend_ratio"] == 1.0
    assert out["pitcher_innings_trend_ratio"] == 1.0
    assert out["pitcher_strikeouts_std_L10"] == 0.0


def test_null_values_are_read_as_zero(extractor):
    """A null strikeout total is 0 in the average but the default 5 for the last start."""
    games = [
        {"game_date": "2026-06-10", "strikeouts": None, "innings_pitched": 5.0,
         "batters_faced": 20, "pitches": 80},
        {"game_date": "2026-06-05", "strikeouts": 5, "innings_pitched": 5.0,
         "batters_faced": 20, "pitches": 80},
    ]  # fmt: skip
    out = extractor.extract_from_games(games, "2026-06-11")
    assert out["pitcher_ema_strikeouts_L5"] == pytest.approx(2.0)
    assert out["pitcher_last_start_strikeouts"] == 5.0  # a null last start reads as the default


@pytest.mark.parametrize(
    "game_date, expected",
    [("2026-06-15", 5.0), ("2026-06-10", 0.0), ("2026-06-01", 0.0), ("2026-07-30", 14.0)],
)
def test_days_rest_is_clamped_between_zero_and_fourteen(extractor, game_date, expected):
    """Rest is the gap since the last start, not below 0 and capped at 14."""
    games = [_starts()[0]]
    assert extractor.extract_from_games(games, game_date)["pitcher_days_rest"] == expected


@pytest.mark.parametrize("bad_date", [None, "garbage"])
def test_unreadable_last_start_date_keeps_default_rest(extractor, bad_date):
    """A missing or unparseable date leaves days rest at 5."""
    games = [dict(_starts()[0], game_date=bad_date)]
    assert extractor.extract_from_games(games, "2026-06-16")["pitcher_days_rest"] == 5.0


def test_extract_from_games_without_games_gives_defaults(extractor):
    """An empty list gives the defaults."""
    assert extractor.extract_from_games([], "2026-06-16") == PitcherFeatureExtractor.get_defaults()


def test_extract_queries_only_earlier_games(extractor, monkeypatch):
    """The query is run with the pitcher name and date string and filters on date < target."""
    seen = {}

    def fake_read(query, conn, params=None):
        seen.update(query=query, conn=conn, params=params)
        return pd.DataFrame(_starts())

    monkeypatch.setattr(pd, "read_sql_query", fake_read)
    out = extractor.extract("Example Pitcher", pd.Timestamp("2026-06-16 13:10"))
    assert seen["conn"] is extractor.conn
    assert seen["params"] == ("Example Pitcher", "2026-06-16")
    assert "game_date < %s" in seen["query"]
    assert out["pitcher_games_sample"] == 3.0
    assert out["pitcher_days_rest"] == 6.0


def test_extract_defaults_for_empty_result(extractor, monkeypatch):
    """No rows means defaults."""
    monkeypatch.setattr(pd, "read_sql_query", lambda *a, **k: pd.DataFrame())
    assert extractor.extract("Example Pitcher", "2026-06-16") == extractor.get_defaults()


def test_extract_defaults_for_failed_query(extractor, monkeypatch):
    """A failing query gives the defaults."""

    def boom(*args, **kwargs):
        raise ValueError("bad query")

    monkeypatch.setattr(pd, "read_sql_query", boom)
    assert extractor.extract("Example Pitcher", "2026-06-16") == extractor.get_defaults()
