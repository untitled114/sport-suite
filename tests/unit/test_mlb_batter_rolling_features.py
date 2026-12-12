"""The MLB batter extractor turns recent game logs into rolling features for each stat type."""

import math
from datetime import datetime

import pandas as pd
import pytest

from mlb.features.extractors.batter_features import BatterFeatureExtractor, _ema


def _games():
    """Three games, most recent first."""
    return [
        {"game_date": "2026-06-10", "at_bats": 4, "hits": 2, "total_bases": 5, "runs": 1,
         "rbis": 2, "home_runs": 1, "walks": 1, "strikeouts": 1, "plate_appearances": 5},
        {"game_date": "2026-06-09", "at_bats": 4, "hits": 0, "total_bases": 0, "runs": 0,
         "rbis": 0, "home_runs": 0, "walks": 0, "strikeouts": 2, "plate_appearances": 4},
        {"game_date": "2026-06-07", "at_bats": 3, "hits": 1, "total_bases": 1, "runs": 0,
         "rbis": 1, "home_runs": 0, "walks": 1, "strikeouts": 0, "plate_appearances": 4},
    ]  # fmt: skip


@pytest.fixture
def extractor():
    return BatterFeatureExtractor(conn=object())


def test_ema_weights_each_value_after_the_first_by_alpha():
    """[2, 0, 1] folds to 2, then 1.2, then 1.12."""
    assert _ema([2, 0, 1]) == pytest.approx(1.12)


def test_ema_skips_missing_values_and_handles_empty():
    """None and NaN are ignored; with nothing valid the result is 0."""
    assert _ema([None, 2.0, float("nan"), 0.0]) == pytest.approx(1.2)
    assert _ema([None, float("nan")]) == 0.0
    assert _ema([]) == 0.0


def test_feature_names_match_the_defaults(extractor):
    """Every feature name has a default and the defaults hold nothing else."""
    assert set(BatterFeatureExtractor.get_defaults()) == set(BatterFeatureExtractor.FEATURE_NAMES)
    assert extractor.name == "BatterFeatures"


def test_hits_features_from_three_games(extractor):
    """Hits EMAs, spread, rates and rest come out as worked by hand."""
    out = extractor.extract_from_games(_games(), "2026-06-12", "HITS")
    assert out["batter_ema_target_L5"] == pytest.approx(1.12)
    assert out["batter_ema_target_L10"] == pytest.approx(1.12)
    assert out["batter_ema_target_L15"] == pytest.approx(1.12)
    assert out["batter_target_std_L10"] == pytest.approx(math.sqrt(2 / 3))
    assert out["batter_target_trend_ratio"] == pytest.approx(1.0)
    assert out["batter_target_per_ab_L10"] == pytest.approx(3 / 11)
    assert out["batter_ema_hits_L10"] == pytest.approx(1.12)
    assert out["batter_ema_total_bases_L10"] == pytest.approx(2.2)
    assert out["batter_ema_home_runs_L15"] == pytest.approx(0.36)
    assert out["batter_ema_runs_L10"] == pytest.approx(0.36)
    assert out["batter_ema_rbis_L10"] == pytest.approx(1.12)
    assert out["batter_ema_at_bats_L10"] == pytest.approx(3.6)
    assert out["batter_ema_plate_appearances_L10"] == pytest.approx(4.36)
    assert out["batter_walk_rate_L15"] == pytest.approx(2 / 13)
    assert out["batter_strikeout_rate_L15"] == pytest.approx(3 / 13)
    assert out["batter_avg_L15"] == pytest.approx(3 / 11)
    assert out["batter_slg_L15"] == pytest.approx(6 / 11)
    assert out["batter_last_game_target"] == 2.0
    assert out["batter_days_rest"] == 2.0
    assert out["batter_games_sample"] == 3.0
    assert set(out) == set(BatterFeatureExtractor.FEATURE_NAMES)


def test_total_bases_target_uses_the_total_bases_column(extractor):
    """Total bases [5, 0, 1] give an EMA of 2.2 and 6 bases over 11 at-bats."""
    out = extractor.extract_from_games(_games(), "2026-06-12", "TOTAL_BASES")
    assert out["batter_ema_target_L10"] == pytest.approx(2.2)
    assert out["batter_target_per_ab_L10"] == pytest.approx(6 / 11)
    assert out["batter_last_game_target"] == 5.0


def test_unknown_stat_type_falls_back_to_hits(extractor):
    """A stat type that has no target column is read as hits."""
    out = extractor.extract_from_games(_games(), "2026-06-12", "STEALS")
    assert out["batter_ema_target_L10"] == pytest.approx(1.12)


