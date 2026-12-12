"""The NBA extractor base class handles queries, dates, numbers and feature validation."""

from datetime import date, datetime

import pandas as pd
import pytest

from nba.features.extractors.base import BaseFeatureExtractor


class _Extractor(BaseFeatureExtractor):
    FEATURE_NAMES = ("alpha", "beta")

    def extract(self, player_name, game_date, stat_type, **kwargs):
        return super().extract(player_name, game_date, stat_type, **kwargs)

    @classmethod
    def get_defaults(cls):
        return {"alpha": 1.5, "beta": 2.0}


@pytest.fixture
def extractor():
    return _Extractor(conn="connection")


def test_base_class_cannot_be_instantiated():
    """The abstract methods block direct use."""
    with pytest.raises(TypeError):
        BaseFeatureExtractor(conn=None)


def test_name_defaults_to_class_name_and_can_be_set():
    """The name is the class name unless one is given."""
    assert _Extractor(conn=None).name == "_Extractor"
    assert _Extractor(conn=None, name="Custom").name == "Custom"


def test_abstract_bodies_return_nothing(extractor):
    """The base extract and get_defaults have empty bodies and return None."""
    assert extractor.extract("Any Player", "2026-01-15", "POINTS") is None

    class _Empty(BaseFeatureExtractor):
        def extract(self, player_name, game_date, stat_type, **kwargs):
            return {}

        @classmethod
        def get_defaults(cls):
            return super().get_defaults()

    assert _Empty(conn=None).get_defaults() is None


def test_safe_query_returns_rows_with_params(extractor, monkeypatch):
    """The frame is returned and the connection and params are passed through."""
    seen = {}
    frame = pd.DataFrame({"x": [1, 2]})

    def fake_read(query, conn, params=None):
        seen.update(query=query, conn=conn, params=params)
        return frame

    monkeypatch.setattr(pd, "read_sql_query", fake_read)
    assert extractor._safe_query("SELECT 1", ("a",)) is frame
    assert seen == {"query": "SELECT 1", "conn": "connection", "params": ("a",)}


def test_safe_query_accepts_an_unused_columns_argument(extractor, monkeypatch):
    """A columns argument does not change the result."""
    frame = pd.DataFrame({"x": [1]})
    monkeypatch.setattr(pd, "read_sql_query", lambda *a, **k: frame)
    assert extractor._safe_query("SELECT 1", (), columns=["x"]) is frame


def test_safe_query_returns_none_for_no_rows(extractor, monkeypatch):
    """An empty frame becomes None."""
    monkeypatch.setattr(pd, "read_sql_query", lambda *a, **k: pd.DataFrame())
    assert extractor._safe_query("SELECT 1", ()) is None


@pytest.mark.parametrize("error", [pd.errors.DatabaseError("x"), ValueError("x"), TypeError("x")])
def test_safe_query_returns_none_for_expected_errors(extractor, monkeypatch, error):
    """Database, value and type errors are swallowed."""

    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(pd, "read_sql_query", boom)
    assert extractor._safe_query("SELECT 1", ()) is None


def test_safe_query_lets_other_errors_through(extractor, monkeypatch):
    """Errors outside the expected set are not hidden."""

    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(pd, "read_sql_query", boom)
    with pytest.raises(RuntimeError):
        extractor._safe_query("SELECT 1", ())


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-01-15", "2026-01-15"),
        ("2026-01-15 19:05:00", "2026-01-15"),
        (datetime(2026, 1, 15, 19, 5), "2026-01-15"),
        (date(2026, 1, 5), "2026-01-05"),
        (pd.Timestamp("2026-01-15 07:00"), "2026-01-15"),
        (20260115, "20260115"),
    ],
)
def test_normalize_date(extractor, value, expected):
    """Dates become YYYY-MM-DD strings; other values are cut to ten characters."""
    assert extractor._normalize_date(value) == expected


@pytest.mark.parametrize(
    "value, expected",
    [(3, 3.0), ("2.5", 2.5), (None, 0.0), ("abc", 0.0), (float("nan"), 0.0), ([1], 0.0)],
)
def test_safe_float(extractor, value, expected):
    """Numbers convert; None, text, NaN and unsupported types give the default."""
    assert extractor._safe_float(value) == expected


def test_safe_float_uses_a_given_default(extractor):
    """The fallback is the default argument."""
    assert extractor._safe_float(None, default=7.0) == 7.0
    assert extractor._safe_float("abc", default=-1.0) == -1.0


def test_validate_features_fills_missing_and_drops_unknown(extractor):
    """Missing features take defaults, unknown ones are removed and values become floats."""
    out = extractor.validate_features({"alpha": "4", "gamma": 9})
    assert out == {"alpha": 4.0, "beta": 2.0}


def test_validate_features_replaces_unusable_values_with_that_default(extractor):
    """A NaN or text value falls back to that feature's own default."""
    out = extractor.validate_features({"alpha": float("nan"), "beta": "bad"})
    assert out == {"alpha": 1.5, "beta": 2.0}
