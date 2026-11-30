"""Tests for engine.ml.model_training - XGBoost training scaffold.

Covers:
    - Pipeline construction (single + multi-output).
    - Feature/target column extraction.
    - Data preparation (NaN imputation).
    - Training smoke test on synthetic data.
    - MLflow logging produces expected artifacts.
    - Optuna HPO smoke test (minimal trial count).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("mlflow")

from engine.ml.model_training import (
    OptunaConfig,
    TrainingConfig,
    build_pipeline,
    build_preprocessor,
    extract_feature_target_columns,
    prepare_data,
    run_optuna_study,
    split_by_group,
    split_train_val_test_by_group,
    train,
)

# Fixtures


def _make_training_df(n_rows: int = 100) -> pd.DataFrame:
    """Build a minimal synthetic DataFrame for training tests.

    Produces a DataFrame with the same column structure as
    SyntheticDatasetGenerator output, but with random values.
    """
    rng = np.random.default_rng(42)
    regions = [
        "DETROIT_FIRST_WAVE",
        "DETROIT_UR",
        "DREXCIYA",
        "UK_IDM",
        "UK_BRAINDANCE",
        "JAPAN_IDM",
    ]

    region_choices = rng.choice(regions, size=n_rows)
    sub_regions: list[str | None] = [
        rng.choice(["TOKYO", "OSAKA"]) if r == "JAPAN_IDM" else None for r in region_choices
    ]

    return pd.DataFrame(
        {
            "bpm": rng.uniform(60, 200, n_rows),
            "pitch_midi": rng.uniform(36, 96, n_rows),
            "swing": [
                float(rng.uniform(0, 1)) if rng.random() > 0.1 else None for _ in range(n_rows)
            ],
            "region": region_choices.tolist(),
            "sub_region": sub_regions,
            "tuning_hz": rng.choice([432.0, 440.0], size=n_rows).tolist(),
            "freq_pitch_ref": rng.uniform(200, 600, n_rows),
            "freq_bpm_harmonic": rng.uniform(100, 400, n_rows),
            "freq_mains_fundamental": rng.uniform(45, 65, n_rows),
            "swing_amount": rng.uniform(0, 1, n_rows),
            "reverb_decay": rng.uniform(100, 2000, n_rows),
            "reverb_diffusion": rng.uniform(0, 1, n_rows),
            "noise_sub_bass_hz": rng.uniform(20, 80, n_rows),
            "noise_floor_hz": rng.uniform(50, 200, n_rows),
            "noise_floor_db": rng.uniform(-90, 0, n_rows),
            "is_perturbed": [i % 2 == 1 for i in range(n_rows)],
            "perturbation_idx": [i % 2 for i in range(n_rows)],
        }
    )


@pytest.fixture
def tracking_store(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """Point MLflow at a SQLite store in tmp_path for one test.

    MLflow 3 refuses the file store. The URI goes through the environment, which
    monkeypatch restores, rather than mlflow.set_tracking_uri, which would outlive the
    test; artifacts default to ./mlruns, so the working directory moves to tmp_path.
    """
    import mlflow

    uri = f"sqlite:///{tmp_path}/mlflow.db"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.delenv("MLFLOW_REGISTRY_URI", raising=False)
    assert mlflow.get_tracking_uri() == uri, "a tracking URI was set before this test"
    return uri


# Pipeline construction


class TestBuildPipeline:
    """Pipeline construction produces valid scikit-learn Pipelines."""

    def test_single_target_pipeline(self) -> None:
        pipeline = build_pipeline(n_targets=1)
        assert hasattr(pipeline, "fit")
        assert hasattr(pipeline, "predict")
        assert "preprocessor" in pipeline.named_steps
        assert "regressor" in pipeline.named_steps

    def test_multi_target_pipeline(self) -> None:
        from sklearn.multioutput import MultiOutputRegressor

        pipeline = build_pipeline(n_targets=5)
        regressor = pipeline.named_steps["regressor"]
        assert isinstance(regressor, MultiOutputRegressor)

    def test_custom_xgboost_params(self) -> None:
        params = {"n_estimators": 200, "max_depth": 4}
        pipeline = build_pipeline(params, n_targets=1)
        regressor = pipeline.named_steps["regressor"]
        assert regressor.n_estimators == 200
        assert regressor.max_depth == 4

    def test_default_params_applied(self) -> None:
        pipeline = build_pipeline(n_targets=1)
        regressor = pipeline.named_steps["regressor"]
        assert regressor.n_estimators == 500
        assert regressor.max_depth == 6


class TestBuildPreprocessor:
    """Preprocessor handles categorical and numeric features."""

    def test_preprocessor_structure(self) -> None:
        preprocessor = build_preprocessor()
        transformer_names = [name for name, _, _ in preprocessor.transformers]
        assert "cat" in transformer_names
        assert "num" in transformer_names


# Feature / target extraction


class TestExtractColumns:
    """Feature and target column identification."""

    def test_feature_columns(self) -> None:
        df = _make_training_df(10)
        feature_cols, _ = extract_feature_target_columns(df)
        assert "bpm" in feature_cols
        assert "pitch_midi" in feature_cols
        assert "swing" in feature_cols
        assert "region" in feature_cols
        assert "sub_region" in feature_cols

    def test_target_columns(self) -> None:
        df = _make_training_df(10)
        _, target_cols = extract_feature_target_columns(df)
        # tuning_hz is reframed OUT of the target set: deterministic
        # A4 reference, not a learned target. Targets are the freq_* columns only.
        assert "tuning_hz" not in target_cols
        assert "freq_pitch_ref" in target_cols
        assert "freq_bpm_harmonic" in target_cols
        assert all(c.startswith("freq_") for c in target_cols)

    def test_metadata_excluded_from_targets(self) -> None:
        df = _make_training_df(10)
        _, target_cols = extract_feature_target_columns(df)
        assert "is_perturbed" not in target_cols
        assert "perturbation_idx" not in target_cols

    def test_missing_feature_column_raises(self) -> None:
        df = _make_training_df(10).drop(columns=["bpm"])
        with pytest.raises(ValueError, match="Missing feature columns"):
            extract_feature_target_columns(df)


# Data preparation


class TestPrepareData:
    """NaN imputation and feature/target matrix preparation."""

    def test_sub_region_nan_imputed(self) -> None:
        df = _make_training_df(20)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, _ = prepare_data(df, feature_cols, target_cols)
        assert not X["sub_region"].isna().any()
        assert "__NaN__" in X["sub_region"].values

    def test_swing_nan_imputed(self) -> None:
        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, _ = prepare_data(df, feature_cols, target_cols)
        assert not X["swing"].isna().any()

    def test_target_nan_imputed(self) -> None:
        df = _make_training_df(10)
        # Inject NaN into a freq column.
        df.loc[0, "freq_pitch_ref"] = None
        feature_cols, target_cols = extract_feature_target_columns(df)
        _, y = prepare_data(df, feature_cols, target_cols)
        assert not y.isna().any().any()

    def test_output_shapes(self) -> None:
        df = _make_training_df(50)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)
        assert len(X) == 50
        assert len(y) == 50
        assert X.shape[1] == len(feature_cols)
        assert y.shape[1] == len(target_cols)


# Training smoke test


@pytest.mark.usefixtures("tracking_store")
class TestTrain:
    """Training pipeline runs end-to-end on synthetic data."""

    def test_train_smoke(self) -> None:
        """Full training run with MLflow tracking to a temporary SQLite store."""
        df = _make_training_df(200)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)

        from sklearn.model_selection import train_test_split

        X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=42)

        config = TrainingConfig(
            test_size=0.2,
            random_state=42,
            experiment_name="test-smoke",
            registry_name="TestModel",
            xgboost_params={"n_estimators": 10, "max_depth": 3},
        )

        pipeline, metrics = train(X_train, y_train, X_test, y_test, config)

        # Pipeline is fitted.
        assert hasattr(pipeline, "predict")
        predictions = pipeline.predict(X_test)
        assert predictions.shape[0] == len(X_test)

        # Metrics are populated.
        assert "rmse_mean" in metrics
        assert "r2_mean" in metrics
        assert metrics["rmse_mean"] >= 0.0

    def test_train_produces_mlflow_artifacts(self) -> None:
        """MLflow run contains logged model artifact."""
        import mlflow

        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)

        from sklearn.model_selection import train_test_split

        X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=42)

        config = TrainingConfig(
            test_size=0.2,
            random_state=42,
            experiment_name="test-artifacts",
            registry_name="TestArtifactModel",
            xgboost_params={"n_estimators": 10, "max_depth": 3},
        )

        train(X_train, y_train, X_test, y_test, config)

        # Verify MLflow experiment exists.
        experiment = mlflow.get_experiment_by_name("test-artifacts")
        assert experiment is not None

        # Verify at least one run exists.
        runs = mlflow.search_runs(experiment_ids=[experiment.experiment_id])
        assert len(runs) >= 1

        # Verify metrics are logged.
        latest_run = runs.iloc[0]
        assert "metrics.rmse_mean" in latest_run.index
        assert "metrics.r2_mean" in latest_run.index

    def test_train_logs_a_skops_model_that_loads(self) -> None:
        """The registered model is in the skops format with the XGBoost types trusted.

        MLflow 3.14 made skops the default sklearn format, and skops loads only the types it
        is told to trust: without the XGBoost types the save fails, and a format left to the
        default differs between MLflow versions.
        """
        import mlflow
        from mlflow.tracking import MlflowClient

        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)
        config = TrainingConfig(
            experiment_name="test-skops",
            registry_name="TestSkopsModel",
            xgboost_params={"n_estimators": 10, "max_depth": 3},
        )

        train(X.iloc[:80], y.iloc[:80], X.iloc[80:], y.iloc[80:], config)

        (version,) = MlflowClient().search_model_versions("name='TestSkopsModel'")
        uri = f"models:/TestSkopsModel/{version.version}"
        flavor = mlflow.models.get_model_info(uri).flavors["sklearn"]
        assert flavor["serialization_format"] == "skops"
        assert flavor["skops_trusted_types"] == [
            "xgboost.core.Booster",
            "xgboost.sklearn.XGBRegressor",
        ]
        predictions = mlflow.pyfunc.load_model(uri).predict(X.iloc[80:])
        assert predictions.shape == (20, len(target_cols))

    def test_train_names_the_newest_version_challenger_without_a_stage(self) -> None:
        """Each run registers a version under the alias challenger and sets no stage.

        MLflow deprecates registry stages in favour of aliases. challenger follows the
        newest version, so after two runs it names the second. Search results carry no
        aliases, so the alias is read through get_model_version_by_alias.
        """
        from mlflow.tracking import MlflowClient

        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)
        config = TrainingConfig(
            experiment_name="test-alias",
            registry_name="TestAliasModel",
            xgboost_params={"n_estimators": 10, "max_depth": 3},
        )

        train(X.iloc[:80], y.iloc[:80], X.iloc[80:], y.iloc[80:], config)
        train(X.iloc[:80], y.iloc[:80], X.iloc[80:], y.iloc[80:], config)

        client = MlflowClient()
        versions = client.search_model_versions("name='TestAliasModel'")
        assert sorted(int(version.version) for version in versions) == [1, 2]
        assert {version.current_stage for version in versions} == {"None"}
        challenger = client.get_model_version_by_alias("TestAliasModel", "challenger")
        assert int(challenger.version) == 2

    def test_train_logs_by_name_and_registers_the_returned_uri(self) -> None:
        """The model is logged by name and registered from the URI that log_model returns.

        MLflow 3 deprecates artifact_path, and a runs:/ URI is resolved through a search
        for the logged model. MLflow announces both on its own loggers, which do not
        propagate to the root logger, so a handler on the mlflow logger collects them.
        """
        import logging
        from logging.handlers import BufferingHandler

        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)
        config = TrainingConfig(
            experiment_name="test-forms",
            registry_name="TestFormsModel",
            xgboost_params={"n_estimators": 10, "max_depth": 3},
        )
        records = BufferingHandler(capacity=10_000)
        records.setLevel(logging.WARNING)
        mlflow_logger = logging.getLogger("mlflow")
        mlflow_logger.addHandler(records)
        try:
            train(X.iloc[:80], y.iloc[:80], X.iloc[80:], y.iloc[80:], config)
        finally:
            mlflow_logger.removeHandler(records)

        messages = [record.getMessage() for record in records.buffer]
        assert not [message for message in messages if "artifact_path" in message], messages
        assert not [message for message in messages if "has no artifacts" in message], messages

    def test_train_tags_the_run_with_the_dataset_hash(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The run records the hash of its dataset, which /tuning reports as provenance."""
        import mlflow

        monkeypatch.setenv("DVC_DATASET_HASH", "0123456789abcdef0123456789abcdef")
        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)
        config = TrainingConfig(
            experiment_name="test-hash",
            registry_name="TestHashModel",
            xgboost_params={"n_estimators": 10, "max_depth": 3},
        )

        train(X.iloc[:80], y.iloc[:80], X.iloc[80:], y.iloc[80:], config)

        experiment = mlflow.get_experiment_by_name("test-hash")
        runs = mlflow.search_runs(experiment_ids=[experiment.experiment_id])
        assert runs["tags.dvc_dataset_hash"].tolist() == ["0123456789abcdef0123456789abcdef"]

    def test_train_returns_what_a_plain_fit_produces(self) -> None:
        """The pipeline and metrics train() returns are those of a plain fit.

        The DVC train stage writes its outputs from them, so a change to the steps that
        log and register the model cannot change an output, and dvc commit records it.
        """
        df = _make_training_df(100)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)
        params = {"n_estimators": 10, "max_depth": 3}
        config = TrainingConfig(
            experiment_name="test-plain",
            registry_name="TestPlainModel",
            xgboost_params=params,
        )
        X_train, X_test, y_train, y_test = X.iloc[:80], X.iloc[80:], y.iloc[:80], y.iloc[80:]

        pipeline, metrics = train(X_train, y_train, X_test, y_test, config)

        reference = build_pipeline(params, random_state=config.random_state, n_targets=y.shape[1])
        reference.fit(X_train, y_train)
        expected = reference.predict(X_test)
        np.testing.assert_array_equal(pipeline.predict(X_test), expected)
        rmse = np.sqrt(np.mean((y_test.to_numpy() - expected) ** 2, axis=0))
        assert metrics["rmse_mean"] == pytest.approx(float(np.mean(rmse)))


