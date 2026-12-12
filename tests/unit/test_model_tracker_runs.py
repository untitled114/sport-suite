"""ModelTracker: experiment setup, run lifecycle, logging helpers and failure handling.

The tracking library is replaced by a mock in every test.
"""

import importlib.util
import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import nba
import nba.models.mlflow_tracking as mod
from nba.models.mlflow_tracking import ModelTracker


@pytest.fixture
def ml(monkeypatch):
    """A mock tracking library installed in the module, reporting no active run."""
    mock = MagicMock()
    mock.active_run.return_value = None
    mock.get_experiment_by_name.return_value = object()
    mock.start_run.return_value = SimpleNamespace(info=SimpleNamespace(run_id="run-1"))
    monkeypatch.setattr(mod, "mlflow", mock, raising=False)
    monkeypatch.setattr(mod, "MLFLOW_AVAILABLE", True)
    monkeypatch.setattr(mod, "_get_git_hash", lambda: "abc1234")
    return mock


@pytest.fixture
def tracker(ml):
    return ModelTracker(experiment="exp", tracking_uri="sqlite:///test.db")


@pytest.fixture
def active(tracker):
    tracker.start_run("run-name")
    return tracker


# ---- import fallback -----------------------------------------------------------------------


def test_module_reports_the_library_as_unavailable_when_it_cannot_be_imported(monkeypatch):
    monkeypatch.setitem(sys.modules, "mlflow", None)
    spec = importlib.util.spec_from_file_location("tracker_without_library", mod.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.MLFLOW_AVAILABLE is False
    assert fresh.ModelTracker().enabled is False


# ---- helpers -------------------------------------------------------------------------------


def test_git_hash_is_the_trimmed_command_output(monkeypatch):
    run = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="d34db33\n"))
    monkeypatch.setattr(subprocess, "run", run)
    assert mod._get_git_hash() == "d34db33"
    assert run.call_args.args[0] == ["git", "rev-parse", "--short", "HEAD"]
    assert run.call_args.kwargs["timeout"] == 5


def test_git_hash_is_none_after_a_failed_command(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", MagicMock(return_value=SimpleNamespace(returncode=128, stdout=""))
    )
    assert mod._get_git_hash() is None


def test_git_hash_is_none_when_git_cannot_run(monkeypatch):
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=FileNotFoundError("git")))
    assert mod._get_git_hash() is None


def test_package_version_comes_from_the_package():
    assert mod._get_package_version() == nba.__version__


def test_package_version_is_unknown_when_the_package_has_none(monkeypatch):
    monkeypatch.delattr(nba, "__version__")
    assert mod._get_package_version() == "unknown"


# ---- construction --------------------------------------------------------------------------


def test_setup_points_the_library_at_the_uri_and_selects_the_experiment(ml):
    t = ModelTracker(experiment="exp", tracking_uri="sqlite:///x.db")
    assert t.enabled is True
    ml.set_tracking_uri.assert_called_once_with("sqlite:///x.db")
    ml.create_experiment.assert_not_called()
    ml.set_experiment.assert_called_once_with("exp")


def test_setup_creates_the_experiment_when_it_does_not_exist(ml):
    ml.get_experiment_by_name.return_value = None
    ModelTracker(experiment="fresh", tracking_uri="sqlite:///x.db")
    ml.create_experiment.assert_called_once_with("fresh")
    ml.set_experiment.assert_called_once_with("fresh")


def test_setup_ends_an_orphaned_run_with_a_warning(ml, caplog):
    ml.active_run.return_value = SimpleNamespace(info=SimpleNamespace(run_id="old-run"))
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        ModelTracker(tracking_uri="sqlite:///x.db")
    ml.end_run.assert_called_once_with()
    assert "old-run" in caplog.text


def test_tracking_uri_defaults_to_the_environment_then_to_a_local_file(ml, monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "sqlite:///from-env.db")
    assert ModelTracker().tracking_uri == "sqlite:///from-env.db"
    monkeypatch.delenv("MLFLOW_TRACKING_URI")
    assert ModelTracker().tracking_uri == "sqlite:///mlruns.db"


