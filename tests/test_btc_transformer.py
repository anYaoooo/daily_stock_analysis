# -*- coding: utf-8 -*-
"""Deterministic contracts for the offline BTC Transformer research module."""

from datetime import datetime, timedelta, timezone
import json

import numpy as np
import pandas as pd
import pytest

torch = pytest.importorskip("torch")

from src.services.btc_transformer import (  # noqa: E402
    ITransformerBackbone,
    MultiTaskTransformer,
    PatchTSTBackbone,
    TransformerFeatureConfig,
    TransformerTrainingConfig,
    WalkForwardTransformerTrainer,
    build_sequences,
    build_transformer_feature_frame,
    derive_trade_signal,
    save_research_artifacts,
    walk_forward_sequence_splits,
)
from src.services.btc_transformer.dataset import SequenceData  # noqa: E402
from src.services.btc_transformer.trainer import (  # noqa: E402
    _correlation_metrics,
    _direction_summary_metrics,
    _fit_target_scales,
    _inverse_target,
    _prior_correct_direction_logits,
    _scale_targets,
    _summarize_trading,
    _trading_metrics,
)

from scripts.train_btc_transformer import _merge_binance_funding, build_arg_parser  # noqa: E402


def _bars(count: int = 180) -> pd.DataFrame:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    close = 90_000.0
    rows = []
    for index in range(count):
        open_price = close
        close *= 1.0 + 0.001 * np.sin(index / 7.0) + 0.0002
        rows.append(
            {
                "date": start + timedelta(minutes=index * 5),
                "open": open_price,
                "high": max(open_price, close) * 1.001,
                "low": min(open_price, close) * 0.999,
                "close": close,
                "volume": 1000.0 + index % 11,
            }
        )
    frame = pd.DataFrame(rows)
    frame.attrs["fetched_at"] = (start + timedelta(minutes=count * 5 + 5)).isoformat()
    return frame


def test_binance_funding_merge_is_delayed_and_does_not_overwrite_okx(tmp_path) -> None:
    bars = _bars(12)
    bars["date"] = pd.date_range(bars.iloc[0]["date"], periods=len(bars), freq="1h", tz="UTC")
    bars["funding_rate"] = 0.0001
    funding = pd.DataFrame({"date": [bars.iloc[0]["date"], bars.iloc[8]["date"]], "fundingRate": [0.002, -0.001]})
    path = tmp_path / "funding.csv"
    funding.to_csv(path, index=False)
    merged = _merge_binance_funding(bars, path)
    assert merged.loc[0, "funding_rate_binance"] != merged.loc[1, "funding_rate_binance"]
    assert pd.isna(merged.loc[0, "funding_rate_binance"])
    assert merged.loc[1, "funding_rate_binance"] == pytest.approx(0.002)
    assert merged.loc[9, "funding_rate_binance"] == pytest.approx(-0.001)
    assert merged["funding_rate"].eq(0.0001).all()


def test_feature_frame_filters_open_bar_and_keeps_future_targets_separate() -> None:
    bars = _bars()
    bars.attrs["fetched_at"] = bars.iloc[-1]["date"] + pd.Timedelta(minutes=2)
    frame = build_transformer_feature_frame(
        bars,
        config=TransformerFeatureConfig(horizons={"15m": 3}, sequence_length=32, bar_hours=5 / 60),
    )
    assert len(frame) == len(bars) - 1
    assert frame.iloc[-1]["date"] == bars.iloc[-2]["date"]
    assert all(column.startswith("feature_") or column.startswith("target_") or column in {"date", "reference_close"} for column in frame)


def test_feature_frame_maps_sparse_okx_derivatives_and_emits_missing_masks() -> None:
    bars = _bars(80)
    bars["funding_rates"] = ["[]"] * len(bars)
    bars.loc[::8, "funding_rates"] = "[0.0002]"
    bars["mark_close"] = bars["close"] * 1.001
    frame = build_transformer_feature_frame(
        bars,
        config=TransformerFeatureConfig(horizons={"1h": 1}, sequence_length=16, bar_hours=5 / 60),
    )
    assert "feature_funding_rate" in frame
    assert "feature_funding_rate_missing" in frame
    assert "feature_mark_close_basis" in frame
    assert frame["feature_funding_rate"].notna().all()
    assert frame["feature_funding_rate_missing"].max() == 1.0


