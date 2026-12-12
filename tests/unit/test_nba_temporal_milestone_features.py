"""The NBA temporal extractor derives calendar milestone and team continuity features."""

import pandas as pd
import pytest

from nba.features.extractors.temporal_features import (
    NBA_MILESTONES,
    TemporalFeatureExtractor,
    _get_season,
    _parse_date,
)


@pytest.fixture
def extractor():
    return TemporalFeatureExtractor(players_conn="players-connection")


@pytest.fixture
def no_history(monkeypatch):
    """The recent-teams query returns nothing."""
    monkeypatch.setattr(pd, "read_sql_query", lambda *a, **k: pd.DataFrame())


def _teams(monkeypatch, teams, seen=None):
    frame = pd.DataFrame(
        {"team_abbrev": teams, "game_date": pd.date_range("2026-02-01", periods=len(teams))[::-1]}
    )

    def fake_read(query, conn, params=None):
        if seen is not None:
            seen.update(query=query, conn=conn, params=params)
        return frame

    monkeypatch.setattr(pd, "read_sql_query", fake_read)


def test_helpers_map_dates_to_the_season_start_year():
    """October onward belongs to the season starting that year, earlier months to the prior one."""
    assert _get_season("2026-03-01") == 2025
    assert _get_season("2025-10-21") == 2025
    assert _get_season("2025-09-30") == 2024
    assert _parse_date("2026-03-01").year == 2026


def test_names_defaults_and_milestone_table_are_consistent():
    """Defaults cover exactly the declared features and three seasons are listed."""
    assert set(TemporalFeatureExtractor.get_defaults()) == set(
        TemporalFeatureExtractor.FEATURE_NAMES
    )
    assert len(TemporalFeatureExtractor.FEATURE_NAMES) == 10
    assert sorted(NBA_MILESTONES) == [2023, 2024, 2025]


def test_milestones_for_a_game_after_the_break(extractor, no_history):
    """1 March 2026 is 24 days past the deadline, 14 past the break and 42 days from the end."""
    out = extractor.extract("Any Player", "2026-03-01", "POINTS")
    assert out["is_post_trade_deadline"] == 1.0
    assert out["days_since_trade_deadline"] == 24.0
    assert out["is_post_allstar"] == 1.0
    assert out["days_since_allstar"] == 14.0
    assert out["is_playoff_push"] == 0.0
    assert out["is_regular_season"] == 1.0
    assert out["season_pct"] == pytest.approx(131 / 173)
    assert set(out) == set(TemporalFeatureExtractor.FEATURE_NAMES)


def test_milestones_before_the_trade_deadline(extractor, no_history):
    """Early January is before both milestones, so flags and day counts are 0."""
    out = extractor.extract("Any Player", "2026-01-10", "POINTS")
    assert out["is_post_trade_deadline"] == 0.0
    assert out["days_since_trade_deadline"] == 0.0
    assert out["is_post_allstar"] == 0.0
    assert out["days_since_allstar"] == 0.0
    assert out["season_pct"] == pytest.approx(81 / 173)


def test_deadline_day_itself_is_not_post_deadline(extractor, no_history):
    """The flag needs the game to be after the deadline date."""
    on_day = extractor.extract("Any Player", "2026-02-05", "POINTS")
    next_day = extractor.extract("Any Player", "2026-02-06", "POINTS")
    assert (on_day["is_post_trade_deadline"], on_day["days_since_trade_deadline"]) == (0.0, 0.0)
    assert (next_day["is_post_trade_deadline"], next_day["days_since_trade_deadline"]) == (1.0, 1.0)


@pytest.mark.parametrize(
    "game_date, expected",
    [("2026-03-12", 0.0), ("2026-03-13", 1.0), ("2026-04-12", 1.0), ("2026-04-13", 0.0)],
)
def test_playoff_push_covers_the_final_thirty_days(extractor, no_history, game_date, expected):
    """The push window runs from 30 days before the last regular-season day to that day."""
    assert extractor.extract("Any Player", game_date, "POINTS")["is_playoff_push"] == expected


@pytest.mark.parametrize("game_date, regular", [("2026-04-17", 1.0), ("2026-04-18", 0.0)])
def test_regular_season_ends_when_the_playoffs_start(extractor, no_history, game_date, regular):
    """The playoffs start date is no longer regular season."""
    assert extractor.extract("Any Player", game_date, "POINTS")["is_regular_season"] == regular


