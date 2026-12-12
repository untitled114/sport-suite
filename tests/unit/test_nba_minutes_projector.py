"""The minutes projector turns two seasons of per-game minutes into one projection per player."""

import logging
import runpy
import sys
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import psycopg2
import pytest

from nba.scripts.loaders import calculate_minutes_projections as cmp
from nba.sql import named_query


@pytest.fixture
def projector():
    return cmp.MinutesProjector()


def _player(**overrides):
    row = {
        "player_id": 1,
        "full_name": "Sample Player",
        "team_abbrev": "AAA",
        "position": "G",
        "curr_mpg": np.nan,
        "curr_gp": np.nan,
        "prev_mpg": 30.0,
        "prev_gp": 70,
        "estimated_age": 27,
        "years_experience": 5,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    "age, expected_mpg, reason",
    [
        (38, 17.0, "Age 38+ decline"),
        (41, 17.0, "Age 38+ decline"),
        (35, 18.4, "Age 35+ decline"),
        (37, 18.4, "Age 35+ decline"),
        (33, 19.4, "Age 33+ decline"),
        (34, 19.4, "Age 33+ decline"),
    ],
)
def test_age_decline_factors_scale_20_minutes(projector, age, expected_mpg, reason):
    """Age 33-34 keeps 97%, 35-37 keeps 92%, 38 and over keeps 85% of 20 minutes."""
    mpg, why = projector.apply_age_adjustment(20.0, age)
    assert mpg == pytest.approx(expected_mpg)
    assert why == reason


@pytest.mark.parametrize("age", [22, 29, 30, 32, np.nan])
def test_no_age_adjustment_below_33_or_unknown(projector, age):
    """Players under 33, and those with an unknown age, keep their minutes."""
    assert projector.apply_age_adjustment(20.0, age) == (20.0, "No adjustment")


def test_second_year_player_with_a_real_role_gets_ten_percent_more(projector):
    """A second-year player with 50 games and 20 minutes is projected 22.0 minutes."""
    mpg, why = projector.apply_experience_adjustment(20.0, 1, 50)
    assert mpg == pytest.approx(22.0)
    assert why == "2nd year bump"


def test_second_year_bump_is_capped_at_36_minutes(projector):
    """34 minutes times 1.10 is 37.4, which is capped to 36."""
    assert projector.apply_experience_adjustment(34.0, 1, 60) == (36, "2nd year bump")


@pytest.mark.parametrize("mpg, prev_gp", [(20.0, 40), (15.0, 60), (20.0, np.nan)])
def test_second_year_player_without_a_role_is_unchanged(projector, mpg, prev_gp):
    """The bump needs more than 40 games and more than 15 minutes."""
    assert projector.apply_experience_adjustment(mpg, 1, prev_gp) == (mpg, "No adjustment")


def test_veteran_with_heavy_minutes_loses_two_percent(projector):
    """A 12-year veteran at 32 minutes is projected 31.36 minutes."""
    mpg, why = projector.apply_experience_adjustment(32.0, 12, 70)
    assert mpg == pytest.approx(31.36)
    assert why == "Veteran load management"


@pytest.mark.parametrize("experience, mpg", [(12, 30.0), (12, 25.0), (9, 34.0), (4, 30.0)])
def test_other_experience_levels_are_unchanged(projector, experience, mpg):
    """Veterans need more than 30 minutes and 10 years; everyone else is untouched."""
    assert projector.apply_experience_adjustment(mpg, experience, 70) == (mpg, "No adjustment")


def test_unknown_experience_is_reported(projector):
    """A missing experience value keeps the minutes and says so."""
    assert projector.apply_experience_adjustment(20.0, np.nan, 70) == (20.0, "Unknown experience")


@pytest.mark.parametrize(
    "overrides, expected",
    [
        ({}, "LOW"),
        ({"prev_mpg": np.nan}, "HIGH - No previous season data"),
        ({"prev_gp": 19}, "MEDIUM - Injury history"),
        ({"prev_gp": 20}, "LOW"),
        ({"estimated_age": 38}, "MEDIUM - Advanced age"),
        ({"estimated_age": 37}, "LOW"),
        ({"prev_mpg": 9.9}, "MEDIUM - Low usage"),
        ({"prev_mpg": 10.0}, "LOW"),
        ({"years_experience": 0}, "HIGH - Rookie (no NBA history)"),
        (
            {"prev_gp": 5, "estimated_age": 40, "prev_mpg": 4.0},
            "MEDIUM - Injury history, Advanced age, Low usage",
        ),
        ({"prev_gp": 5, "years_experience": 0}, "HIGH - Rookie (no NBA history)"),
    ],
)
def test_uncertainty_flag(projector, overrides, expected):
    """Each risk factor adds a flag; a rookie or a missing season is always HIGH."""
    assert projector.flag_uncertainty(pd.Series(_player(**overrides))) == expected


