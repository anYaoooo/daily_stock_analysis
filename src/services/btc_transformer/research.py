# -*- coding: utf-8 -*-
"""Research-only multi-seed and one-variable ablation orchestration.

The orchestrator deliberately keeps labels, feature construction and
walk-forward windows fixed across every candidate.  Its payload is suitable
for offline comparison only; it is never a production forecast or promotion
input.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import pandas as pd
import numpy as np

from .features import build_transformer_feature_frame, relabel_transformer_frame
from .trainer import TransformerTrainingConfig, WalkForwardTransformerTrainer


DEFAULT_RESEARCH_SEEDS = (7, 13, 29, 43, 71)
MIN_RESEARCH_SEEDS = 5
MIN_RESEARCH_EPOCHS = 20
SUPPORTED_ARCHITECTURES = ("patchtst", "itransformer", "fusion")


def run_label_sweep(
    bars: pd.DataFrame,
    *,
    config: TransformerTrainingConfig,
    multipliers: Sequence[float],
    progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Compare label bands with fixed features, capacity, seed and trading policy.

    All folds are development evidence. No candidate is automatically selected
    and no final model is fitted on the evaluated labels.
    """
    scales = tuple(dict.fromkeys(float(value) for value in multipliers))
    if len(scales) < 2 or not all(np.isfinite(v) and v > 0 for v in scales):
        raise ValueError("label sweep requires at least two distinct finite positive multipliers")
    if config.folds < 2:
        raise ValueError("label sweep requires at least two walk-forward folds")
    frame = build_transformer_feature_frame(bars, config=config.feature)
    runs = []
    expected_windows = None
    for multiplier in scales:
        if progress:
            progress({"event": "candidate", "multiplier": multiplier, "seed": config.seed})
        feature = replace(config.feature, neutral_band=config.feature.neutral_band * multiplier,
                          neutral_bands={h: config.feature.neutral_band_for(h) * multiplier for h in config.feature.horizons})
        candidate = replace(config, feature=feature)
        trainer = WalkForwardTransformerTrainer(candidate, progress=progress) if progress else WalkForwardTransformerTrainer(candidate)
        result = trainer.build(
            bars, feature_frame=relabel_transformer_frame(frame, feature), fit_latest=False,
        )
        folds = result.get("walk_forward", {}).get("folds", [])
        if len(folds) < 2:
            raise ValueError("insufficient continuous samples for two disjoint walk-forward folds")
        windows = _signature(folds)
        if expected_windows is not None and windows != expected_windows:
            raise RuntimeError("label sweep decision windows changed between candidates")
        expected_windows = windows
        result["neutral_band_multiplier"] = multiplier
        runs.append(result)
    return {
        "mode": "offline_label_sweep", "research_only": True,
        "participates_in_decision": False, "eligible_for_promotion": False,
        "protocol": {
            "multipliers": list(scales), "same_regression_targets": True,
            "same_features": True, "same_seed": True, "same_capacity": True,
            "same_trading_thresholds": True, "validation_window_signature": expected_windows,
            "selection": "development comparison only; independent holdout required before promotion",
            "latest_model_fitted": False,
        },
        "runs": runs,
    }


def _signature(value: Any) -> str:
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _label_signature(frame: pd.DataFrame) -> str:
    columns = ["date", *sorted(column for column in frame.columns if column.startswith("target_"))]
    available = [column for column in columns if column in frame.columns]
    payload = frame[available].to_json(orient="split", date_format="iso", double_precision=15)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _metric_mean_from_runs(runs: Sequence[Mapping[str, Any]], key: str) -> Optional[float]:
    values = [
        float(summary[key])
        for run in runs
        for summary in (run.get("evaluations", {}) or {}).values()
        if isinstance(summary, Mapping) and summary.get(key) is not None
    ]
    return sum(values) / len(values) if values else None


def _normalise_architectures(architectures: Iterable[str]) -> tuple[str, ...]:
    values = tuple(dict.fromkeys(str(item).strip().lower() for item in architectures if str(item).strip()))
    if not values:
        values = SUPPORTED_ARCHITECTURES
    unsupported = [item for item in values if item not in SUPPORTED_ARCHITECTURES]
    if unsupported:
        raise ValueError(f"unsupported architectures: {unsupported}")
    return values


def _normalise_seeds(seeds: Sequence[int]) -> tuple[int, ...]:
    values = tuple(dict.fromkeys(int(seed) for seed in seeds))
    if len(values) < MIN_RESEARCH_SEEDS:
        raise ValueError(f"research requires at least {MIN_RESEARCH_SEEDS} distinct seeds")
    return values


