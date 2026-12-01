# -*- coding: utf-8 -*-
"""BTC-specific technical framework signals for analysis prompts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import pandas as pd
import numpy as np

_SUPPORTED_CRYPTO_CODES = {"BTC", "BTCUSDT", "BTC-USD", "BTC/USD", "BTCUSD"}
BTC_HOURLY_LOOKBACK_BARS = 72
_BAR_DURATION_BY_PERIOD = {
    "hourly": timedelta(hours=1),
    "four_hour": timedelta(hours=4),
    "daily": timedelta(days=1),
}
_EWMA_VOLATILITY_LAMBDA = 0.94
_EWMA_VOLATILITY_MIN_RETURNS = 20
_DIRECTION_WEIGHTS = {
    "price_structure": 0.45,
    "ema_structure": 0.30,
    "momentum": 0.15,
    "price_action": 0.10,
}


def _is_supported_crypto_code(code: str) -> bool:
    return (code or "").strip().upper() in _SUPPORTED_CRYPTO_CODES


def _safe_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(number):
        return None
    return number


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    if value is None:
        return None
    return round(value, digits)


def _pct_change(current: Optional[float], base: Optional[float]) -> Optional[float]:
    if current is None or base is None or base <= 0:
        return None
    return (current - base) / base * 100


def _build_direction_snapshot(
    bars: pd.DataFrame,
    *,
    close: float,
    ema20: Optional[float],
    ema50: Optional[float],
    atr_pct: Optional[float],
    price_action: str,
    period: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one symmetric, volatility-normalized direction vote.

    This is deliberately separate from execution events: a breakout/sweep can
    describe a setup, but it should not turn a mixed market into a forced long
    or short signal by itself.
    """
    window = bars["close"].tail(20).astype(float)
    first = _safe_float(window.iloc[0]) if not window.empty else close
    last = _safe_float(window.iloc[-1]) if not window.empty else close
    return_pct = _pct_change(last, first) or 0.0
    path = float(window.diff().abs().sum()) if len(window) > 1 else 0.0
    efficiency = abs(last - first) / path if path > 0 else 0.0
    volatility = max(atr_pct or 0.0, 0.0)
    # A fixed 4% floor is suitable for a daily BTC bar but almost guarantees
    # ``neutral`` on a 1h bar. Keep the threshold volatility-aware and scale
    # the noise floor with the actual bar period.
    threshold_floor = 1.5 if period == "hourly" else 2.5 if period == "four_hour" else 4.0
    threshold_pct = max(threshold_floor, volatility * 1.5)
    price_component = max(-1.0, min(1.0, return_pct / threshold_pct))

    atr_fraction = (atr_pct or 0.0) / 100.0
    ema_scale = max(atr_fraction * 1.5, 0.005)
    close_component = (
        max(-1.0, min(1.0, (close / ema20 - 1.0) / ema_scale))
        if ema20 and ema20 > 0
        else 0.0
    )
    spread_component = (
        max(-1.0, min(1.0, (ema20 / ema50 - 1.0) / ema_scale))
        if ema20 and ema50 and ema50 > 0
        else 0.0
    )
    ema_component = (close_component + spread_component) / 2.0

    momentum_component = 0.0
    if len(bars) >= 6:
        base = _safe_float(bars["close"].iloc[-6])
        if base and base > 0:
            momentum_component = max(
                -1.0,
                min(1.0, ((close / base - 1.0) / max(atr_fraction * (5.0 ** 0.5), 0.015))),
            )

    action_component = {
        "breakout": 1.0,
        "bullish_push": 0.5,
        "liquidity_sweep_low": 0.25,
        "breakdown": -1.0,
        "bearish_push": -0.5,
        "liquidity_sweep_high": -0.25,
    }.get(str(price_action or "").lower(), 0.0)
    components = {
        "price_structure": round(price_component, 4),
        "ema_structure": round(ema_component, 4),
        "momentum": round(momentum_component, 4),
        "price_action": round(action_component, 4),
    }
    score = sum(_DIRECTION_WEIGHTS[key] * components[key] for key in _DIRECTION_WEIGHTS)
    bias = "long" if score >= 0.45 else "short" if score <= -0.45 else "neutral"
    directional_components = [
        value for value in components.values() if abs(value) >= 0.20
    ]
    supporting_components = sum(
        1
        for value in directional_components
        if (score >= 0 and value > 0) or (score < 0 and value < 0)
    )
    opposing_components = sum(
        1
        for value in directional_components
        if (score >= 0 and value < 0) or (score < 0 and value > 0)
    )
    evidence_quality = (
        "aligned"
        if supporting_components >= 3 and opposing_components == 0
        else "mixed"
        if opposing_components > 0
        else "limited"
    )
    trend = "震荡"
    if abs(return_pct) >= threshold_pct and efficiency >= 0.35:
        trend = "上涨" if return_pct > 0 else "下跌"
    return {
        "version": "btc-direction-v2",
        "score": round(score, 4),
        "bias": bias,
        "components": components,
        "weights": _DIRECTION_WEIGHTS.copy(),
        "evidence_quality": evidence_quality,
        "supporting_components": supporting_components,
        "opposing_components": opposing_components,
        "price_return_20_pct": round(return_pct, 4),
        "price_slope_pct": round(
            float(np.polyfit(np.arange(len(window)), window.to_numpy(dtype=float), 1)[0])
            * (len(window) - 1)
            / max(float(window.mean()), 1e-12)
            * 100.0,
            4,
        ) if len(window) >= 2 else 0.0,
        "price_range_pct": round(
            (float(window.max()) - float(window.min())) / max(first, 1e-12) * 100.0,
            4,
        ) if not window.empty else 0.0,
        "directional_efficiency": round(float(np.clip(efficiency, 0.0, 1.0)), 4),
        "threshold_pct": round(threshold_pct, 4),
        "period": period,
        "trend": trend,
    }


