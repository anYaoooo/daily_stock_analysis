#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Evaluate the deterministic BTC direction vote on historical 1h candles.

This is an offline research tool. It reads the CSV produced by
``backfill_btc_history.py`` and never writes to the application database.
Signals are scored with the same MFE/MAE definition used by the BTC backtest.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from src.crypto_technical import _infer_bias, build_crypto_technical_context  # noqa: E402

DEFAULT_INPUT = Path("data/btc_okx_perpetual_1h_training.csv")


def _direction_score(direction: str, close: float, future: pd.DataFrame) -> Optional[bool]:
    if direction not in {"long", "short"} or close <= 0 or future.empty:
        return None
    high = float(future["high"].max())
    low = float(future["low"].min())
    if direction == "long":
        mfe = max((high - close) / close * 100.0, 0.0)
        mae = max((close - low) / close * 100.0, 0.0)
    else:
        mfe = max((close - low) / close * 100.0, 0.0)
        mae = max((high - close) / close * 100.0, 0.0)
    return bool(mfe > mae)


def _close_direction_score(direction: str, entry_price: float, exit_price: float) -> Optional[bool]:
    """Whether the realized close-to-close trade return had the right sign.

    ``MFE > MAE`` is retained as a setup/opportunity metric, but it can mark a
    trade correct even when the window ends in a loss. This metric is the
    stricter outcome definition used alongside it.
    """
    signed = _signed_return_pct(direction, entry_price, exit_price)
    return signed > 0 if signed is not None else None


def _accuracy(correct: list[bool]) -> Optional[float]:
    return round(sum(correct) / len(correct), 6) if correct else None


def _signed_return_pct(direction: str, entry_price: float, exit_price: float) -> Optional[float]:
    """Return the gross directional return for one long/short round trip."""
    if direction not in {"long", "short"} or entry_price <= 0 or exit_price <= 0:
        return None
    sign = 1.0 if direction == "long" else -1.0
    return sign * (exit_price / entry_price - 1.0) * 100.0


def _net_return_pct(
    direction: str,
    entry_price: float,
    exit_price: float,
    *,
    fee_bps: float,
    slippage_bps: float,
) -> Optional[float]:
    """Apply a transparent round-trip fee/slippage approximation.

    The historical script has no order-book data, so slippage is modeled as a
    fixed cost on both sides. This is deliberately conservative and is not a
    substitute for the execution engine's fill simulation.
    """
    gross = _signed_return_pct(direction, entry_price, exit_price)
    if gross is None:
        return None
    round_trip_cost_pct = 2.0 * max(float(fee_bps), 0.0) / 100.0
    round_trip_cost_pct += 2.0 * max(float(slippage_bps), 0.0) / 100.0
    return gross - round_trip_cost_pct


def _mean(values: list[float]) -> Optional[float]:
    return round(sum(values) / len(values), 6) if values else None


def _trade_metrics(
    records: list[Dict[str, Any]],
    *,
    fee_bps: float,
    slippage_bps: float,
) -> Dict[str, Any]:
    correct = [bool(item["correct"]) for item in records]
    close_correct = [bool(item["close_correct"]) for item in records]
    gross = [float(item["gross_return_pct"]) for item in records]
    net = [float(item["net_return_pct"]) for item in records]
    equity = 1.0
    peak = 1.0
    max_drawdown_pct = 0.0
    for value in net:
        equity *= max(0.0, 1.0 + value / 100.0)
        peak = max(peak, equity)
        max_drawdown_pct = min(max_drawdown_pct, (equity / peak - 1.0) * 100.0)
    gross_profit = sum(value for value in net if value > 0)
    gross_loss = abs(sum(value for value in net if value < 0))
    return {
        "samples": len(records),
        "directional_accuracy": _accuracy(correct),
        "mfe_mae_accuracy": _accuracy(correct),
        "close_directional_accuracy": _accuracy(close_correct),
        "avg_gross_return_pct": _mean(gross),
        "avg_net_return_pct": _mean(net),
        "net_positive_rate": round(sum(value > 0 for value in net) / len(net), 6) if net else None,
        "cumulative_net_return_pct": round((equity - 1.0) * 100.0, 6) if records else None,
        "max_drawdown_pct": round(max_drawdown_pct, 6) if records else None,
        "profit_factor": round(gross_profit / gross_loss, 6) if gross_loss > 0 else None,
        "round_trip_cost_bps": round(2.0 * (max(float(fee_bps), 0.0) + max(float(slippage_bps), 0.0)), 4),
    }