def test_feature_frame_does_not_manufacture_absent_optional_channels() -> None:
    frame = build_transformer_feature_frame(
        _bars(80),
        config=TransformerFeatureConfig(horizons={"1h": 1}, sequence_length=16, bar_hours=5 / 60),
    )
    assert "feature_funding_rate" not in frame
    assert "feature_funding_rate_missing" not in frame
    assert "feature_open_interest" not in frame
    assert "feature_open_interest_missing" not in frame


def test_state_features_cover_multiscale_derivatives_without_forward_fill_leakage() -> None:
    bars = _bars(220)
    bars["open_interest"] = np.linspace(100.0, 120.0, len(bars))
    bars.loc[100:, "open_interest"] = np.nan
    bars["funding_rate"] = np.where(np.arange(len(bars)) % 8 == 0, 0.001, np.nan)
    bars["liquidation_long"] = np.where(np.arange(len(bars)) % 12 == 0, 10.0, np.nan)
    bars["liquidation_short"] = np.where(np.arange(len(bars)) % 15 == 0, 8.0, np.nan)
    frame = build_transformer_feature_frame(
        bars,
        config=TransformerFeatureConfig(horizons={"1h": 1}, sequence_length=32, bar_hours=5 / 60, state_features=True),
    )
    assert "feature_state_realized_vol_24h" in frame
    assert "feature_state_open_interest_coverage_24h" in frame
    assert "feature_state_liquidation_imbalance" in frame
    # OI snapshots expire after the configured age cap instead of being carried indefinitely.
    assert frame.loc[150, "feature_state_open_interest_available"] == 0.0
    assert frame.loc[150, "feature_open_interest"] == 0.0
    assert frame.loc[150, "feature_open_interest_missing"] == 1.0


def test_cli_exposes_state_features_and_label_sweep() -> None:
    args = build_arg_parser().parse_args(["--state-features", "--neutral-band-multipliers", "0.5,1,2"])
    assert args.state_features is True
    assert args.neutral_band_multipliers == [0.5, 1.0, 2.0]


def test_state_features_are_prefix_invariant_and_do_not_repeat_liquidations():
    bars = _bars(250)
    bars["date"] = pd.date_range("2025-01-01", periods=250, freq="1h", tz="UTC")
    bars.attrs.clear()
    bars["oi"] = np.arange(250) + 1000.0
    bars["funding_rate"] = np.sin(np.arange(250)) * 0.001
    bars["liquidation_long"] = 0.0
    bars["liquidation_short"] = 0.0
    bars.loc[190, "liquidation_long"] = 100.0
    bars.loc[191, ["liquidation_long", "liquidation_short"]] = np.nan
    cfg = TransformerFeatureConfig(horizons={"h": 1}, bar_hours=1, state_features=True)
    full = build_transformer_feature_frame(bars, config=cfg)
    prefix = build_transformer_feature_frame(bars.iloc[:210], config=cfg)
    columns = [c for c in full if c.startswith("feature_state_")]
    pd.testing.assert_frame_equal(full.loc[:209, columns], prefix[columns])
    assert full.loc[191, "feature_state_liquidation_long_available"] == 0
    assert full.loc[191, "feature_liquidation_long"] == 0
    assert full.loc[191, "feature_state_liquidation_long_sum_log1p_4h"] == 0
    assert full.loc[200, "feature_state_liquidation_long_sum_log1p_4h"] == 0
    assert full.loc[200, "feature_state_open_interest_change_4h"] == pytest.approx(1200 / 1196 - 1)


def test_relabel_preserves_regression_and_inclusive_neutral_boundaries():
    from src.services.btc_transformer.features import relabel_transformer_frame
    frame = pd.DataFrame({"target_return_h": [-0.02, -0.01, 0.0, 0.01, 0.02, np.nan],
                          "target_volatility_h": [0.001] * 6})
    cfg = TransformerFeatureConfig(horizons={"h": 1}, neutral_band=0.01, neutral_bands={})
    narrow = relabel_transformer_frame(frame, cfg)
    wide = relabel_transformer_frame(frame, TransformerFeatureConfig(horizons={"h": 1}, neutral_band=0.02))
    pd.testing.assert_series_equal(narrow.target_return_h, wide.target_return_h)
    assert narrow.target_direction_h.iloc[:5].tolist() == [-1, 0, 0, 0, 1]
    assert wide.target_direction_h.iloc[:5].tolist() == [0, 0, 0, 0, 0]
    assert pd.isna(narrow.target_direction_h.iloc[-1])