def _build_ewma_volatility_forecast(
    bars: pd.DataFrame,
    *,
    period: Optional[str],
) -> Dict[str, Any]:
    """Forecast next-bar volatility from closed returns using EWMA variance."""

    closes = pd.to_numeric(bars.get("close"), errors="coerce")
    closes = closes.where(closes > 0).dropna()
    returns = closes.pct_change().dropna()
    returns = returns[returns.map(pd.notna)]
    sample_count = int(len(returns))
    base = {
        "model": "ewma",
        "model_version": "btc-ewma-vol-v1",
        "bar_period": period,
        "sample_count": sample_count,
        "ewma_lambda": _EWMA_VOLATILITY_LAMBDA,
    }
    if sample_count < _EWMA_VOLATILITY_MIN_RETURNS:
        return {
            **base,
            "data_quality": "insufficient",
            "forecast_sigma_pct": None,
            "realized_sigma_20_pct": None,
            "historical_percentile": None,
            "regime": "insufficient",
            "position_multiplier_cap": 1.0,
            "risk_action": "no_adjustment",
        }

    alpha = 1.0 - _EWMA_VOLATILITY_LAMBDA
    sigma_series = returns.pow(2).ewm(alpha=alpha, adjust=False).mean().pow(0.5)
    forecast_sigma = _safe_float(sigma_series.iloc[-1])
    realized_sigma = _safe_float(returns.tail(20).std(ddof=0))
    history = sigma_series.iloc[:-1].dropna()
    percentile = None
    if forecast_sigma is not None and not history.empty:
        percentile = float((history <= forecast_sigma).mean() * 100)

    regime = "normal"
    position_cap = 1.0
    risk_action = "normal"
    if percentile is not None and percentile >= 90:
        regime = "extreme"
        position_cap = 0.25
        risk_action = "reduce_position_strongly"
    elif percentile is not None and percentile >= 75:
        regime = "elevated"
        position_cap = 0.5
        risk_action = "reduce_position"
    elif percentile is not None and percentile <= 10:
        regime = "compressed"
        risk_action = "require_breakout_confirmation"

    return {
        **base,
        "data_quality": "available",
        "forecast_sigma_pct": _round(
            forecast_sigma * 100 if forecast_sigma is not None else None,
            4,
        ),
        "realized_sigma_20_pct": _round(
            realized_sigma * 100 if realized_sigma is not None else None,
            4,
        ),
        "historical_percentile": _round(percentile, 2),
        "regime": regime,
        "position_multiplier_cap": position_cap,
        "risk_action": risk_action,
    }