def _direction_from_score(score: Any, threshold: float) -> Optional[str]:
    try:
        value = float(score)
    except (TypeError, ValueError):
        return None
    if value >= threshold:
        return "long"
    if value <= -threshold:
        return "short"
    return "neutral"


def _evaluate_single_horizon(
    frame: pd.DataFrame,
    *,
    horizon: int,
    lookback: int,
    stride: int,
    random_seed: int,
    fee_bps: float,
    slippage_bps: float,
    direction_threshold: float,
) -> dict[str, Any]:
    rng = random.Random(int(random_seed))
    model_correct: list[bool] = []
    always_long: list[bool] = []
    previous_direction: list[bool] = []
    random_direction: list[bool] = []
    always_long_close: list[bool] = []
    previous_direction_close: list[bool] = []
    random_direction_close: list[bool] = []
    model_records: list[Dict[str, Any]] = []
    model_records_by_direction: Dict[str, list[Dict[str, Any]]] = {"long": [], "short": []}
    signal_counts = {"long": 0, "short": 0, "neutral": 0}
    candidate_count = 0

    for index in range(lookback - 1, len(frame) - horizon, stride):
        candidate_count += 1
        window = frame.iloc[max(0, index - lookback + 1) : index + 1].copy()
        window.attrs["period"] = "hourly"
        window.attrs["fetched_at"] = frame.loc[index, "date"] + pd.Timedelta(hours=1)
        context = build_crypto_technical_context(window, "BTC", lookback=lookback)
        score = None
        if isinstance(context, dict) and isinstance(context.get("direction"), dict):
            score = context["direction"].get("score")
        direction = _direction_from_score(score, direction_threshold) or _infer_bias(context)
        signal_counts[direction] = signal_counts.get(direction, 0) + 1
        future = frame.iloc[index + 1 : index + 1 + horizon]
        close = float(frame.loc[index, "close"])
        model_result = _direction_score(direction, close, future)
        if model_result is not None:
            model_correct.append(model_result)

            entry_price = float(future.iloc[0]["open"])
            exit_price = float(future.iloc[-1]["close"])
            gross = _signed_return_pct(direction, entry_price, exit_price)
            close_correct = _close_direction_score(direction, entry_price, exit_price)
            net = _net_return_pct(
                direction,
                entry_price,
                exit_price,
                fee_bps=fee_bps,
                slippage_bps=slippage_bps,
            )
            if gross is not None and net is not None:
                record = {
                    "direction": direction,
                    "correct": model_result,
                    "close_correct": bool(close_correct),
                    "gross_return_pct": gross,
                    "net_return_pct": net,
                    "score": float(score) if score is not None else None,
                }
                model_records.append(record)
                model_records_by_direction[direction].append(record)

        long_result = _direction_score("long", close, future)
        if long_result is not None:
            always_long.append(long_result)
            always_long_close.append(bool(_close_direction_score("long", float(future.iloc[0]["open"]), float(future.iloc[-1]["close"]))))

        if index > 0:
            prior_direction = "long" if float(frame.loc[index, "close"]) >= float(frame.loc[index - 1, "close"]) else "short"
            prior_result = _direction_score(prior_direction, close, future)
            if prior_result is not None:
                previous_direction.append(prior_result)
                previous_direction_close.append(bool(_close_direction_score(prior_direction, float(future.iloc[0]["open"]), float(future.iloc[-1]["close"]))))

        random_direction_name = "long" if rng.random() >= 0.5 else "short"
        random_result = _direction_score(random_direction_name, close, future)
        if random_result is not None:
            random_direction.append(random_result)
            random_direction_close.append(bool(_close_direction_score(random_direction_name, float(future.iloc[0]["open"]), float(future.iloc[-1]["close"]))))

    model_metrics = _trade_metrics(model_records, fee_bps=fee_bps, slippage_bps=slippage_bps)
    model_metrics["signals"] = signal_counts
    model_metrics["evaluated_signals"] = len(model_correct)
    model_metrics["candidate_bars"] = candidate_count
    model_metrics["direction_threshold"] = round(float(direction_threshold), 6)
    model_metrics["coverage"] = round(len(model_correct) / candidate_count, 6) if candidate_count else None
    model_metrics["by_direction"] = {
        direction: _trade_metrics(records, fee_bps=fee_bps, slippage_bps=slippage_bps)
        for direction, records in model_records_by_direction.items()
    }
    strength_buckets = {
        "threshold_to_0.60": [],
        "0.60_to_0.75": [],
        "0.75_to_1.00": [],
    }
    for record in model_records:
        score_value = abs(float(record.get("score") or 0.0))
        if score_value < 0.60:
            strength_buckets["threshold_to_0.60"].append(record)
        elif score_value < 0.75:
            strength_buckets["0.60_to_0.75"].append(record)
        else:
            strength_buckets["0.75_to_1.00"].append(record)
    model_metrics["by_strength"] = {
        name: _trade_metrics(records, fee_bps=fee_bps, slippage_bps=slippage_bps)
        for name, records in strength_buckets.items()
    }

    return {
        "horizon_bars": horizon,
        "direction_threshold": round(float(direction_threshold), 6),
        "mfe_mae_definition": "direction_correct = mfe_pct > mae_pct (opportunity metric)",
        "close_direction_definition": "close_direction_correct = signed_return(entry=next_open, exit=window_close) > 0",
        "trade_return_definition": "entry=next_bar_open; exit=last_horizon_bar_close; net=gross-round_trip_fee_and_slippage",
        "trading_costs": {
            "fee_bps_per_side": max(float(fee_bps), 0.0),
            "slippage_bps_per_side": max(float(slippage_bps), 0.0),
            "round_trip_cost_bps": round(2.0 * (max(float(fee_bps), 0.0) + max(float(slippage_bps), 0.0)), 4),
        },
        "deterministic_vote": {
            **model_metrics,
            "directional_accuracy": _accuracy(model_correct),
        },
        "baselines": {
            "always_long": {
                "samples": len(always_long),
                "directional_accuracy": _accuracy(always_long),
                "close_directional_accuracy": _accuracy(always_long_close),
            },
            "previous_bar_direction": {
                "samples": len(previous_direction),
                "directional_accuracy": _accuracy(previous_direction),
                "close_directional_accuracy": _accuracy(previous_direction_close),
            },
            "random_50_50": {
                "seed": int(random_seed),
                "samples": len(random_direction),
                "directional_accuracy": _accuracy(random_direction),
                "close_directional_accuracy": _accuracy(random_direction_close),
            },
        },
    }