def test_trend_ratio_compares_five_game_and_fifteen_game_averages(extractor):
    """One big recent game followed by six zeros gives 1.296 / 0.46656."""
    games = [{"game_date": "2026-06-10", "hits": 10}] + [
        {"game_date": f"2026-06-0{d}", "hits": 0} for d in range(9, 3, -1)
    ]
    out = extractor.extract_from_games(games, "2026-06-11", "HITS")
    assert out["batter_ema_target_L5"] == pytest.approx(1.296)
    assert out["batter_ema_target_L15"] == pytest.approx(0.46656)
    assert out["batter_target_trend_ratio"] == pytest.approx(1 / 0.36)


def test_all_zero_target_keeps_a_neutral_trend_ratio(extractor):
    """With no production the trend ratio stays 1.0 instead of dividing by zero."""
    games = [{"game_date": "2026-06-10", "hits": 0}, {"game_date": "2026-06-09", "hits": 0}]
    out = extractor.extract_from_games(games, "2026-06-11")
    assert out["batter_target_trend_ratio"] == 1.0
    assert out["batter_target_per_ab_L10"] == 0.0


def test_missing_columns_are_zero_and_rates_keep_their_defaults(extractor):
    """Without at-bats or plate appearances the slash rates are not recomputed."""
    games = [{"game_date": "2026-06-10", "hits": 2}, {"game_date": "2026-06-09", "hits": 1}]
    out = extractor.extract_from_games(games, "2026-06-11")
    defaults = BatterFeatureExtractor.get_defaults()
    assert out["batter_avg_L15"] == defaults["batter_avg_L15"]
    assert out["batter_walk_rate_L15"] == defaults["batter_walk_rate_L15"]
    assert out["batter_ema_at_bats_L10"] == 0.0
    assert out["batter_target_std_L10"] == 0.0


def test_null_values_count_as_zero(extractor):
    """A null hits value is read as 0 in the average."""
    games = [{"game_date": "2026-06-10", "hits": None}, {"game_date": "2026-06-09", "hits": 2}]
    out = extractor.extract_from_games(games, "2026-06-11")
    assert out["batter_ema_target_L10"] == pytest.approx(0.8)
    assert out["batter_last_game_target"] == 0.0


@pytest.mark.parametrize(
    "game_date, expected",
    [("2026-06-11", 1.0), ("2026-06-10", 0.0), ("2026-06-09", 0.0), ("2026-07-30", 14.0)],
)
def test_days_rest_is_clamped_between_zero_and_fourteen(extractor, game_date, expected):
    """Rest is the day gap, never negative and capped at 14."""
    games = [{"game_date": "2026-06-10", "hits": 1}]
    out = extractor.extract_from_games(games, game_date)
    assert out["batter_days_rest"] == expected


@pytest.mark.parametrize("bad_date", [None, "not a date"])
def test_unreadable_last_game_date_keeps_default_rest(extractor, bad_date):
    """A missing or unparseable game date leaves days rest at its default."""
    out = extractor.extract_from_games([{"game_date": bad_date, "hits": 1}], "2026-06-11")
    assert out["batter_days_rest"] == 1.0


def test_extract_from_games_without_games_gives_defaults(extractor):
    """An empty list returns the defaults."""
    assert extractor.extract_from_games([], "2026-06-11") == BatterFeatureExtractor.get_defaults()


def test_extract_queries_before_the_game_date(extractor, monkeypatch):
    """The query takes the player name and the date string, and reads only earlier games."""
    seen = {}

    def fake_read(query, conn, params=None):
        seen.update(query=query, conn=conn, params=params)
        return pd.DataFrame(_games())

    monkeypatch.setattr(pd, "read_sql_query", fake_read)
    out = extractor.extract("Example Batter", datetime(2026, 6, 12, 19, 5), "HITS")
    assert seen["conn"] is extractor.conn
    assert seen["params"] == ("Example Batter", "2026-06-12")
    assert "game_date < %s" in seen["query"]
    assert out["batter_games_sample"] == 3.0
    assert out["batter_ema_target_L10"] == pytest.approx(1.12)


def test_extract_defaults_when_no_rows(extractor, monkeypatch):
    """An empty result gives the defaults."""
    monkeypatch.setattr(pd, "read_sql_query", lambda *a, **k: pd.DataFrame())
    out = extractor.extract("Example Batter", "2026-06-12")
    assert out == BatterFeatureExtractor.get_defaults()


def test_extract_defaults_when_query_fails(extractor, monkeypatch):
    """A database error is swallowed and the defaults come back."""

    def boom(*args, **kwargs):
        raise pd.errors.DatabaseError("connection lost")

    monkeypatch.setattr(pd, "read_sql_query", boom)
    assert extractor.extract("Example Batter", "2026-06-12") == extractor.get_defaults()
