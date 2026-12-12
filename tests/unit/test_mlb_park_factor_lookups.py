"""MLB park factors: computed lookups with neutral fallbacks, altitude and the live refresh."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from mlb.config import park_factors as pf


@pytest.mark.parametrize(
    "team, runs, runs100",
    [("COL", 1.24, 124), ("ATH", 1.101, 110), ("TEX", 0.886, 89), ("WSH", 1.041, 104),
     ("oak", 1.101, 110), (" nyy ", 1.022, 102)],
)  # fmt: skip
def test_runs_factor_and_scaled_factor(team, runs, runs100):
    """The runs factor is rounded to three places; the scaled one is on the 100 scale."""
    assert pf.get_park_factor(team) == runs
    assert pf.get_park_factor_100(team) == runs100


@pytest.mark.parametrize("team", ["XXX", "", None])
def test_unknown_park_has_no_runs_factor(team):
    """An unknown or empty team gives None for the runs factor."""
    assert pf.get_park_factor(team) is None
    assert pf.get_park_factor_100(team) is None


@pytest.mark.parametrize(
    "team, hr, hits",
    [("COL", 1.15, 1.232), ("SFG", 0.763, 0.996), ("WSH", 1.001, 1.073), ("LAD", 1.204, 0.929)],
)
def test_hr_and_hits_factors(team, hr, hits):
    """HR and hits factors come from the snapshot, rounded to three places."""
    assert pf.get_park_hr_factor(team) == hr
    assert pf.get_park_hits_factor(team) == hits


@pytest.mark.parametrize("team", ["XXX", "", None])
def test_unknown_park_hr_and_hits_are_neutral(team):
    """Unknown parks fall back to the neutral factor of 1.0."""
    assert pf.get_park_hr_factor(team) == 1.0
    assert pf.get_park_hits_factor(team) == 1.0


def test_thin_sample_is_treated_as_unknown():
    """A park below the minimum games has no runs factor and neutral HR and hits factors."""
    thin = {"COL": (1.5, 1.4, 1.3, pf.MIN_GAMES - 1)}
    with patch.dict(pf.COMPUTED_PARK_FACTORS, thin):
        assert pf.get_park_factor("COL") is None
        assert pf.get_park_hr_factor("COL") == 1.0
        assert pf.get_park_hits_factor("COL") == 1.0


def test_sample_at_the_minimum_is_trusted():
    """A park with exactly the minimum games is used."""
    at_minimum = {"COL": (1.5, 1.4, 1.3, pf.MIN_GAMES)}
    with patch.dict(pf.COMPUTED_PARK_FACTORS, at_minimum):
        assert pf.get_park_factor("COL") == 1.5
        assert pf.get_park_hr_factor("COL") == 1.4
        assert pf.get_park_hits_factor("COL") == 1.3


def test_snapshot_covers_thirty_parks_with_enough_games():
    """Every park in the snapshot has a sample at least the minimum, and an altitude entry."""
    assert len(pf.COMPUTED_PARK_FACTORS) == 30
    assert all(v[3] >= pf.MIN_GAMES for v in pf.COMPUTED_PARK_FACTORS.values())
    assert set(pf.PARK_ALTITUDE_FEET) == set(pf.COMPUTED_PARK_FACTORS)


@pytest.mark.parametrize(
    "team, feet",
    [("COL", 5200), ("ARI", 1059), ("MIA", 8), ("WSH", 30), ("oak", 30), ("XXX", 500),
     ("", 500), (None, 500)],
)  # fmt: skip
def test_park_altitude(team, feet):
    """Known parks give their elevation in feet; unknown parks give the neutral altitude."""
    assert pf.get_park_altitude(team) == feet


def test_sub_factors_for_coors():
    """The bundle for COL holds every factor, flags the park and records the hand."""
    assert pf.get_park_sub_factors("COL", "L") == {
        "park_runs_factor": 1.24,
        "park_hr_factor": 1.15,
        "park_hits_factor": 1.232,
        "park_altitude_feet": 5200.0,
        "park_is_coors": 1.0,
        "park_factors_known": 1.0,
        "park_batter_hand_known": 1.0,
    }


def test_sub_factors_for_unknown_park():
    """An unknown park gets neutral factors, the neutral altitude and known flags of zero."""
    assert pf.get_park_sub_factors("XXX") == {
        "park_runs_factor": 1.0,
        "park_hr_factor": 1.0,
        "park_hits_factor": 1.0,
        "park_altitude_feet": 500.0,
        "park_is_coors": 0.0,
        "park_factors_known": 0.0,
        "park_batter_hand_known": 0.0,
    }


@pytest.mark.parametrize(
    "hand, known",
    [("L", 1.0), ("r", 1.0), (" s ", 1.0), ("X", 0.0), ("", 0.0), (None, 0.0)],
)
def test_sub_factors_batter_hand_flag(hand, known):
    """Only L, R or S (any case, trimmed) count as a known hand; the factors do not change."""
    result = pf.get_park_sub_factors("SFG", hand)
    assert result["park_batter_hand_known"] == known
    assert result["park_hr_factor"] == 0.763
    assert result["park_is_coors"] == 0.0


def _conn(rows):
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


def test_load_computed_factors_replaces_the_snapshot():
    """The live table replaces the snapshot and the count of parks loaded is returned."""
    rows = [
        ("COL", Decimal("1.3000"), Decimal("1.2000"), Decimal("1.1000"), 100),
        ("SEA", Decimal("0.9000"), Decimal("0.8000"), Decimal("0.9500"), 90),
    ]
    conn, cursor = _conn(rows)
    with patch.dict(pf.COMPUTED_PARK_FACTORS):
        assert pf.load_computed_factors(conn, "rolling_test") == 2
        assert pf.COMPUTED_PARK_FACTORS == {
            "COL": (1.3, 1.2, 1.1, 100),
            "SEA": (0.9, 0.8, 0.95, 90),
        }
        assert pf.get_park_factor("COL") == 1.3
        assert pf.get_park_factor("ARI") is None
    sql, params = cursor.execute.call_args[0]
    assert "mlb_teams.park_factors" in sql
    assert params == ("rolling_test",)
    cursor.close.assert_called_once()


def test_load_computed_factors_default_window_label():
    """Without a label the rolling 2024 to 2026 window is read."""
    conn, cursor = _conn([])
    with patch.dict(pf.COMPUTED_PARK_FACTORS):
        pf.load_computed_factors(conn)
    assert cursor.execute.call_args[0][1] == ("rolling_2024_2026",)


def test_load_computed_factors_skips_null_factors_and_defaults_games_to_zero():
    """Rows with a NULL factor are skipped; a NULL game count loads as zero (too thin)."""
    rows = [
        ("COL", None, 1.2, 1.1, 100),
        ("SEA", 0.9, None, 0.95, 90),
        ("BOS", 1.0, 1.0, None, 90),
        ("MIA", 1.05, 1.02, 0.99, None),
        ("TEX", 0.95, 0.96, 0.97, 120),
    ]
    conn, _ = _conn(rows)
    with patch.dict(pf.COMPUTED_PARK_FACTORS):
        assert pf.load_computed_factors(conn) == 2
        assert pf.COMPUTED_PARK_FACTORS["MIA"] == (1.05, 1.02, 0.99, 0)
        assert set(pf.COMPUTED_PARK_FACTORS) == {"MIA", "TEX"}
        assert pf.get_park_factor("MIA") is None
        assert pf.get_park_factor("TEX") == 0.95


def test_load_computed_factors_with_no_usable_rows_keeps_the_snapshot():
    """When nothing usable is returned the existing snapshot stays in place."""
    conn, _ = _conn([("COL", None, None, None, 5)])
    with patch.dict(pf.COMPUTED_PARK_FACTORS):
        before = dict(pf.COMPUTED_PARK_FACTORS)
        assert pf.load_computed_factors(conn) == 0
        assert pf.COMPUTED_PARK_FACTORS == before