def evaluate_history(
    bars: pd.DataFrame,
    *,
    horizon_bars: int = 24,
    lookback_bars: int = 60,
    step: int = 24,
    random_seed: int = 7,
    horizons: Optional[Sequence[int]] = None,
    fee_bps: float = 5.0,
    slippage_bps: float = 2.0,
    direction_threshold: float = 0.45,
) -> dict[str, Any]:
    required = {"date", "open", "high", "low", "close", "volume"}
    missing = required.difference(bars.columns)
    if missing:
        raise ValueError(f"missing columns: {', '.join(sorted(missing))}")
    frame = bars.copy()
    frame["date"] = pd.to_datetime(frame["date"], utc=True, errors="coerce")
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=list(required)).sort_values("date").drop_duplicates("date", keep="last")
    frame = frame[frame["close"] > 0].reset_index(drop=True)
    horizon = max(1, int(horizon_bars))
    lookback = max(20, int(lookback_bars))
    stride = max(1, int(step))
    threshold = min(max(float(direction_threshold), 0.0), 1.0)
    horizon_values = [horizon]
    if horizons is not None:
        horizon_values.extend(max(1, int(value)) for value in horizons)
        horizon_values = list(dict.fromkeys(horizon_values))

    evaluations = {
        str(value): _evaluate_single_horizon(
            frame,
            horizon=value,
            lookback=lookback,
            stride=stride,
            random_seed=random_seed,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
            direction_threshold=threshold,
        )
        for value in horizon_values
    }
    primary = evaluations.get(str(horizon)) or next(iter(evaluations.values()))
    result = {
        "input_rows": int(len(frame)),
        "horizon_bars": horizon,
        "lookback_bars": lookback,
        "step": stride,
        "direction_threshold": threshold,
        **primary,
    }
    if horizons is not None:
        result["horizon_evaluations"] = evaluations
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="离线评估 BTC 确定性方向投票与朴素基线。")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="1h 训练 CSV 路径。")
    parser.add_argument("--horizon-bars", type=int, default=24, help="MFE/MAE 前瞻窗口，默认 24 根。")
    parser.add_argument(
        "--horizons",
        type=str,
        default=None,
        help="逗号分隔的多个前瞻窗口，例如 1,4,12,24；传入后同时输出各窗口统计。",
    )
    parser.add_argument("--lookback-bars", type=int, default=60, help="指标上下文窗口，默认 60 根。")
    parser.add_argument("--step", type=int, default=24, help="抽样步长，默认每 24 根 K 线评估；传 1 可全量逐根评估。")
    parser.add_argument("--seed", type=int, default=7, help="随机基线种子。")
    parser.add_argument("--fee-bps", type=float, default=5.0, help="每边手续费（bps），默认 5。")
    parser.add_argument("--slippage-bps", type=float, default=2.0, help="每边滑点（bps），默认 2。")
    parser.add_argument("--direction-threshold", type=float, default=0.45, help="对称方向分数触发多空的绝对阈值，默认 0.45。")
    parser.add_argument("--walk-forward", action="store_true", help="在相同决策时点比较规则、训练基线和朴素基线。")
    parser.add_argument("--tail-days", type=int, default=None, help="仅评估 CSV 末尾指定天数。")
    parser.add_argument("--min-train-bars", type=int, default=336)
    parser.add_argument("--validation-bars", type=int, default=168)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--holdout-bars", type=int, default=720)
    parser.add_argument("--model", choices=("linear", "lightgbm"), default="linear")
    parser.add_argument("--output", type=Path, default=None)
    return parser


