"""Player names resolve to one NBA player id, using the profile table and the log seasons.

A name shared by two profiles resolves to the current one, else the one with game logs in the
season of the date given, else to nothing (with one log message per name).
"""

import logging
import re
from datetime import date
from unittest.mock import MagicMock

import pytest

from nba.utils.player_lookup import PlayerLookup, Profile


def name_key(text):
    """A small stand-in for the database's name key: lower case, no punctuation, no suffix."""
    text = re.sub(r"[^a-z ]", "", text.lower())
    text = re.sub(r" (jr|sr|ii|iii|iv)$", "", text)
    return text.replace(" ", "")


class FakeCursor:
    def __init__(self, profiles, logs, executed):
        self.profiles, self.logs, self.executed = profiles, logs, executed
        self._last = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        self._last = (sql, params)

    def fetchall(self):
        sql, params = self._last
        if "unnest" in sql:
            return [(n, name_key(n)) for n in params[0]]
        if "player_profile" in sql:
            return [(pid, name, name_key(name), cur) for pid, name, cur in self.profiles]
        return self.logs


def make_conn(profiles, logs=()):
    executed = []
    conn = MagicMock()
    conn.cursor.side_effect = lambda: FakeCursor(profiles, list(logs), executed)
    conn.executed = executed
    return conn


PROFILES = [
    (1, "Nikola Jokic", False),
    (2, "Jabari Smith Jr.", True),
    (3, "Gary Trent", False),
    (4, "Gary Trent Jr.", True),
    (5, "Brandon Williams", False),
    (6, "Brandon Williams", False),
    (7, "Dennis Smith", True),
    (8, "Dennis Smith", True),
]
# player_id, season (end year), latest game date
LOGS = [
    (5, 2024, date(2024, 4, 14)),
    (5, 2025, date(2025, 4, 10)),
    (6, 2025, date(2025, 4, 12)),
    (6, 2026, date(2026, 3, 1)),
    (7, 2026, date(2026, 3, 2)),
    (8, 2026, date(2026, 2, 20)),
    (1, 2026, date(2026, 3, 3)),
]


@pytest.fixture
def lookup():
    return PlayerLookup(make_conn(PROFILES, LOGS))


def test_load_reads_profiles_and_log_seasons(lookup):
    """Construction loads every profile once and records each player's seasons and latest log."""
    assert lookup.conn.executed[0][0].count("players.name_key") == 1
    assert len(lookup.conn.executed) == 2
    assert lookup.latest_log[5] == date(2025, 4, 10)
    assert lookup.latest_log[6] == date(2026, 3, 1)
    assert lookup._seasons[5] == {2024, 2025}


def test_latest_log_keeps_the_newest_date_across_seasons():
    """The latest log is the maximum over the player's seasons, whatever the row order."""
    logs = [(1, 2026, date(2026, 3, 3)), (1, 2025, date(2025, 4, 1)), (1, 2027, date(2027, 1, 5))]
    lk = PlayerLookup(make_conn(PROFILES, logs))
    assert lk.latest_log[1] == date(2027, 1, 5)


def test_profile_is_immutable():
    """A profile record cannot be changed after it is made."""
    p = Profile(1, "A B", True)
    with pytest.raises(AttributeError):
        p.player_id = 2


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Nikola Jokic", 1),
        ("NIKOLA JOKIC", 1),
        ("Jabari Smith", 2),
        ("Jabari Smith Jr.", 2),
    ],
)
def test_single_profile_resolves_directly(lookup, name, expected):
    """A name with exactly one profile resolves to it."""
    assert lookup.resolve(name) == expected


def test_shared_key_prefers_the_current_profile(lookup):
    """Gary Trent and Gary Trent Jr. share a key; the profile with a team set wins."""
    assert lookup.resolve("Gary Trent") == 4
    assert lookup.resolve("Gary Trent Jr.") == 4


@pytest.mark.parametrize(
    "on_date, expected",
    [
        (date(2024, 1, 15), 5),
        ("2026-01-15", 6),
        ("2025-10-01", 6),
    ],
)
def test_shared_key_uses_the_season_of_the_date(lookup, on_date, expected):
    """With no current profile, the one with logs in the date's season is chosen."""
    assert lookup.resolve("Brandon Williams", on_date) == expected


def test_shared_key_with_no_date_is_unresolved(lookup, caplog):
    """Without a date a shared name cannot be separated and resolves to None."""
    with caplog.at_level(logging.WARNING):
        assert lookup.resolve("Brandon Williams") is None
    assert "matches profiles [5, 6]" in caplog.text
    assert "'Brandon Williams'" in caplog.text


def test_two_current_profiles_in_one_season_are_unresolved(lookup, caplog):
    """When both current profiles played that season the name resolves to None."""
    with caplog.at_level(logging.WARNING):
        assert lookup.resolve("Dennis Smith", date(2026, 2, 1)) is None
    assert "matches profiles [7, 8]" in caplog.text


def test_no_profile_in_the_season_is_unresolved(lookup):
    """A date in a season where neither profile has logs resolves to None."""
    assert lookup.resolve("Brandon Williams", date(2031, 1, 1)) is None


def test_unknown_name_is_logged_once(lookup, caplog):
    """An unknown name resolves to None and is warned about a single time."""
    with caplog.at_level(logging.WARNING):
        assert lookup.resolve("Nobody Here") is None
        assert lookup.resolve("Nobody Here") is None
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["player_lookup: no profile for 'Nobody Here' (key 'nobodyhere')"]


@pytest.mark.parametrize("name", ["", None])
def test_empty_name_resolves_to_none_without_a_query(name):
    """An empty or missing name returns None and does not touch the database."""
    conn = make_conn(PROFILES, LOGS)
    lk = PlayerLookup(conn)
    before = len(conn.executed)
    assert lk.resolve(name) is None
    assert len(conn.executed) == before


def test_prefetch_asks_for_each_new_name_once_sorted(lookup):
    """Prefetch sends the distinct, unseen, non-empty names in one sorted query."""
    lookup.prefetch(["Zed Name", "Abe Name", "Abe Name", "", None])
    sql, params = lookup.conn.executed[-1]
    assert "players.name_key(n)" in sql
    assert params == (["Abe Name", "Zed Name"],)
    assert lookup._keys == {"Abe Name": "abename", "Zed Name": "zedname"}


def test_prefetch_skips_names_already_cached(lookup):
    """A second prefetch of the same names runs no query."""
    lookup.prefetch(["Abe Name"])
    count = len(lookup.conn.executed)
    lookup.prefetch(["Abe Name"])
    lookup.prefetch([])
    assert len(lookup.conn.executed) == count


def test_key_is_cached_after_the_first_call(lookup):
    """key() queries once per name and then answers from memory."""
    assert lookup.key("Abe Name") == "abename"
    count = len(lookup.conn.executed)
    assert lookup.key("Abe Name") == "abename"
    assert len(lookup.conn.executed) == count