def test_default_experiment_name():
    assert ModelTracker.__init__.__defaults__[0] == "nba-model-cascade"


def test_disabled_tracker_never_touches_the_library(monkeypatch):
    mock = MagicMock()
    monkeypatch.setattr(mod, "mlflow", mock, raising=False)
    monkeypatch.setattr(mod, "MLFLOW_AVAILABLE", False)
    t = ModelTracker()
    assert t.enabled is False
    assert t.start_run("r") is None
    t.log_params({"a": 1})
    t.log_metrics({"a": 1.0})
    t.log_feature_importance(["a"], [1.0])
    t.log_artifact("/tmp/file")
    t.log_model_path("/tmp/model")
    t.end_run()
    assert t.run_id is None
    assert mock.mock_calls == []


# ---- run lifecycle -------------------------------------------------------------------------


def test_start_run_returns_the_run_id_and_marks_the_tracker_active(tracker, ml):
    assert tracker.start_run("POINTS_run") == "run-1"
    assert tracker.run_id == "run-1"
    assert ml.start_run.call_args.kwargs["run_name"] == "POINTS_run"


def test_start_run_tags_carry_time_version_and_git_hash(tracker, ml):
    tracker.start_run("r")
    tags = ml.start_run.call_args.kwargs["tags"]
    assert set(tags) == {"timestamp", "git_hash", "package_version"}
    assert tags["git_hash"] == "abc1234"
    assert tags["package_version"] == nba.__version__
    assert tags["timestamp"].endswith(("-05:00", "-04:00"))


def test_start_run_omits_the_git_hash_when_unavailable(tracker, ml, monkeypatch):
    monkeypatch.setattr(mod, "_get_git_hash", lambda: None)
    tracker.start_run("r")
    assert "git_hash" not in ml.start_run.call_args.kwargs["tags"]


def test_extra_tags_are_added_and_may_override_defaults(tracker, ml):
    tracker.start_run("r", tags={"stat_type": "POINTS", "git_hash": "manual"})
    tags = ml.start_run.call_args.kwargs["tags"]
    assert tags["stat_type"] == "POINTS"
    assert tags["git_hash"] == "manual"


def test_start_run_ends_a_lingering_run_first(tracker, ml):
    ml.active_run.return_value = object()
    tracker.start_run("r")
    ml.end_run.assert_called_once_with()


def test_start_run_failure_returns_none_and_stays_inactive(active, ml, caplog):
    ml.start_run.side_effect = RuntimeError("store locked")
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        assert active.start_run("again") is None
    assert active.run_id is None
    assert "store locked" in caplog.text


def test_end_run_closes_the_run_and_clears_the_id(active, ml):
    active.end_run()
    ml.end_run.assert_called_once_with()
    assert active.run_id is None


def test_end_run_without_a_run_does_nothing(tracker, ml):
    tracker.end_run()
    ml.end_run.assert_not_called()


def test_end_run_error_is_logged_and_the_tracker_is_left_inactive(active, ml, caplog):
    ml.end_run.side_effect = RuntimeError("gone")
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        active.end_run()
    assert "end_run failed" in caplog.text
    assert active._active is False
    assert active.run_id is None


# ---- parameters and metrics ----------------------------------------------------------------


def test_params_keep_primitives_and_stringify_the_rest(active, ml):
    active.log_params({"s": "x", "i": 3, "f": 0.5, "b": True, "l": [1, 2], "n": None})
    ml.log_params.assert_called_once_with(
        {"s": "x", "i": 3, "f": 0.5, "b": True, "l": "[1, 2]", "n": "None"}
    )


def test_params_error_is_logged(active, ml, caplog):
    ml.log_params.side_effect = RuntimeError("bad")
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        active.log_params({"a": 1})
    assert "log_params failed" in caplog.text