def test_dense_requested_folds_never_overlap_or_calibrate_on_unrealized_labels():
    splits = walk_forward_sequence_splits(200, min_train_samples=50, validation_samples=40,
                                         folds=12, purge_samples=24)
    assert len(splits) == 2
    assert splits[-1]["validation_end"] == 200
    for previous, current in zip(splits, splits[1:]):
        assert previous["validation_end"] + 24 <= current["validation_start"]


def test_label_sweep_runs_real_models_on_same_windows():
    from src.services.btc_transformer.research import run_label_sweep
    bars = _bars(290)
    cfg = TransformerTrainingConfig(
        feature=TransformerFeatureConfig(horizons={"h": 1}, neutral_band=0.001, sequence_length=8),
        epochs=1, folds=2, min_train_samples=24, validation_samples=8, purge_samples=2,
        d_model=8, n_heads=2, layers=1, patch_length=8, stride=8,
    )
    result = run_label_sweep(bars, config=cfg, multipliers=[0.5, 2])
    first, second = result["runs"]
    assert first["walk_forward"] == second["walk_forward"]
    assert first["forecasts"] == second["forecasts"] == {}
    assert len(first["fold_evaluations"]["h"]) == 2
    left, right = first["oof_predictions"]["h"], second["oof_predictions"]["h"]
    assert [r["actual_return"] for r in left] == [r["actual_return"] for r in right]
    assert [r["actual_direction"] for r in left] != [r["actual_direction"] for r in right]
    assert len({r["timestamp"] for r in left}) == 16


def test_research_artifact_saves_oof_as_per_sample_jsonl(tmp_path) -> None:
    payload = {
        "research_only": True,
        "participates_in_decision": False,
        "eligible_for_promotion": False,
        "runs": [{
            "architecture": "patchtst",
            "seed": 7,
            "feature_set": "full",
            "removed_feature": None,
            "oof_predictions": {
                "1h": [{"fold": 1, "sample_index": 42, "predicted_return": 0.01}],
            },
        }],
    }
    summary_path = tmp_path / "summary.json"
    oof_path = tmp_path / "oof.jsonl"

    compact = save_research_artifacts(payload, summary_path, oof_path=oof_path)

    assert "oof_predictions" not in compact["runs"][0]
    assert compact["oof_prediction_count"] == 1
    row = json.loads(oof_path.read_text(encoding="utf-8"))
    assert row["architecture"] == "patchtst"
    assert row["horizon"] == "1h"
    assert row["sample_index"] == 42


def test_neutral_band_can_vary_by_horizon() -> None:
    config = TransformerFeatureConfig(
        horizons={"1h": 1, "4h": 4},
        neutral_band=0.002,
        neutral_bands={"4h": 0.01},
    )
    assert config.neutral_band_for("1h") == pytest.approx(0.002)
    assert config.neutral_band_for("4h") == pytest.approx(0.01)


def test_sequence_dataset_shapes_and_label_encoding() -> None:
    frame = build_transformer_feature_frame(
        _bars(360),
        config=TransformerFeatureConfig(horizons={"15m": 3, "1h": 12}, sequence_length=32, bar_hours=5 / 60),
    )
    data = build_sequences(frame, sequence_length=32, horizons={"15m": 3, "1h": 12})
    assert data.features.ndim == 3
    assert data.features.shape[1] == 32
    assert data.features.shape[2] == len(data.feature_names)
    assert set(np.unique(data.directions["15m"])).issubset({0, 1, 2})
    assert set(np.unique(data.regimes["1h"])).issubset({0, 1, 2, 3})


def _sequence_frame(count=12, minutes=60):
    return pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=count, freq=pd.Timedelta(minutes=minutes), tz="UTC"),
        "feature_value": np.arange(count, dtype=float),
        "target_return_h": np.arange(count, dtype=float) / 100,
        "target_volatility_h": 0.01,
        "target_direction_h": 1.0,
        "target_regime_h": "trend_up",
    })