def evaluate_walk_forward(bars: pd.DataFrame, *, horizons=(1, 4, 12, 24), lookback=72,
                          min_train=336, validation=168, folds=5, holdout=720,
                          fee_bps=5.0, slippage_bps=2.0, threshold=0.45, model="linear"):
    """Compare causal models on identical non-overlapping execution windows.

    Reuse the training service's features, train-only scaling and model fitting.
    The fixed tail is excluded from development folds, including its purge.
    """
    import numpy as np
    import hashlib
    from src.services.btc_training import (
        BtcTrainingConfig, build_feature_frame, fixed_holdout_split,
        walk_forward_splits, _fit_models, _predict,
    )

    if any(value <= 0 for value in (*horizons, min_train, validation, folds, holdout)):
        raise ValueError("horizons and split sizes must be positive")
    if fee_bps < 0 or slippage_bps < 0 or not 0 < threshold <= 1:
        raise ValueError("costs must be nonnegative and threshold must be in (0, 1]")
    frame = bars.copy()
    frame["date"] = pd.to_datetime(frame["date"], utc=True)
    frame = frame.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    if not frame["date"].diff().dropna().eq(pd.Timedelta(hours=1)).all():
        raise ValueError("walk-forward requires contiguous hourly bars")
    output = {"mode": "offline_research", "participates_in_decision": False,
              "source_start": str(frame.date.min()), "source_end": str(frame.date.max()),
              "model": model, "horizons": {}, "execution": "next_open_to_horizon_close",
              "selection": "fixed thresholds; holdout excluded from development folds"}
    output["input_fingerprint"] = hashlib.sha256(pd.util.hash_pandas_object(frame, index=False).values.tobytes()).hexdigest()
    output["config"] = {"lookback": lookback, "min_train": min_train, "validation": validation,
                        "folds": folds, "holdout": holdout, "direction_threshold": threshold,
                        "fee_bps_per_side": fee_bps, "slippage_bps_per_side": slippage_bps}
    cost_pct = 2 * (fee_bps + slippage_bps) / 100
    for horizon in horizons:
        cfg = BtcTrainingConfig(horizons={"h": horizon}, lookback_bars=lookback,
                                min_train_bars=min_train, model=model,
                                fee_bps_per_side=fee_bps, slippage_bps_per_side=slippage_bps)
        features = build_feature_frame(frame, config=cfg)
        columns = [column for column in features if column.startswith("feature_")]
        labeled = features.dropna().copy()
        tail = fixed_holdout_split(len(labeled), min_train_bars=min_train,
                                   holdout_bars=holdout, purge_bars=horizon)
        if tail is None:
            raise ValueError("not enough labeled bars for the requested fixed holdout")
        splits = walk_forward_splits(tail["train_end"], min_train_bars=min_train,
                                     validation_bars=validation, folds=folds, purge_bars=horizon)
        splits.append({"train_end": tail["train_end"], "validation_start": tail["holdout_start"],
                       "validation_end": tail["holdout_end"], "evaluation": "holdout"})
        records = {"development": [], "holdout": []}
        fold_results = []
        last_exit = {"development": -1, "holdout": -1}
        for fold_no, split in enumerate(splits):
            scope = split.get("evaluation", "development")
            train = labeled.iloc[:split["train_end"]]
            test = labeled.iloc[split["validation_start"]:split["validation_end"]]
            candidates = []
            for idx in test.index:
                if idx >= last_exit[scope]:
                    candidates.append(idx)
                    last_exit[scope] = idx + horizon
            test = test.loc[candidates]
            if test.empty:
                continue
            predicted = _predict(_fit_models(train, columns, "h", cfg), test, columns, cfg)
            decisions = np.array([-1, 0, 1])[predicted["direction_probabilities"].argmax(axis=1)]
            rows = []
            for offset, idx in enumerate(test.index):
                window = frame.iloc[max(0, idx - lookback + 1):idx + 1].copy()
                window.attrs.update(period="hourly", fetched_at=frame.loc[idx, "date"] + pd.Timedelta(hours=1))
                technical = build_crypto_technical_context(window, "BTC", lookback=lookback)
                score = technical["direction"]["score"]
                rule = 1 if score >= threshold else -1 if score <= -threshold else 0
                gross = (frame.loc[idx + horizon, "close"] / frame.loc[idx + 1, "open"] - 1) * 100
                signals = {"rule": rule, model: int(decisions[offset]), "always_long": 1,
                           "previous_bar": 1 if frame.loc[idx, "close"] >= frame.loc[idx - 1, "close"] else -1}
                for name, direction in signals.items():
                    rows.append({"model": name, "direction": direction, "decision_at": str(frame.loc[idx, "date"]),
                                 "regime": "trend" if abs(score) >= threshold else "range",
                                 "rule_active": rule != 0, "gross_return_pct": direction * gross,
                                 "net_return_pct": direction * gross - cost_pct if direction else 0,
                                 "close_correct": bool(direction * gross > 0), "correct": bool(direction * gross > 0)})
            records[scope].extend(rows)
            fold_results.append({"scope": scope, "fold": fold_no, "train_end": str(train.date.iloc[-1]),
                                 "validation_start": str(test.date.iloc[0]), "purge_bars": horizon,
                                 "models": _comparison_metrics(rows, fee_bps, slippage_bps)})
        output["horizons"][str(horizon)] = {
            "folds": fold_results,
            **{scope: _comparison_metrics(rows, fee_bps, slippage_bps) for scope, rows in records.items()},
            "holdout_split": tail,
        }
    return output


