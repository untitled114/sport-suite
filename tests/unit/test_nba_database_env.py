"""NBA database settings are built from the environment, and the password has no default."""

import importlib
from unittest.mock import MagicMock

import pytest

import nba.config.database as db

ENV_NAMES = [
    "NBA_DB_USER", "DB_USER", "NBA_DB_PASSWORD", "DB_PASSWORD", "DB_HOST", "DB_PORT",
    "DB_NAME", "NBA_DB_CONNECT_TIMEOUT", "NBA_INT_DB_HOST", "NBA_INT_DB_PORT",
    "NBA_INT_DB_NAME", "NBA_INT_DB_USER", "NBA_INT_DB_PASSWORD",
]  # fmt: skip


@pytest.fixture
def clean_env(monkeypatch):
    """Remove every variable the module reads and fix the module's default credentials."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(db, "DB_DEFAULT_USER", "default-user")
    monkeypatch.setattr(db, "DB_DEFAULT_PASSWORD", "example-password")
    return monkeypatch


@pytest.fixture
def reload_module():
    """Reload the module under a given environment; restore the real one afterwards."""
    with pytest.MonkeyPatch.context() as mp:

        def reload(**env):
            for name in ENV_NAMES:
                mp.delenv(name, raising=False)
            for name, value in env.items():
                mp.setenv(name, value)
            return importlib.reload(db)

        yield reload
    importlib.reload(db)


def test_import_without_password_warns_and_leaves_it_unset(reload_module):
    """With no password in the environment the import warns and the default is None."""
    with pytest.warns(RuntimeWarning, match="DB_PASSWORD environment variable not set"):
        module = reload_module(DB_USER="reader")
    assert module.DB_DEFAULT_PASSWORD is None
    assert module.DB_DEFAULT_USER == "reader"
    assert module.get_schema_config("players")["password"] is None


def test_import_user_falls_back_to_postgres(reload_module):
    """With no user variable the default user is postgres."""
    with pytest.warns(RuntimeWarning):
        module = reload_module()
    assert module.DB_DEFAULT_USER == "postgres"


def test_import_with_password_does_not_warn(reload_module, recwarn):
    """A password in the environment is used and no warning is raised."""
    module = reload_module(DB_PASSWORD="example-password")
    assert module.DB_DEFAULT_PASSWORD == "example-password"
    assert not [w for w in recwarn if issubclass(w.category, RuntimeWarning)]


def test_nba_specific_variables_take_priority_on_import(reload_module):
    """NBA_DB_USER and NBA_DB_PASSWORD win over DB_USER and DB_PASSWORD."""
    module = reload_module(
        NBA_DB_USER="nba-user",
        DB_USER="other-user",
        NBA_DB_PASSWORD="example-password",
        DB_PASSWORD="other-password",
    )
    assert module.DB_DEFAULT_USER == "nba-user"
    assert module.DB_DEFAULT_PASSWORD == "example-password"


def test_get_db_config_defaults(clean_env):
    """With nothing set the config uses the arguments and the module's credentials."""
    assert db.get_db_config("NBA_INT", 5500, "sportsuite") == {
        "host": "localhost",
        "port": 5500,
        "database": "sportsuite",
        "user": "default-user",
        "password": "example-password",
        "connect_timeout": 10,
    }


def test_get_db_config_custom_default_host(clean_env):
    """A different default host is used when the variable is not set."""
    assert db.get_db_config("NBA_INT", 5500, "x", default_host="db.example.test")["host"] == (
        "db.example.test"
    )


def test_get_db_config_reads_prefixed_variables(clean_env):
    """Prefixed variables override each part, and the port and timeout become integers."""
    clean_env.setenv("NBA_INT_DB_HOST", "db.example.test")
    clean_env.setenv("NBA_INT_DB_PORT", "6001")
    clean_env.setenv("NBA_INT_DB_NAME", "other")
    clean_env.setenv("NBA_INT_DB_USER", "intel")
    clean_env.setenv("NBA_INT_DB_PASSWORD", "example-password-2")
    clean_env.setenv("NBA_DB_CONNECT_TIMEOUT", "3")
    assert db.get_db_config("NBA_INT", 5500, "sportsuite") == {
        "host": "db.example.test",
        "port": 6001,
        "database": "other",
        "user": "intel",
        "password": "example-password-2",
        "connect_timeout": 3,
    }


