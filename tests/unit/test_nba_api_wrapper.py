"""
Unit tests for nba.scripts.utilities.nba_api_wrapper.

Every nba_api endpoint is replaced by a small stand-in, and the module's clock is a fake whose
sleep only advances the fake time, so rate limiting, caching and retries run instantly.
"""

import runpy
import sys
import types
from unittest.mock import MagicMock

import pandas as pd
import pytest
import requests

import nba.scripts.utilities.nba_api_wrapper as w
from nba.scripts.utilities.nba_api_wrapper import NBAApiWrapper, current_players_frame


class FakeClock:
    """A clock whose sleep advances time instead of waiting."""

    def __init__(self, now=1000.0):
        self.now = now
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    """The wrapper module's time source replaced by a FakeClock."""
    fake = FakeClock()
    monkeypatch.setattr(w, "time", fake)
    return fake


def _endpoint_class(name, frames):
    """An endpoint class returning ``frames`` from get_data_frames, recording its kwargs."""
    calls = []

    class Endpoint:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def get_data_frames(self):
            return frames

    Endpoint.__name__ = name
    Endpoint.calls = calls
    return Endpoint


# ---------------------------------------------------------------------------
# current_players_frame
# ---------------------------------------------------------------------------
def test_current_players_frame_renames_and_casts():
    """Ids become ints, columns are renamed and an empty team becomes missing."""
    raw = {
        "resultSets": [
            {
                "headers": ["PERSON_ID", "DISPLAY_FIRST_LAST", "TEAM_ABBREVIATION", "EXTRA"],
                "rowSet": [
                    ["1628369", "Jayson Tatum", "BOS", 1],
                    [203999, "Nikola Jokic", "", 2],
                ],
            }
        ]
    }
    df = current_players_frame(raw)
    assert list(df.columns) == ["id", "full_name", "team_abbrev"]
    assert df["id"].tolist() == [1628369, 203999]
    assert df["full_name"].tolist() == ["Jayson Tatum", "Nikola Jokic"]
    assert df["team_abbrev"].iloc[0] == "BOS"
    assert df["team_abbrev"].iloc[1] is None or pd.isna(df["team_abbrev"].iloc[1])


def test_current_players_frame_missing_result_set_raises():
    """A response without result sets is an error, not an empty frame."""
    with pytest.raises((KeyError, IndexError)):
        current_players_frame({"resultSets": []})


# ---------------------------------------------------------------------------
# construction and rate limiting
# ---------------------------------------------------------------------------
def test_init_defaults():
    """Defaults give a three second spacing and an hour of caching."""
    api = NBAApiWrapper()
    assert api.requests_per_minute == 20
    assert api.min_delay == 3.0
    assert api.cache_ttl == 3600
    assert api.cache == {}


def test_rate_limit_sleeps_only_the_remaining_gap(clock):
    """A call 1.0s after the last one waits the other 2.0s of a 3.0s spacing."""
    api = NBAApiWrapper(requests_per_minute=20)
    api.last_request_time = clock.now - 1.0
    api._rate_limit()
    assert clock.sleeps == [pytest.approx(2.0)]
    assert api.last_request_time == clock.now


def test_rate_limit_no_sleep_when_enough_time_passed(clock):
    """No wait is needed when the spacing has already elapsed."""
    api = NBAApiWrapper(requests_per_minute=20)
    api.last_request_time = clock.now - 10
    api._rate_limit()
    assert clock.sleeps == []
    assert api.last_request_time == clock.now


def test_rate_limit_spaces_back_to_back_calls(clock):
    """Two immediate calls are separated by the full minimum delay."""
    api = NBAApiWrapper(requests_per_minute=15)
    api._rate_limit()
    first = clock.now
    api._rate_limit()
    assert clock.sleeps[-1] == pytest.approx(4.0)
    assert clock.now - first == pytest.approx(4.0)


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------
def test_cache_round_trip_and_miss(clock):
    """A saved value is returned; an unknown key gives None."""
    api = NBAApiWrapper()
    api._save_to_cache("k", {"a": 1})
    assert api._get_from_cache("k") == {"a": 1}
    assert api._get_from_cache("other") is None


def test_cache_entry_expires_and_is_removed(clock):
    """An entry older than the TTL is dropped on read."""
    api = NBAApiWrapper(cache_ttl=60)
    api._save_to_cache("k", "v")
    clock.now += 59
    assert api._get_from_cache("k") == "v"
    clock.now += 1
    assert api._get_from_cache("k") is None
    assert "k" not in api.cache


