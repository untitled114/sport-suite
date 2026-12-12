"""The NBA game context extractor derives pace, margin and recent-game load features."""

import numpy as np
import pandas as pd
import pytest

from nba.features.extractors.game_context_features import GameContextFeatureExtractor

GAMES_CONN = "games-connection"
PLAYERS_CONN = "players-connection"


@pytest.fixture
def extractor():
    return GameContextFeatureExtractor(games_conn=GAMES_CONN, players_conn=PLAYERS_CONN)


def _recent(minutes, plus_minus, points, fga):
    """Recent games, newest first, with the columns the player query returns."""
    return pd.DataFrame(
        {
            "minutes_played": minutes,
            "plus_minus": plus_minus,
            "points": points,
            "fg_attempted": fga,
        }
    )


FIVE_GAMES = _recent(
    [30, 34, 36, 32, 28], [10, -20, 4, 16, -6], [20, 25, 18, 30, 12], [15, 18, 14, 20, 10]
)


def _serve(monkeypatch, pace=None, player=None, calls=None):
    """Answer the two queries by connection; a value that is an Exception is raised."""

    def fake_read(query, conn, params=None):
        if calls is not None:
            calls.append((query, conn, params))
        result = pace if conn == GAMES_CONN else player
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(pd, "read_sql_query", fake_read)


def test_names_and_defaults(extractor):
    """Defaults cover the declared features and the connections are kept apart."""
    assert set(GameContextFeatureExtractor.get_defaults()) == set(
        GameContextFeatureExtractor.FEATURE_NAMES
    )
    assert len(GameContextFeatureExtractor.FEATURE_NAMES) == 8
    assert extractor.conn == GAMES_CONN
    assert extractor.players_conn == PLAYERS_CONN
    assert extractor.name == "GameContext"


def test_player_features_from_five_games(extractor, monkeypatch):
    """Each player feature matches the hand computed value for five games."""
    _serve(monkeypatch, pace=pd.DataFrame(), player=FIVE_GAMES)
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_minutes_stability"] == pytest.approx(np.sqrt(10))
    assert out["player_plus_minus_L5"] == pytest.approx(0.8)
    assert out["player_usage_proxy"] == pytest.approx(77 / 160)
    assert out["player_scoring_efficiency"] == pytest.approx(105 / 77)
    assert out["player_blowout_risk"] == pytest.approx(0.4)
    assert out["player_minutes_vs_avg"] == pytest.approx(30 / 32)
    assert out["game_pace"] == 100.0
    assert out["opp_score_margin_avg"] == 0.0
    assert set(out) == set(GameContextFeatureExtractor.FEATURE_NAMES)


def test_five_game_windows_ignore_older_games(extractor, monkeypatch):
    """Plus/minus, usage and efficiency use the latest five; stability and blowouts use all."""
    seven = _recent(
        [30, 34, 36, 32, 28, 40, 20],
        [10, -20, 4, 16, -6, 30, -30],
        [20, 25, 18, 30, 12, 50, 0],
        [15, 18, 14, 20, 10, 40, 0],
    )
    _serve(monkeypatch, player=seven)
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_plus_minus_L5"] == pytest.approx(0.8)
    assert out["player_usage_proxy"] == pytest.approx(77 / 160)
    assert out["player_scoring_efficiency"] == pytest.approx(105 / 77)
    assert out["player_blowout_risk"] == pytest.approx(4 / 7)
    assert out["player_minutes_vs_avg"] == pytest.approx(30 * 7 / 220)
    assert out["player_minutes_stability"] == pytest.approx(6.3994, abs=1e-4)


def test_player_query_params_and_connection(extractor, monkeypatch):
    """The player query is run on the players connection for games before the date."""
    calls = []
    _serve(monkeypatch, player=FIVE_GAMES, calls=calls)
    extractor.extract("Any Player", "2026-01-15 19:00:00", "POINTS")
    assert len(calls) == 1
    query, conn, params = calls[0]
    assert conn == PLAYERS_CONN
    assert params == ("Any Player", "2026-01-15")
    assert "game_date < %s" in query


def test_two_games_use_the_plus_minus_mean_and_skip_stability(extractor, monkeypatch):
    """With two games stability and blowout risk stay at defaults; the rest are computed."""
    _serve(monkeypatch, player=_recent([30, 20], [4, -2], [10, 8], [8, 4]))
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_minutes_stability"] == 0.0
    assert out["player_blowout_risk"] == 0.0
    assert out["player_plus_minus_L5"] == pytest.approx(1.0)
    assert out["player_minutes_vs_avg"] == pytest.approx(30 / 25)
    assert out["player_usage_proxy"] == pytest.approx(12 / 50)
    assert out["player_scoring_efficiency"] == pytest.approx(18 / 12)


def test_single_game_keeps_the_load_ratio_default(extractor, monkeypatch):
    """One game is too little to compare with an average."""
    _serve(monkeypatch, player=_recent([30], [4], [10], [8]))
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_minutes_vs_avg"] == 1.0
    assert out["player_plus_minus_L5"] == pytest.approx(4.0)