def test_missing_games_and_age_add_no_flags(projector):
    """Unknown games played, age and experience are not treated as risks."""
    row = pd.Series(_player(prev_gp=np.nan, estimated_age=np.nan, years_experience=np.nan))
    assert projector.flag_uncertainty(row) == "LOW"


def _projected(projector, rows, min_games=5):
    projector.player_data = pd.DataFrame(rows)
    return projector.calculate_projections(min_games=min_games).set_index("player_id")


def test_player_with_enough_current_games_uses_the_actual_average(projector, monkeypatch):
    """With 10 games in hand and a threshold of 5 the projection is the current average."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(projector, [_player(player_id=1, curr_mpg=30.5, curr_gp=10)])
    assert out.loc[1, "projected_mpg"] == 30.5
    assert out.loc[1, "method"] == "Actual (from 10 games)"
    assert out.loc[1, "uncertainty"] == "LOW"


def test_threshold_is_inclusive(projector, monkeypatch):
    """Exactly min_games games counts as enough; one fewer falls back to last season."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(
        projector,
        [
            _player(player_id=1, curr_mpg=31.0, curr_gp=5),
            _player(player_id=2, curr_mpg=31.0, curr_gp=4, prev_mpg=28.0),
        ],
    )
    assert out.loc[1, "method"] == "Actual (from 5 games)"
    assert out.loc[2, "projected_mpg"] == 28.0
    assert out.loc[2, "method"] == "Baseline from 2025"


def test_age_35_baseline_projection(projector, monkeypatch):
    """A 35-year-old at 30 minutes projects to 27.6 (30 x 0.92) with the age reason."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(
        projector,
        [_player(player_id=2, curr_gp=2, curr_mpg=20.0, estimated_age=35, years_experience=12)],
    )
    assert out.loc[2, "projected_mpg"] == 27.6
    assert out.loc[2, "baseline_mpg"] == 30.0
    assert out.loc[2, "method"] == "Baseline from 2025 + Age 35+ decline"
    assert out.loc[2, "uncertainty"] == "LOW"


def test_veteran_baseline_projection_rounds_to_one_decimal(projector, monkeypatch):
    """32 x 0.98 = 31.36 is stored as 31.4 and the baseline stays 32.0."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(projector, [_player(player_id=3, prev_mpg=32.0, years_experience=12)])
    assert out.loc[3, "projected_mpg"] == 31.4
    assert out.loc[3, "baseline_mpg"] == 32.0
    assert out.loc[3, "method"] == "Baseline from 2025 + Veteran load management"


def test_age_and_experience_reasons_are_joined(projector, monkeypatch):
    """Both adjustments apply in turn: 36 x 0.97 = 34.92, then 34.92 x 0.98 = 34.2216."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(
        projector,
        [_player(player_id=4, prev_mpg=36.0, estimated_age=33, years_experience=12)],
    )
    assert out.loc[4, "projected_mpg"] == 34.2
    assert out.loc[4, "method"] == "Baseline from 2025 + Age 33+ decline, Veteran load management"


def test_old_injured_low_usage_player_is_medium_uncertainty(projector, monkeypatch):
    """8 minutes at age 39 projects to 6.8 and carries all three flags."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(
        projector,
        [_player(player_id=5, prev_mpg=8.0, prev_gp=15, estimated_age=39, years_experience=5)],
    )
    assert out.loc[5, "projected_mpg"] == 6.8
    assert out.loc[5, "uncertainty"] == "MEDIUM - Injury history, Advanced age, Low usage"


def test_player_with_no_history_has_no_projection(projector, monkeypatch):
    """No previous or current minutes gives an empty projection marked HIGH."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(projector, [_player(player_id=6, prev_mpg=np.nan, curr_gp=2)])
    assert pd.isna(out.loc[6, "projected_mpg"])
    assert out.loc[6, "method"] == "No data"
    assert out.loc[6, "uncertainty"] == "HIGH - No historical data"


def test_projection_carries_the_player_fields(projector, monkeypatch):
    """The result keeps name, team, position and the current average beside the projection."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    out = _projected(projector, [_player(player_id=7, curr_mpg=12.0, curr_gp=1)])
    assert out.loc[7, "player_name"] == "Sample Player"
    assert out.loc[7, "team"] == "AAA"
    assert out.loc[7, "position"] == "G"
    assert out.loc[7, "curr_mpg"] == 12.0
    assert projector.projections is not None


def test_uncertainty_summary_is_logged(projector, monkeypatch, caplog):
    """The summary counts one LOW and one HIGH player."""
    monkeypatch.setattr(cmp, "previous_nba_season", lambda: 2025)
    with caplog.at_level(logging.INFO, logger=cmp.logger.name):
        _projected(
            projector,
            [_player(player_id=1), _player(player_id=2, prev_mpg=np.nan, curr_gp=0)],
        )
    assert "LOW: 1 players" in caplog.text
    assert "HIGH: 1 players" in caplog.text
    assert "MEDIUM: 0 players" in caplog.text