def test_clear_cache_and_stats(clock):
    """Stats count entries; clearing empties them."""
    api = NBAApiWrapper(cache_ttl=120)
    api._save_to_cache("a", 1)
    api._save_to_cache("b", 2)
    assert api.get_cache_stats() == {"total_entries": 2, "cache_ttl_seconds": 120}
    api.clear_cache()
    assert api.get_cache_stats() == {"total_entries": 0, "cache_ttl_seconds": 120}


# ---------------------------------------------------------------------------
# _api_call_with_retry
# ---------------------------------------------------------------------------
def test_retry_returns_first_frame_on_success(clock):
    """The first frame of the endpoint is returned and kwargs are forwarded."""
    df = pd.DataFrame({"x": [1, 2]})
    ep = _endpoint_class("Thing", [df, pd.DataFrame()])
    out = NBAApiWrapper()._api_call_with_retry(ep, season="2025-26")
    assert out is df
    assert ep.calls == [{"season": "2025-26"}]
    assert clock.sleeps == []


def test_retry_backs_off_exponentially_then_succeeds(clock):
    """Two failures wait 1s and 2s (plus rate spacing) before the third call works."""
    df = pd.DataFrame({"x": [1]})
    attempts = []

    def endpoint(**kwargs):
        attempts.append(kwargs)
        if len(attempts) < 3:
            raise requests.ConnectionError("reset")
        return types.SimpleNamespace(get_data_frames=lambda: [df])

    api = NBAApiWrapper(requests_per_minute=60)
    api.last_request_time = clock.now - 100
    assert api._api_call_with_retry(endpoint, max_retries=3, a=1) is df
    assert len(attempts) == 3
    assert 1 in clock.sleeps and 2 in clock.sleeps
    assert clock.sleeps.index(1) < clock.sleeps.index(2)
    assert 4 not in clock.sleeps


def test_retry_raises_after_last_attempt_without_extra_wait(clock, caplog):
    """After the final failure the error is raised and logged with no further sleep."""

    def endpoint(**kwargs):
        raise requests.Timeout("slow")

    api = NBAApiWrapper(requests_per_minute=60)
    api.last_request_time = clock.now - 100
    with caplog.at_level("WARNING"):
        with pytest.raises(requests.Timeout):
            api._api_call_with_retry(endpoint, max_retries=2)
    assert [s for s in clock.sleeps if s in (1, 2, 4)] == [1]
    assert "API call failed after 2 attempts" in caplog.text
    assert "attempt 2/2" in caplog.text


@pytest.mark.parametrize(
    "exc",
    [
        KeyError("k"),
        ValueError("v"),
        TypeError("t"),
        OSError("socket closed"),
        ConnectionResetError("reset by peer"),
        requests.ConnectionError("down"),
        requests.Timeout("slow"),
    ],
)
def test_retry_covers_parsing_and_transport_errors(clock, exc):
    """Malformed responses and every transport failure (an OSError) are retried."""
    calls = []

    def endpoint(**kwargs):
        calls.append(1)
        raise exc

    with pytest.raises(type(exc)):
        NBAApiWrapper()._api_call_with_retry(endpoint, max_retries=3)
    assert len(calls) == 3


def test_retry_does_not_catch_other_errors(clock):
    """An unrelated exception is raised at once, without retries."""
    calls = []

    def endpoint(**kwargs):
        calls.append(1)
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        NBAApiWrapper()._api_call_with_retry(endpoint)
    assert len(calls) == 1


def test_retry_with_zero_attempts_is_rejected(clock):
    """With no attempts allowed a ValueError is raised and nothing is called."""
    endpoint = MagicMock()
    with pytest.raises(ValueError, match="max_retries must be at least 1"):
        NBAApiWrapper()._api_call_with_retry(endpoint, max_retries=0)
    endpoint.assert_not_called()


# ---------------------------------------------------------------------------
# _read_with_retry
# ---------------------------------------------------------------------------
def test_read_with_retry_returns_what_read_extracts(clock):
    """The endpoint is built from the kwargs and read() decides the returned value."""
    seen = []

    def endpoint(**kwargs):
        seen.append(kwargs)
        return types.SimpleNamespace(value=42)

    out = NBAApiWrapper()._read_with_retry(endpoint, lambda ep: ep.value, game_id="g1")
    assert out == 42
    assert seen == [{"game_id": "g1"}]
    assert clock.sleeps == []