# Optuna HPO smoke test


@pytest.mark.usefixtures("tracking_store")
class TestOptunaStudy:
    """Optuna hyperparameter optimisation smoke test."""

    def test_optuna_smoke(self) -> None:
        """Run 3 Optuna trials and verify best pipeline is returned."""
        df = _make_training_df(200)
        feature_cols, target_cols = extract_feature_target_columns(df)
        X, y = prepare_data(df, feature_cols, target_cols)

        from sklearn.model_selection import train_test_split

        X_tmp, X_test, y_tmp, y_test = train_test_split(X, y, test_size=0.2, random_state=42)
        X_train, X_val, y_train, y_val = train_test_split(
            X_tmp, y_tmp, test_size=0.2, random_state=42
        )

        training_config = TrainingConfig(
            test_size=0.2,
            random_state=42,
            experiment_name="test-optuna",
            registry_name="TestOptunaModel",
        )

        optuna_config = OptunaConfig(
            n_trials=3,
            timeout_seconds=300,
            sampler_seed=42,
            xgboost_ranges={
                "n_estimators_min": 10,
                "n_estimators_max": 50,
                "max_depth_min": 2,
                "max_depth_max": 5,
                "learning_rate_min": 0.05,
                "learning_rate_max": 0.2,
                "subsample_min": 0.7,
                "subsample_max": 1.0,
                "colsample_bytree_min": 0.7,
                "colsample_bytree_max": 1.0,
                "min_child_weight_min": 1,
                "min_child_weight_max": 5,
                "reg_alpha_min": 0.0,
                "reg_alpha_max": 0.5,
                "reg_lambda_min": 0.0,
                "reg_lambda_max": 0.5,
            },
        )

        with patch("optuna.logging.set_verbosity"):
            best_pipeline, best_metrics, study = run_optuna_study(
                X_train,
                y_train,
                X_val,
                y_val,
                X_test,
                y_test,
                training_config,
                optuna_config,
            )

        # Study completed expected trials.
        assert len(study.trials) == 3

        # Best pipeline is fitted.
        predictions = best_pipeline.predict(X_test)
        assert predictions.shape[0] == len(X_test)

        # Best metrics are populated.
        assert "rmse_mean" in best_metrics
        assert best_metrics["rmse_mean"] >= 0.0