def test_metrics_are_logged_as_floats_and_non_numbers_are_skipped(active, ml):
    active.log_metrics({"rmse": 6.5, "n": 10, "name": "text", "none": None})
    logged = [c.args for c in ml.log_metric.call_args_list]
    assert logged == [("rmse", 6.5), ("n", 10.0)]
    assert isinstance(logged[1][1], float)


def test_metrics_error_is_logged(active, ml, caplog):
    ml.log_metric.side_effect = RuntimeError("bad")
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        active.log_metrics({"a": 1.0})
    assert "log_metrics failed" in caplog.text


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.log_params({"a": 1}),
        lambda t: t.log_metrics({"a": 1.0}),
        lambda t: t.log_feature_importance(["a"], [1.0]),
        lambda t: t.log_artifact("/tmp/f"),
        lambda t: t.log_model_path("/tmp/m.pkl"),
    ],
)
def test_logging_without_a_started_run_sends_nothing(tracker, ml, call):
    ml.reset_mock()
    call(tracker)
    assert ml.mock_calls == []


# ---- feature importance --------------------------------------------------------------------


def test_importance_logs_the_top_features_in_descending_order(active, ml):
    active.log_feature_importance(["a", "b", "c"], [0.1, 0.5, 0.3], head="classifier", top_n=2)
    metrics = [c.args for c in ml.log_metric.call_args_list]
    tags = [c.args for c in ml.set_tag.call_args_list]
    assert metrics == [
        ("classifier_feature_importance_1", 0.5),
        ("classifier_feature_importance_2", 0.3),
    ]
    assert tags == [("classifier_top_feature_1", "b"), ("classifier_top_feature_2", "c")]


def test_importance_uploads_a_json_file_and_removes_it_afterwards(active, ml):
    seen = {}

    def capture(path, folder):
        seen["path"] = Path(path)
        seen["folder"] = folder
        seen["content"] = json.loads(Path(path).read_text())

    ml.log_artifact.side_effect = capture
    active.log_feature_importance(["a", "b"], [1, 2.5])
    assert seen["folder"] == "feature_importance"
    assert seen["content"] == {"b": 2.5, "a": 1.0}
    assert seen["path"].name.startswith("regressor_feature_importance_")
    assert seen["path"].suffix == ".json"
    assert not seen["path"].exists()


def test_importance_file_is_removed_even_when_the_upload_fails(active, ml, caplog):
    seen = {}

    def fail(path, folder):
        seen["path"] = Path(path)
        raise RuntimeError("upload failed")

    ml.log_artifact.side_effect = fail
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        active.log_feature_importance(["a"], [1.0])
    assert not seen["path"].exists()
    assert "log_feature_importance failed" in caplog.text


def test_importance_default_keeps_twenty_features(active, ml):
    names = [f"f{i}" for i in range(25)]
    active.log_feature_importance(names, list(range(25)))
    assert ml.log_metric.call_count == 20
    assert ml.set_tag.call_args_list[0].args == ("regressor_top_feature_1", "f24")


# ---- artifacts and lineage -----------------------------------------------------------------


def test_artifact_is_logged_with_its_folder(active, ml):
    active.log_artifact("/tmp/report.json", "reports")
    ml.log_artifact.assert_called_once_with("/tmp/report.json", "reports")


def test_artifact_folder_defaults_to_none(active, ml):
    active.log_artifact("/tmp/report.json")
    ml.log_artifact.assert_called_once_with("/tmp/report.json", None)


def test_artifact_error_is_logged(active, ml, caplog):
    ml.log_artifact.side_effect = RuntimeError("nope")
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        active.log_artifact("/tmp/x")
    assert "log_artifact failed" in caplog.text


def test_model_path_is_recorded_as_a_tag(active, ml):
    active.log_model_path("/models/points_a.pkl")
    ml.set_tag.assert_called_once_with("model_pkl_path", "/models/points_a.pkl")


def test_model_path_error_is_logged(active, ml, caplog):
    ml.set_tag.side_effect = RuntimeError("nope")
    with caplog.at_level(logging.WARNING, logger="nba.mlflow_tracking"):
        active.log_model_path("/models/points_a.pkl")
    assert "log_model_path failed" in caplog.text