@pytest.mark.parametrize("minutes", [5, 60])
@pytest.mark.parametrize("damage", ["nan", "inf", "removed"])
def test_sequence_builder_does_not_compress_missing_time_rows(minutes, damage) -> None:
    frame = _sequence_frame(minutes=minutes)
    if damage == "removed":
        frame = frame.drop(index=5)
    else:
        frame.loc[5, "feature_value"] = np.nan if damage == "nan" else np.inf
    data = build_sequences(frame, sequence_length=3, horizons={"h": 1}, bar_hours=minutes / 60)
    ends = data.features[:, -1, 0].astype(int)
    assert ends.tolist() == [2, 3, 4, 8, 9, 10, 11]
    np.testing.assert_array_equal(np.diff(data.features[:, :, 0], axis=1), 1)
    np.testing.assert_allclose(data.returns["h"], ends / 100)


def test_missing_label_excludes_only_its_decision_not_feature_history():
    frame = _sequence_frame()
    frame.loc[5, ["target_direction_h", "target_return_h"]] = np.nan
    data = build_sequences(frame, sequence_length=3, horizons={"h": 1})
    assert data.features[:, -1, 0].tolist() == [2, 3, 4, 6, 7, 8, 9, 10, 11]


@pytest.mark.parametrize("damage", ["nan", "inf", "removed"])
def test_latest_window_cannot_fall_back_to_stale_history(damage):
    from src.services.btc_transformer.dataset import latest_sequence
    frame = _sequence_frame()
    if damage == "removed":
        frame = frame.drop(index=10)
    else:
        frame.loc[11, "feature_value"] = np.nan if damage == "nan" else np.inf
    with pytest.raises(ValueError, match="continuous and complete"):
        latest_sequence(frame, sequence_length=3, feature_columns=["feature_value"], bar_hours=1)


def test_latest_window_can_start_immediately_after_a_gap():
    from src.services.btc_transformer.dataset import latest_sequence
    frame = _sequence_frame().drop(index=8)
    values, timestamp = latest_sequence(frame, sequence_length=3, feature_columns=["feature_value"], bar_hours=1)
    assert values[:, 0].tolist() == [9, 10, 11]
    assert timestamp == frame.iloc[-1].date


@pytest.mark.parametrize("minutes", [5, 60])
def test_feature_labels_keep_configured_duration_across_missing_bars(minutes):
    bars = _bars(40)
    bars["date"] = pd.date_range("2025-01-01", periods=40, freq=pd.Timedelta(minutes=minutes), tz="UTC")
    bars.attrs.clear()
    frame = build_transformer_feature_frame(
        bars.drop(index=11), config=TransformerFeatureConfig(horizons={"h": 2}, bar_hours=minutes / 60),
    )
    assert len(frame) == 40
    assert pd.isna(frame.loc[11, "reference_close"])
    assert pd.isna(frame.loc[10, "target_return_h"])
    assert pd.isna(frame.loc[10, "target_direction_h"])
    assert frame.loc[12, "target_return_h"] == pytest.approx(np.log(bars.loc[14, "close"] / bars.loc[12, "close"]))
    assert pd.isna(frame.loc[10, "target_volatility_h"])
    assert pd.isna(frame.loc[10, "target_regime_h"])


def test_feature_builder_preserves_invalid_last_bar_as_missing():
    bars = _bars(40)
    bars.loc[39, "close"] = np.nan
    frame = build_transformer_feature_frame(bars)
    assert len(frame) == 40
    assert frame.iloc[-1].date == bars.iloc[-1].date
    assert pd.isna(frame.iloc[-1].reference_close)


def test_trainer_reports_incomplete_latest_window_without_stale_forecast():
    frame = _sequence_frame(60)
    frame.loc[59, "feature_value"] = np.nan
    config = TransformerTrainingConfig(
        feature=TransformerFeatureConfig(horizons={"h": 1}, sequence_length=8, bar_hours=1),
        epochs=1, min_train_samples=24, validation_samples=4, purge_samples=2,
        folds=1, d_model=8, n_heads=2, layers=1, patch_length=4, stride=2,
    )
    result = WalkForwardTransformerTrainer(config).build(pd.DataFrame(), feature_frame=frame)
    assert result["data_quality"] == "insufficient"
    assert "latest window" in result["reason"]
    assert result["forecasts"] == {}
    assert result["evaluations"]["h"]["samples"] == 4


