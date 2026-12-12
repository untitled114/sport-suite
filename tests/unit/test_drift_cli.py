"""The drift command line: building a reference, showing it, status, argument handling."""

import inspect
import logging
import pickle
import re
import runpy
import sys
from pathlib import Path

import pandas as pd
import pytest

import nba.core.cli_drift_check as cli
import nba.core.drift_service as drift_service
from nba.core.reference_distributions import FeatureDistribution, ReferenceDistributions

DEFAULT_VERSION = inspect.signature(cli.generate_reference).parameters["model_version"].default


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """Reference, training and model folders all inside tmp_path."""
    ref_dir = tmp_path / "reference"
    train_dir = tmp_path / "datasets"
    model_dir = tmp_path / "models"
    for folder in (train_dir, model_dir):
        folder.mkdir()
    monkeypatch.setattr(cli, "REFERENCE_DIR", ref_dir)
    monkeypatch.setattr(cli, "TRAINING_DIR", train_dir)
    monkeypatch.setattr(drift_service, "REFERENCE_DIR", ref_dir)
    monkeypatch.setenv("NBA_MODEL_DIR", str(model_dir))
    return ref_dir, train_dir, model_dir


def _default_dataset(stat, caplog):
    """The dataset path the command looks up for a stat type, read from its own message."""
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        assert cli.generate_reference(stat) == 1
    path = Path(re.search(r"Training data not found: (\S+)", caplog.text).group(1))
    caplog.clear()
    return path


def _training_frame():
    return pd.DataFrame(
        {
            "player_name": ["A", "B", "C", "D"],
            "avg_pts": [10.0, 20.0, 30.0, 40.0],
            "rest_days": [1, 2, 3, 2],
        }
    )


def _save_reference(folder, stat_type):
    feat = FeatureDistribution("f", 1.0, 1.0, 0.0, 2.0, 0.5, 1.0, 1.5, 0.0, 30)
    folder.mkdir(parents=True, exist_ok=True)
    ReferenceDistributions(stat_type, "2026-03-01T08:00:00-05:00", 321, {"f": feat}).save(
        str(folder / f"{stat_type.lower()}_reference.json")
    )


# ---- generate_reference --------------------------------------------------------------------


def test_missing_training_file_returns_one_and_names_the_option(dirs, caplog):
    with caplog.at_level(logging.ERROR):
        code = cli.generate_reference("points", training_path="/nonexistent/train.csv")
    assert code == 1
    assert "Training data not found" in caplog.text
    assert "--training-file" in caplog.text


def test_default_training_file_is_looked_up_by_stat_type_and_version(dirs, caplog):
    with caplog.at_level(logging.ERROR):
        assert cli.generate_reference("rebounds") == 1
    assert "training_REBOUNDS_2023_2025.csv" in caplog.text


def test_default_training_file_without_a_feature_list_is_an_error(dirs, caplog):
    _training_frame().to_csv(_default_dataset("POINTS", caplog))
    with caplog.at_level(logging.ERROR):
        assert cli.generate_reference("POINTS") == 1
    assert "Model features not found" in caplog.text
    assert not (dirs[0] / "points_reference.json").exists()


def test_explicit_training_file_without_a_feature_list_uses_every_numeric_column(
    dirs, tmp_path, capsys
):
    ref_dir = dirs[0]
    csv = tmp_path / "mine.csv"
    _training_frame().to_csv(csv, index=False)
    assert cli.generate_reference("points", training_path=str(csv)) == 0
    saved = ReferenceDistributions.load(str(ref_dir / "points_reference.json"))
    assert sorted(saved.features) == ["avg_pts", "rest_days"]
    assert saved.training_samples == 4
    out = capsys.readouterr().out
    assert "Stat type: POINTS" in out
    assert f"Model: {DEFAULT_VERSION.upper()}" in out
    assert "Features: 2" in out
    assert "Training Samples: 4" in out
    assert str(ref_dir / "points_reference.json") in out


def test_saved_feature_list_limits_the_reference(dirs, tmp_path, capsys):
    ref_dir, _, model_dir = dirs
    (model_dir / f"assists_{DEFAULT_VERSION}_features.pkl").write_bytes(
        pickle.dumps(["rest_days", "gone"])
    )
    csv = tmp_path / "mine.csv"
    _training_frame().to_csv(csv, index=False)
    assert cli.generate_reference("ASSISTS", DEFAULT_VERSION, str(csv)) == 0
    saved = ReferenceDistributions.load(str(ref_dir / "assists_reference.json"))
    assert list(saved.features) == ["rest_days"]
    assert "Features: 1" in capsys.readouterr().out


