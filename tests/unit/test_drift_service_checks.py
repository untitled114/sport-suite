"""DriftService: reference loading, single-vector and batch checks, severity labels, status."""

import json
import logging

import numpy as np
import pandas as pd
import pytest

import nba.core.drift_service as drift_service
from nba.core.drift_service import DriftCheckResult, DriftService
from nba.core.reference_distributions import FeatureDistribution, ReferenceDistributions


def _feature(name, mean=0.0, std=1.0, low=-1.0, high=1.0, missing_rate=0.0):
    return FeatureDistribution(
        name=name, mean=mean, std=std, min=low, max=high, p25=mean - std / 2, p50=mean,
        p75=mean + std / 2, missing_rate=missing_rate, unique_count=50,
    )  # fmt: skip


def _write_reference(path, features, stat_type="POINTS"):
    ReferenceDistributions(stat_type, "2026-03-01T08:00:00-05:00", 900, features).save(str(path))
    return str(path)


@pytest.fixture
def service(tmp_path):
    """One feature: mean 10, std 2, range 4..16 (accepted range -2..22 at the default 1.5)."""
    path = _write_reference(tmp_path / "ref.json", {"f": _feature("f", 10.0, 2.0, 4.0, 16.0)})
    return DriftService("points", reference_path=path)


def _many(count):
    """A service with count features g0..g(count-1), each mean 0, std 1, range -1..1."""
    feats = {f"g{i}": _feature(f"g{i}") for i in range(count)}
    return feats


def _service_for(tmp_path, features):
    return DriftService("POINTS", reference_path=_write_reference(tmp_path / "r.json", features))


# ---- loading -------------------------------------------------------------------------------


def test_stat_type_is_upper_cased_and_thresholds_are_kept(tmp_path):
    svc = DriftService("assists", str(tmp_path / "none.json"), 2.5, 0.2, 2.0)
    assert (svc.stat_type, svc.z_threshold, svc.missing_threshold, svc.range_multiplier) == (
        "ASSISTS", 2.5, 0.2, 2.0,
    )  # fmt: skip


def test_reference_is_loaded_from_an_explicit_path(service):
    assert service.reference.stat_type == "POINTS"
    assert list(service.reference.features) == ["f"]


def test_default_reference_file_is_named_after_the_stat_type(tmp_path, monkeypatch):
    monkeypatch.setattr(drift_service, "REFERENCE_DIR", tmp_path)
    _write_reference(tmp_path / "rebounds_reference.json", {"f": _feature("f")}, "REBOUNDS")
    assert DriftService("Rebounds").reference.stat_type == "REBOUNDS"


