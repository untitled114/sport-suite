"""The MLB name normalizer resolves names against the pitcher and batter profile tables.

Covers the pure name rules, the mapping built from both tables (a two-way player keeps the
role with more game logs), the on-disk cache and the module-level helpers.
"""

import os
import pickle
import time
from unittest.mock import MagicMock

import pytest

import mlb.utils.name_normalizer as mn
from mlb.utils.name_normalizer import NameNormalizer

PITCHERS = [
    ("Shohei Ohtani", 660271, 10),
    ("Jacob deGrom", 594798, 120),
    ("Luis Garcia", 100, 30),
]
BATTERS = [
    ("Shohei Ohtani", 660271, 150),
    ("José Ramírez", 608070, 900),
    ("Luis García", 200, 500),
]


def _connection(*row_sets):
    cursor = MagicMock()
    cursor.fetchall.side_effect = list(row_sets)
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


@pytest.fixture
def make(monkeypatch, tmp_path):
    """Build a normalizer from fake pitcher and batter rows, cache file in a temp folder."""
    monkeypatch.setattr(NameNormalizer, "CACHE_FILE", tmp_path / "cache.pkl")
    monkeypatch.setattr(NameNormalizer, "_get_db_config", staticmethod(lambda: {"host": "h"}))

    def factory(pitchers=PITCHERS, batters=BATTERS, use_cache=False):
        conn, cursor = _connection(pitchers, batters)
        connect = MagicMock(return_value=conn)
        monkeypatch.setattr("psycopg2.connect", connect)
        normalizer = NameNormalizer(use_cache=use_cache)
        normalizer.test_conn, normalizer.test_cursor = conn, cursor
        normalizer.test_connect = connect
        return normalizer

    return factory


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("José Ramírez", "Jose Ramirez"),
        ("shohei ohtani", "Shohei Ohtani"),
        ("Ronald Acuña Jr.", "Ronald Acuna"),
        ("  Julio   Rodríguez ", "Julio Rodriguez"),
        ("J.D. Martinez", "JD Martinez"),
        ("jd martinez", "JD Martinez"),
        ("aj minter", "AJ Minter"),
        ("cj abrams", "CJ Abrams"),
        ("tj friedl", "TJ Friedl"),
        ("jp crawford", "JP Crawford"),
        ("cc sabathia", "CC Sabathia"),
        ("dj lemahieu", "DJ LeMahieu"),
        ("jt realmuto", "JT Realmuto"),
        ("paul dejong", "Paul DeJong"),
        ("jacob degrom", "Jacob deGrom"),
        ("andrew mccutchen", "Andrew McCutchen"),
        ("ryan mcmahon", "Ryan McMahon"),
        ("shane mcclanahan", "Shane McClanahan"),
        ("brandon mckenzie", "Brandon McKenzie"),
        ("Cal Ripken Sr.", "Cal Ripken"),
        ("Fernando Tatis Jr", "Fernando Tatis"),
        ("Example Player II", "Example Player"),
        ("Example Player III", "Example Player"),
        ("Example Player IV", "Example Player"),
        ("Example Player V", "Example Player"),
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


def test_nickname_map_is_applied_after_normalization(monkeypatch):
    """A normalized name found in the nickname map is replaced by its mapped form."""
    monkeypatch.setitem(NameNormalizer.NICKNAME_MAP, "Jose Ramirez", "Joey Ramirez")
    assert NameNormalizer.normalize_name("José Ramírez") == "Joey Ramirez"
    assert NameNormalizer.normalize_name("Jose Altuve") == "Jose Altuve"


def test_nickname_map_is_empty_by_default():
    """No nickname is mapped unless one is added."""
    assert NameNormalizer.NICKNAME_MAP == {}


def test_module_level_normalize_matches_static_method():
    """The convenience function gives the same answer as the static method."""
    assert mn.normalize_name("José Ramírez") == "Jose Ramirez"


def test_real_db_config_uses_the_mlb_players_schema():
    """The default config targets the mlb_players schema through the search path."""
    config = NameNormalizer._get_db_config()
    assert "mlb_players" in config["options"]


def test_two_way_player_takes_the_role_with_more_games(make):
    """A name in both tables resolves to the role with the most game logs."""
    n = make()
    info = n.get_player_info("Shohei Ohtani")
    assert info["player_type"] == "batter"
    assert info["game_count"] == 150
    assert info["player_id"] == 660271
    assert info["has_duplicates"] is True
    assert info["original_names"] == ["Shohei Ohtani", "Shohei Ohtani"]


def test_pitcher_only_player_is_typed_pitcher(make):
    """A name held only in the pitcher table is typed as a pitcher."""
    n = make()
    assert n.get_player_type("Jacob DeGrom") == "pitcher"
    assert n.get_canonical_player_id("jacob degrom") == 594798


def test_accented_and_plain_spellings_share_one_entry(make):
    """Two spellings differing only by accents merge, and the larger game count wins."""
    n = make()
    info = n.get_player_info("Luis Garcia")
    assert info["player_id"] == 200
    assert info["player_type"] == "batter"
    assert info["all_player_ids"] == [100, 200]
    assert info["original_names"] == ["Luis Garcia", "Luis García"]
    assert n.reverse_mapping["Luis García"] == "Luis Garcia"


