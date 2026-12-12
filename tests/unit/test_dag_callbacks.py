"""DAG callbacks: what they build and send from a context, and that a notifier never breaks them.

The module is loaded by file path and needs no scheduler package.
"""

import importlib.util
import logging
import re
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

CALLBACKS_FILE = Path(__file__).resolve().parents[2] / "airflow" / "dags" / "callbacks.py"
# The notifier module the callbacks import lazily; its name is read from the source.
NOTIFIER = re.search(r"from (\w+) import alert_pipeline_failure", CALLBACKS_FILE.read_text()).group(
    1
)


@pytest.fixture
def cb():
    spec = importlib.util.spec_from_file_location("dag_callbacks_under_test", CALLBACKS_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def notifier(monkeypatch):
    """A stand-in notifier module whose alert function records its calls."""
    stand_in = types.ModuleType(NOTIFIER)
    stand_in.alert_pipeline_failure = MagicMock()
    monkeypatch.setitem(sys.modules, NOTIFIER, stand_in)
    return stand_in.alert_pipeline_failure


@pytest.fixture
def sent(cb, monkeypatch):
    """Replace the desktop/log notification with a recorder."""
    recorder = MagicMock()
    monkeypatch.setattr(cb, "_notify", recorder)
    return recorder


def _context(exception=None, *, task_id="fetch_lines", run_id="scheduled__2026-12-01", **ti):
    task_instance = SimpleNamespace(task_id=task_id, run_id=run_id, try_number=1, max_tries=2)
    for key, value in ti.items():
        setattr(task_instance, key, value)
    return {
        "dag": SimpleNamespace(dag_id="nba_full_pipeline"),
        "task_instance": task_instance,
        "exception": exception,
    }


# ---- error_kind ----------------------------------------------------------------------------


def test_error_kind_names_the_type_and_never_the_text(cb):
    text = cb.error_kind(ValueError("secret-detail"))
    assert text == "ValueError (full text in the task log)"
    assert "secret-detail" not in text


def test_error_kind_shows_a_safe_note_as_written(cb):
    assert cb.error_kind(cb.SafeNote("3 of 12 checks failed")) == "3 of 12 checks failed"


@pytest.mark.parametrize("value", [None, "a string", 42])
def test_error_kind_of_a_non_exception_is_generic(cb, value):
    assert cb.error_kind(value) == "error (full text in the task log)"


# ---- _notify -------------------------------------------------------------------------------


def test_desktop_notification_is_used_when_display_and_tool_exist(cb, monkeypatch):
    run = MagicMock()
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(cb.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cb.subprocess, "run", run)
    cb._notify("Title", "Body", "critical")
    run.assert_called_once_with(
        ["notify-send", "-u", "critical", "-t", "10000", "-a", "Airflow", "Title", "Body"],
        check=False,
        capture_output=True,
    )


def test_notification_falls_back_to_the_log_when_the_tool_fails(cb, monkeypatch, caplog):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(cb.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cb.subprocess, "run", MagicMock(side_effect=OSError("no tool")))
    with caplog.at_level(logging.INFO, logger="airflow.callbacks"):
        cb._notify("Title", "Body")
    assert "Title: Body" in caplog.text


@pytest.mark.parametrize("display, tool", [(None, "/usr/bin/notify-send"), (":0", None)])
def test_notification_goes_to_the_log_without_display_or_tool(
    cb, monkeypatch, caplog, display, tool
):
    run = MagicMock()
    if display is None:
        monkeypatch.delenv("DISPLAY", raising=False)
    else:
        monkeypatch.setenv("DISPLAY", display)
    monkeypatch.setattr(cb.shutil, "which", lambda name: tool)
    monkeypatch.setattr(cb.subprocess, "run", run)
    with caplog.at_level(logging.INFO, logger="airflow.callbacks"):
        cb._notify("Title", "Body")
    run.assert_not_called()
    assert "Title: Body" in caplog.text


@pytest.mark.parametrize(
    "urgency, level",
    [("critical", logging.WARNING), ("normal", logging.INFO), ("low", logging.INFO)],
)
def test_log_level_follows_urgency(cb, monkeypatch, caplog, urgency, level):
    monkeypatch.delenv("DISPLAY", raising=False)
    with caplog.at_level(logging.DEBUG, logger="airflow.callbacks"):
        cb._notify("T", "M", urgency)
    assert [r.levelno for r in caplog.records] == [level]


# ---- on_success ----------------------------------------------------------------------------


def test_success_message_names_the_dag_and_task(cb, sent):
    cb.on_success(_context())
    sent.assert_called_once_with(
        "OK nba_full_pipeline", "Task 'fetch_lines' completed successfully", "normal"
    )


def test_success_without_a_task_instance_says_dag(cb, sent):
    cb.on_success({"dag": SimpleNamespace(dag_id="d")})
    sent.assert_called_once_with("OK d", "Task 'DAG' completed successfully", "normal")


# ---- on_failure and dag_failure ------------------------------------------------------------


def test_failure_notifies_critically_and_alerts_with_the_run_id(cb, sent, notifier):
    cb.on_failure(_context(RuntimeError("password=example-password")))
    kind = "RuntimeError (full text in the task log)"
    sent.assert_called_once_with(
        "nba_full_pipeline FAILED", f"Task 'fetch_lines' failed: {kind}", "critical"
    )
    notifier.assert_called_once_with(
        "nba_full_pipeline", "fetch_lines", kind, "scheduled__2026-12-01"
    )


def test_failure_never_sends_the_error_text(cb, sent, notifier):
    cb.on_failure(_context(RuntimeError("password=example-password")))
    assert "example-password" not in repr(sent.call_args_list)
    assert "example-password" not in repr(notifier.call_args_list)


def test_failure_without_a_task_instance_uses_dag_and_empty_run_id(cb, sent, notifier):
    cb.on_failure({"dag": SimpleNamespace(dag_id="d"), "exception": KeyError("k")})
    notifier.assert_called_once_with("d", "DAG", "KeyError (full text in the task log)", "")


def test_failure_with_a_safe_note_sends_the_note(cb, sent, notifier):
    cb.on_failure(_context(cb.SafeNote("2 checks failed")))
    assert notifier.call_args.args[2] == "2 checks failed"


def test_failure_survives_a_notifier_that_raises(cb, sent, notifier, caplog):
    notifier.side_effect = RuntimeError("gateway down")
    with caplog.at_level(logging.WARNING, logger="airflow.callbacks"):
        cb.on_failure(_context(ValueError("x")))
    assert sent.call_count == 1
    assert "gateway down" in caplog.text


def test_failure_survives_a_missing_notifier_module(cb, sent, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, NOTIFIER, None)
    with caplog.at_level(logging.WARNING, logger="airflow.callbacks"):
        cb.on_failure(_context(ValueError("x")))
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_dag_failure_message_has_no_failed_word_after_the_task(cb, sent, notifier):
    cb.dag_failure(_context(OSError("disk")))
    kind = "OSError (full text in the task log)"
    sent.assert_called_once_with(
        "nba_full_pipeline FAILED", f"Task 'fetch_lines': {kind}", "critical"
    )
    notifier.assert_called_once_with(
        "nba_full_pipeline", "fetch_lines", kind, "scheduled__2026-12-01"
    )


def test_dag_failure_without_a_task_instance(cb, sent, notifier):
    cb.dag_failure({"dag": SimpleNamespace(dag_id="d")})
    notifier.assert_called_once_with("d", "DAG", "error (full text in the task log)", "")


def test_dag_failure_survives_a_notifier_that_raises(cb, sent, notifier):
    notifier.side_effect = Exception("boom")
    cb.dag_failure(_context(ValueError("x")))
    assert sent.call_count == 1


# ---- on_retry ------------------------------------------------------------------------------


def test_retry_before_the_last_attempt_only_notifies_locally(cb, sent, notifier):
    cb.on_retry(_context(ValueError("x"), try_number=1, max_tries=2))
    sent.assert_called_once_with(
        "nba_full_pipeline retrying", "Task 'fetch_lines' is retrying (attempt 1)...", "normal"
    )
    notifier.assert_not_called()


def test_retry_on_the_last_attempt_also_sends_an_alert_with_an_empty_run_id(cb, sent, notifier):
    cb.on_retry(_context(ValueError("x"), try_number=2, max_tries=2))
    notifier.assert_called_once_with(
        "nba_full_pipeline",
        "fetch_lines",
        "Final retry #2: ValueError (full text in the task log)",
        "",
    )


def test_retry_beyond_the_maximum_also_alerts(cb, sent, notifier):
    cb.on_retry(_context(None, try_number=5, max_tries=2))
    assert notifier.call_args.args[2] == "Final retry #5: error (full text in the task log)"


def test_retry_without_a_task_instance_announces_no_last_attempt(cb, sent, notifier):
    """With no task instance the attempt is unknown: the retry is noted, no alert is sent."""
    cb.on_retry({"dag": SimpleNamespace(dag_id="d"), "exception": ValueError("x")})
    sent.assert_called_once_with("d retrying", "Task 'DAG' is retrying (attempt 0)...", "normal")
    notifier.assert_not_called()


def test_retry_survives_a_notifier_that_raises(cb, sent, notifier):
    notifier.side_effect = Exception("boom")
    cb.on_retry(_context(ValueError("x"), try_number=2, max_tries=2))
    assert sent.call_count == 1


def test_callbacks_module_is_importable_without_a_subprocess_call(cb, monkeypatch):
    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=AssertionError("no process")))
    monkeypatch.delenv("DISPLAY", raising=False)
    cb.on_success(_context())
