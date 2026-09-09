"""Measured interval liquidations for offline training, never inferred from OI.

CSV contract: date (UTC interval start), available_at, liquidation_long,
liquidation_short (quote notional), complete (true/false), source, symbol,
unit (quote_notional). A zero must be explicitly observed. Missing intervals
and late publications remain missing; interval flows are never forward filled.
Each interval is assigned to the next bar to allow one bar of publication lag.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pandas as pd


def merge_measured_liquidations(bars: pd.DataFrame, path: Path, *, bar_hours: float, expected_symbol: str) -> pd.DataFrame:
    required = {"date", "available_at", "liquidation_long", "liquidation_short", "complete", "source", "symbol", "unit"}
    measured = pd.read_csv(path)
    if not required.issubset(measured.columns):
        raise ValueError(f"liquidation CSV missing columns: {sorted(required - set(measured.columns))}")
    if measured.empty:
        raise ValueError("liquidation CSV contains no measurements")
    for key in ("source", "symbol", "unit"):
        if measured[key].isna().any() or measured[key].astype(str).str.strip().eq("").any() or measured[key].nunique() != 1:
            raise ValueError(f"liquidation CSV must identify exactly one nonempty {key}")
    if measured["unit"].iloc[0] != "quote_notional":
        raise ValueError("liquidation amounts must be quote_notional, not counts or contract quantities")
    if not expected_symbol or measured["symbol"].iloc[0] != expected_symbol:
        raise ValueError("liquidation symbol must match the explicitly configured training instrument")
    duration = pd.Timedelta(hours=bar_hours)
    if duration <= pd.Timedelta(0):
        raise ValueError("bar_hours must be positive")
    for column in ("date", "available_at"):
        measured[column] = pd.to_datetime(measured[column], utc=True, errors="raise", format="mixed")
        if measured[column].isna().any():
            raise ValueError(f"liquidation CSV contains missing {column}")
    if measured["date"].duplicated().any():
        raise ValueError("liquidation intervals must be unique; aggregate and deduplicate events at the source")
    complete = measured["complete"].astype(str).str.lower()
    if not complete.isin(["true", "false", "1", "0"]).all():
        raise ValueError("liquidation complete must be true/false or 1/0")
    complete = complete.isin(["true", "1"])
    amounts = ["liquidation_long", "liquidation_short"]
    for column in amounts:
        measured[column] = pd.to_numeric(measured[column], errors="raise")
    if (~np.isfinite(measured.loc[complete, amounts])).any().any() or measured[amounts].lt(0).any().any():
        raise ValueError("complete liquidation intervals require finite nonnegative amounts on both sides")
    if (measured["available_at"] < measured["date"] + duration).any():
        raise ValueError("interval liquidations cannot be available before their interval closes")
    result = bars.copy()
    if set(amounts).intersection(result.columns):
        raise ValueError("input already contains liquidation columns; provide a single explicit source")
    result["date"] = pd.to_datetime(result["date"], utc=True, errors="raise", format="mixed")
    if result.empty or result["date"].isna().any() or result["date"].duplicated().any():
        raise ValueError("OHLCV dates must be nonempty, valid and unique for liquidation alignment")
    if ((measured["date"] - result["date"].min()) % duration != pd.Timedelta(0)).any():
        raise ValueError("liquidation interval starts do not align with the OHLCV bar grid")
    # Use the preceding interval's flow. A publication arriving later than this
    # decision remains unknown rather than leaking into earlier feature history.
    measured["date"] = measured["date"] + duration
    observed = complete & measured["available_at"].le(measured["date"] + duration)
    measured.loc[~observed, amounts] = np.nan
    aligned = measured.set_index("date")[amounts]
    result = result.join(aligned, on="date")
    result.attrs.update(bars.attrs)
    result.attrs["measured_liquidations"] = {
        "source": str(measured["source"].iloc[0]), "symbol": str(measured["symbol"].iloc[0]),
        "unit": "quote_notional", "input_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "interval_hours": bar_hours, "rows": len(measured),
        "observed_rows": int(observed.sum()), "late_or_incomplete_rows": int((~observed).sum()),
        "lag_bars": 1,
        "alignment": "previous_interval; available_at <= decision_bar_close; no fill",
    }
    return result