def test_research_ablation_keeps_invalid_time_steps(monkeypatch):
    from src.services.btc_transformer import research
    frame = _sequence_frame(50)
    frame["feature_aux"] = frame.feature_value + 1
    frame.loc[17, "feature_aux"] = np.nan
    monkeypatch.setattr(research, "build_transformer_feature_frame", lambda *a, **kw: frame)
    observed = []

    def build(self, bars, *, feature_frame, feature_columns, **kwargs):
        assert len(feature_frame) == 50
        data = build_sequences(feature_frame, sequence_length=8, horizons={"h": 1}, feature_columns=feature_columns, bar_hours=1)
        observed.append(data.timestamps)
        assert not any(frame.loc[17, "date"] <= stamp <= frame.loc[24, "date"] for stamp in data.timestamps)
        return {"data_quality": "available", "walk_forward": {"folds": []}}

    monkeypatch.setattr(research.WalkForwardTransformerTrainer, "build", build)
    research.run_research_experiment(
        pd.DataFrame(), config=TransformerTrainingConfig(epochs=20),
        architectures=("fusion",), seeds=(7, 13, 29, 43, 71),
        ablation_features=("feature_aux",),
    )
    assert len(observed) == 10
    assert all(np.array_equal(observed[0], dates) for dates in observed)


def test_latest_sequence_rejects_a_gap_in_the_latest_window() -> None:
    frame = build_transformer_feature_frame(
        _bars(380),
        config=TransformerFeatureConfig(horizons={"15m": 3}, sequence_length=32, bar_hours=5 / 60),
    )
    frame.loc[frame.index[-4], "feature_log_return_1"] = np.nan
    with pytest.raises(ValueError, match="continuous and complete"):
        from src.services.btc_transformer.dataset import latest_sequence
        latest_sequence(frame, sequence_length=32, feature_columns=["feature_log_return_1"], bar_hours=5 / 60)


def test_backbones_and_fusion_emit_all_multi_task_heads() -> None:
    inputs = torch.randn(2, 32, 6)
    assert PatchTSTBackbone(feature_count=6, sequence_length=32, patch_length=8, stride=4, d_model=16, n_heads=4, layers=1)(inputs).shape == (2, 16)
    assert ITransformerBackbone(feature_count=6, sequence_length=32, d_model=16, n_heads=4, layers=1)(inputs).shape == (2, 16)
    outputs = MultiTaskTransformer(feature_count=6, sequence_length=32, horizons=("15m", "1h"), architecture="fusion", d_model=16, n_heads=4, layers=1)(inputs)
    assert set(outputs) == {"return", "volatility", "direction", "regime"}
    assert outputs["direction"]["1h"].shape == (2, 3)
    assert outputs["regime"]["15m"].shape == (2, 4)


def test_walk_forward_sequence_splits_preserve_purge_gap() -> None:
    splits = walk_forward_sequence_splits(500, min_train_samples=200, validation_samples=40, folds=3, purge_samples=48)
    assert len(splits) == 3
    assert all(item["train_end"] + item["purge_samples"] <= item["validation_start"] for item in splits)
    assert all(item["train_start"] == 0 for item in splits)


def test_training_config_purge_covers_longest_horizon() -> None:
    config = TransformerTrainingConfig(
        feature=TransformerFeatureConfig(horizons={"1h": 1, "24h": 100}, sequence_length=32),
        purge_samples=2,
    )
    assert config.purge_samples == 100


def test_trade_signal_abstains_until_cost_confidence_and_direction_agree() -> None:
    low_confidence = derive_trade_signal([0.34, 0.33, 0.33], 0.02, trading_cost_bps=10, min_signal_edge_bps=5, confidence_threshold=0.55)
    assert low_confidence["action"] == "hold"
    assert low_confidence["reason"] == "low_confidence"

    conflicting = derive_trade_signal([0.10, 0.10, 0.80], -0.02, trading_cost_bps=10, min_signal_edge_bps=5, confidence_threshold=0.55)
    assert conflicting["action"] == "hold"
    assert conflicting["reason"] == "return_direction_conflict"

    signal = derive_trade_signal([0.10, 0.10, 0.80], 0.02, trading_cost_bps=10, min_signal_edge_bps=5, confidence_threshold=0.55)
    assert signal["action"] == "long"
    assert signal["reason"] == "cost_aware_signal"

    invalid_return = derive_trade_signal([0.10, 0.10, 0.80], float("nan"))
    assert invalid_return == {"action": "hold", "reason": "invalid_predicted_return"}