def test_get_db_config_missing_password_is_none(clean_env):
    """With no password anywhere the config holds None, so the connection fails later."""
    clean_env.setattr(db, "DB_DEFAULT_PASSWORD", None)
    assert db.get_db_config("NBA_INT", 5500, "sportsuite")["password"] is None


def test_get_schema_config_defaults(clean_env):
    """The default schema config targets port 5500, database sportsuite, with a search path."""
    assert db.get_schema_config("players") == {
        "host": "localhost",
        "port": 5500,
        "database": "sportsuite",
        "user": "default-user",
        "password": "example-password",
        "connect_timeout": 10,
        "options": "-c search_path=players,public",
    }


def test_get_schema_config_reads_environment(clean_env):
    """DB_HOST, DB_PORT, DB_NAME, DB_USER and DB_PASSWORD override the defaults."""
    clean_env.setenv("DB_HOST", "db.example.test")
    clean_env.setenv("DB_PORT", "5599")
    clean_env.setenv("DB_NAME", "scratch")
    clean_env.setenv("DB_USER", "reader")
    clean_env.setenv("DB_PASSWORD", "example-password-2")
    clean_env.setenv("NBA_DB_CONNECT_TIMEOUT", "25")
    config = db.get_schema_config("games")
    assert config["host"] == "db.example.test"
    assert config["port"] == 5599
    assert config["database"] == "scratch"
    assert config["user"] == "reader"
    assert config["password"] == "example-password-2"
    assert config["connect_timeout"] == 25
    assert config["options"] == "-c search_path=games,public"


def test_get_schema_config_missing_password_is_none(clean_env):
    """With no password configured the schema config holds None."""
    clean_env.setattr(db, "DB_DEFAULT_PASSWORD", None)
    assert db.get_schema_config("players")["password"] is None


def test_unknown_schema_raises_listing_valid_ones(clean_env):
    """An unknown schema name raises ValueError that lists the valid names."""
    with pytest.raises(ValueError, match="Unknown schema: bogus") as err:
        db.get_schema_config("bogus")
    assert "players" in str(err.value) and "features" in str(err.value)


@pytest.mark.parametrize(
    "getter, schema",
    [
        (db.get_players_db_config, "players"),
        (db.get_games_db_config, "games"),
        (db.get_team_db_config, "teams"),
        (db.get_intelligence_db_config, "intelligence"),
        (db.get_predictions_db_config, "predictions"),
        (db.get_features_db_config, "features"),
    ],
)
def test_named_getters_target_their_schema(clean_env, getter, schema):
    """Each named getter returns the config whose search path is its schema."""
    assert getter()["options"] == f"-c search_path={schema},public"
    assert getter() == db.get_schema_config(schema)


def test_schemas_map_to_themselves():
    """The six schema names map to themselves."""
    assert db.SCHEMAS == {
        k: k for k in ("players", "games", "teams", "intelligence", "predictions", "features")
    }


@pytest.mark.parametrize("autocommit", [True, False])
def test_get_connection_connects_with_schema_config(clean_env, monkeypatch, autocommit):
    """The connection is opened with the schema config and given the autocommit setting."""
    conn = MagicMock()
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr("psycopg2.connect", connect)
    result = db.get_connection("predictions", autocommit=autocommit)
    assert result is conn
    connect.assert_called_once_with(**db.get_schema_config("predictions"))
    assert conn.autocommit is autocommit


def test_get_connection_autocommit_defaults_to_true(clean_env, monkeypatch):
    """Autocommit is on unless asked otherwise."""
    conn = MagicMock()
    monkeypatch.setattr("psycopg2.connect", MagicMock(return_value=conn))
    assert db.get_connection("players").autocommit is True


def test_get_connection_unknown_schema_does_not_connect(clean_env, monkeypatch):
    """An unknown schema raises before any connection is attempted."""
    connect = MagicMock()
    monkeypatch.setattr("psycopg2.connect", connect)
    with pytest.raises(ValueError):
        db.get_connection("bogus")
    connect.assert_not_called()
