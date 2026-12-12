"""The MLB role schema drops the feature families that are dead for a stat type."""

import pytest

from mlb.features.feature_schema import (
    BATTER_STATS,
    PITCHER_STATS,
    drop_dead_features,
    is_dead_feature,
    live_feature_names,
)

SAMPLE = [
    "pitcher_ema_strikeouts_L5",
    "statcast_pitcher_whiff",
    "pitchmix_fastball_pct",
    "saber_pitcher_fip",
    "opp_team_k_rate",
    "batter_ema_hits_L10",
    "statcast_batter_xba",
    "battedball_hard_hit",
    "saber_batter_woba",
    "volume_expected_pa",
    "h2h_avg",
    "bvp_ops",
    "opp_pitcher_k_per_9",
    "park_factor",
    "season_phase_encoded",
    "is_home",
]


def test_stat_groups():
    """Strikeouts are the pitcher stat; hits and total bases lead the batter stats."""
    assert PITCHER_STATS == ("STRIKEOUTS",)
    assert BATTER_STATS[:2] == ("HITS", "TOTAL_BASES")
    assert not set(PITCHER_STATS) & set(BATTER_STATS)


@pytest.mark.parametrize("stat", BATTER_STATS)
def test_batter_rows_drop_pitcher_families_and_keep_opposing_starter(stat):
    """Batter stats lose own-pitching and opposing-lineup families only."""
    live = live_feature_names(SAMPLE, stat)
    assert live == SAMPLE[5:]
    assert "opp_pitcher_k_per_9" in live


def test_pitcher_rows_drop_batter_families_and_keep_opposing_lineup():
    """Strikeouts lose batting families and the opposing starter family."""
    live = live_feature_names(SAMPLE, "STRIKEOUTS")
    assert live == ["pitcher_ema_strikeouts_L5", "statcast_pitcher_whiff", "pitchmix_fastball_pct",
                    "saber_pitcher_fip", "opp_team_k_rate", "park_factor",
                    "season_phase_encoded", "is_home"]  # fmt: skip
    assert "opp_pitcher_k_per_9" not in live


def test_stat_type_is_case_insensitive():
    """Lower case stat types behave like upper case ones."""
    assert is_dead_feature("batter_avg_L15", "strikeouts") is True
    assert is_dead_feature("pitcher_ema_strikeouts_L5", "hits") is True


@pytest.mark.parametrize("stat", [None, "", "STEALS"])
def test_unknown_stat_type_drops_nothing(stat):
    """A stat type outside both groups keeps every feature."""
    assert is_dead_feature("batter_avg_L15", stat) is False
    assert live_feature_names(SAMPLE, stat) == SAMPLE


def test_opposing_prefixes_are_not_swallowed_by_own_role_prefixes():
    """opp_pitcher_ is live for batters and opp_team_ for pitchers, dead on the other side."""
    assert is_dead_feature("opp_pitcher_k_per_9", "HITS") is False
    assert is_dead_feature("opp_team_k_rate", "STRIKEOUTS") is False
    assert is_dead_feature("opp_team_k_rate", "HITS") is True
    assert is_dead_feature("opp_pitcher_k_per_9", "STRIKEOUTS") is True


def test_drop_dead_features_keeps_values_of_live_names():
    """The returned dict holds only live names with their values unchanged."""
    features = {"batter_avg_L15": 0.3, "pitcher_ema_strikeouts_L5": 6.0, "park_factor": 104.0}
    assert drop_dead_features(features, "HITS") == {"batter_avg_L15": 0.3, "park_factor": 104.0}
    assert drop_dead_features(features, "STRIKEOUTS") == {
        "pitcher_ema_strikeouts_L5": 6.0,
        "park_factor": 104.0,
    }
    assert drop_dead_features({}, "HITS") == {}


def test_live_feature_names_keeps_order_and_accepts_any_iterable():
    """Order is preserved and a generator works."""
    names = (n for n in ["z_last", "pitcher_x", "a_first"])
    assert live_feature_names(names, "HITS") == ["z_last", "a_first"]
