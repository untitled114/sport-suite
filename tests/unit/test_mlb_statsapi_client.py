"""
Unit tests for mlb.scripts.utilities.statsapi_wrapper.

HTTP is replaced by a mocked session and time.sleep is patched; payloads are small
hand-written shapes of the MLB Stats API responses.
"""

import runpy
from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import requests

import mlb.scripts.utilities.statsapi_wrapper as mod
from mlb.scripts.utilities.statsapi_wrapper import StatsAPIWrapper, get_current_season


def _resp(payload):
    r = MagicMock()
    r.json.return_value = payload
    return r


@pytest.fixture
def api():
    with patch.object(mod.time, "sleep"):
        client = StatsAPIWrapper(requests_per_minute=0)
        client.session = MagicMock()
        yield client


def _get_args(client):
    args, kwargs = client.session.get.call_args
    return args[0], kwargs


# ---------------------------------------------------------------------------
# construction and rate limiting
# ---------------------------------------------------------------------------
def test_init_strips_trailing_slash_and_computes_delay():
    client = StatsAPIWrapper(requests_per_minute=30, base_url="http://example.test/api/")
    assert client.base_url == "http://example.test/api"
    assert client.min_delay == 2.0


def test_init_zero_rate_means_no_delay():
    assert StatsAPIWrapper(requests_per_minute=0).min_delay == 0.0


def test_session_headers_ask_for_gzip_without_brotli():
    client = StatsAPIWrapper()
    assert client.session.headers["Accept-Encoding"] == "gzip, deflate"
    assert client.session.headers["Accept"] == "application/json"


def test_rate_limit_noop_when_unlimited():
    client = StatsAPIWrapper(requests_per_minute=0)
    with patch.object(mod.time, "sleep") as sleep:
        client._rate_limit()
    sleep.assert_not_called()
    assert client.last_request_time == 0.0


def test_rate_limit_sleeps_for_remaining_delay():
    client = StatsAPIWrapper(requests_per_minute=60)
    client.last_request_time = 100.0
    with (
        patch.object(mod.time, "time", side_effect=[100.25, 101.0]),
        patch.object(mod.time, "sleep") as sleep,
    ):
        client._rate_limit()
    sleep.assert_called_once_with(pytest.approx(0.75))
    assert client.last_request_time == 101.0


def test_rate_limit_does_not_sleep_when_enough_time_passed():
    client = StatsAPIWrapper(requests_per_minute=60)
    client.last_request_time = 100.0
    with (
        patch.object(mod.time, "time", side_effect=[200.0, 200.0]),
        patch.object(mod.time, "sleep") as sleep,
    ):
        client._rate_limit()
    sleep.assert_not_called()


# ---------------------------------------------------------------------------
# _get retries
# ---------------------------------------------------------------------------
def test_get_builds_url_and_passes_params_and_timeout(api):
    api.session.get.return_value = _resp({"ok": 1})
    assert api._get("/teams", params={"sportId": 1}) == {"ok": 1}
    url, kwargs = _get_args(api)
    assert url == f"{mod.BASE_URL}/teams"
    assert kwargs == {"params": {"sportId": 1}, "timeout": 30}


def test_get_waits_exponentially_after_each_failed_attempt(api):
    api.session.get.side_effect = requests.ConnectionError("down")
    with patch.object(mod.time, "sleep") as sleep:
        with pytest.raises(requests.ConnectionError):
            api._get("/teams", max_retries=4)
    assert [c[0][0] for c in sleep.call_args_list] == [1, 2, 4]
    assert api.session.get.call_count == 4


def test_get_retries_on_invalid_json(api):
    bad = MagicMock()
    bad.json.side_effect = ValueError("not json")
    api.session.get.side_effect = [bad, _resp({"teams": []})]
    assert api._get("/teams") == {"teams": []}
    assert api.session.get.call_count == 2


def test_get_retries_on_http_error_status(api):
    failing = _resp({})
    failing.raise_for_status.side_effect = requests.HTTPError("503")
    api.session.get.side_effect = [failing, _resp({"x": 1})]
    assert api._get("/x") == {"x": 1}


def test_get_single_attempt_raises_without_sleeping(api):
    api.session.get.side_effect = requests.Timeout("slow")
    with patch.object(mod.time, "sleep") as sleep:
        with pytest.raises(requests.Timeout):
            api._get("/x", max_retries=1)
    sleep.assert_not_called()


def test_get_with_zero_retries_raises_runtime_error(api):
    with pytest.raises(RuntimeError, match="GET /x failed"):
        api._get("/x", max_retries=0)
    api.session.get.assert_not_called()


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------
def test_get_teams_uses_sport_id(api):
    api.session.get.return_value = _resp({"teams": [{"id": 1}]})
    assert api.get_teams(sport_id=11) == [{"id": 1}]
    assert _get_args(api)[1]["params"] == {"sportId": 11}


