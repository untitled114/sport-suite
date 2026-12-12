"""The NBA name normalizer turns feed spellings into one canonical name and resolves ids.

Covers the pure name rules (accents, suffixes, initials, mixed-case surnames, nicknames), the
mapping built from the players table, the on-disk cache and the module-level helpers.
"""

import os
import pickle
import runpy
import time
from unittest.mock import MagicMock, mock_open

import pytest

import nba.utils.name_normalizer as nn
from nba.utils.name_normalizer import NameNormalizer

ROWS = [
    ("Nikola Jokić", 203999, 700),
    ("Gary Trent Jr.", 1629018, 300),
    ("Gary Trent", 9999, 20),
    ("P.J. Washington Jr.", 1629023, 400),
    ("Brandon Williams", 1585, 5),
    ("Brandon Williams", 1630314, 90),
]


def _connection(rows):
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


@pytest.fixture
def make(monkeypatch, tmp_path):
    """Build a normalizer from fake database rows, with the cache file in a temp folder."""
    monkeypatch.setattr(NameNormalizer, "CACHE_FILE", tmp_path / "cache.pkl")
    monkeypatch.setattr(NameNormalizer, "_get_db_config", staticmethod(lambda: {"host": "h"}))

    def factory(rows=ROWS, use_cache=False):
        conn, cursor = _connection(rows)
        connect = MagicMock(return_value=conn)
        monkeypatch.setattr(nn.psycopg2, "connect", connect)
        normalizer = NameNormalizer(use_cache=use_cache)
        normalizer.test_conn, normalizer.test_cursor, normalizer.test_connect = (
            conn,
            cursor,
            connect,
        )
        return normalizer

    return factory


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Nikola Jokić", "Nikola Jokic"),
        ("nikola jokic", "Nikola Jokic"),
        ("  Luka   Dončić  ", "Luka Doncic"),
        ("Kristaps Porziņģis", "Kristaps Porzingis"),
        ("P.J. Washington Jr.", "PJ Washington"),
        ("pj washington", "PJ Washington"),
        ("tj mcconnell", "TJ McConnell"),
        ("aj green", "AJ Green"),
        ("OG Anunoby", "OG Anunoby"),
        ("Russell Westbrook III", "Russell Westbrook"),
        ("Gary Trent Jr", "Gary Trent"),
        ("Larry Nance Sr.", "Larry Nance"),
        ("Wendell Carter II", "Wendell Carter"),
        ("Marvin Bagley IV", "Marvin Bagley"),
        ("Example Player V", "Example Player"),
        ("lebron james", "LeBron James"),
        ("demar derozan", "DeMar DeRozan"),
        ("lamelo ball", "LaMelo Ball"),
        ("zach lavine", "Zach LaVine"),
        ("jalen mcdaniels", "Jalen McDaniels"),
        ("kris dunn mccollum", "Kris Dunn McCollum"),
        ("Royce Oneale", "Royce O'Neale"),
        ("dayron sharpe", "Day'Ron Sharpe"),
        ("Nicolas Claxton", "Nic Claxton"),
        ("Carlton Carrington", "Bub Carrington"),
        ("Moritz Wagner", "Moe Wagner"),
        ("Mohamed Bamba", "Mo Bamba"),
        ("Luguentz Dort", "Lu Dort"),
        ("Sviatoslav Mykhailiuk", "Svi Mykhailiuk"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_name_exact_results(raw, expected):
    """Each spelling normalises to the exact canonical name."""
    assert NameNormalizer.normalize_name(raw) == expected


def test_only_one_suffix_is_removed():
    """A name ending in two suffix-like words loses only the first matching one."""
    assert NameNormalizer.normalize_name("Foo Bar Jr Iii") == "Foo Bar Jr"


def test_module_level_normalize_matches_static_method():
    """The convenience function gives the same answer as the static method."""
    assert nn.normalize_name("Nikola Jokić") == "Nikola Jokic"


def test_build_picks_the_profile_with_most_games(make):
    """When two profiles share a normalized name, the one with most game logs is canonical."""
    n = make()
    info = n.get_player_info("Gary Trent Jr.")
    assert info["player_id"] == 1629018
    assert info["game_count"] == 300
    assert info["has_duplicates"] is True
    assert info["original_names"] == ["Gary Trent Jr.", "Gary Trent"]
    assert info["all_player_ids"] == [1629018, 9999]


def test_build_same_spelling_twice_is_a_duplicate(make):
    """Two profiles with one spelling resolve to the larger one and are flagged."""
    n = make()
    assert n.get_canonical_player_id("Brandon Williams") == 1630314
    assert n.has_duplicates("Brandon Williams") is True


def test_build_single_profile_has_no_duplicates(make):
    """A name held by one profile is not flagged as a duplicate."""
    n = make()
    assert n.has_duplicates("Nikola Jokić") is False
    assert n.get_all_variations("Nikola Jokic") == ["Nikola Jokić"]


def test_reverse_mapping_points_original_names_to_normalized(make):
    """Every original spelling maps to its normalized name."""
    n = make()
    assert n.reverse_mapping["P.J. Washington Jr."] == "PJ Washington"
    assert n.reverse_mapping["Gary Trent"] == "Gary Trent"


def test_lookup_accepts_any_spelling(make):
    """A lookup normalises its input first, so accents, case and suffixes do not matter."""
    n = make()
    assert n.get_canonical_player_id("NIKOLA JOKIC") == 203999
    assert n.get_canonical_player_id("pj washington") == 1629023


def test_unknown_name_returns_empty_results(make):
    """A name that is not in the mapping gives None, False and an empty list."""
    n = make()
    assert n.get_canonical_player_id("Nobody Here") is None
    assert n.get_player_info("Nobody Here") is None
    assert n.has_duplicates("Nobody Here") is False
    assert n.get_all_variations("Nobody Here") == []


def test_build_closes_cursor_and_connection(make):
    """The database cursor and connection are closed after the build."""
    n = make()
    n.test_cursor.close.assert_called_once()
    n.test_conn.close.assert_called_once()
    n.test_connect.assert_called_once_with(host="h")


def test_build_closes_connection_when_query_fails(make, monkeypatch):
    """A failing query still closes the cursor and connection and propagates the error."""
    conn, cursor = _connection([])
    cursor.execute.side_effect = RuntimeError("query failed")
    monkeypatch.setattr(nn.psycopg2, "connect", MagicMock(return_value=conn))
    monkeypatch.setattr(NameNormalizer, "_get_db_config", staticmethod(lambda: {}))
    with pytest.raises(RuntimeError):
        NameNormalizer(use_cache=False)
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_build_runs_the_named_query(make):
    """The build executes the players-with-game-counts query once."""
    n = make()
    sql = n.test_cursor.execute.call_args[0][0]
    assert "player_id" in sql
    n.test_cursor.execute.assert_called_once()


def test_empty_database_gives_empty_mapping(make):
    """No rows in the table gives an empty mapping."""
    n = make(rows=[])
    assert n.mapping == {}
    assert n.reverse_mapping == {}


def test_real_db_config_uses_the_players_schema(monkeypatch):
    """The default config targets the players schema through the search path."""
    config = NameNormalizer._get_db_config()
    assert config["options"] == "-c search_path=players,public"


def test_cache_is_written_and_reused(make, tmp_path):
    """A first build saves the cache and a second normalizer loads it without the database."""
    first = make(use_cache=True)
    assert (tmp_path / "cache.pkl").exists()
    second = make(use_cache=True)
    second.test_connect.assert_not_called()
    assert second.get_canonical_player_id("Nikola Jokic") == 203999
    assert second.mapping == first.mapping


def test_cache_content_has_both_mappings(make, tmp_path):
    """The cache file holds the mapping, the reverse mapping and a timestamp."""
    make(use_cache=True)
    with open(tmp_path / "cache.pkl", "rb") as f:
        data = pickle.load(f)
    assert set(data) == {"mapping", "reverse_mapping", "created_at"}
    assert data["reverse_mapping"]["Nikola Jokić"] == "Nikola Jokic"


def test_stale_cache_is_rebuilt(make, tmp_path):
    """A cache older than the maximum age is ignored and the database is read again."""
    make(use_cache=True)
    old = time.time() - 48 * 3600
    os.utime(tmp_path / "cache.pkl", (old, old))
    again = make(use_cache=True)
    again.test_connect.assert_called_once()


def test_cache_missing_keys_is_rebuilt(make, tmp_path, capsys):
    """A cache file without the expected keys triggers a rebuild."""
    with open(tmp_path / "cache.pkl", "wb") as f:
        pickle.dump({"mapping": {}}, f)
    n = make(use_cache=True)
    n.test_connect.assert_called_once()
    assert "Error loading cache" in capsys.readouterr().out


def test_cache_save_failure_is_reported_not_raised(make, monkeypatch, capsys):
    """A failure while writing the cache prints a warning and leaves the mapping intact."""
    monkeypatch.setattr(nn.pickle, "dump", MagicMock(side_effect=ValueError("bad")))
    n = make(use_cache=True)
    assert "Could not save cache" in capsys.readouterr().out
    assert n.get_canonical_player_id("Nikola Jokic") == 203999


def test_rebuild_cache_rereads_database_and_saves(make, tmp_path):
    """rebuild_cache queries again and rewrites the cache file when caching is on."""
    n = make(use_cache=True)
    n.test_connect.reset_mock()
    (tmp_path / "cache.pkl").unlink()
    n.rebuild_cache()
    n.test_connect.assert_called_once()
    assert (tmp_path / "cache.pkl").exists()


def test_rebuild_cache_without_cache_does_not_write(make, tmp_path):
    """With caching off, rebuild_cache does not create a file."""
    n = make(use_cache=False)
    n.rebuild_cache()
    assert not (tmp_path / "cache.pkl").exists()


def test_print_stats_lists_duplicates_by_game_count(make, capsys):
    """print_stats reports totals and the duplicate names, largest game count first."""
    n = make()
    n.print_stats()
    out = capsys.readouterr().out
    assert "NAME NORMALIZER STATISTICS" in out
    assert "Total normalized names: 4" in out
    assert "Total original names: 5" in out
    assert "Names with duplicates: 2" in out
    assert out.index("Gary Trent") < out.index("Brandon Williams")
    assert "player_id= 1630314" in out


def test_get_normalizer_returns_one_instance(monkeypatch):
    """The singleton is created once and reused, and rebuild forces a fresh one."""
    made = []

    class Fake:
        def __init__(self, use_cache=True):
            self.use_cache = use_cache
            self.rebuilt = False
            made.append(self)

        def rebuild_cache(self):
            self.rebuilt = True

    monkeypatch.setattr(nn, "NameNormalizer", Fake)
    monkeypatch.setattr(nn, "_normalizer_instance", None)
    first = nn.get_normalizer(use_cache=False)
    assert nn.get_normalizer() is first
    assert first.use_cache is False and first.rebuilt is False
    fresh = nn.get_normalizer(rebuild=True)
    assert fresh is not first and fresh.rebuilt is True
    assert len(made) == 2


def test_module_level_lookups_use_the_singleton(make, monkeypatch):
    """The convenience lookups go through the shared normalizer."""
    monkeypatch.setattr(nn, "_normalizer_instance", make())
    assert nn.get_canonical_player_id("Nikola Jokić") == 203999
    assert nn.get_player_info("Nikola Jokic")["game_count"] == 700
    assert nn.get_player_info("Nobody Here") is None


def test_script_entry_prints_report_for_known_and_unknown_names(monkeypatch, capsys):
    """Running the module as a script prints the statistics and each sample name's result."""
    conn, cursor = _connection(ROWS)
    monkeypatch.setattr("psycopg2.connect", MagicMock(return_value=conn))
    monkeypatch.setattr("pathlib.Path.exists", lambda self: False)
    monkeypatch.setattr("builtins.open", mock_open())
    runpy.run_module("nba.utils.name_normalizer", run_name="__main__")
    out = capsys.readouterr().out
    assert "NAME NORMALIZER STATISTICS" in out
    assert "'Nikola Jokić':" in out
    assert "Canonical player_id: 203999" in out
    assert "'Luka Dončić': NOT FOUND" in out
    assert "Has duplicates: False" in out
