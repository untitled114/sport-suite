"""The nightly backup DAG: schedule, task wiring, the command the task runs, the failure path.

The module is loaded by file path with small stand-ins for the scheduler package and the
callbacks module, so the tests need neither installed.
"""

import importlib.util
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[2]
DAG_FILE = REPO / "airflow" / "dags" / "ops_db_backup.py"


class _Timetable:
    """Stand-in for the cron timetable: keeps its arguments."""

    def __init__(self, expression, timezone=None):
        self.expression = expression
        self.timezone = timezone


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


@pytest.fixture
def loaded(monkeypatch):
    """Load the DAG file; return (module, record of what the decorators saw)."""
    record = {"dag_kwargs": None, "dag_function": None, "tasks": {}, "task_calls": []}

    def dag(**kwargs):
        record["dag_kwargs"] = kwargs

        def decorate(fn):
            record["dag_function"] = fn
            return fn

        return decorate

    def task(task_id=None, **kwargs):
        def decorate(fn):
            record["tasks"][task_id] = fn

            def wrapper(*args, **kw):
                record["task_calls"].append(task_id)

            wrapper.function = fn
            return wrapper

        return decorate

    callbacks = _module(
        "callbacks", on_success="ok-callback", on_failure="fail-callback", on_retry="retry-callback"
    )
    stand_ins = {
        "callbacks": callbacks,
        "airflow": _module("airflow"),
        "airflow.decorators": _module("airflow.decorators", dag=dag, task=task),
        "airflow.timetables": _module("airflow.timetables"),
        "airflow.timetables.trigger": _module(
            "airflow.timetables.trigger", CronTriggerTimetable=_Timetable
        ),
    }
    for name, mod in stand_ins.items():
        monkeypatch.setitem(sys.modules, name, mod)

    spec = importlib.util.spec_from_file_location("ops_db_backup_under_test", DAG_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, record


@pytest.fixture
def dag_kwargs(loaded):
    return loaded[1]["dag_kwargs"]


@pytest.fixture
def backup_task(loaded):
    return loaded[1]["tasks"]["backup_databases"]


# ---- DAG definition ------------------------------------------------------------------------


def test_dag_id_and_tags(dag_kwargs):
    assert dag_kwargs["dag_id"] == "ops_db_backup"
    assert dag_kwargs["tags"] == ["ops", "backup"]


def test_schedule_is_three_in_the_morning_eastern(dag_kwargs):
    schedule = dag_kwargs["schedule"]
    assert isinstance(schedule, _Timetable)
    assert schedule.expression == "0 3 * * *"
    assert schedule.timezone == "America/New_York"


def test_dag_does_not_catch_up_and_runs_one_at_a_time(dag_kwargs):
    assert dag_kwargs["catchup"] is False
    assert dag_kwargs["max_active_runs"] == 1
    assert dag_kwargs["start_date"] == datetime(2026, 9, 23)


def test_dag_documentation_is_the_module_docstring(loaded, dag_kwargs):
    module, _ = loaded
    assert dag_kwargs["doc_md"] == module.__doc__
    assert "Nightly Database Backup" in dag_kwargs["doc_md"]


def test_default_arguments(loaded, dag_kwargs):
    args = dag_kwargs["default_args"]
    assert args["owner"] == "ops"
    assert args["depends_on_past"] is False
    assert args["retries"] == 1
    assert args["retry_delay"] == timedelta(minutes=15)
    assert args["execution_timeout"] == timedelta(minutes=30)


def test_default_arguments_wire_the_three_callbacks(dag_kwargs):
    args = dag_kwargs["default_args"]
    assert args["on_success_callback"] == "ok-callback"
    assert args["on_failure_callback"] == "fail-callback"
    assert args["on_retry_callback"] == "retry-callback"


def test_dag_function_is_called_once_and_calls_its_single_task(loaded):
    _, record = loaded
    assert record["dag_function"].__name__ == "ops_db_backup"
    assert list(record["tasks"]) == ["backup_databases"]
    assert record["task_calls"] == ["backup_databases"]


def test_script_path_points_into_the_repository(loaded):
    module, _ = loaded
    assert module.PROJECT_ROOT == str(REPO)
    assert module.BACKUP_SCRIPT == f"{REPO}/scripts/ops/backup_databases.sh"


# ---- the task ------------------------------------------------------------------------------


def _result(returncode=0, stdout=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout)


def test_task_runs_the_backup_script_through_bash(loaded, backup_task, monkeypatch):
    module, _ = loaded
    run = MagicMock(return_value=_result(0, "dumping\nall done\n"))
    monkeypatch.setattr(module.subprocess, "run", run)
    backup_task()
    run.assert_called_once_with(
        ["bash", module.BACKUP_SCRIPT], capture_output=True, text=True, timeout=1800
    )


def test_task_returns_the_last_output_line(loaded, backup_task, monkeypatch):
    module, _ = loaded
    monkeypatch.setattr(
        module.subprocess, "run", MagicMock(return_value=_result(0, "dumping\nall done\n\n"))
    )
    assert backup_task() == "all done"


def test_task_prints_the_script_output(loaded, backup_task, monkeypatch, capsys):
    module, _ = loaded
    monkeypatch.setattr(module.subprocess, "run", MagicMock(return_value=_result(0, "step 1\n")))
    backup_task()
    assert "step 1" in capsys.readouterr().out


@pytest.mark.parametrize("stdout", ["", "  \n\n"])
def test_task_returns_ok_when_the_script_prints_nothing(loaded, backup_task, monkeypatch, stdout):
    module, _ = loaded
    monkeypatch.setattr(module.subprocess, "run", MagicMock(return_value=_result(0, stdout)))
    assert backup_task() == "ok"


def test_non_zero_exit_raises_with_the_exit_code_and_output(loaded, backup_task, monkeypatch):
    module, _ = loaded
    monkeypatch.setattr(
        module.subprocess, "run", MagicMock(return_value=_result(3, "dump of sportsuite failed"))
    )
    with pytest.raises(RuntimeError) as exc:
        backup_task()
    assert str(exc.value) == "backup failed (exit 3): dump of sportsuite failed"


def test_failure_message_keeps_only_the_last_1500_characters(loaded, backup_task, monkeypatch):
    module, _ = loaded
    output = "A" * 400 + "B" * 1500
    monkeypatch.setattr(module.subprocess, "run", MagicMock(return_value=_result(1, output)))
    with pytest.raises(RuntimeError) as exc:
        backup_task()
    assert str(exc.value) == "backup failed (exit 1): " + "B" * 1500


def test_a_script_timeout_is_not_swallowed(loaded, backup_task, monkeypatch):
    module, _ = loaded
    boom = module.subprocess.TimeoutExpired(cmd="bash", timeout=1800)
    monkeypatch.setattr(module.subprocess, "run", MagicMock(side_effect=boom))
    with pytest.raises(module.subprocess.TimeoutExpired):
        backup_task()