def _comparison_metrics(rows, fee_bps, slippage_bps):
    output = {}
    for model in dict.fromkeys(row["model"] for row in rows):
        candidates = [row for row in rows if row["model"] == model]
        active = [row for row in candidates if row["direction"]]
        metrics = _trade_metrics(active, fee_bps=fee_bps, slippage_bps=slippage_bps)
        # These experiments measure window-end returns, not MFE/MAE.
        metrics.pop("mfe_mae_accuracy", None)
        metrics.pop("directional_accuracy", None)
        metrics.update(candidate_count=len(candidates), coverage=len(active) / len(candidates))
        metrics["by_direction"] = {
            label: _trade_metrics([row for row in active if row["direction"] == sign],
                                  fee_bps=fee_bps, slippage_bps=slippage_bps)
            for label, sign in (("long", 1), ("short", -1))
        }
        metrics["by_regime"] = {
            regime: _trade_metrics([row for row in active if row["regime"] == regime],
                                   fee_bps=fee_bps, slippage_bps=slippage_bps)
            for regime in ("trend", "range")
        }
        metrics["on_rule_signal_times"] = _trade_metrics(
            [row for row in active if row["rule_active"]], fee_bps=fee_bps, slippage_bps=slippage_bps)
        for item in [*metrics["by_direction"].values(), *metrics["by_regime"].values(), metrics["on_rule_signal_times"]]:
            item.pop("mfe_mae_accuracy", None)
            item.pop("directional_accuracy", None)
        output[model] = metrics
    return output


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        horizons = None
        if args.horizons:
            horizons = [int(item.strip()) for item in args.horizons.split(",") if item.strip()]
        bars = pd.read_csv(args.input)
        if args.tail_days is not None:
            dates = pd.to_datetime(bars["date"], utc=True)
            bars = bars.loc[dates > dates.max() - pd.Timedelta(days=args.tail_days)]
        if args.walk_forward:
            result = evaluate_walk_forward(
                bars, horizons=horizons or [args.horizon_bars], lookback=args.lookback_bars,
                min_train=args.min_train_bars, validation=args.validation_bars, folds=args.folds,
                holdout=args.holdout_bars, fee_bps=args.fee_bps, slippage_bps=args.slippage_bps,
                threshold=args.direction_threshold, model=args.model,
            )
        else:
            result = evaluate_history(
                bars,
                horizon_bars=args.horizon_bars,
                lookback_bars=args.lookback_bars,
                step=args.step,
                random_seed=args.seed,
                horizons=horizons,
                fee_bps=args.fee_bps,
                slippage_bps=args.slippage_bps,
                direction_threshold=args.direction_threshold,
            )
    except (OSError, ValueError, pd.errors.ParserError) as exc:
        print(f"评估失败: {exc}", file=sys.stderr)
        return 1
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
