"""The MLB game context extractor reads the park factor and home side for a matchup."""

import pandas as pd
import pytest

from mlb.features.extractors.game_context_features import (
    NEUTRAL_PARK_FACTOR,
    GameContextFeatureExtractor,
)


@pytest.fixture
def extractor():
    return GameContextFeatureExtractor(games_conn=object())


def _rows(monkeypatch, frame, seen=None):
    def fake_read(query, conn, params=None):
        if seen is not None:
            seen.update(query=query, conn=conn, params=params)
        return frame

    monkeypatch.setattr(pd, "read_sql_query", fake_read)


def test_defaults_name_exactly_the_declared_features(extractor):
    """Defaults match FEATURE_NAMES and are neutral."""
    defaults = GameContextFeatureExtractor.get_defaults()
    assert set(defaults) == set(GameContextFeatureExtractor.FEATURE_NAMES)
    assert defaults["park_factor"] == NEUTRAL_PARK_FACTOR == 100.0
    assert extractor.name == "GameContext"


def test_known_home_game_reads_park_factor(extractor, monkeypatch):
    """A matching game row sets the park factor, marks the venue known and sets home."""
    seen = {}
    _rows(monkeypatch, pd.DataFrame({"home_team": ["NYY"], "away_team": ["BOS"],
                                     "park_factor": [112.0]}), seen)  # fmt: skip
    out = extractor.extract("Any Player", "2026-06-15 19:05:00", "HITS", team="NYY", opponent="BOS")
    assert seen["params"] == ("2026-06-15", "NYY", "BOS", "BOS", "NYY")
    assert seen["conn"] is extractor.conn
    assert out == {
        "park_factor": 112.0,
        "is_home": 1.0,
        "run_environment": pytest.approx(1.12),
        "venue_known": 1.0,
    }


def test_known_away_game_sets_is_home_false(extractor, monkeypatch):
    """When the opponent is the home team the player is away."""
    _rows(monkeypatch, pd.DataFrame({"home_team": ["BOS"], "away_team": ["NYY"],
                                     "park_factor": [96.0]}))  # fmt: skip
    out = extractor.extract("Any Player", "2026-06-15", team="NYY", opponent="BOS")
    assert out["is_home"] == 0.0
    assert out["run_environment"] == pytest.approx(0.96)


@pytest.mark.parametrize("stored", [0.0, -5.0, None, float("nan")])
def test_unusable_park_factor_is_neutral_but_venue_stays_known(extractor, monkeypatch, stored):
    """A zero, negative or null park factor falls back to 100 for a found game."""
    _rows(monkeypatch, pd.DataFrame({"home_team": ["NYY"], "away_team": ["BOS"],
                                     "park_factor": [stored]}))  # fmt: skip
    out = extractor.extract("Any Player", "2026-06-15", team="NYY", opponent="BOS")
    assert out["park_factor"] == 100.0
    assert out["run_environment"] == 1.0
    assert out["venue_known"] == 1.0


def test_missing_home_team_keeps_the_given_is_home(extractor, monkeypatch):
    """When the row has no home team the flag passed in is kept."""
    _rows(monkeypatch, pd.DataFrame({"home_team": [None], "away_team": ["BOS"],
                                     "park_factor": [105.0]}))  # fmt: skip
    out = extractor.extract("Any Player", "2026-06-15", team="NYY", opponent="BOS", is_home=False)
    assert out["is_home"] == 0.0
    assert out["park_factor"] == 105.0


def test_no_game_row_gives_defaults(extractor, monkeypatch):
    """An empty result leaves the neutral defaults."""
    _rows(monkeypatch, pd.DataFrame())
    out = extractor.extract("Any Player", "2026-06-15", team="NYY", opponent="BOS")
    assert out == {"park_factor": 100.0, "is_home": 1.0, "run_environment": 1.0, "venue_known": 0.0}


def test_query_error_gives_defaults(extractor, monkeypatch):
    """A database error leaves the defaults."""

    def boom(*args, **kwargs):
        raise pd.errors.DatabaseError("down")

    monkeypatch.setattr(pd, "read_sql_query", boom)
    out = extractor.extract("Any Player", "2026-06-15", team="NYY", opponent="BOS")
    assert out == GameContextFeatureExtractor.get_defaults()


def test_no_query_without_both_teams(extractor, monkeypatch):
    """With a team missing no query is made and is_home comes from the argument."""

    def fail(*args, **kwargs):
        raise AssertionError("query must not run")

    monkeypatch.setattr(pd, "read_sql_query", fail)
    out = extractor.extract("Any Player", "2026-06-15", team="NYY", is_home=False)
    assert out["is_home"] == 0.0
    assert out["venue_known"] == 0.0
    assert (
        extractor.extract("Any Player", "2026-06-15", opponent="BOS", is_home=True)["is_home"]
        == 1.0
    )


def test_compute_derived_scales_park_factor_to_a_ratio(extractor):
    """The run environment is the park factor over 100."""
    out = extractor.compute_derived({"park_factor": 85.0})
    assert out["run_environment"] == pytest.approx(0.85)
    assert out["is_home"] == 1.0
    assert out["venue_known"] == 0.0


def test_from_park_factor_with_known_venue(extractor):
    """Prefetched values fill the features directly."""
    out = extractor.from_park_factor(95.0, False)
    assert out == {
        "park_factor": 95.0,
        "is_home": 0.0,
        "run_environment": pytest.approx(0.95),
        "venue_known": 1.0,
    }


def test_from_park_factor_marks_unknown_venue(extractor):
    """venue_known=False is carried through."""
    out = extractor.from_park_factor(108, True, venue_known=False)
    assert out["park_factor"] == 108.0
    assert out["venue_known"] == 0.0
    assert out["is_home"] == 1.0


@pytest.mark.parametrize("park_factor", [None, 0, -10])
def test_from_park_factor_ignores_unusable_values(extractor, park_factor):
    """None, zero and negative factors leave the neutral default and no venue."""
    out = extractor.from_park_factor(park_factor, None)
    assert out == GameContextFeatureExtractor.get_defaults()