def _utc_timestamp(value: Any) -> Optional[pd.Timestamp]:
    try:
        timestamp = pd.to_datetime(value, utc=True, errors="coerce")
    except (TypeError, ValueError):
        return None
    if pd.isna(timestamp):
        return None
    return pd.Timestamp(timestamp)


def _analysis_as_of(df: pd.DataFrame, override: Optional[datetime]) -> pd.Timestamp:
    if override is not None:
        timestamp = _utc_timestamp(override)
        if timestamp is not None:
            return timestamp
    timestamp = _utc_timestamp(df.attrs.get("fetched_at"))
    if timestamp is not None:
        return timestamp
    return pd.Timestamp(datetime.now(timezone.utc))


def _infer_period(df: pd.DataFrame, open_times: pd.Series) -> Optional[str]:
    configured = str(df.attrs.get("period") or "").strip().lower()
    if configured in _BAR_DURATION_BY_PERIOD:
        return configured

    valid_times = open_times.dropna().sort_values()
    if len(valid_times) < 2:
        return None
    median_delta = valid_times.diff().dropna().median()
    if median_delta <= pd.Timedelta(hours=1, minutes=30):
        return "hourly"
    if median_delta <= pd.Timedelta(hours=6):
        return "four_hour"
    if median_delta <= pd.Timedelta(days=2):
        return "daily"
    return None


def _split_closed_bars(
    df: pd.DataFrame,
    *,
    as_of: Optional[datetime],
) -> tuple[pd.DataFrame, Optional[Dict[str, Any]], Dict[str, Any]]:
    """Separate exchange-confirmed candles from the currently forming candle."""
    if "date" not in df.columns:
        return pd.DataFrame(), None, {"reason": "missing_bar_open_time"}

    ordered = df.sort_values("date").copy()
    open_times = pd.to_datetime(ordered["date"], utc=True, errors="coerce")
    period = _infer_period(df, open_times)
    duration = _BAR_DURATION_BY_PERIOD.get(period or "")
    if duration is None or open_times.isna().any():
        return pd.DataFrame(), None, {
            "reason": "unknown_bar_period_or_timestamp",
            "period": period,
        }

    snapshot_at = _analysis_as_of(df, as_of)
    close_times = open_times + duration
    closed_mask = close_times <= snapshot_at
    closed = ordered.loc[closed_mask].copy()
    partial = ordered.loc[~closed_mask].copy()

    live_partial_bar = None
    if not partial.empty:
        latest_index = partial.index[-1]
        latest = partial.loc[latest_index]
        latest_open = open_times.loc[latest_index]
        latest_close = close_times.loc[latest_index]
        live_partial_bar = {
            "is_closed": False,
            "open_time": latest_open.isoformat(),
            "close_time": latest_close.isoformat(),
            "price": _round(_safe_float(latest.get("close"))),
            "volume": _round(_safe_float(latest.get("volume")), 4),
        }

    latest_closed_at = None
    if not closed.empty:
        latest_index = closed.index[-1]
        latest_closed_at = open_times.loc[latest_index].isoformat()
    metadata = {
        "period": period,
        "as_of": snapshot_at.isoformat(),
        "closed_bar_count": int(len(closed)),
        "partial_bar_count": int(len(partial)),
        "latest_closed_bar_open_time": latest_closed_at,
        "indicators_use_closed_bars_only": True,
    }
    return closed, live_partial_bar, metadata