def test_day_counts_are_capped_and_progress_is_clamped(extractor, no_history):
    """Well after the season ends the counts stop at 60 and progress at 1.0."""
    out = extractor.extract("Any Player", "2026-04-20", "POINTS")
    assert out["days_since_trade_deadline"] == 60.0
    assert out["days_since_allstar"] == 60.0
    assert out["season_pct"] == 1.0
    assert out["is_regular_season"] == 0.0


def test_listed_earlier_season_uses_its_own_dates(extractor, no_history):
    """15 January 2024 is day 83 of the 173 day 2023-24 season, before its deadline."""
    out = extractor.extract("Any Player", "2024-01-15", "POINTS")
    assert out["season_pct"] == pytest.approx(83 / 173)
    assert out["is_post_trade_deadline"] == 0.0


def test_unlisted_season_uses_default_offsets_from_october_22(extractor, no_history):
    """For 2027-28 the deadline falls 107 days and the break 115 days after 22 October 2027."""
    out = extractor.extract("Any Player", "2028-02-20", "POINTS")
    assert out["days_since_trade_deadline"] == 14.0
    assert out["days_since_allstar"] == 6.0
    assert out["is_post_trade_deadline"] == 1.0
    assert out["is_playoff_push"] == 0.0
    assert out["season_pct"] == pytest.approx(121 / 174)


def test_team_continuity_after_a_recent_move(extractor, monkeypatch, no_history):
    """Three straight games for the current team after earlier games elsewhere."""
    seen = {}
    _teams(monkeypatch, ["LAL", "LAL", "LAL", "BOS", "BOS"], seen)
    out = extractor.extract("Any Player", "2026-03-01 19:30:00", "POINTS")
    assert out["player_games_with_team"] == 3.0
    assert out["team_tenure_games"] == 3.0
    assert out["is_new_team"] == 1.0
    assert seen["conn"] == "players-connection"
    assert seen["params"] == ("Any Player", "2026-03-01")
    assert "game_date < %s" in seen["query"]


def test_team_continuity_for_an_established_player(extractor, monkeypatch):
    """All games with one team: no move flagged."""
    _teams(monkeypatch, ["DEN"] * 6)
    out = extractor.extract("Any Player", "2026-03-01", "POINTS")
    assert out["player_games_with_team"] == 6.0
    assert out["team_tenure_games"] == 6.0
    assert out["is_new_team"] == 0.0


def test_consecutive_run_stops_at_the_first_other_team(extractor, monkeypatch):
    """A return to the team after one game away counts only the leading run."""
    _teams(monkeypatch, ["LAL", "BOS", "LAL", "LAL"])
    out = extractor.extract("Any Player", "2026-03-01", "POINTS")
    assert out["player_games_with_team"] == 1.0
    assert out["team_tenure_games"] == 3.0
    assert out["is_new_team"] == 1.0


def test_move_older_than_fifteen_games_is_not_new(extractor, monkeypatch):
    """A team change beyond the last 15 games does not set the new-team flag."""
    _teams(monkeypatch, ["LAL"] * 15 + ["BOS"] * 3)
    out = extractor.extract("Any Player", "2026-03-01", "POINTS")
    assert out["player_games_with_team"] == 15.0
    assert out["team_tenure_games"] == 15.0
    assert out["is_new_team"] == 0.0


def test_empty_history_keeps_default_continuity(extractor, no_history):
    """No earlier games leaves the established-player defaults of 30 and 40 games."""
    out = extractor.extract("Any Player", "2026-03-01", "POINTS")
    assert out["player_games_with_team"] == 30.0
    assert out["team_tenure_games"] == 40.0
    assert out["is_new_team"] == 0.0


def test_failed_query_keeps_defaults_but_still_computes_milestones(extractor, monkeypatch):
    """A database error leaves continuity at its defaults; milestone features remain."""

    def boom(*args, **kwargs):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(pd, "read_sql_query", boom)
    out = extractor.extract("Any Player", "2026-03-01", "POINTS")
    assert out["player_games_with_team"] == 30.0
    assert out["team_tenure_games"] == 40.0
    assert out["days_since_trade_deadline"] == 24.0