# Group-aware split (spec-level leakage prevention - #2)


class TestSplitByGroup:
    """split_by_group keeps every group wholly on one side (acceptance #2)."""

    @staticmethod
    def _make_grouped(n_groups: int, rows_per: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
        """Build X, y, groups mirroring 1 baseline + (rows_per - 1) perturbations."""
        n = n_groups * rows_per
        groups = pd.Series(np.repeat(np.arange(n_groups), rows_per))
        X = pd.DataFrame({"f": np.arange(n, dtype=float)})
        y = pd.DataFrame({"t": np.arange(n, dtype=float)})
        return X, y, groups

    def test_no_group_in_both_partitions(self) -> None:
        """The literal #2 acceptance: no spec_id appears in both partitions."""
        n_groups, rows_per = 10, 11
        X, y, groups = self._make_grouped(n_groups, rows_per)
        X_train, X_test, y_train, y_test = split_by_group(
            X, y, groups, test_size=0.2, random_state=42
        )
        train_groups = set(groups.loc[X_train.index])
        test_groups = set(groups.loc[X_test.index])
        # Disjoint group partitions.
        assert train_groups.isdisjoint(test_groups)
        # Split is at the group level: 20% of 10 groups -> 2 test, 8 train.
        assert len(test_groups) == 2
        assert len(train_groups) == 8
        # Every row accounted for exactly once.
        assert len(X_train) + len(X_test) == n_groups * rows_per
        assert X_train.index.intersection(X_test.index).empty
        # X and y stay row-aligned through the split.
        assert list(X_train.index) == list(y_train.index)
        assert list(X_test.index) == list(y_test.index)

    def test_deterministic(self) -> None:
        """Same random_state -> identical split."""
        X, y, groups = self._make_grouped(8, 11)
        a = split_by_group(X, y, groups, test_size=0.25, random_state=42)
        b = split_by_group(X, y, groups, test_size=0.25, random_state=42)
        assert list(a[1].index) == list(b[1].index)  # X_test rows identical


# Group-aware three-way split (HPO validation split)


class TestSplitTrainValTestByGroup:
    """split_train_val_test_by_group yields three group-disjoint partitions."""

    @staticmethod
    def _make_grouped(n_groups: int, rows_per: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
        """Build X, y, groups mirroring 1 baseline + (rows_per - 1) perturbations."""
        n = n_groups * rows_per
        groups = pd.Series(np.repeat(np.arange(n_groups), rows_per))
        X = pd.DataFrame({"f": np.arange(n, dtype=float)})
        y = pd.DataFrame({"t": np.arange(n, dtype=float)})
        return X, y, groups

    def test_three_way_group_disjoint(self) -> None:
        """No spec_id appears in more than one of train/val/test (acceptance #3)."""
        n_groups, rows_per = 20, 11
        X, y, groups = self._make_grouped(n_groups, rows_per)
        X_train, X_val, X_test, y_train, y_val, y_test = split_train_val_test_by_group(
            X, y, groups, test_size=0.2, val_size=0.2, random_state=42
        )
        g_train = set(groups.loc[X_train.index])
        g_val = set(groups.loc[X_val.index])
        g_test = set(groups.loc[X_test.index])
        # Pairwise disjoint group partitions.
        assert g_train.isdisjoint(g_val)
        assert g_train.isdisjoint(g_test)
        assert g_val.isdisjoint(g_test)
        # All groups partitioned exactly once - none lost, none duplicated.
        assert g_train | g_val | g_test == set(range(n_groups))
        assert len(g_train) + len(g_val) + len(g_test) == n_groups
        # Every row accounted for exactly once.
        assert len(X_train) + len(X_val) + len(X_test) == n_groups * rows_per
        # X and y stay row-aligned within each partition.
        assert list(X_train.index) == list(y_train.index)
        assert list(X_val.index) == list(y_val.index)
        assert list(X_test.index) == list(y_test.index)
        # Train is the largest partition.
        assert len(g_train) > len(g_val)
        assert len(g_train) > len(g_test)

    def test_deterministic(self) -> None:
        """Same random_state -> identical three-way split."""
        X, y, groups = self._make_grouped(20, 11)
        a = split_train_val_test_by_group(
            X, y, groups, test_size=0.2, val_size=0.2, random_state=42
        )
        b = split_train_val_test_by_group(
            X, y, groups, test_size=0.2, val_size=0.2, random_state=42
        )
        assert list(a[2].index) == list(b[2].index)  # X_test rows identical
        assert list(a[1].index) == list(b[1].index)  # X_val rows identical