def test_load_player_data_queries_current_and_previous_season(projector, monkeypatch):
    """Seasons are passed under their end year: 2026 and 2025."""
    frame = pd.DataFrame({"prev_mpg": [30.0, np.nan], "curr_mpg": [np.nan, 12.0]})
    read_sql = MagicMock(return_value=frame)
    monkeypatch.setattr(cmp.pd, "read_sql", read_sql)
    monkeypatch.setattr(cmp, "current_season", lambda: 2026)
    projector.conn = MagicMock()
    out = projector.load_player_data()
    args, kwargs = read_sql.call_args
    assert args == (named_query("players_with_two_seasons_of_minutes"), projector.conn)
    assert kwargs == {"params": {"curr": 2026, "prev": 2025}}
    assert out is frame
    assert projector.player_data is frame


def _saved(rows, projector, monkeypatch):
    execute_values = MagicMock()
    monkeypatch.setattr(cmp, "execute_values", execute_values)
    projector.conn = MagicMock()
    projector.projections = pd.DataFrame(rows)
    projector.save_to_database()
    return execute_values


def test_save_writes_typed_tuples_and_skips_empty_projections(projector, monkeypatch):
    """Rows without a projected value are dropped; missing baselines become None."""
    rows = [
        {
            "player_id": 11,
            "projected_mpg": 27.6,
            "baseline_mpg": 30.0,
            "curr_mpg": 25.5,
            "method": "Baseline from 2025",
        },
        {
            "player_id": 12,
            "projected_mpg": 12.0,
            "baseline_mpg": np.nan,
            "curr_mpg": np.nan,
            "method": "Actual (from 9 games)",
        },
        {
            "player_id": 13,
            "projected_mpg": np.nan,
            "baseline_mpg": np.nan,
            "curr_mpg": np.nan,
            "method": "No data",
        },
    ]
    execute_values = _saved(rows, projector, monkeypatch)
    cursor = projector.conn.cursor.return_value
    execute_values.assert_called_once_with(
        cursor,
        named_query("minutes_projections_upsert"),
        [
            (11, 27.6, 30.0, 25.5, "Baseline from 2025"),
            (12, 12.0, None, None, "Actual (from 9 games)"),
        ],
    )
    projector.conn.commit.assert_called_once_with()


def test_save_truncates_method_to_50_characters(projector, monkeypatch):
    """The method column holds 50 characters, so longer text is cut."""
    long_method = "Baseline from 2025 + Age 33+ decline, Veteran load management"
    rows = [
        {
            "player_id": 1,
            "projected_mpg": 20.0,
            "baseline_mpg": 20.0,
            "curr_mpg": 1.0,
            "method": long_method,
        }
    ]
    execute_values = _saved(rows, projector, monkeypatch)
    saved = execute_values.call_args[0][2][0]
    assert saved[4] == long_method[:50]
    assert len(saved[4]) == 50


def test_save_with_nothing_to_write_warns_and_does_not_commit(projector, monkeypatch, caplog):
    """A table of only empty projections writes nothing."""
    rows = [
        {
            "player_id": 1,
            "projected_mpg": np.nan,
            "baseline_mpg": np.nan,
            "curr_mpg": np.nan,
            "method": "No data",
        }
    ]
    with caplog.at_level(logging.WARNING, logger=cmp.logger.name):
        execute_values = _saved(rows, projector, monkeypatch)
    execute_values.assert_not_called()
    projector.conn.commit.assert_not_called()
    assert "No projections to save" in caplog.text


def test_sample_display_lists_top_minutes_and_high_uncertainty(projector, caplog):
    """The top list is ordered by projected minutes; HIGH players are listed separately."""
    projector.projections = pd.DataFrame(
        {
            "player_name": ["Low Minutes", "Top Minutes", "No Data"],
            "team": ["AAA", "BBB", "CCC"],
            "projected_mpg": [10.0, 35.5, None],
            "uncertainty": ["LOW", "LOW", "HIGH - No historical data"],
        }
    )
    with caplog.at_level(logging.INFO, logger=cmp.logger.name):
        projector.display_sample_projections()
    assert "Top Minutes (BBB): 35.5 MPG (LOW)" in caplog.text
    assert caplog.text.index("Top Minutes") < caplog.text.index("Low Minutes")
    assert "No Data (CCC): nan MPG - HIGH - No historical data" in caplog.text