def test_missing_reference_file_leaves_the_service_without_a_reference(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        svc = DriftService("POINTS", str(tmp_path / "absent.json"))
    assert svc.reference is None
    assert "not found" in caplog.text


@pytest.mark.parametrize("content", ["{not json", json.dumps({"created_at": "x"})])
def test_unreadable_reference_file_is_logged_and_ignored(tmp_path, caplog, content):
    bad = tmp_path / "bad.json"
    bad.write_text(content)
    with caplog.at_level(logging.WARNING):
        svc = DriftService("POINTS", str(bad))
    assert svc.reference is None
    assert "Failed to load" in caplog.text


# ---- result object -------------------------------------------------------------------------


def test_result_percentage_and_dict():
    result = DriftCheckResult("POINTS", "t", 10, 8, drifted_features=["a", "b"], severity="high")
    assert result.has_drift is True
    assert result.drift_percentage == 25.0
    data = result.to_dict()
    assert data["drifted_count"] == 2
    assert data["drift_percentage"] == 25.0
    assert data["has_drift"] is True
    assert data["severity"] == "high"


def test_result_with_nothing_checked_has_zero_percentage():
    result = DriftCheckResult("POINTS", "t", 3, 0)
    assert result.drift_percentage == 0.0
    assert result.has_drift is False


def test_result_percentage_is_rounded_in_the_dict():
    result = DriftCheckResult("POINTS", "t", 3, 3, drifted_features=["a"])
    assert result.drift_percentage == pytest.approx(100 / 3)
    assert result.to_dict()["drift_percentage"] == 33.33


# ---- single vector -------------------------------------------------------------------------


def test_check_without_a_reference_is_unknown(tmp_path):
    svc = DriftService("POINTS", str(tmp_path / "absent.json"))
    result = svc.check_drift({"a": 1.0, "b": 2.0})
    assert (result.severity, result.total_features, result.checked_features) == ("unknown", 2, 0)
    assert result.has_drift is False


def test_value_inside_range_and_threshold_is_not_drift(service):
    result = service.check_drift({"f": 12.0})
    assert result.drifted_features == []
    assert result.severity == "none"
    assert result.checked_features == 1


def test_high_zscore_inside_the_range_is_reported_with_its_score(service):
    # z = |17 - 10| / 2 = 3.5, above 3.0; 17 is inside the accepted range -2..22
    result = service.check_drift({"f": 17.0})
    assert result.drifted_features == ["f"]
    assert result.drift_details["f"]["reasons"] == ["high_zscore_3.5"]
    assert result.drift_details["f"]["value"] == 17.0
    assert result.drift_details["f"]["reference_range"] == [4.0, 16.0]


def test_zscore_exactly_at_the_threshold_is_not_drift(service):
    # z = |16 - 10| / 2 = 3.0, not above 3.0
    assert service.check_drift({"f": 16.0}).drifted_features == []


def test_value_beyond_the_expanded_range_reports_range_and_zscore(service):
    # range 4..16 widened by (16 - 4) * 0.5 = 6 each side; 23 is above 22; z = 13 / 2 = 6.5
    result = service.check_drift({"f": 23.0})
    assert result.drift_details["f"]["reasons"] == ["out_of_range", "high_zscore_6.5"]


def test_value_just_inside_the_expanded_range_is_not_out_of_range(service):
    # 22 is the upper bound (not beyond it); z = 6.0 so only the score fires
    reasons = service.check_drift({"f": 22.0}).drift_details["f"]["reasons"]
    assert reasons == ["high_zscore_6.0"]


def test_value_below_the_expanded_range_is_out_of_range(service):
    reasons = service.check_drift({"f": -3.0}, check_zscore=False).drift_details["f"]["reasons"]
    assert reasons == ["out_of_range"]


def test_range_multiplier_changes_the_accepted_range(tmp_path):
    path = _write_reference(tmp_path / "r.json", {"f": _feature("f", 10.0, 2.0, 4.0, 16.0)})
    tight = DriftService("POINTS", path, range_multiplier=1.0)
    # no widening: 17 is beyond 16
    assert tight.check_drift({"f": 17.0}, check_zscore=False).drifted_features == ["f"]


def test_range_check_can_be_switched_off(service):
    result = service.check_drift({"f": 23.0}, check_range=False)
    assert result.drift_details["f"]["reasons"] == ["high_zscore_6.5"]


def test_zscore_check_can_be_switched_off(service):
    assert service.check_drift({"f": 17.0}, check_zscore=False).drifted_features == []


def test_zero_std_feature_skips_the_zscore_check(tmp_path):
    # range 0..10 widened to -5..15; 12 is inside, and a zero std would divide by zero
    svc = _service_for(tmp_path, {"c": _feature("c", 5.0, 0.0, 0.0, 10.0)})
    assert svc.check_drift({"c": 12.0}).drifted_features == []


def test_zero_std_feature_still_gets_the_range_check(tmp_path):
    svc = _service_for(tmp_path, {"c": _feature("c", 5.0, 0.0, 0.0, 10.0)})
    result = svc.check_drift({"c": 16.0})
    assert result.drift_details["c"]["reasons"] == ["out_of_range"]


def test_unknown_feature_is_listed_as_missing_and_not_checked(service):
    result = service.check_drift({"f": 10.0, "other": 1.0})
    assert result.missing_features == ["other"]
    assert result.checked_features == 1
    assert result.total_features == 2


@pytest.mark.parametrize("empty", [None, float("nan"), np.nan])
def test_value_missing_where_training_rarely_missed_is_drift(tmp_path, empty):
    svc = _service_for(tmp_path, {"f": _feature("f", 10.0, 2.0, 4.0, 16.0, missing_rate=0.02)})
    result = svc.check_drift({"f": empty})
    assert result.drifted_features == ["f"]
    detail = result.drift_details["f"]
    assert detail["value"] is None
    assert detail["reasons"] == ["unexpected_missing"]
    assert detail["reference_mean"] == 10.0


def test_value_missing_where_training_often_missed_is_not_drift(tmp_path):
    svc = _service_for(tmp_path, {"f": _feature("f", missing_rate=0.3)})
    result = svc.check_drift({"f": None})
    assert result.drifted_features == []
    assert result.checked_features == 1


def test_missing_rate_equal_to_the_threshold_is_not_unexpected(tmp_path):
    svc = _service_for(tmp_path, {"f": _feature("f", missing_rate=0.1)})
    assert svc.check_drift({"f": None}).drifted_features == []


def test_missing_check_can_be_switched_off(tmp_path):
    svc = _service_for(tmp_path, {"f": _feature("f", missing_rate=0.0)})
    assert svc.check_drift({"f": None}, check_missing=False).drifted_features == []


def test_integer_values_are_accepted(service):
    assert service.check_drift({"f": 30}).drift_details["f"]["value"] == 30.0


# ---- severity labels -----------------------------------------------------------------------


def _severity(tmp_path, count, drifting):
    svc = _service_for(tmp_path, _many(count))
    values = {f"g{i}": (50.0 if i < drifting else 0.0) for i in range(count)}
    return svc.check_drift(values)


@pytest.mark.parametrize(
    "count, drifting, label",
    [
        (10, 0, "none"),
        (11, 1, "low"),  # 9.09 percent
        (10, 1, "medium"),  # exactly 10 percent
        (6, 1, "medium"),  # 16.67 percent
        (10, 2, "high"),  # exactly 20 percent
        (4, 4, "high"),
    ],
)
def test_single_vector_severity_follows_the_percentage_bands(tmp_path, count, drifting, label):
    assert _severity(tmp_path, count, drifting).severity == label


def test_all_unknown_features_give_severity_none_not_unknown(service):
    result = service.check_drift({"x": 1.0})
    assert result.checked_features == 0
    assert result.severity == "none"


# ---- batch ---------------------------------------------------------------------------------


def _batch(service, values):
    return service.check_batch_drift(pd.DataFrame({"f": values}))


def test_batch_without_reference_is_unknown(tmp_path):
    svc = DriftService("POINTS", str(tmp_path / "absent.json"))
    result = svc.check_batch_drift(pd.DataFrame({"a": [1.0], "b": [2.0]}))
    assert (result.severity, result.total_features, result.checked_features) == ("unknown", 2, 0)


def test_empty_batch_is_unknown(service):
    result = service.check_batch_drift(pd.DataFrame({"f": []}))
    assert (result.severity, result.checked_features, result.total_features) == ("unknown", 0, 1)


def test_batch_matching_the_reference_is_clean(service):
    # mean 10, sample std sqrt(8/3) = 1.633; ratio to 2 is 0.82
    result = _batch(service, [8.0, 10.0, 12.0, 10.0])
    assert result.drifted_features == []
    assert result.severity == "none"


def test_batch_mean_shift_is_reported_with_its_score(service):
    # values 17, 19, 21, 19: mean 19, sample std sqrt(8/3); shift |19 - 10| / 2 = 4.5
    result = _batch(service, [17.0, 19.0, 21.0, 19.0])
    detail = result.drift_details["f"]
    assert detail["reasons"] == ["mean_shift_4.5"]
    assert detail["batch_mean"] == pytest.approx(19.0)
    assert detail["batch_std"] == pytest.approx((8 / 3) ** 0.5)
    assert detail["reference_std"] == 2.0


def test_batch_with_a_much_wider_spread_reports_variance_change(service):
    # values 0, 20, 10, 10: mean 10, sample std sqrt(200/3) = 8.165; ratio 4.08
    result = _batch(service, [0.0, 20.0, 10.0, 10.0])
    assert result.drift_details["f"]["reasons"] == ["variance_change_4.08"]


def test_batch_with_no_spread_reports_a_zero_variance_ratio(service):
    result = _batch(service, [10.0, 10.0, 10.0])
    assert result.drift_details["f"]["reasons"] == ["variance_change_0.00"]


def test_batch_reports_both_reasons_in_order(service):
    # values 29, 31: mean 30, sample std 1.414; shift 10.0; ratio 0.71 is inside 0.5..2
    assert _batch(service, [29.0, 31.0]).drift_details["f"]["reasons"] == ["mean_shift_10.0"]
    # values 30, 30: mean shift 10.0 and ratio 0.00
    reasons = _batch(service, [30.0, 30.0]).drift_details["f"]["reasons"]
    assert reasons == ["mean_shift_10.0", "variance_change_0.00"]


def test_batch_std_ratio_inside_the_accepted_band_is_clean(tmp_path):
    # reference std 1; values -1, 1 have sample std sqrt(2) = 1.414, ratio inside 0.5..2
    svc = _service_for(tmp_path, {"f": _feature("f", 0.0, 1.0)})
    assert svc.check_batch_drift(pd.DataFrame({"f": [-1.0, 1.0]})).drifted_features == []


def test_batch_ignores_missing_values_when_averaging(service):
    result = _batch(service, [8.0, np.nan, 12.0, 10.0, np.nan])
    assert result.drifted_features == []
    assert result.checked_features == 1


def test_batch_column_with_only_missing_values_is_counted_but_not_judged(service):
    result = _batch(service, [np.nan, np.nan])
    assert result.checked_features == 1
    assert result.drifted_features == []
    assert result.severity == "none"


def test_batch_lists_columns_without_a_reference_as_missing(service):
    df = pd.DataFrame({"f": [8.0, 10.0, 12.0], "extra": [1.0, 2.0, 3.0]})
    result = service.check_batch_drift(df)
    assert result.missing_features == ["extra"]
    assert result.total_features == 2
    assert result.checked_features == 1


def test_batch_zero_std_reference_skips_both_checks(tmp_path):
    svc = _service_for(tmp_path, {"c": _feature("c", 5.0, 0.0, 5.0, 5.0)})
    assert svc.check_batch_drift(pd.DataFrame({"c": [50.0, 60.0]})).drifted_features == []


@pytest.mark.parametrize(
    "count, drifting, label",
    [(10, 0, "none"), (11, 1, "low"), (10, 1, "medium"), (5, 1, "high")],
)
def test_batch_severity_follows_the_percentage_bands(tmp_path, count, drifting, label):
    svc = _service_for(tmp_path, _many(count))
    df = pd.DataFrame(
        {f"g{i}": ([50.0, 50.0] if i < drifting else [-1.0, 1.0]) for i in range(count)}
    )
    assert svc.check_batch_drift(df).severity == label


# ---- alerts and status ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "severity, expected",
    [("none", False), ("low", False), ("unknown", False), ("medium", True), ("high", True)],
)
def test_only_medium_and_high_severity_alert(service, severity, expected):
    result = DriftCheckResult("POINTS", "t", 1, 1, severity=severity)
    assert service.should_alert(result) is expected


def test_status_without_a_reference(tmp_path):
    svc = DriftService("points", str(tmp_path / "absent.json"))
    assert svc.get_status() == {"stat_type": "POINTS", "status": "no_reference", "features": 0}


def test_status_with_a_reference(service):
    assert service.get_status() == {
        "stat_type": "POINTS",
        "status": "ready",
        "features": 1,
        "reference_created": "2026-03-01T08:00:00-05:00",
        "training_samples": 900,
        "thresholds": {"z_threshold": 3.0, "missing_threshold": 0.1, "range_multiplier": 1.5},
    }
