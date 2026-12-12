"""Reference distributions: per-feature statistics, building from data, save/load, model features."""

import json
import logging
import pickle

import numpy as np
import pandas as pd
import pytest

from nba.core.reference_distributions import (
    FeatureDistribution,
    ReferenceDistributions,
    build_from_training_dataset,
    build_reference_distributions,
    compute_feature_distribution,
    load_model_features,
)


def _dist(name="f1", **overrides):
    values = dict(
        name=name, mean=10.0, std=2.0, min=4.0, max=16.0, p25=8.5, p50=10.0, p75=11.5,
        missing_rate=0.05, unique_count=40, is_categorical=False,
    )  # fmt: skip
    values.update(overrides)
    return FeatureDistribution(**values)


def test_statistics_of_a_numeric_series_with_one_gap():
    dist = compute_feature_distribution(pd.Series([1, 2, 3, 4, 5, np.nan]), "usage")
    assert dist.name == "usage"
    assert dist.mean == pytest.approx(3.0)
    assert dist.std == pytest.approx(2.5**0.5)  # sample variance 10 / 4
    assert (dist.min, dist.max) == (1.0, 5.0)
    assert (dist.p25, dist.p50, dist.p75) == (2.0, 3.0, 4.0)
    assert dist.missing_rate == pytest.approx(1 / 6)
    assert dist.unique_count == 5


def test_few_distinct_values_mark_a_feature_categorical():
    assert compute_feature_distribution(pd.Series([0, 1] * 10), "flag").is_categorical is True


def test_ten_distinct_values_is_still_categorical_and_eleven_is_not():
    assert compute_feature_distribution(pd.Series(range(10)), "a").is_categorical is True
    assert compute_feature_distribution(pd.Series(range(11)), "b").is_categorical is False


def test_boolean_series_is_converted_to_numbers():
    dist = compute_feature_distribution(pd.Series([True, False, True, True]), "home")
    assert dist.mean == pytest.approx(0.75)
    assert (dist.min, dist.max) == (0.0, 1.0)
    assert dist.unique_count == 2


def test_all_missing_series_gives_zero_statistics_and_full_missing_rate():
    dist = compute_feature_distribution(pd.Series([np.nan, np.nan, np.nan]), "gone")
    assert dist.missing_rate == 1.0
    assert (dist.mean, dist.std, dist.min, dist.max) == (0.0, 0.0, 0.0, 0.0)
    assert dist.unique_count == 0
    assert dist.is_categorical is False


def test_empty_series_counts_as_fully_missing():
    dist = compute_feature_distribution(pd.Series([], dtype=float), "none")
    assert dist.missing_rate == 1.0
    assert dist.unique_count == 0


def test_feature_distribution_dict_round_trip():
    dist = _dist(is_categorical=True)
    assert FeatureDistribution.from_dict(dist.to_dict()) == dist
    assert set(dist.to_dict()) == {
        "name", "mean", "std", "min", "max", "p25", "p50", "p75",
        "missing_rate", "unique_count", "is_categorical",
    }  # fmt: skip


def _stat_key(data):
    """The key under which a saved reference holds its stat type."""
    return next(k for k, v in data.items() if v in ("POINTS", "REBOUNDS", "ASSISTS"))


def test_reference_dict_holds_the_stat_type_under_one_key():
    ref = ReferenceDistributions("POINTS", "2026-01-05T09:00:00-05:00", 120, {"f1": _dist()})
    data = ref.to_dict()
    assert [k for k, v in data.items() if v == "POINTS"] == [_stat_key(data)]
    assert data["training_samples"] == 120
    assert data["features"]["f1"]["mean"] == 10.0


def test_reference_from_dict_without_features_is_empty():
    saved = ReferenceDistributions("ASSISTS", "2026-01-05", 7, {"f1": _dist()}).to_dict()
    del saved["features"]
    ref = ReferenceDistributions.from_dict(saved)
    assert ref.stat_type == "ASSISTS"
    assert ref.features == {}


def test_reference_from_dict_without_its_stat_type_raises():
    with pytest.raises(KeyError):
        ReferenceDistributions.from_dict({"created_at": "x", "training_samples": 1})