def _build_event_context(
    bars: pd.DataFrame,
    *,
    close: float,
    recent_high: Optional[float],
    recent_low: Optional[float],
    high_swept: bool,
    low_swept: bool,
    close_above_resistance: bool,
    close_below_support: bool,
    latest_open: Optional[float],
    latest_high: Optional[float],
    latest_low: Optional[float],
    atr14: Optional[float],
    vwap: Optional[float],
    ema20: Optional[float],
) -> Dict[str, Any]:
    """Summarize BTC events into a symmetric, bounded right-side state machine."""
    prior = bars.iloc[:-1] if len(bars) > 1 else bars
    reference_window = prior.tail(12)
    event_window = bars.tail(6)

    reference_high = _safe_float(reference_window["high"].max()) if not reference_window.empty else None
    event_low = _safe_float(event_window["low"].min()) if not event_window.empty else None
    event_low_bar = event_window.loc[event_window["low"].idxmin()] if event_low is not None else None
    event_bar_high = _safe_float(event_low_bar.get("high")) if event_low_bar is not None else None

    drop_from_reference_high_pct = _pct_change(event_low, reference_high)
    rebound_from_event_low_pct = _pct_change(close, event_low)
    atr_move = None
    if reference_high is not None and event_low is not None and atr14 and atr14 > 0:
        atr_move = (reference_high - event_low) / atr14

    shock_move = bool(
        (drop_from_reference_high_pct is not None and drop_from_reference_high_pct <= -3.0)
        or (atr_move is not None and atr_move >= 2.0)
    )
    # Freeze the selloff trial trigger at the event candle high.  EMA/VWAP are
    # later quality and scale-in references; choosing only levels still above
    # the current close made the trigger move higher after every reclaim and
    # turned an early right-side trial into a late, retrospective confirmation.
    confirmation_price = event_bar_high
    confirmation_source = "event_bar_high" if event_bar_high is not None else None
    if confirmation_price is None:
        fallback_candidates = [value for value in (ema20, vwap) if value is not None]
        confirmation_price = min(fallback_candidates) if fallback_candidates else None
        confirmation_source = "ema20_or_vwap_fallback" if confirmation_price is not None else None
    invalidation_buffer = atr14 * 0.3 if atr14 is not None and atr14 > 0 else None
    long_invalidation = (event_low - invalidation_buffer) if event_low is not None and invalidation_buffer is not None else event_low
    short_breakdown = recent_low if recent_low is not None else event_low

    event_open = _safe_float(latest_open)
    event_high = _safe_float(latest_high)
    event_low_price = _safe_float(latest_low)
    body_high = max(value for value in (event_open, close) if value is not None)
    body_low = min(value for value in (event_open, close) if value is not None)
    band_buffer = atr14 * 0.25 if atr14 is not None and atr14 > 0 else max(abs(close) * 0.002, 1.0)
    stop_buffer = invalidation_buffer if invalidation_buffer is not None else band_buffer

    right_side_state = "wait"
    right_side_direction = "wait"
    right_side_confirmation = None
    right_side_invalidation = None
    right_side_retest_zone = None
    right_side_continuation = None

    # A sweep arms a directional setup but never becomes an immediate market order.
    # The continuation branch allows a small trial when there is no retest, while
    # the ATR guard prevents a late, overextended entry.
    if high_swept and not close_above_resistance:
        right_side_state = "sweep_detected"
        right_side_direction = "short"
        right_side_confirmation = body_low
        right_side_invalidation = (event_high + stop_buffer) if event_high is not None else None
        right_side_retest_zone = [
            _round(body_low - band_buffer),
            _round(body_low + band_buffer),
        ]
        right_side_continuation = body_low
    elif low_swept and not close_below_support:
        right_side_state = "sweep_detected"
        right_side_direction = "long"
        right_side_confirmation = body_high
        right_side_invalidation = (event_low_price - stop_buffer) if event_low_price is not None else None
        right_side_retest_zone = [
            _round(body_high - band_buffer),
            _round(body_high + band_buffer),
        ]
        right_side_continuation = body_high
    elif close_below_support:
        right_side_state = "breakdown_confirmed"
        right_side_direction = "short"
        right_side_confirmation = short_breakdown
        right_side_invalidation = (recent_high + stop_buffer) if recent_high is not None else None
        right_side_retest_zone = (
            [_round(short_breakdown - band_buffer), _round(short_breakdown + band_buffer)]
            if short_breakdown is not None
            else None
        )
        right_side_continuation = short_breakdown
    elif close_above_resistance:
        right_side_state = "breakout_confirmed"
        right_side_direction = "long"
        right_side_confirmation = recent_high
        right_side_invalidation = (recent_low - stop_buffer) if recent_low is not None else None
        right_side_retest_zone = (
            [_round(recent_high - band_buffer), _round(recent_high + band_buffer)]
            if recent_high is not None
            else None
        )
        right_side_continuation = recent_high
    elif shock_move and confirmation_price is not None:
        right_side_state = (
            "selloff_rebound_confirmed"
            if close >= confirmation_price
            else "selloff_rebound_candidate"
        )
        right_side_direction = "long"
        right_side_confirmation = confirmation_price
        right_side_invalidation = long_invalidation
        right_side_retest_zone = [
            _round(confirmation_price - band_buffer),
            _round(confirmation_price + band_buffer),
        ]
        right_side_continuation = confirmation_price

    no_chase_distance_atr = 0.5 if shock_move and right_side_direction == "long" else 0.75
    no_chase_distance = (
        atr14 * no_chase_distance_atr
        if atr14 is not None and atr14 > 0
        else band_buffer * (2 if no_chase_distance_atr == 0.5 else 3)
    )
    no_chase_price = None
    if right_side_confirmation is not None:
        no_chase_price = (
            right_side_confirmation - no_chase_distance
            if right_side_direction == "short"
            else right_side_confirmation + no_chase_distance
        )

    right_side = {
        "version": "btc-right-side-v1",
        "state": right_side_state,
        "direction": right_side_direction,
        "confirmation_price": _round(right_side_confirmation),
        "continuation_price": _round(right_side_continuation),
        "retest_zone": right_side_retest_zone,
        "invalidation_price": _round(right_side_invalidation),
        "confirmation_source": confirmation_source,
        "no_chase_distance_atr": no_chase_distance_atr,
        "no_chase_price": _round(no_chase_price),
        "max_wait_bars": 4,
        "trial_position_pct": 25,
        "confirmation_add_requires_retest": True,
    }

    event_type = "none"
    suggested_direction = "wait"
    urgency = "normal"
    interpretation = "未检测到足够明确的急跌、扫低或反转事件。"

    if high_swept and not close_above_resistance:
        event_type = "liquidity_sweep_high_reversal_candidate"
        suggested_direction = "conditional_short"
        urgency = "high"
        interpretation = "插针扫过前高后未收盘站上，启动右侧空头状态；先等收盘确认，直接下跌时仅允许受追价保护的小仓试空。"
    elif low_swept and not close_below_support:
        event_type = "liquidity_sweep_low_reversal_candidate"
        suggested_direction = "conditional_long"
        urgency = "high"
        interpretation = "插针扫过前低后未收盘跌破，启动右侧多头状态；先等收盘确认，直接上涨时仅允许受追价保护的小仓试多。"
    elif shock_move:
        urgency = "high"
        if confirmation_price is not None and close >= confirmation_price:
            event_type = "selloff_rebound_confirmed"
            suggested_direction = "long"
            interpretation = "急跌后已收回关键确认价，允许评估日内反弹多单，但必须使用事件低点下方作为失效边界。"
        elif rebound_from_event_low_pct is not None and rebound_from_event_low_pct >= 0.5:
            event_type = "selloff_rebound_candidate"
            suggested_direction = "conditional_long"
            interpretation = "急跌后从低点反弹，但尚未完全确认，需等待确认价触发，避免左侧抄底。"
        else:
            event_type = "sharp_selloff_wait_reclaim"
            suggested_direction = "wait"
            interpretation = "急跌仍未出现足够右侧确认，不应直接抄底；必须同时给出上破确认与下破延续两套条件。"
    elif close_below_support:
        event_type = "breakdown_continuation"
        suggested_direction = "conditional_short"
        urgency = "high"
        interpretation = "收盘跌破前低/支撑，优先按跌破延续处理，反抽不过确认价时偏空。"

    return {
        "type": event_type,
        "suggested_direction": suggested_direction,
        "urgency": urgency,
        "reference_high": _round(reference_high),
        "event_low": _round(event_low),
        "event_bar_high": _round(event_bar_high),
        "drop_from_reference_high_pct": _round(drop_from_reference_high_pct, 2),
        "rebound_from_event_low_pct": _round(rebound_from_event_low_pct, 2),
        "atr_move": _round(atr_move, 2),
        "trigger_reference": {
            "long_confirmation_price": _round(confirmation_price),
            "long_confirmation_source": confirmation_source,
            "long_invalidation_price": _round(long_invalidation),
            "short_breakdown_price": _round(short_breakdown),
            "stop_buffer_atr": _round(invalidation_buffer),
        },
        "right_side": right_side,
        "interpretation": interpretation,
    }