def test_read_with_retry_retries_a_failing_read(clock):
    """A failure while reading the answer (not only while calling) is retried."""
    reads = []

    def read(ep):
        reads.append(1)
        if len(reads) < 3:
            raise KeyError("resultSet")
        return "ok"

    api = NBAApiWrapper(requests_per_minute=60)
    api.last_request_time = clock.now - 100
    assert api._read_with_retry(lambda **kw: object(), read, max_retries=3) == "ok"
    assert len(reads) == 3
    assert [s for s in clock.sleeps if s in (1, 2, 4)] == [1, 2]


def test_read_with_retry_raises_the_last_failure(clock):
    """The error of the final attempt is the one raised."""
    errors = iter([OSError("first"), OSError("second")])

    def endpoint(**kwargs):
        raise next(errors)

    with pytest.raises(OSError, match="second"):
        NBAApiWrapper()._read_with_retry(endpoint, lambda ep: ep, max_retries=2)


def test_read_with_retry_rejects_zero_attempts(clock):
    """Zero attempts raise ValueError without calling the endpoint."""
    endpoint = MagicMock()
    with pytest.raises(ValueError, match="at least 1"):
        NBAApiWrapper()._read_with_retry(endpoint, lambda ep: ep, max_retries=0)
    endpoint.assert_not_called()


def test_each_attempt_is_rate_limited(clock):
    """Every attempt, including retries, waits for the minimum spacing."""
    calls = []

    def endpoint(**kwargs):
        calls.append(clock.now)
        raise ValueError("x")

    api = NBAApiWrapper(requests_per_minute=20)
    with pytest.raises(ValueError):
        api._api_call_with_retry(endpoint, max_retries=3)
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    assert all(g >= 3.0 for g in gaps)


# ---------------------------------------------------------------------------
# static lists
# ---------------------------------------------------------------------------
def test_get_all_players_active_only_and_cached(monkeypatch, clock):
    """Only active players are kept and a repeat call uses the cache."""
    get_players = MagicMock(
        return_value=[
            {"id": 1, "full_name": "A", "is_active": True},
            {"id": 2, "full_name": "B", "is_active": False},
        ]
    )
    monkeypatch.setattr(w.static_players, "get_players", get_players)
    api = NBAApiWrapper()
    first = api.get_all_players()
    assert first["id"].tolist() == [1]
    assert api.get_all_players() is first
    get_players.assert_called_once_with()


def test_get_all_players_includes_inactive_when_asked(monkeypatch, clock):
    """active_only=False keeps everyone and caches under its own key."""
    monkeypatch.setattr(
        w.static_players,
        "get_players",
        lambda: [{"id": 1, "is_active": True}, {"id": 2, "is_active": False}],
    )
    api = NBAApiWrapper()
    assert api.get_all_players(season="2025-26", active_only=False)["id"].tolist() == [1, 2]
    assert "all_players_2025-26_False" in api.cache


def test_get_all_teams_cached(monkeypatch, clock):
    """The team list is built once into a frame."""
    get_teams = MagicMock(return_value=[{"id": 10, "abbreviation": "BOS"}])
    monkeypatch.setattr(w.static_teams, "get_teams", get_teams)
    api = NBAApiWrapper()
    df = api.get_all_teams()
    assert df["abbreviation"].tolist() == ["BOS"]
    assert api.get_all_teams() is df
    get_teams.assert_called_once_with()


def test_get_current_season_players(monkeypatch):
    """The live player list is requested for the season and shaped by current_players_frame."""
    raw = {
        "resultSets": [
            {
                "headers": ["PERSON_ID", "DISPLAY_FIRST_LAST", "TEAM_ABBREVIATION"],
                "rowSet": [[7, "Rookie One", "SAS"]],
            }
        ]
    }
    cls = MagicMock()
    cls.return_value.get_dict.return_value = raw
    mod = types.ModuleType("nba_api.stats.endpoints.commonallplayers")
    mod.CommonAllPlayers = cls
    monkeypatch.setitem(sys.modules, "nba_api.stats.endpoints.commonallplayers", mod)
    df = NBAApiWrapper().get_current_season_players("2026-27")
    cls.assert_called_once_with(
        is_only_current_season=1, league_id="00", season="2026-27", timeout=60
    )
    assert df.to_dict("records") == [{"id": 7, "full_name": "Rookie One", "team_abbrev": "SAS"}]