def test_default_dataset_with_a_feature_list_succeeds(dirs, capsys, caplog):
    ref_dir, _, model_dir = dirs
    _training_frame().to_csv(_default_dataset("THREES", caplog), index=False)
    (model_dir / f"threes_{DEFAULT_VERSION}_features.pkl").write_bytes(pickle.dumps(["avg_pts"]))
    assert cli.generate_reference("THREES") == 0
    assert (ref_dir / "threes_reference.json").exists()
    assert "Stat type: THREES" in capsys.readouterr().out


# ---- show_reference / show_status ----------------------------------------------------------


def test_show_reference_prints_the_loaded_reference(dirs, capsys):
    _save_reference(dirs[0], "POINTS")
    assert cli.show_reference("POINTS") == 0
    out = capsys.readouterr().out
    assert "Stat type: POINTS" in out
    assert "Features: 1" in out
    assert "Reference Created: 2026-03-01T08:00:00-05:00" in out
    assert "Training Samples: 321" in out


def test_show_reference_without_a_file_returns_one_and_says_what_to_run(dirs, caplog):
    with caplog.at_level(logging.INFO):
        assert cli.show_reference("POINTS") == 1
    assert "not ready: no_reference" in caplog.text
    assert "--generate-reference" in caplog.text


def test_status_lists_all_four_stat_types_with_their_state(dirs, capsys):
    _save_reference(dirs[0], "REBOUNDS")
    assert cli.show_status() == 0
    out = capsys.readouterr().out
    assert out.index("POINTS") < out.index("REBOUNDS") < out.index("ASSISTS") < out.index("THREES")
    assert "OK REBOUNDS" in out
    assert "FAILED POINTS" in out
    assert "FAILED ASSISTS" in out
    assert "FAILED THREES" in out
    assert "Status: no_reference" in out
    assert "Features: 1" in out
    assert "Reference: 2026-03-01T08:00:00-05:00" in out


# ---- main ----------------------------------------------------------------------------------


def _run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["cli_drift_check", *args])
    return cli.main()


def test_main_status_runs_the_status_report(dirs, monkeypatch, capsys):
    assert _run(monkeypatch, "--status") == 0
    assert "Drift Detection Status" in capsys.readouterr().out


def test_main_status_takes_priority_over_the_other_modes(dirs, monkeypatch, capsys):
    assert _run(monkeypatch, "--status", "--show-reference", "--stat-type", "POINTS") == 0
    assert "Drift Detection Status" in capsys.readouterr().out


def test_main_generate_without_stat_type_fails(dirs, monkeypatch, caplog):
    with caplog.at_level(logging.ERROR):
        assert _run(monkeypatch, "--generate-reference") == 1
    assert "--stat-type required with --generate-reference" in caplog.text


def test_main_show_without_stat_type_fails(dirs, monkeypatch, caplog):
    with caplog.at_level(logging.ERROR):
        assert _run(monkeypatch, "--show-reference") == 1
    assert "--stat-type required with --show-reference" in caplog.text


def test_main_generate_passes_the_arguments_through(dirs, monkeypatch, tmp_path):
    csv = tmp_path / "mine.csv"
    _training_frame().to_csv(csv, index=False)
    code = _run(
        monkeypatch, "--generate-reference", "--stat-type", "POINTS", "--training-file", str(csv)
    )
    assert code == 0
    assert (dirs[0] / "points_reference.json").exists()


def test_main_generate_with_a_missing_file_returns_one(dirs, monkeypatch, tmp_path):
    code = _run(
        monkeypatch, "--generate-reference", "--stat-type", "POINTS",
        "--training-file", str(tmp_path / "absent.csv"),
    )  # fmt: skip
    assert code == 1


def test_main_show_reference_reports_the_stat_type(dirs, monkeypatch, capsys):
    _save_reference(dirs[0], "ASSISTS")
    assert _run(monkeypatch, "--show-reference", "--stat-type", "ASSISTS") == 0
    assert "Stat type: ASSISTS" in capsys.readouterr().out


def test_main_without_a_mode_prints_help_and_returns_zero(dirs, monkeypatch, capsys):
    assert _run(monkeypatch) == 0
    assert "Drift detection CLI tool" in capsys.readouterr().out


def test_main_rejects_an_unknown_stat_type(dirs, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "--stat-type", "BLOCKS")
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_main_rejects_an_unknown_model_version(dirs, monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "--model-version", "nope")
    assert exc.value.code == 2


def test_debug_flag_sets_the_root_log_level(dirs, monkeypatch):
    seen = {}
    monkeypatch.setattr(logging, "basicConfig", lambda **kw: seen.update(kw))
    _run(monkeypatch, "--debug")
    assert seen["level"] == logging.DEBUG
    _run(monkeypatch)
    assert seen["level"] == logging.INFO


def test_running_the_module_as_a_script_exits_with_main_status(dirs, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["cli_drift_check", "--status"])
    with pytest.warns(RuntimeWarning):
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("nba.core.cli_drift_check", run_name="__main__")
    assert exc.value.code == 0
    assert "Drift Detection Status" in capsys.readouterr().out
