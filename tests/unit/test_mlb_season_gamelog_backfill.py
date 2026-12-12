"""
Unit tests for mlb.scripts.backfill_season_gamelogs.

The per-role loaders and time.sleep are mocked; only the orchestration is checked.
"""

import logging
import sys
from unittest.mock import MagicMock, patch

import pytest

import mlb.scripts.backfill_season_gamelogs as mod


@pytest.fixture
def loaders():
    with (
        patch.object(mod, "load_pitcher_gamelogs", return_value=11) as pitchers,
        patch.object(mod, "load_batter_gamelogs", return_value=22) as batters,
        patch.object(mod.time, "sleep") as sleep,
    ):
        yield MagicMock(pitchers=pitchers, batters=batters, sleep=sleep)


def test_backfill_both_roles_runs_pitchers_then_batters(loaders):
    assert mod.backfill([2024, 2025]) == {"pitchers": 11, "batters": 22}
    loaders.pitchers.assert_called_once_with([2024, 2025])
    loaders.batters.assert_called_once_with([2024, 2025])
    loaders.sleep.assert_called_once_with(1)


def test_backfill_pitchers_only_skips_batters(loaders):
    assert mod.backfill([2024], role="pitchers") == {"pitchers": 11, "batters": 0}
    loaders.batters.assert_not_called()


def test_backfill_batters_only_skips_pitchers_and_pause(loaders):
    assert mod.backfill([2024], role="batters") == {"pitchers": 0, "batters": 22}
    loaders.pitchers.assert_not_called()
    loaders.sleep.assert_not_called()


def test_backfill_unknown_role_loads_nothing(loaders):
    assert mod.backfill([2024], role="catchers") == {"pitchers": 0, "batters": 0}
    loaders.pitchers.assert_not_called()
    loaders.batters.assert_not_called()


def test_main_passes_seasons_and_role(monkeypatch, caplog):
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "2024", "2025", "--role", "batters"])
    with (
        patch.object(mod, "backfill", return_value={"pitchers": 0, "batters": 5}) as backfill,
        caplog.at_level(logging.INFO, logger=mod.logger.name),
    ):
        mod.main()
    backfill.assert_called_once_with([2024, 2025], role="batters")
    assert "Backfill complete: 0 pitcher logs, 5 batter logs" in caplog.text


def test_main_defaults_to_current_season_and_both_roles(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog"])
    with (
        patch.object(mod, "get_current_season", return_value=2026),
        patch.object(mod, "backfill", return_value={"pitchers": 1, "batters": 2}) as backfill,
    ):
        mod.main()
    backfill.assert_called_once_with([2026], role="both")


def test_main_rejects_unknown_role(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "--role", "catchers"])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2


def test_main_rejects_non_numeric_season(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["prog", "--season", "abc"])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