def test_reference_save_then_load_returns_an_equal_object(tmp_path):
    ref = ReferenceDistributions("REBOUNDS", "2026-02-01T08:00:00-05:00", 55, {"f1": _dist()})
    target = tmp_path / "rebounds_reference.json"
    ref.save(str(target))
    on_disk = json.loads(target.read_text())
    assert on_disk[_stat_key(on_disk)] == "REBOUNDS"
    assert ReferenceDistributions.load(str(target)) == ref


def test_reference_load_of_a_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        ReferenceDistributions.load(str(tmp_path / "absent.json"))


def test_get_feature_returns_none_for_an_unknown_name():
    ref = ReferenceDistributions("POINTS", "t", 1, {"f1": _dist()})
    assert ref.get_feature("f1").mean == 10.0
    assert ref.get_feature("other") is None


def test_build_reference_skips_columns_that_are_not_in_the_frame(caplog):
    df = pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": [4.0, 4.0, 6.0]})
    with caplog.at_level(logging.WARNING):
        ref = build_reference_distributions(df, ["a", "zzz"], "POINTS")
    assert list(ref.features) == ["a"]
    assert "zzz" in caplog.text
    assert ref.stat_type == "POINTS"
    assert ref.training_samples == 3
    assert ref.created_at.endswith(("-05:00", "-04:00"))


def test_build_reference_defaults_the_stat_type_to_unknown():
    ref = build_reference_distributions(pd.DataFrame({"a": [1.0]}), ["a"])
    assert ref.stat_type == "UNKNOWN"


@pytest.fixture
def training_csv(tmp_path):
    df = pd.DataFrame(
        {
            "player_name": ["A", "B", "C", "D"],
            "game_date": ["2026-01-01"] * 4,
            "opponent_team": ["BOS", "NYK", "BOS", "MIA"],
            "label": [1, 0, 1, 1],
            "avg_pts": [10.0, 20.0, 30.0, 40.0],
            "rest_days": [1, 2, 3, 2],
        }
    )
    path = tmp_path / "training.csv"
    df.to_csv(path, index=False)
    return path


def test_dataset_without_model_features_keeps_only_numeric_feature_columns(training_csv):
    ref = build_from_training_dataset(str(training_csv), "POINTS")
    assert sorted(ref.features) == ["avg_pts", "rest_days"]
    assert ref.training_samples == 4
    assert ref.features["avg_pts"].mean == pytest.approx(25.0)
    assert ref.features["rest_days"].max == 3.0


def test_dataset_with_model_features_keeps_those_found_and_warns_about_the_rest(
    training_csv, caplog
):
    with caplog.at_level(logging.WARNING):
        ref = build_from_training_dataset(
            str(training_csv), "POINTS", model_features=["rest_days", "not_there"]
        )
    assert list(ref.features) == ["rest_days"]
    assert "not_there" in caplog.text


def test_dataset_is_saved_when_an_output_path_is_given(training_csv, tmp_path):
    out = tmp_path / "out.json"
    ref = build_from_training_dataset(str(training_csv), "ASSISTS", str(out))
    assert ReferenceDistributions.load(str(out)) == ref


def test_dataset_writes_nothing_without_an_output_path(training_csv, tmp_path):
    build_from_training_dataset(str(training_csv), "ASSISTS")
    assert not (tmp_path / "out.json").exists()


def test_model_features_are_read_from_the_features_file(tmp_path, monkeypatch):
    monkeypatch.setenv("NBA_MODEL_DIR", str(tmp_path))
    (tmp_path / "points_alpha_features.pkl").write_bytes(pickle.dumps(["f1", "f2", "f3"]))
    assert load_model_features("POINTS", "alpha") == ["f1", "f2", "f3"]


def test_model_features_default_version_file_name(tmp_path, monkeypatch):
    monkeypatch.setenv("NBA_MODEL_DIR", str(tmp_path))
    version = load_model_features.__defaults__[0]
    (tmp_path / f"rebounds_{version}_features.pkl").write_bytes(pickle.dumps(["g1"]))
    assert load_model_features("REBOUNDS") == ["g1"]


def test_model_features_missing_file_raises_with_its_path(tmp_path, monkeypatch):
    monkeypatch.setenv("NBA_MODEL_DIR", str(tmp_path))
    with pytest.raises(FileNotFoundError, match="points_alpha_features.pkl"):
        load_model_features("POINTS", "alpha")