def test_trading_metrics_use_non_overlapping_decision_stride() -> None:
    logits = np.tile(np.array([[0.0, -2.0, 2.0]]), (8, 1))
    actual_returns = np.full(8, 0.01, dtype=float)
    predicted_returns = np.full(8, 0.02, dtype=float)
    net_returns, signal_mask = _trading_metrics(
        actual_returns,
        predicted_returns,
        logits,
        trading_cost_bps=10.0,
        min_signal_edge_bps=5.0,
        confidence_threshold=0.55,
        decision_stride=4,
    )
    summary = _summarize_trading(net_returns, signal_mask)
    assert len(net_returns) == 2
    assert summary["decision_samples"] == 2
    assert summary["trades"] == 2


def test_trading_metrics_can_apply_prior_fold_temperature() -> None:
    logits = np.array([[0.0, 0.0, 2.0]], dtype=float)
    actual_returns = np.array([0.01], dtype=float)
    predicted_returns = np.array([0.02], dtype=float)
    _, uncalibrated_mask = _trading_metrics(
        actual_returns,
        predicted_returns,
        logits,
        trading_cost_bps=10.0,
        min_signal_edge_bps=5.0,
        confidence_threshold=0.65,
    )
    _, calibrated_mask = _trading_metrics(
        actual_returns,
        predicted_returns,
        logits,
        trading_cost_bps=10.0,
        min_signal_edge_bps=5.0,
        confidence_threshold=0.65,
        probability_temperature=3.0,
    )
    assert bool(uncalibrated_mask[0]) is True
    assert bool(calibrated_mask[0]) is False


def test_training_config_exposes_cost_aware_signal_defaults() -> None:
    config = TransformerTrainingConfig()
    assert config.class_weighted_loss is True
    assert config.class_weight_power == pytest.approx(0.5)
    assert config.min_train_samples == 5000
    assert config.epochs == 30
    assert config.return_loss_weight == 1.0
    assert config.volatility_loss_weight == 0.3
    assert config.direction_loss_weight == 1.0
    assert config.regime_loss_weight == 0.0
    assert config.trading_cost_bps == 10.0
    assert config.min_signal_edge_bps == 5.0
    assert config.signal_confidence_threshold == 0.55
    assert config.direction_consistency_weight == 0.0


def test_transformer_cli_exposes_training_device() -> None:
    args = build_arg_parser().parse_args(["--device", "cuda:0"])
    assert args.device == "cuda:0"


def test_transformer_cli_exposes_neutral_band() -> None:
    args = build_arg_parser().parse_args(["--neutral-band-bps", "35"])
    assert args.neutral_band_bps == 35


def test_transformer_cli_exposes_horizon_neutral_bands() -> None:
    args = build_arg_parser().parse_args(["--neutral-band-bps-by-horizon", "1h:25,24h:100"])
    assert args.neutral_band_bps_by_horizon == {"1h": 25.0, "24h": 100.0}


def test_transformer_cli_enables_class_weighting_explicitly() -> None:
    assert build_arg_parser().parse_args([]).class_weighted_loss is True
    assert build_arg_parser().parse_args(["--class-weighted-loss"]).class_weighted_loss is True
    assert build_arg_parser().parse_args(["--no-class-weighted-loss"]).class_weighted_loss is False


def test_transformer_cli_exposes_class_weight_power() -> None:
    args = build_arg_parser().parse_args(["--class-weight-power", "0.25"])
    assert args.class_weight_power == pytest.approx(0.25)


