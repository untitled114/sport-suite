"""MLB named queries are read from the .sql files beside the package, by file name."""

import pytest

from mlb import sql


def test_named_query_returns_the_file_text():
    """The text returned is exactly the content of the named file."""
    expected = (sql._HERE / "batter_last_30_games.sql").read_text(encoding="utf-8")
    assert sql.named_query("batter_last_30_games") == expected
    assert expected.startswith("-- A batter's last 30 game logs")


def test_named_query_is_cached():
    """A second call returns the same string object."""
    assert sql.named_query("batter_last_30_games") is sql.named_query("batter_last_30_games")


def test_named_query_unknown_name_raises():
    """A name with no file raises FileNotFoundError naming the query."""
    with pytest.raises(FileNotFoundError, match="no query named 'no_such_query'"):
        sql.named_query("no_such_query")


def test_names_are_sorted_stems_of_the_sql_files():
    """names() lists every .sql file stem, sorted."""
    listed = sql.names()
    assert listed == sorted(listed)
    assert "batter_last_30_games" in listed
    assert listed == sorted(p.stem for p in sql._HERE.glob("*.sql"))


def test_every_named_query_loads_and_is_not_empty():
    """Each listed name loads to non-empty text."""
    for name in sql.names():
        assert sql.named_query(name).strip()


def test_lookup_uses_the_package_folder(tmp_path, monkeypatch):
    """Files are looked up in the folder held by _HERE."""
    (tmp_path / "sample_query.sql").write_text("SELECT 1;\n", encoding="utf-8")
    monkeypatch.setattr(sql, "_HERE", tmp_path)
    sql.named_query.cache_clear()
    try:
        assert sql.named_query("sample_query") == "SELECT 1;\n"
        assert sql.names() == ["sample_query"]
    finally:
        sql.named_query.cache_clear()