def test_missing_plus_minus_values_are_dropped(extractor, monkeypatch):
    """Null plus/minus rows do not count toward the mean or the blowout share."""
    _serve(
        monkeypatch,
        player=_recent(
            [30, 31, 32, 33, 34], [20, None, -4, None, 8], [1, 1, 1, 1, 1], [2, 2, 2, 2, 2]
        ),
    )
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_plus_minus_L5"] == pytest.approx(8.0)
    assert out["player_blowout_risk"] == pytest.approx(1 / 3)


def test_zero_minutes_and_zero_shots_keep_defaults(extractor, monkeypatch):
    """Rows with no minutes and no attempts give no usage, efficiency or load ratio."""
    _serve(monkeypatch, player=_recent([0, 0, 0], [0, 0, 0], [0, 0, 0], [0, 0, 0]))
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_usage_proxy"] == 0.0
    assert out["player_scoring_efficiency"] == 0.0
    assert out["player_minutes_vs_avg"] == 1.0
    assert out["player_blowout_risk"] == 0.0


def test_no_games_keeps_defaults(extractor, monkeypatch):
    """An empty or None result leaves every default."""
    defaults = GameContextFeatureExtractor.get_defaults()
    _serve(monkeypatch, player=pd.DataFrame())
    assert extractor.extract("Any Player", "2026-01-15", "POINTS") == defaults
    _serve(monkeypatch, player=None)
    assert extractor.extract("Any Player", "2026-01-15", "POINTS") == defaults


def test_player_query_failure_keeps_defaults(extractor, monkeypatch):
    """A database error gives the defaults."""
    _serve(monkeypatch, player=RuntimeError("down"))
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out == GameContextFeatureExtractor.get_defaults()


def test_opponent_pace_and_margin(extractor, monkeypatch):
    """The opponent's pace and margin are read from the first row with its params."""
    calls = []
    _serve(
        monkeypatch,
        pace=pd.DataFrame({"avg_pace": [99.5], "avg_margin": [8.25], "games": [10]}),
        player=pd.DataFrame(),
        calls=calls,
    )
    out = extractor.extract("Any Player", "2026-01-15", "POINTS", opponent_team="BOS")
    assert out["game_pace"] == 99.5
    assert out["opp_score_margin_avg"] == 8.25
    query, conn, params = calls[0]
    assert conn == GAMES_CONN
    assert params == ("BOS", "2026-01-15")
    assert "game_date < %s" in query


def test_no_opponent_skips_the_pace_query(extractor, monkeypatch):
    """Without an opponent only the player query runs."""
    calls = []
    _serve(monkeypatch, player=pd.DataFrame(), calls=calls)
    extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert [c[1] for c in calls] == [PLAYERS_CONN]


def test_missing_pace_or_margin_keeps_that_default(extractor, monkeypatch):
    """A null pace keeps 100 while a present margin is used, and the reverse."""
    _serve(monkeypatch, pace=pd.DataFrame({"avg_pace": [None], "avg_margin": [7.0]}),
           player=pd.DataFrame())  # fmt: skip
    out = extractor.extract("Any Player", "2026-01-15", "POINTS", opponent_team="BOS")
    assert (out["game_pace"], out["opp_score_margin_avg"]) == (100.0, 7.0)
    _serve(monkeypatch, pace=pd.DataFrame({"avg_pace": [101.2], "avg_margin": [float("nan")]}),
           player=pd.DataFrame())  # fmt: skip
    out = extractor.extract("Any Player", "2026-01-15", "POINTS", opponent_team="BOS")
    assert (out["game_pace"], out["opp_score_margin_avg"]) == (101.2, 0.0)


def test_empty_pace_result_keeps_defaults(extractor, monkeypatch):
    """No team games gives the neutral pace and margin."""
    _serve(monkeypatch, pace=pd.DataFrame(), player=pd.DataFrame())
    out = extractor.extract("Any Player", "2026-01-15", "POINTS", opponent_team="BOS")
    assert (out["game_pace"], out["opp_score_margin_avg"]) == (100.0, 0.0)


def test_pace_failure_does_not_stop_player_features(extractor, monkeypatch):
    """A failed pace query keeps pace defaults while player features are still computed."""
    _serve(monkeypatch, pace=RuntimeError("down"), player=FIVE_GAMES)
    out = extractor.extract("Any Player", "2026-01-15", "POINTS", opponent_team="BOS")
    assert out["game_pace"] == 100.0
    assert out["player_blowout_risk"] == pytest.approx(0.4)


def test_all_plus_minus_missing_keeps_that_default(extractor, monkeypatch):
    """When every plus/minus is null the average stays 0 and blowout risk is not computed."""
    _serve(monkeypatch, player=_recent([30, 31, 32], [None, None, None], [1, 1, 1], [2, 2, 2]))
    out = extractor.extract("Any Player", "2026-01-15", "POINTS")
    assert out["player_plus_minus_L5"] == 0.0
    assert out["player_blowout_risk"] == 0.0
