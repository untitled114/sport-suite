"""MLB team abbreviations: alternate feed codes map to the canonical code and validate."""

import pytest

from mlb.utils import team_abbrev as ta


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("CHW", "CWS"),
        ("KC", "KCR"),
        ("KAN", "KCR"),
        ("SD", "SDP"),
        ("SF", "SFG"),
        ("SFO", "SFG"),
        ("TB", "TBR"),
        ("TAM", "TBR"),
        ("WSH", "WSN"),
        ("WAS", "WSN"),
        ("WSP", "WSN"),
        ("AZ", "ARI"),
        ("LA", "LAD"),
        ("NY", "NYY"),
        ("OAK", "ATH"),
        ("chw", "CWS"),
        ("  sd  ", "SDP"),
        ("NYY", "NYY"),
        ("CHC", "CHC"),
        ("zzz", "ZZZ"),
    ],
)
def test_normalize_team_abbrev(raw, expected):
    """Alternate codes map to the canonical code; unknown codes are only upper-cased."""
    assert ta.normalize_team_abbrev(raw) == expected


@pytest.mark.parametrize("raw", ["", None])
def test_normalize_empty_gives_empty_string(raw):
    """Empty or missing input gives an empty string."""
    assert ta.normalize_team_abbrev(raw) == ""


def test_thirty_canonical_teams():
    """The canonical set has 30 teams."""
    assert len(ta.VALID_TEAMS) == 30


def test_every_mapping_target_is_a_valid_team():
    """No alternate code maps to a code outside the canonical set."""
    assert set(ta.TEAM_NORMALIZATION_MAP.values()) <= ta.VALID_TEAMS


@pytest.mark.parametrize(
    "raw, expected",
    [("NYY", True), ("oak", True), ("CHW", True), ("WSH", True), ("XYZ", False),
     ("", False), (None, False)],
)  # fmt: skip
def test_validate_team_abbrev(raw, expected):
    """A code is valid when it normalises to a canonical team."""
    assert ta.validate_team_abbrev(raw) is expected