def run_research_experiment(
    bars: pd.DataFrame,
    *,
    config: TransformerTrainingConfig,
    architectures: Sequence[str] = SUPPORTED_ARCHITECTURES,
    seeds: Sequence[int] = DEFAULT_RESEARCH_SEEDS,
    ablation_features: Optional[Sequence[str]] = None,
    as_of: Any = None,
    progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Run fixed-protocol multi-seed candidates and one-variable ablations.

    Every run receives the same ``TransformerFeatureConfig`` and therefore the
    same target labels, sequence length, purge gap and validation window.  An
    ablation removes exactly one feature from that shared feature set.
    """

    if int(config.epochs) < MIN_RESEARCH_EPOCHS:
        raise ValueError(f"research requires at least {MIN_RESEARCH_EPOCHS} epochs")
    normalized_seeds = _normalise_seeds(seeds)
    normalized_architectures = _normalise_architectures(architectures)

    feature_frame = build_transformer_feature_frame(bars, config=config.feature, as_of=as_of)
    available_features = tuple(column for column in feature_frame.columns if column.startswith("feature_"))
    # Keep a common invalid-row mask without removing time steps, so ablation
    # cannot recover a window that was unavailable to the full feature set.
    common_feature_frame = feature_frame.copy()
    incomplete = common_feature_frame[list(available_features)].isna().any(axis=1)
    common_feature_frame.loc[incomplete, list(available_features)] = float("nan")
    label_signature = _label_signature(common_feature_frame)
    requested_ablation = tuple(dict.fromkeys(str(item) for item in (ablation_features or ()) if str(item)))
    unknown = [item for item in requested_ablation if item not in available_features]
    if unknown:
        raise ValueError(f"unknown ablation features: {unknown}")

    feature_sets: list[tuple[str, Optional[str], tuple[str, ...]]] = [("full", None, available_features)]
    for feature in requested_ablation:
        feature_sets.append(("ablation", feature, tuple(item for item in available_features if item != feature)))

    runs: list[dict[str, Any]] = []
    validation_window_signature: Optional[str] = None
    for architecture in normalized_architectures:
        for feature_set_name, removed_feature, selected_features in feature_sets:
            for seed in normalized_seeds:
                if progress:
                    progress({"event": "candidate", "architecture": architecture, "feature_set": removed_feature or "full", "seed": seed})
                run_config = TransformerTrainingConfig(
                    feature=config.feature,
                    architecture=architecture,
                    patch_length=config.patch_length,
                    stride=config.stride,
                    d_model=config.d_model,
                    n_heads=config.n_heads,
                    layers=config.layers,
                    dropout=config.dropout,
                    epochs=config.epochs,
                    batch_size=config.batch_size,
                    learning_rate=config.learning_rate,
                    weight_decay=config.weight_decay,
                    folds=config.folds,
                    min_train_samples=config.min_train_samples,
                    validation_samples=config.validation_samples,
                    purge_samples=config.purge_samples,
                    seed=seed,
                    device=config.device,
                    class_weighted_loss=config.class_weighted_loss,
                    class_weight_power=config.class_weight_power,
                    target_clip_sigma=config.target_clip_sigma,
                    return_loss_weight=config.return_loss_weight,
                    volatility_loss_weight=config.volatility_loss_weight,
                    direction_loss_weight=config.direction_loss_weight,
                    regime_loss_weight=config.regime_loss_weight,
                    direction_consistency_weight=config.direction_consistency_weight,
                    trading_cost_bps=config.trading_cost_bps,
                    min_signal_edge_bps=config.min_signal_edge_bps,
                    signal_confidence_threshold=config.signal_confidence_threshold,
                )
                trainer = WalkForwardTransformerTrainer(run_config, progress=progress) if progress else WalkForwardTransformerTrainer(run_config)
                result = trainer.build(
                    bars,
                    as_of=as_of,
                    feature_columns=selected_features,
                    feature_frame=common_feature_frame,
                )
                run_window_signature = _signature((result.get("walk_forward") or {}).get("folds", []))
                if validation_window_signature is None:
                    validation_window_signature = run_window_signature
                elif run_window_signature != validation_window_signature:
                    raise RuntimeError("research validation windows changed between candidates")
                run_oof = result.get("oof_predictions", {})
                oof_prediction_count = sum(
                    len(rows) for rows in run_oof.values() if isinstance(rows, list)
                ) if isinstance(run_oof, Mapping) else 0
                runs.append(
                    {
                        "architecture": architecture,
                        "seed": seed,
                        "feature_set": feature_set_name,
                        "removed_feature": removed_feature,
                        "feature_count": len(selected_features),
                        "feature_columns": list(selected_features),
                        "data_quality": result.get("data_quality"),
                        "evaluations": result.get("evaluations", {}),
                        "fold_evaluations": result.get("fold_evaluations", {}),
                        "training_history": result.get("training_history", []),
                        "oof_predictions": run_oof,
                        "oof_prediction_count": oof_prediction_count,
                        "label_signature": label_signature,
                        "validation_window_signature": run_window_signature,
                    }
                )

    summary: dict[str, Any] = {}
    for architecture in normalized_architectures:
        architecture_runs = [item for item in runs if item["architecture"] == architecture]
        summary[architecture] = {}
        for feature_set_name, removed_feature, _ in feature_sets:
            selected = [
                item for item in architecture_runs
                if item["feature_set"] == feature_set_name and item["removed_feature"] == removed_feature
            ]
            summary[architecture][removed_feature or "full"] = {
                "runs": len(selected),
                "available_runs": sum(item.get("data_quality") == "available" for item in selected),
                "mean_direction_accuracy": _metric_mean_from_runs(selected, "direction_accuracy"),
                "mean_return_mae": _metric_mean_from_runs(selected, "return_mae"),
                "mean_pearson_ic": _metric_mean_from_runs(selected, "pearson_ic"),
                "mean_spearman_ic": _metric_mean_from_runs(selected, "spearman_ic"),
            }

    return {
        "mode": "offline_research_experiment",
        "research_only": True,
        "participates_in_decision": False,
        "eligible_for_promotion": False,
        "promotion_eligible": False,
        "protocol": {
            "same_labels": True,
            "same_validation_window": True,
            "label_signature": label_signature,
            "validation_window_signature": validation_window_signature,
            "ablation": "one_variable_at_a_time",
            "seed_count": len(normalized_seeds),
            "seeds": list(normalized_seeds),
            "epochs": int(config.epochs),
            "validation_samples": int(config.validation_samples),
            "purge_samples": int(config.purge_samples),
            "horizons": dict(config.feature.horizons),
            "neutral_bands": dict(config.feature.neutral_bands),
            "architectures": list(normalized_architectures),
            "feature_count": len(available_features),
            "feature_columns": list(available_features),
            "ablation_features": list(requested_ablation),
        },
        "validity_decision": {
            "status": "pending_review",
            "reason": "Required multi-seed/epoch evidence is collected; structure effectiveness still requires human review of the fixed-window metrics.",
            "minimum_seeds_met": len(normalized_seeds) >= MIN_RESEARCH_SEEDS,
            "minimum_epochs_met": int(config.epochs) >= MIN_RESEARCH_EPOCHS,
            "automatic_promotion": False,
        },
        "summary": summary,
        "runs": runs,
    }


def run_holdout_research(
    bars: pd.DataFrame,
    *,
    config: TransformerTrainingConfig,
    holdout_start: Any,
    multipliers: Sequence[float] = (0.5, 1.0, 2.0),
    seeds: Sequence[int] = DEFAULT_RESEARCH_SEEDS,
    min_liquidation_coverage: float = 0.9,
    progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Select bands on development folds, then score only the winner on holdout.

    Twenty epochs is a budget floor, not a claim of convergence. Epoch loss
    traces and seed dispersion are retained for review. The caller must reserve
    an unseen UTC cutoff before running; historical prior access is unknowable.
    """
    normalized_seeds = _normalise_seeds(seeds)
    scales = tuple(dict.fromkeys(float(v) for v in multipliers))
    if not scales or not all(np.isfinite(v) and v > 0 for v in scales):
        raise ValueError("neutral band multipliers must be finite positive numbers")
    if config.epochs < MIN_RESEARCH_EPOCHS or config.folds < 2:
        raise ValueError("holdout research requires at least 20 epochs and two development folds")
    if not config.feature.state_features:
        raise ValueError("holdout research requires state_features to validate measured liquidations")
    if not np.isfinite(min_liquidation_coverage) or not 0 < min_liquidation_coverage <= 1:
        raise ValueError("minimum liquidation coverage must be in (0, 1]")
    provenance = bars.attrs.get("measured_liquidations")
    if not provenance:
        raise ValueError("holdout research requires --liquidation-csv with measured source provenance")
    boundary = pd.Timestamp(holdout_start)
    if pd.isna(boundary):
        raise ValueError("holdout_start must be a valid timestamp")
    boundary = boundary.tz_localize("UTC") if boundary.tzinfo is None else boundary.tz_convert("UTC")
    cutoff = boundary - pd.Timedelta(hours=config.purge_samples * config.feature.bar_hours)
    dates = pd.to_datetime(bars["date"], utc=True)
    development_bars = bars.loc[dates < cutoff].copy()
    if development_bars.empty or not (dates >= boundary).any():
        raise ValueError("holdout boundary must leave both development and holdout data")
    development = build_transformer_feature_frame(development_bars, config=config.feature)
    full = build_transformer_feature_frame(bars, config=config.feature)
    columns = [c for c in development if c.startswith("feature_")]
    coverage = {}
    for name, subset in (("development", development), ("holdout", full.loc[full["date"] >= boundary])):
        available = subset["feature_state_liquidation_pair_available"]
        coverage[name] = float(available.mean()) if len(available) else 0.0
        if coverage[name] < min_liquidation_coverage:
            raise ValueError(f"{name} measured liquidation coverage {coverage[name]:.1%} below {min_liquidation_coverage:.1%}")
    runs, candidate_scores = [], {}
    expected_windows = None
    total_runs = (len(scales) + 1) * len(normalized_seeds)
    for multiplier in scales:
        feature = replace(config.feature, neutral_band=config.feature.neutral_band * multiplier,
                          neutral_bands={h: config.feature.neutral_band_for(h) * multiplier for h in config.feature.horizons})
        candidate_frame = relabel_transformer_frame(development, feature)
        scores = []
        for seed in normalized_seeds:
            if progress:
                progress({"event": "candidate", "stage": "development", "multiplier": multiplier,
                          "seed": seed, "run": len(runs) + 1, "runs": total_runs})
            candidate = replace(config, feature=feature, seed=seed)
            result = WalkForwardTransformerTrainer(candidate, progress=progress).build(
                development_bars, feature_frame=candidate_frame, feature_columns=columns, fit_latest=False)
            folds = result.get("walk_forward", {}).get("folds", [])
            if len(folds) != config.folds:
                raise ValueError(f"requested {config.folds} development folds, only {len(folds)} available")
            if any(min(f["measured_liquidation_coverage"].values()) < min_liquidation_coverage for f in folds):
                raise ValueError("a development fold lacks the required measured liquidation coverage")
            signature = _signature(folds)
            if expected_windows is not None and signature != expected_windows:
                raise RuntimeError("development windows changed across bands or seeds")
            expected_windows = signature
            # Regression truth is invariant across bands. Normalize each horizon
            # by its zero-return baseline, then average horizons and seeds equally.
            ratios = []
            for horizon in config.feature.horizons:
                baseline = float(np.mean([abs(r["actual_return"]) for r in result["oof_predictions"][horizon]]))
                if baseline <= 0:
                    raise ValueError("zero-variation development returns cannot select a label band")
                ratios.append(result["evaluations"][horizon]["return_mae"] / baseline)
            score = float(np.mean(ratios))
            if not np.isfinite(score):
                raise ValueError("non-finite development selection score")
            scores.append(score)
            result.update(neutral_band_multiplier=multiplier, seed=seed, selection_score=score)
            runs.append(result)
        candidate_scores[multiplier] = float(np.mean(scores))
    selected = min(scales, key=lambda v: (candidate_scores[v], v))
    if progress:
        progress({"event": "selection", "multiplier": selected, "score": candidate_scores[selected]})
    holdout_runs = []
    for development_run in (r for r in runs if r["neutral_band_multiplier"] == selected):
        seed = development_run["seed"]
        feature = replace(config.feature, neutral_band=config.feature.neutral_band * selected,
                          neutral_bands={h: config.feature.neutral_band_for(h) * selected for h in config.feature.horizons})
        if progress:
            progress({"event": "candidate", "stage": "holdout", "multiplier": selected, "seed": seed,
                      "run": len(runs) + len(holdout_runs) + 1, "runs": total_runs})
        result = WalkForwardTransformerTrainer(replace(config, feature=feature, seed=seed), progress=progress).build(
            bars, feature_frame=relabel_transformer_frame(full, feature), feature_columns=columns,
            fit_latest=False, evaluation_start=boundary, calibration_oof=development_run["oof_predictions"])
        if min(v["samples"] for v in result["evaluations"].values()) < config.validation_samples:
            raise ValueError("holdout has fewer complete samples than validation_samples")
        if min(result["walk_forward"]["folds"][0]["measured_liquidation_coverage"].values()) < min_liquidation_coverage:
            raise ValueError("holdout decisions lack the required measured liquidation coverage")
        result.update(neutral_band_multiplier=selected, seed=seed)
        holdout_runs.append(result)
    dispersion = {}
    for horizon in config.feature.horizons:
        dispersion[horizon] = {}
        for metric in ("return_mae", "balanced_accuracy", "macro_f1", "direction_brier", "pearson_ic"):
            values = [r["evaluations"][horizon][metric] for r in holdout_runs if r["evaluations"][horizon][metric] is not None]
            dispersion[horizon][metric] = {"count": len(values), "mean": float(np.mean(values)) if values else None,
                                           "std": float(np.std(values)) if values else None}
    return {
        "mode": "offline_holdout_research", "research_only": True, "participates_in_decision": False,
        "eligible_for_promotion": False,
        "protocol": {"holdout_start": str(boundary), "development_cutoff": str(cutoff),
                     "seeds": list(normalized_seeds), "epochs": config.epochs, "multipliers": list(scales),
                     "selection_metric": "mean_across_seeds_and_horizons(return_mae / zero_return_mae)",
                     "selection_tie_break": "smallest multiplier", "holdout_used_for_selection": False,
                     "calibration": "selected candidate development OOF only", "latest_model_fitted": False,
                     "prior_holdout_access": "caller must ensure this cutoff was reserved before inspection"},
        "liquidation_measurements": {**provenance, "coverage": coverage, "minimum_coverage": min_liquidation_coverage},
        "selected_multiplier": selected, "development_scores": candidate_scores,
        "runs": runs, "holdout_runs": holdout_runs, "holdout_seed_dispersion": dispersion,
        "training_assessment": "minimum budget met; inspect epoch traces and seed dispersion for convergence",
    }


def save_research_artifacts(
    payload: Mapping[str, Any],
    summary_path: Path,
    *,
    oof_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Persist a compact summary and one JSONL row per OOF sample.

    OOF rows are kept outside the task result so polling the Web endpoint does
    not repeatedly transfer the full prediction set.  Both files remain under
    the research-only namespace selected by the caller.
    """

    summary_target = Path(summary_path)
    oof_target = Path(oof_path) if oof_path is not None else summary_target.with_name(f"{summary_target.stem}-oof.jsonl")
    summary_target.parent.mkdir(parents=True, exist_ok=True)
    oof_target.parent.mkdir(parents=True, exist_ok=True)

    compact_runs: list[dict[str, Any]] = []
    total_oof = 0
    with oof_target.open("w", encoding="utf-8", newline="\n") as output:
        for run_index, raw_run in enumerate(payload.get("runs", [])):
            run = dict(raw_run) if isinstance(raw_run, Mapping) else {}
            predictions = run.pop("oof_predictions", {})
            run_count = 0
            if isinstance(predictions, Mapping):
                for horizon, rows in predictions.items():
                    if not isinstance(rows, list):
                        continue
                    for row in rows:
                        if not isinstance(row, Mapping):
                            continue
                        output.write(json.dumps({
                            "run_index": run_index,
                            "architecture": run.get("architecture"),
                            "seed": run.get("seed"),
                            "feature_set": run.get("feature_set"),
                            "removed_feature": run.get("removed_feature"),
                            "horizon": horizon,
                            **dict(row),
                        }, ensure_ascii=False, separators=(",", ":")) + "\n")
                        run_count += 1
            run["oof_prediction_count"] = run_count
            compact_runs.append(run)
            total_oof += run_count

    compact_payload = dict(payload)
    compact_payload["runs"] = compact_runs
    compact_payload["mode"] = "offline_research_experiment"
    compact_payload["research_only"] = True
    compact_payload["participates_in_decision"] = False
    compact_payload["eligible_for_promotion"] = False
    compact_payload["promotion_eligible"] = False
    compact_payload["oof_prediction_count"] = total_oof
    compact_payload["oof_artifact_path"] = str(oof_target)
    compact_payload["artifact_path"] = str(summary_target)
    summary_target.write_text(
        json.dumps(compact_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return compact_payload


__all__ = [
    "DEFAULT_RESEARCH_SEEDS",
    "MIN_RESEARCH_EPOCHS",
    "MIN_RESEARCH_SEEDS",
    "SUPPORTED_ARCHITECTURES",
    "run_research_experiment",
    "save_research_artifacts",
]