# ---------------------------------------------------------------------------
# endpoint-backed getters
# ---------------------------------------------------------------------------
@pytest.fixture
def fixed_season(monkeypatch):
    """The default season label pinned."""
    monkeypatch.setattr(w, "_current_nba_season", lambda: "2026-27")


def test_player_season_stats_arguments_and_cache(monkeypatch, clock, fixed_season):
    """Season defaults to the current one, arguments are forwarded, result is cached."""
    df = pd.DataFrame({"USG_PCT": [0.3]})
    ep = _endpoint_class("LeagueDashPlayerStats", [df])
    monkeypatch.setattr(w, "LeagueDashPlayerStats", ep)
    api = NBAApiWrapper()
    assert api.get_player_season_stats() is df
    assert api.get_player_season_stats() is df
    assert ep.calls == [
        {
            "season": "2026-27",
            "per_mode_detailed": "PerGame",
            "measure_type_detailed_defense": "Advanced",
            "season_type_all_star": "Regular Season",
        }
    ]
    api.get_player_season_stats(season="2024-25", measure="Base")
    assert ep.calls[1]["season"] == "2024-25"
    assert ep.calls[1]["measure_type_detailed_defense"] == "Base"


def test_player_game_logs_arguments_and_cache_key(monkeypatch, clock, fixed_season):
    """The cache key holds player, season and season type."""
    df = pd.DataFrame({"PTS": [20]})
    ep = _endpoint_class("PlayerGameLog", [df])
    monkeypatch.setattr(w, "PlayerGameLog", ep)
    api = NBAApiWrapper()
    assert api.get_player_game_logs(1628369) is df
    assert ep.calls == [
        {"player_id": 1628369, "season": "2026-27", "season_type_all_star": "Regular Season"}
    ]
    assert "player_game_logs_1628369_2026-27_Regular Season" in api.cache
    api.get_player_game_logs(1628369, season="2025-26", season_type="Playoffs")
    assert ep.calls[1]["season_type_all_star"] == "Playoffs"
    assert len(ep.calls) == 2


def test_player_info_returns_first_row_as_dict(monkeypatch, clock):
    """The profile is the first row as a dict and is cached."""
    df = pd.DataFrame([{"DISPLAY_FIRST_LAST": "Jayson Tatum", "HEIGHT": "6-8"}])
    ep = _endpoint_class("CommonPlayerInfo", [df])
    monkeypatch.setattr(w, "CommonPlayerInfo", ep)
    api = NBAApiWrapper()
    info = api.get_player_info(5)
    assert info == {"DISPLAY_FIRST_LAST": "Jayson Tatum", "HEIGHT": "6-8"}
    assert api.get_player_info(5) is info
    assert ep.calls == [{"player_id": 5}]


def test_player_info_empty_result_is_empty_dict_and_not_cached(monkeypatch, clock):
    """No rows gives an empty dict and nothing is cached, so the next call asks again."""
    ep = _endpoint_class("CommonPlayerInfo", [pd.DataFrame()])
    monkeypatch.setattr(w, "CommonPlayerInfo", ep)
    api = NBAApiWrapper()
    assert api.get_player_info(5) == {}
    assert api.get_player_info(5) == {}
    assert len(ep.calls) == 2
    assert api.cache == {}


def test_team_game_logs_arguments(monkeypatch, clock, fixed_season):
    """Team id, season and season type reach the endpoint."""
    df = pd.DataFrame({"W": [1]})
    ep = _endpoint_class("TeamGameLog", [df])
    monkeypatch.setattr(w, "TeamGameLog", ep)
    api = NBAApiWrapper()
    assert api.get_team_game_logs(1610612738) is df
    assert ep.calls == [
        {"team_id": 1610612738, "season": "2026-27", "season_type_all_star": "Regular Season"}
    ]
    assert api.get_team_game_logs(1610612738) is df
    assert len(ep.calls) == 1


def test_season_games_arguments(monkeypatch, clock, fixed_season, caplog):
    """The league finder is asked for the season, type and the NBA league id."""
    df = pd.DataFrame({"GAME_ID": ["a", "b", "c"]})
    ep = _endpoint_class("LeagueGameFinder", [df])
    monkeypatch.setattr(w, "LeagueGameFinder", ep)
    api = NBAApiWrapper()
    with caplog.at_level("INFO"):
        assert api.get_season_games(season_type="Playoffs") is df
    assert ep.calls == [
        {
            "season_nullable": "2026-27",
            "season_type_nullable": "Playoffs",
            "league_id_nullable": "00",
        }
    ]
    assert "Retrieved 3 game records" in caplog.text