def test_get_teams_missing_key_is_empty(api):
    api.session.get.return_value = _resp({})
    assert api.get_teams() == []


def test_team_id_map_skips_teams_without_id_and_missing_abbreviation(api):
    api.session.get.return_value = _resp(
        {"teams": [{"id": 111, "abbreviation": "BOS"}, {"abbreviation": "XXX"}, {"id": 5}]}
    )
    assert api.get_team_id_map() == {111: "BOS", 5: None}


def test_get_roster_path_and_type(api):
    api.session.get.return_value = _resp({"roster": [{"person": {"id": 9}}]})
    assert api.get_roster(111, roster_type="40Man") == [{"person": {"id": 9}}]
    url, kwargs = _get_args(api)
    assert url.endswith("/teams/111/roster")
    assert kwargs["params"] == {"rosterType": "40Man"}


def test_get_roster_defaults_to_active_and_empty(api):
    api.session.get.return_value = _resp({})
    assert api.get_roster(111) == []
    assert _get_args(api)[1]["params"] == {"rosterType": "active"}


def test_get_schedule_flattens_dates_and_sends_hydrate(api):
    api.session.get.return_value = _resp(
        {"dates": [{"games": [{"gamePk": 1}, {"gamePk": 2}]}, {"games": [{"gamePk": 3}]}, {}]}
    )
    games = api.get_schedule("2024-07-01")
    assert [g["gamePk"] for g in games] == [1, 2, 3]
    assert _get_args(api)[1]["params"] == {
        "sportId": 1,
        "date": "2024-07-01",
        "hydrate": "probablePitcher,team,venue",
    }


def test_get_schedule_without_dates_is_empty(api):
    api.session.get.return_value = _resp({})
    assert api.get_schedule("2024-07-01") == []


def test_get_people_joins_ids_in_one_request(api):
    api.session.get.return_value = _resp({"people": [{"id": 1}, {"id": 2}]})
    assert api.get_people([1, 2, 3]) == [{"id": 1}, {"id": 2}]
    assert _get_args(api)[1]["params"] == {"personIds": "1,2,3"}
    assert api.session.get.call_count == 1


def test_get_people_empty_list_makes_no_request(api):
    assert api.get_people([]) == []
    api.session.get.assert_not_called()


def test_get_boxscore_path(api):
    api.session.get.return_value = _resp({"teams": {}})
    assert api.get_boxscore(744914) == {"teams": {}}
    assert _get_args(api)[0].endswith("/game/744914/boxscore")


@pytest.mark.parametrize("group", ["hitting", "pitching"])
def test_get_player_game_log_returns_first_group_splits(api, group):
    api.session.get.return_value = _resp({"stats": [{"splits": [{"date": "2024-07-01"}]}]})
    assert api.get_player_game_log(684320, group, 2024) == [{"date": "2024-07-01"}]
    url, kwargs = _get_args(api)
    assert url.endswith("/people/684320/stats")
    assert kwargs["params"] == {"stats": "gameLog", "group": group, "season": 2024}


def test_get_player_game_log_null_splits_is_empty(api):
    api.session.get.return_value = _resp({"stats": [{"splits": None}]})
    assert api.get_player_game_log(1, "hitting", 2024) == []


def test_get_player_game_log_no_stats_is_empty(api):
    api.session.get.return_value = _resp({"stats": []})
    assert api.get_player_game_log(1, "hitting", 2024) == []


def test_get_player_game_log_rejects_unknown_group_before_request(api):
    with pytest.raises(ValueError, match="group must be"):
        api.get_player_game_log(1, "fielding", 2024)
    api.session.get.assert_not_called()


# ---------------------------------------------------------------------------
# get_current_season and the module smoke run
# ---------------------------------------------------------------------------
def test_current_season_uses_given_year():
    assert get_current_season(datetime(2025, 12, 31, tzinfo=ZoneInfo("America/New_York"))) == 2025


def test_current_season_default_is_this_year_in_eastern_time():
    assert get_current_season() == datetime.now(ZoneInfo("America/New_York")).year


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_module_smoke_run_prints_team_and_game_counts(capsys):
    payloads = [
        _resp({"teams": [{"id": 1}, {"id": 2}]}),
        _resp({"dates": [{"games": [{"gamePk": 1}]}]}),
    ]
    with (
        patch.object(requests.Session, "get", side_effect=payloads),
        patch("time.sleep"),
    ):
        runpy.run_module("mlb.scripts.utilities.statsapi_wrapper", run_name="__main__")
    out = capsys.readouterr().out
    assert "Found 2 teams" in out
    assert "1 games on" in out
    assert "smoke test complete" in out