def build_crypto_technical_context(
    df: pd.DataFrame,
    code: str,
    *,
    lookback: int = 60,
    as_of: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Build Price Action/Fibonacci/Volume/VWAP/EMA context for supported crypto symbols."""
    if not _is_supported_crypto_code(code) or df is None or df.empty:
        return None

    required = {"open", "high", "low", "close", "volume"}
    if not required.issubset(set(df.columns)):
        return None

    closed_bars, live_partial_bar, bar_metadata = _split_closed_bars(df, as_of=as_of)
    bars = closed_bars.tail(max(20, lookback)).copy()
    if len(bars) < 20:
        return None

    for column in ("open", "high", "low", "close", "volume"):
        bars[column] = pd.to_numeric(bars[column], errors="coerce")
    bars = bars.dropna(subset=["high", "low", "close"])
    if bars.empty:
        return None

    latest = bars.iloc[-1]
    prev = bars.iloc[-2] if len(bars) >= 2 else latest
    close = _safe_float(latest.get("close"))
    high = _safe_float(latest.get("high"))
    low = _safe_float(latest.get("low"))
    prev_close = _safe_float(prev.get("close"))
    if close is None or high is None or low is None:
        return None

    swing_high = _safe_float(bars["high"].max())
    swing_low = _safe_float(bars["low"].min())
    swing_range = (swing_high - swing_low) if swing_high is not None and swing_low is not None else None
    fib_levels: Dict[str, Optional[float]] = {}
    if swing_range and swing_range > 0 and swing_high is not None:
        for label, ratio in (
            ("38.2%", 0.382),
            ("50.0%", 0.5),
            ("61.8%", 0.618),
        ):
            fib_levels[label] = _round(swing_high - swing_range * ratio)

    ema_fast = bars["close"].ewm(span=20, adjust=False).mean()
    ema_slow = bars["close"].ewm(span=50, adjust=False).mean()
    ema20 = _safe_float(ema_fast.iloc[-1])
    ema50 = _safe_float(ema_slow.iloc[-1])

    typical_price = (bars["high"] + bars["low"] + bars["close"]) / 3
    volume = bars["volume"].fillna(0)
    volume_sum = _safe_float(volume.tail(20).sum())
    vwap = None
    if volume_sum and volume_sum > 0:
        vwap = _safe_float((typical_price.tail(20) * volume.tail(20)).sum() / volume_sum)

    avg_volume = _safe_float(volume.tail(21).iloc[:-1].mean()) if len(volume) >= 21 else _safe_float(volume.mean())
    latest_volume = _safe_float(latest.get("volume"))
    volume_ratio = None
    if avg_volume and avg_volume > 0 and latest_volume is not None:
        volume_ratio = latest_volume / avg_volume

    prev_close_series = bars["close"].shift(1)
    true_range = pd.concat(
        [
            bars["high"] - bars["low"],
            (bars["high"] - prev_close_series).abs(),
            (bars["low"] - prev_close_series).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = _safe_float(true_range.tail(14).mean()) if len(true_range.dropna()) >= 14 else None
    atr_pct = (atr14 / close * 100) if atr14 is not None and close > 0 else None

    prior_bars = bars.iloc[:-1] if len(bars) > 1 else bars
    recent_high = _safe_float(prior_bars["high"].tail(20).max())
    recent_low = _safe_float(prior_bars["low"].tail(20).min())
    body_high = max(_safe_float(latest.get("open")) or close, close)
    body_low = min(_safe_float(latest.get("open")) or close, close)
    close_change_pct = None
    if prev_close and prev_close > 0:
        close_change_pct = (close - prev_close) / prev_close * 100

    high_swept = recent_high is not None and high > recent_high
    low_swept = recent_low is not None and low < recent_low
    close_above_resistance = recent_high is not None and close > recent_high
    close_below_support = recent_low is not None and close < recent_low

    price_action = "range"
    if close_above_resistance:
        price_action = "breakout"
    elif close_below_support:
        price_action = "breakdown"
    elif high_swept and not close_above_resistance:
        price_action = "liquidity_sweep_high"
    elif low_swept and not close_below_support:
        price_action = "liquidity_sweep_low"
    elif close_change_pct is not None and close_change_pct > 0 and close >= body_high:
        price_action = "bullish_push"
    elif close_change_pct is not None and close_change_pct < 0 and close <= body_low:
        price_action = "bearish_push"

    volume_confirmation = "normal"
    if volume_ratio is not None:
        if volume_ratio >= 1.5:
            volume_confirmation = "high"
        elif volume_ratio <= 0.7:
            volume_confirmation = "low"

    vwap_position = None
    if vwap is not None:
        vwap_position = "above" if close > vwap else "below" if close < vwap else "at"

    ema_structure = None
    if ema20 is not None and ema50 is not None:
        if close > ema20 > ema50:
            ema_structure = "bullish"
        elif close < ema20 < ema50:
            ema_structure = "bearish"
        else:
            ema_structure = "mixed"

    event_context = _build_event_context(
        bars,
        close=close,
        recent_high=recent_high,
        recent_low=recent_low,
        high_swept=bool(high_swept),
        low_swept=bool(low_swept),
        close_above_resistance=bool(close_above_resistance),
        close_below_support=bool(close_below_support),
        latest_open=_safe_float(latest.get("open")),
        latest_high=high,
        latest_low=low,
        atr14=atr14,
        vwap=vwap,
        ema20=ema20,
    )
    volatility_forecast = _build_ewma_volatility_forecast(
        bars,
        period=bar_metadata.get("period"),
    )
    direction_snapshot = _build_direction_snapshot(
        bars,
        close=close,
        ema20=ema20,
        ema50=ema50,
        atr_pct=atr_pct,
        price_action=price_action,
        period=bar_metadata.get("period"),
    )

    intraday_range = None
    if bar_metadata.get("period") == "hourly" and len(bars) >= 7:
        range_bars = bars.tail(7)
        timestamps = pd.to_datetime(range_bars["date"], utc=True)
        if timestamps.diff().iloc[1:].eq(pd.Timedelta(hours=1)).all():
            range_prior = range_bars.iloc[:-1]
            intraday_range = {
                "low": _safe_float(range_prior["low"].min()),
                "high": _safe_float(range_prior["high"].max()),
                "latest_open": _safe_float(latest.get("open")),
                "latest_low": low,
                "latest_high": high,
                "latest_close": close,
            }

    return {
        "framework": "Price Action + Fibonacci + Volume + VWAP + EMA",
        "lookback_bars": int(len(bars)),
        "bar_state": bar_metadata,
        "live_partial_bar": live_partial_bar,
        "price_action": {
            "state": price_action,
            "recent_high": _round(recent_high),
            "recent_low": _round(recent_low),
            "close_change_pct": _round(close_change_pct, 2),
            "high_swept": bool(high_swept),
            "low_swept": bool(low_swept),
            "close_above_resistance": bool(close_above_resistance),
            "close_below_support": bool(close_below_support),
        },
        "fibonacci": {
            "swing_high": _round(swing_high),
            "swing_low": _round(swing_low),
            "retracement_levels": fib_levels,
        },
        "volume": {
            "latest": _round(latest_volume, 4),
            "average": _round(avg_volume, 4),
            "ratio": _round(volume_ratio, 2),
            "confirmation": volume_confirmation,
        },
        "volatility": {
            "atr14": _round(atr14),
            "atr14_pct": _round(atr_pct, 2),
            "forecast": volatility_forecast,
            "stop_loss_guidance": "止损距离应避开日常 ATR 噪音，除非是明确的超短线计划。",
        },
        "vwap": {
            "rolling_20": _round(vwap),
            "price_position": vwap_position,
        },
        "ema": {
            "ema20": _round(ema20),
            "ema50": _round(ema50),
            "structure": ema_structure,
        },
        "direction": direction_snapshot,
        "event": event_context,
        "intraday_range": intraday_range,
    }


def _infer_bias(context: Optional[Dict[str, Any]]) -> str:
    if not isinstance(context, dict):
        return "neutral"

    direction = context.get("direction")
    if isinstance(direction, dict) and str(direction.get("version") or "") == "btc-direction-v2":
        bias = str(direction.get("bias") or "neutral").strip().lower()
        if bias in {"long", "short", "neutral"}:
            return bias

    ema_structure = ((context.get("ema") or {}).get("structure") or "").strip().lower()
    vwap_position = ((context.get("vwap") or {}).get("price_position") or "").strip().lower()
    price_action = ((context.get("price_action") or {}).get("state") or "").strip().lower()

    bullish_score = 0
    bearish_score = 0
    if ema_structure == "bullish":
        bullish_score += 2
    elif ema_structure == "bearish":
        bearish_score += 2

    if vwap_position == "above":
        bullish_score += 1
    elif vwap_position == "below":
        bearish_score += 1

    if price_action in {"breakout", "bullish_push", "liquidity_sweep_low"}:
        bullish_score += 1
    elif price_action in {"breakdown", "bearish_push", "liquidity_sweep_high"}:
        bearish_score += 1

    if bullish_score > bearish_score:
        return "long"
    if bearish_score > bullish_score:
        return "short"
    return "neutral"


def _alignment(daily_bias: str, hourly_bias: str) -> str:
    if daily_bias in {"long", "short"} and hourly_bias == daily_bias:
        return f"aligned_{daily_bias}"
    if daily_bias == "short" and hourly_bias == "long":
        return "countertrend_long"
    if daily_bias == "long" and hourly_bias == "short":
        return "countertrend_short"
    if daily_bias in {"long", "short"}:
        return f"wait_for_{daily_bias}_trigger"
    if hourly_bias in {"long", "short"}:
        return "hourly_only_wait_daily_confirmation"
    return "neutral"


def _opportunity_text(alignment: str) -> str:
    if alignment == "aligned_long":
        return "小时线与日线偏多共振，可寻找顺日线的日内多单触发；止损与仓位必须受日线失效位约束。"
    if alignment == "aligned_short":
        return "小时线与日线偏空共振，可寻找顺日线的日内空单触发；止损与仓位必须受日线失效位约束。"
    if alignment == "countertrend_long":
        return "日线偏空但小时线偏多，可评估逆日线短线多单机会；必须轻仓、严格止损、限定日内有效期，不能升级为日线反转。"
    if alignment == "countertrend_short":
        return "日线偏多但小时线偏空，可评估逆日线短线空单机会；必须轻仓、严格止损、限定日内有效期，不能升级为日线反转。"
    if alignment == "hourly_only_wait_daily_confirmation":
        return "小时线有短线信号但缺少明确日线方向，可作为独立日内机会评估，需降低仓位并写清触发与失效条件。"
    if alignment.startswith("wait_for_"):
        return "日线方向存在，但小时线尚未给出同向触发，等待小时线回踩/突破/跌破确认。"
    return "多空证据不足，日内以等待或区间观察为主。"


def build_crypto_multi_timeframe_context(
    daily_df: pd.DataFrame,
    hourly_df: Optional[pd.DataFrame],
    code: str,
) -> Optional[Dict[str, Any]]:
    """Build a BTC context where the hourly layer can express independent intraday opportunities."""
    daily_context = build_crypto_technical_context(daily_df, code)
    if not daily_context:
        return None

    hourly_context = build_crypto_technical_context(hourly_df, code, lookback=BTC_HOURLY_LOOKBACK_BARS) if hourly_df is not None else None
    result = dict(daily_context)
    result["timeframes"] = {"daily": daily_context}

    daily_bias = _infer_bias(daily_context)
    hourly_bias = _infer_bias(hourly_context)
    alignment = _alignment(daily_bias, hourly_bias)

    if hourly_context:
        result["timeframes"]["hourly"] = hourly_context

    result["intraday"] = {
        "timeframe": "1h",
        "rule": "小时线作为独立日内机会层，日线提供背景、关键位和风险边界，但不一票否决小时线方向。",
        "daily_bias": daily_bias,
        "hourly_bias": hourly_bias,
        "alignment": alignment,
        "opportunity": _opportunity_text(alignment),
        "notes": [
            "顺日线方向的小时线触发优先级更高；逆日线机会只能按短线/日内计划处理。",
            "小时线入场、加减仓与止损应参考日线关键支撑/阻力和失效条件，但允许给出相反方向短线机会。",
        ],
    }
    return result