def test_getter_propagates_error_after_retries(monkeypatch, clock):
    """A persistent failure reaches the caller and caches nothing."""

    class Broken:
        __name__ = "Broken"

        def __init__(self, **kwargs):
            raise requests.ConnectionError("down")

    monkeypatch.setattr(w, "PlayerGameLog", Broken)
    api = NBAApiWrapper()
    with pytest.raises(requests.ConnectionError):
        api.get_player_game_logs(1, season="2025-26")
    assert api.cache == {}


# ---------------------------------------------------------------------------
# get_box_score
# ---------------------------------------------------------------------------
def _box_score_class(players, teams, calls):
    """A box score endpoint class exposing the two result sets by name."""

    class BoxScore:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.player_stats = types.SimpleNamespace(get_data_frame=lambda: players)
            self.team_stats = types.SimpleNamespace(get_data_frame=lambda: teams)

    return BoxScore


def test_box_score_reads_player_and_team_sets_by_name(monkeypatch, clock):
    """Player and team stats come from their named result sets and the result is cached."""
    players, teams = pd.DataFrame({"p": [1]}), pd.DataFrame({"t": [2]})
    calls = []
    monkeypatch.setattr(w, "BoxScoreTraditionalV2", _box_score_class(players, teams, calls))
    api = NBAApiWrapper()
    result = api.get_box_score("0022301186")
    assert set(result) == {"player_stats", "team_stats"}
    assert result["player_stats"] is players and result["team_stats"] is teams
    assert api.get_box_score("0022301186") is result
    assert calls == [{"game_id": "0022301186"}]
    assert "box_score_0022301186" in api.cache


def test_box_score_retries_a_failing_read(monkeypatch, clock):
    """A transport failure while reading a result set is retried and then succeeds."""
    players, teams = pd.DataFrame({"p": [1]}), pd.DataFrame({"t": [2]})
    calls = []

    class Flaky:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            attempt = len(calls)

            def players_frame():
                if attempt == 1:
                    raise ConnectionResetError("reset")
                return players

            self.player_stats = types.SimpleNamespace(get_data_frame=players_frame)
            self.team_stats = types.SimpleNamespace(get_data_frame=lambda: teams)

    monkeypatch.setattr(w, "BoxScoreTraditionalV2", Flaky)
    result = NBAApiWrapper().get_box_score("g")
    assert result["player_stats"] is players
    assert len(calls) == 2


def test_box_score_failure_is_raised_and_not_cached(monkeypatch, clock):
    """After the retries a failure reaches the caller; no empty frames are made up."""
    calls = []

    class Broken:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            raise OSError("down")

    monkeypatch.setattr(w, "BoxScoreTraditionalV2", Broken)
    api = NBAApiWrapper()
    with pytest.raises(OSError, match="down"):
        api.get_box_score("g")
    assert len(calls) == 3
    assert api.cache == {}


# ---------------------------------------------------------------------------
# helpers and entry point
# ---------------------------------------------------------------------------
def test_current_season_helper_delegates(monkeypatch):
    """The late-imported season helper returns the season module's label."""
    import nba.utils.season as season

    monkeypatch.setattr(season, "current_nba_season", lambda: "2030-31")
    assert w._current_nba_season() == "2030-31"


def test_convenience_wrappers_set_their_rate():
    """Player wrapper allows 20 calls a minute and the game wrapper 15."""
    assert w.get_players_wrapper().requests_per_minute == 20
    assert w.get_games_wrapper("2025-26").requests_per_minute == 15


def test_script_entry_point_prints_summary(monkeypatch, capsys):
    """Run as a script, the demo prints player, team and game counts and cache stats."""
    from nba_api.stats.endpoints import leaguegamefinder

    import nba.utils.season as season

    frame = pd.DataFrame({"GAME_ID": ["a", "b"]})
    monkeypatch.setattr(leaguegamefinder, "LeagueGameFinder", _endpoint_class("F", [frame]))
    monkeypatch.setattr(season, "current_nba_season", lambda: "2026-27")
    monkeypatch.setattr(sys, "argv", ["nba_api_wrapper.py"])
    runpy.run_path(w.__file__, run_name="__main__")
    out = capsys.readouterr().out
    assert "Fetching games for 2026-27" in out
    assert "Found 2 game records" in out
    assert "'cache_ttl_seconds': 3600" in out
    assert "NBA API Wrapper test complete!" in out