def test_transformer_cli_exposes_loss_weights() -> None:
    args = build_arg_parser().parse_args(
        [
            "--return-loss-weight",
            "0.5",
            "--volatility-loss-weight",
            "0.2",
            "--direction-loss-weight",
            "1.5",
            "--regime-loss-weight",
            "0.1",
        ]
    )
    assert args.return_loss_weight == 0.5
    assert args.volatility_loss_weight == 0.2
    assert args.direction_loss_weight == 1.5
    assert args.regime_loss_weight == 0.1


def test_default_neutral_bands_are_wider_for_short_horizons() -> None:
    config = TransformerFeatureConfig()
    assert config.neutral_band_for("1h") == pytest.approx(0.002)
    assert config.neutral_band_for("4h") == pytest.approx(0.004)
    assert config.neutral_band_for("24h") == pytest.approx(0.01)


def test_weighted_logits_can_be_prior_corrected() -> None:
    logits = np.array([[0.0, 0.0, 0.0]], dtype=float)
    corrected = _prior_correct_direction_logits(logits, np.array([2.0, 1.0, 2.0]))
    assert corrected[0, 1] > corrected[0, 0]
    assert corrected[0, 1] > corrected[0, 2]


def test_direction_summary_metrics_report_balanced_quality() -> None:
    metrics = _direction_summary_metrics([[8, 2, 0], [1, 7, 2], [0, 1, 9]])
    assert metrics["balanced_accuracy"] == pytest.approx(0.8)
    assert metrics["macro_f1"] == pytest.approx(0.79975, abs=1e-4)


def test_correlation_metrics_report_linear_and_rank_relationships() -> None:
    pearson, spearman = _correlation_metrics([1, 2, 3, 4], [2, 4, 6, 8])
    assert pearson == pytest.approx(1.0)
    assert spearman == pytest.approx(1.0)
    assert _correlation_metrics([1, 1], [2, 3]) == (None, None)


def test_transformer_cli_exposes_target_clip() -> None:
    args = build_arg_parser().parse_args(["--target-clip-sigma", "4"])
    assert args.target_clip_sigma == 4


def test_transformer_cli_disables_direction_consistency_by_default() -> None:
    assert build_arg_parser().parse_args([]).direction_consistency_weight == 0.0


def test_training_config_exposes_direction_consistency_weight() -> None:
    config = TransformerTrainingConfig(direction_consistency_weight=0.4)
    assert config.direction_consistency_weight == 0.4


def test_target_scaling_is_train_only_and_bounded() -> None:
    data = SequenceData(
        features=np.zeros((6, 2, 1), dtype=np.float32),
        returns={"1h": np.array([0.01, -0.02, 0.03, 0.04, 10.0, 0.0], dtype=np.float32)},
        volatilities={"1h": np.array([0.01, 0.02, 0.03, 0.04, 10.0, 0.0], dtype=np.float32)},
        directions={"1h": np.zeros(6, dtype=np.int64)},
        regimes={"1h": np.zeros(6, dtype=np.int64)},
        timestamps=np.arange(6),
        feature_names=("feature_x",),
        horizons=("1h",),
    )
    scales = _fit_target_scales(data, [0, 1, 2, 3])
    assert scales["1h"]["return"] < 0.1
    assert scales["1h"]["volatility"] < 0.1
    scaled = _scale_targets(data, scales, clip_sigma=5.0)
    assert float(np.max(np.abs(scaled.returns["1h"]))) <= 5.0
    assert float(np.max(scaled.volatilities["1h"])) <= 5.0
    restored = _inverse_target(np.array([2.0]), scales["1h"]["return"], clip_sigma=5.0)
    assert restored[0] == pytest.approx(2.0 * scales["1h"]["return"])


def test_training_result_records_effective_configuration() -> None:
    config = TransformerTrainingConfig(
        feature=TransformerFeatureConfig(horizons={"1h": 1}, sequence_length=32),
        architecture="itransformer",
        d_model=16,
        n_heads=4,
        layers=1,
        epochs=2,
        folds=1,
        min_train_samples=20,
        validation_samples=8,
        purge_samples=1,
        device="cpu",
    )
    # The configuration is exposed through the trainer payload even before a
    # dataset is available, which keeps constrained runs auditable.
    trainer = WalkForwardTransformerTrainer(config)
    result = trainer.build(pd.DataFrame())
    assert result["training_config"]["sequence_length"] == 32
    assert result["training_config"]["device"] == "cpu"