def test_lookup_accepts_any_spelling(make):
    """A lookup normalises its input first."""
    n = make()
    assert n.get_canonical_player_id("JOSE RAMIREZ") == 608070
    assert n.get_player_type("José Ramírez") == "batter"
    assert n.has_duplicates("José Ramírez") is False
    assert n.get_all_variations("Jose Ramirez") == ["José Ramírez"]


def test_unknown_name_returns_empty_results(make):
    """A name that is not in the mapping gives None, False and an empty list."""
    n = make()
    assert n.get_canonical_player_id("Nobody Here") is None
    assert n.get_player_info("Nobody Here") is None
    assert n.get_player_type("Nobody Here") is None
    assert n.has_duplicates("Nobody Here") is False
    assert n.get_all_variations("Nobody Here") == []


def test_build_queries_both_profile_tables_with_autocommit(make):
    """The build reads the pitcher table, then the batter table, on an autocommit connection."""
    n = make()
    sqls = [c[0][0] for c in n.test_cursor.execute.call_args_list]
    assert len(sqls) == 2
    assert "FROM pitcher_profile p" in sqls[0] and "pitcher_game_logs" in sqls[0]
    assert "FROM batter_profile p" in sqls[1] and "batter_game_logs" in sqls[1]
    assert n.test_conn.autocommit is True
    n.test_connect.assert_called_once_with(host="h")


def test_build_closes_cursor_and_connection(make):
    """The cursor and connection are closed after the build."""
    n = make()
    n.test_cursor.close.assert_called_once()
    n.test_conn.close.assert_called_once()


def test_build_closes_connection_when_query_fails(monkeypatch):
    """A failing query still closes the cursor and connection and propagates the error."""
    conn, cursor = _connection([])
    cursor.execute.side_effect = RuntimeError("query failed")
    monkeypatch.setattr("psycopg2.connect", MagicMock(return_value=conn))
    monkeypatch.setattr(NameNormalizer, "_get_db_config", staticmethod(lambda: {}))
    with pytest.raises(RuntimeError):
        NameNormalizer(use_cache=False)
    cursor.close.assert_called_once()
    conn.close.assert_called_once()


def test_empty_tables_give_empty_mapping(make):
    """No rows in either table gives an empty mapping."""
    n = make(pitchers=[], batters=[])
    assert n.mapping == {}
    assert n.reverse_mapping == {}


def test_cache_is_written_and_reused(make, tmp_path):
    """A first build saves the cache and a second normalizer loads it without the database."""
    first = make(use_cache=True)
    assert (tmp_path / "cache.pkl").exists()
    second = make(use_cache=True)
    second.test_connect.assert_not_called()
    assert second.mapping == first.mapping
    assert second.get_player_type("Jose Ramirez") == "batter"


def test_cache_content_has_both_mappings(make, tmp_path):
    """The cache file holds the mapping, the reverse mapping and a timestamp."""
    make(use_cache=True)
    with open(tmp_path / "cache.pkl", "rb") as f:
        data = pickle.load(f)
    assert set(data) == {"mapping", "reverse_mapping", "created_at"}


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
    monkeypatch.setattr(mn.pickle, "dump", MagicMock(side_effect=ValueError("bad")))
    n = make(use_cache=True)
    assert "Could not save cache" in capsys.readouterr().out
    assert n.get_canonical_player_id("Jose Ramirez") == 608070


def test_rebuild_cache_rereads_database_and_saves(make, monkeypatch, tmp_path):
    """rebuild_cache queries again and rewrites the cache file when caching is on."""
    n = make(use_cache=True)
    (tmp_path / "cache.pkl").unlink()
    conn, _ = _connection(PITCHERS, BATTERS)
    monkeypatch.setattr("psycopg2.connect", MagicMock(return_value=conn))
    n.rebuild_cache()
    conn.close.assert_called_once()
    assert (tmp_path / "cache.pkl").exists()


def test_rebuild_cache_without_cache_does_not_write(make, monkeypatch, tmp_path):
    """With caching off, rebuild_cache does not create a file."""
    n = make(use_cache=False)
    conn, _ = _connection(PITCHERS, BATTERS)
    monkeypatch.setattr("psycopg2.connect", MagicMock(return_value=conn))
    n.rebuild_cache()
    assert not (tmp_path / "cache.pkl").exists()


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

    monkeypatch.setattr(mn, "NameNormalizer", Fake)
    monkeypatch.setattr(mn, "_normalizer_instance", None)
    first = mn.get_normalizer(use_cache=False)
    assert mn.get_normalizer() is first
    assert first.use_cache is False and first.rebuilt is False
    fresh = mn.get_normalizer(rebuild=True)
    assert fresh is not first and fresh.rebuilt is True
    assert len(made) == 2


def test_module_level_lookups_use_the_singleton(make, monkeypatch):
    """The convenience lookups go through the shared normalizer."""
    monkeypatch.setattr(mn, "_normalizer_instance", make())
    assert mn.get_canonical_player_id("José Ramírez") == 608070
    assert mn.get_player_info("Jose Ramirez")["game_count"] == 900
    assert mn.get_player_info("Nobody Here") is None
