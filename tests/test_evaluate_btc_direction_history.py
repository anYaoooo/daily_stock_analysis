from datetime import datetime, timedelta, timezone

import pandas as pd

from scripts.evaluate_btc_direction_history import (
    _close_direction_score,
    _direction_score,
    evaluate_history,
)


def test_direction_score_uses_mfe_greater_than_mae() -> None:
    future = pd.DataFrame({"high": [105.0, 106.0], "low": [99.0, 100.0]})

    assert _direction_score("long", 100.0, future) is True
    assert _direction_score("short", 100.0, future) is False


def test_close_direction_score_requires_positive_realized_directional_return() -> None:
    assert _close_direction_score("long", 100.0, 99.0) is False
    assert _close_direction_score("short", 100.0, 99.0) is True


def test_evaluate_history_returns_model_and_baseline_metrics() -> None:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows = []
    for index in range(100):
        close = 100.0 + index * 0.2
        rows.append(
            {
                "date": start + timedelta(hours=index),
                "open": close - 0.05,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": 1000.0,
            }
        )

    result = evaluate_history(pd.DataFrame(rows), horizon_bars=12, lookback_bars=60, step=5)

    assert result["input_rows"] == 100
    assert result["deterministic_vote"]["evaluated_signals"] > 0
    assert set(result["baselines"]) == {"always_long", "previous_bar_direction", "random_50_50"}
    assert "close_directional_accuracy" in result["deterministic_vote"]
    assert "max_drawdown_pct" in result["deterministic_vote"]


def test_evaluate_history_reports_multiple_horizons_and_net_return() -> None:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows = []
    for index in range(120):
        close = 100.0 + index * 0.3
        rows.append(
            {
                "date": start + timedelta(hours=index),
                "open": close + 0.05,
                "high": close + 0.2,
                "low": close - 0.1,
                "close": close,
                "volume": 1000.0,
            }
        )

    result = evaluate_history(
        pd.DataFrame(rows),
        horizon_bars=4,
        horizons=[1, 4, 12],
        lookback_bars=60,
        step=5,
        fee_bps=5.0,
        slippage_bps=2.0,
    )

    assert set(result["horizon_evaluations"]) == {"1", "4", "12"}
    four_hour = result["horizon_evaluations"]["4"]
    assert four_hour["trading_costs"]["round_trip_cost_bps"] == 14.0
    assert four_hour["deterministic_vote"]["coverage"] is not None
    assert "avg_net_return_pct" in four_hour["deterministic_vote"]
    assert "by_direction" in four_hour["deterministic_vote"]
    assert "by_strength" in four_hour["deterministic_vote"]


def test_evaluate_history_accepts_custom_direction_threshold() -> None:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows = []
    for index in range(100):
        close = 100.0 + index * 0.2
        rows.append(
            {
                "date": start + timedelta(hours=index),
                "open": close,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": 1000.0,
            }
        )

    result = evaluate_history(
        pd.DataFrame(rows),
        horizon_bars=12,
        lookback_bars=60,
        step=5,
        direction_threshold=0.7,
    )

    assert result["direction_threshold"] == 0.7
    assert result["deterministic_vote"]["direction_threshold"] == 0.7


def test_primary_horizon_is_kept_when_multiple_horizons_omit_it() -> None:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows = []
    for index in range(90):
        close = 100.0 + index * 0.2
        rows.append(
            {
                "date": start + timedelta(hours=index),
                "open": close,
                "high": close + 0.1,
                "low": close - 0.1,
                "close": close,
                "volume": 1000.0,
            }
        )

    result = evaluate_history(pd.DataFrame(rows), horizon_bars=24, horizons=[1, 4], step=10)

    assert set(result["horizon_evaluations"]) == {"1", "4", "24"}
    assert result["horizon_bars"] == 24


def _comparison_bars():
    import numpy as np

    rng = np.random.default_rng(7)
    prices = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, 360)))
    return pd.DataFrame({
        "date": pd.date_range("2025-01-01", periods=360, freq="h", tz="UTC"),
        "open": prices, "high": prices * 1.002, "low": prices * 0.998,
        "close": prices * 1.0001, "volume": rng.uniform(500, 1500, 360),
    })


def test_comparison_excludes_holdout_and_uses_same_nonoverlapping_times():
    from scripts.evaluate_btc_direction_history import evaluate_walk_forward

    bars = _comparison_bars()
    result = evaluate_walk_forward(bars, horizons=(4,), lookback=24, min_train=72,
                                   validation=48, folds=2, holdout=48)
    horizon = result["horizons"]["4"]
    held = horizon["holdout"]
    assert set(held) == {"rule", "linear", "always_long", "previous_bar"}
    assert len({value["candidate_count"] for value in held.values()}) == 1
    assert held["always_long"]["samples"] == 12
    assert "mfe_mae_accuracy" not in held["rule"]
    holdout_start = pd.Timestamp(horizon["folds"][-1]["validation_start"])
    for fold in horizon["folds"]:
        assert pd.Timestamp(fold["train_end"]) + pd.Timedelta(hours=4) < pd.Timestamp(fold["validation_start"])
        if fold["scope"] == "development":
            assert pd.Timestamp(fold["validation_start"]) < holdout_start

    changed = bars.copy()
    changed.loc[changed.index[-30:], ["open", "high", "low", "close"]] *= 1.5
    second = evaluate_walk_forward(changed, horizons=(4,), lookback=24, min_train=72,
                                   validation=48, folds=2, holdout=48)
    assert result["horizons"]["4"]["development"] == second["horizons"]["4"]["development"]


def test_comparison_rejects_gaps_instead_of_changing_horizon_duration():
    import pytest
    from scripts.evaluate_btc_direction_history import evaluate_walk_forward

    with pytest.raises(ValueError, match="contiguous"):
        evaluate_walk_forward(_comparison_bars().drop(index=200), horizons=(4,))
