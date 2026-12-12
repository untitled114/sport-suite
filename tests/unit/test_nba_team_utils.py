"""NBA team abbreviations: variants map to the official three-letter code, names resolve."""

import pytest

from nba.utils import team_utils as t


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("GS", "GSW"),
        ("gs", "GSW"),
        ("NO", "NOP"),
        ("NOR", "NOP"),
        ("SA", "SAS"),
        ("WSH", "WAS"),
        ("NY", "NYK"),
        ("UTAH", "UTA"),
        ("UTH", "UTA"),
        ("PHO", "PHX"),
        ("BRK", "BKN"),
        ("  lal  ", "LAL"),
        ("GOLDEN STATE", "GSW"),
        ("Brooklyn", "BKN"),
        ("LAL", "LAL"),
        ("XYZ", "XYZ"),
    ],
)
def test_normalize_team_abbrev(raw, expected):
    """Known variants map to the official code; other codes pass through upper-cased."""
    assert t.normalize_team_abbrev(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_normalize_team_abbrev_empty_is_none(raw):
    """Missing, empty and blank values give None."""
    assert t.normalize_team_abbrev(raw) is None


@pytest.mark.parametrize(
    "raw, expected",
    [("GSW", True), ("gsw", True), (" lal ", True), ("GS", False), ("LAKERS", False),
     ("", False), (None, False)],
)  # fmt: skip
def test_validate_team_abbrev(raw, expected):
    """Only canonical codes validate, ignoring case and surrounding spaces."""
    assert t.validate_team_abbrev(raw) is expected


def test_valid_set_has_thirty_teams_and_every_mapping_lands_in_it():
    """There are 30 teams, and every non-empty normalization target is a valid code."""
    assert len(t.get_all_valid_teams()) == 30
    targets = {v for v in t.TEAM_NORMALIZATION_MAP.values() if v is not None}
    assert targets <= t.VALID_NBA_TEAMS
    assert set(t.TEAM_NAME_TO_ABBREV.values()) == t.VALID_NBA_TEAMS


def test_get_all_valid_teams_returns_a_copy():
    """Changing the returned set does not change the module's set."""
    teams = t.get_all_valid_teams()
    teams.add("ZZZ")
    assert "ZZZ" not in t.VALID_NBA_TEAMS


def test_get_team_mapping_returns_a_copy():
    """Changing the returned mapping does not change the module's mapping."""
    mapping = t.get_team_mapping()
    assert mapping["GS"] == "GSW" and mapping[""] is None
    mapping["GS"] = "ZZZ"
    assert t.TEAM_NORMALIZATION_MAP["GS"] == "GSW"


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Boston Celtics", "BOS"),
        ("Celtics", "BOS"),
        ("boston", "BOS"),
        ("  Boston  ", "BOS"),
        ("BOS", "BOS"),
        ("bos", "BOS"),
        ("GS", "GSW"),
        ("NY", "NYK"),
        ("PHO", "PHX"),
        ("UTAH", "UTA"),
        ("Cavs", "CLE"),
        ("Sixers", "PHI"),
        ("76ers", "PHI"),
        ("LA Clippers", "LAC"),
        ("Los Angeles Lakers", "LAL"),
        ("Golden State Warriors", "GSW"),
        ("Portland Trail Blazers", "POR"),
        ("Oklahoma City Thunder", "OKC"),
        ("The Miami Heat Franchise", "MIA"),
    ],
)
def test_team_name_to_abbrev(name, expected):
    """Full names, nicknames, cities, codes and variants all resolve to the official code."""
    assert t.team_name_to_abbrev(name) == expected


@pytest.mark.parametrize("name", [None, "", "Unknown Team", "   "])
def test_team_name_to_abbrev_unrecognised_is_none(name):
    """Empty and unrecognised names give None."""
    assert t.team_name_to_abbrev(name) is None