def test_sample_display_with_no_projections_logs_only_the_header(projector, caplog):
    """An empty projection table lists no players."""
    projector.projections = pd.DataFrame()
    with caplog.at_level(logging.INFO, logger=cmp.logger.name):
        projector.display_sample_projections()
    assert "SAMPLE PROJECTIONS" in caplog.text
    assert "Top Minutes Players" not in caplog.text


def test_connect_uses_the_players_config(projector, monkeypatch):
    """Connecting passes the module's database settings to psycopg2."""
    connect = MagicMock()
    monkeypatch.setattr(cmp.psycopg2, "connect", connect)
    monkeypatch.setattr(cmp, "DB_CONFIG", {"host": "db.example", "port": 5500})
    projector.connect()
    connect.assert_called_once_with(host="db.example", port=5500)
    assert projector.conn is connect.return_value


def test_connect_failure_is_logged_and_raised(projector, monkeypatch, caplog):
    """A refused connection is logged and re-raised."""
    monkeypatch.setattr(
        cmp.psycopg2, "connect", MagicMock(side_effect=psycopg2.OperationalError("refused"))
    )
    with caplog.at_level(logging.ERROR, logger=cmp.logger.name):
        with pytest.raises(psycopg2.OperationalError):
            projector.connect()
    assert "Database connection failed: refused" in caplog.text


def test_close_closes_an_open_connection_and_tolerates_none(projector):
    """close() closes the connection when there is one and does nothing otherwise."""
    projector.close()
    conn = MagicMock()
    projector.conn = conn
    projector.close()
    conn.close.assert_called_once_with()


def _stub_steps(projector):
    projector.load_player_data = MagicMock()
    projector.calculate_projections = MagicMock()
    projector.display_sample_projections = MagicMock()
    projector.save_to_database = MagicMock()


def test_run_without_update_does_not_save(projector, caplog):
    """A plain run loads, calculates and displays but leaves the database alone."""
    _stub_steps(projector)
    with caplog.at_level(logging.INFO, logger=cmp.logger.name):
        projector.run(update_db=False, min_games=7)
    projector.load_player_data.assert_called_once_with(min_games=7)
    projector.calculate_projections.assert_called_once_with(min_games=7)
    projector.save_to_database.assert_not_called()
    assert "Run with --update" in caplog.text


def test_run_with_update_saves(projector):
    """An update run saves the projections."""
    _stub_steps(projector)
    projector.run(update_db=True)
    projector.save_to_database.assert_called_once_with()


def test_run_failure_rolls_back_and_raises(projector, caplog):
    """A failing step rolls the connection back and propagates the error."""
    _stub_steps(projector)
    projector.conn = MagicMock()
    projector.calculate_projections.side_effect = ValueError("bad data")
    with caplog.at_level(logging.ERROR, logger=cmp.logger.name):
        with pytest.raises(ValueError):
            projector.run()
    projector.conn.rollback.assert_called_once_with()
    assert "Projection failed: bad data" in caplog.text


def test_run_failure_without_a_connection_still_raises(projector):
    """With no connection there is nothing to roll back."""
    _stub_steps(projector)
    projector.load_player_data.side_effect = KeyError("prev_mpg")
    with pytest.raises(KeyError):
        projector.run()


@pytest.fixture
def fake_projector(monkeypatch):
    instance = MagicMock()
    monkeypatch.setattr(cmp, "MinutesProjector", MagicMock(return_value=instance))
    return instance


def test_main_defaults(fake_projector, monkeypatch):
    """With no arguments main runs without saving and with a 5-game threshold."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    cmp.main()
    fake_projector.connect.assert_called_once_with()
    fake_projector.run.assert_called_once_with(update_db=False, min_games=5)
    fake_projector.close.assert_called_once_with()


def test_main_passes_flags(fake_projector, monkeypatch):
    """--update and --min-games reach run()."""
    monkeypatch.setattr(sys, "argv", ["prog", "--update", "--min-games", "10"])
    cmp.main()
    fake_projector.run.assert_called_once_with(update_db=True, min_games=10)


def test_main_closes_the_connection_when_run_fails(fake_projector, monkeypatch, caplog):
    """A failed run is logged, re-raised, and the connection is still closed."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    fake_projector.run.side_effect = TypeError("boom")
    with caplog.at_level(logging.ERROR, logger=cmp.logger.name):
        with pytest.raises(TypeError):
            cmp.main()
    fake_projector.close.assert_called_once_with()
    assert "Failed: boom" in caplog.text


def test_running_the_file_as_a_script_calls_main(monkeypatch):
    """Executing the module as a script connects first, and a refused connection is raised."""
    monkeypatch.setattr(sys, "argv", ["prog"])
    monkeypatch.setattr(
        psycopg2, "connect", MagicMock(side_effect=psycopg2.OperationalError("refused"))
    )
    with pytest.raises(psycopg2.OperationalError):
        runpy.run_path(cmp.__file__, run_name="__main__")
