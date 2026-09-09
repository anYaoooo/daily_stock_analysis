# -*- coding: utf-8 -*-
"""Leakage-aware fixed-length sequence datasets for BTC multi-task training."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

try:  # PyTorch remains optional for the existing non-ML application paths.
    import torch
    from torch.utils.data import Dataset
except ImportError:  # pragma: no cover - exercised only in minimal deployments
    torch = None  # type: ignore[assignment]

    class Dataset:  # type: ignore[no-redef]
        pass


REGIME_LABELS = ("trend_up", "trend_down", "high_volatility", "sideways")
REGIME_TO_INDEX = {label: index for index, label in enumerate(REGIME_LABELS)}


@dataclass(frozen=True)
class SequenceData:
    """Numpy representation used to construct train/validation datasets."""

    features: np.ndarray
    returns: dict[str, np.ndarray]
    volatilities: dict[str, np.ndarray]
    directions: dict[str, np.ndarray]
    regimes: dict[str, np.ndarray]
    timestamps: np.ndarray
    feature_names: tuple[str, ...]
    horizons: tuple[str, ...]

    @property
    def sample_count(self) -> int:
        return int(self.features.shape[0])


def _require_torch() -> Any:
    if torch is None:
        raise RuntimeError("PyTorch is required for BTC Transformer training; install torch>=2.2")
    return torch


def _feature_columns(frame: pd.DataFrame, columns: Optional[Sequence[str]]) -> list[str]:
    selected = list(columns) if columns is not None else [column for column in frame.columns if column.startswith("feature_")]
    if not selected:
        raise ValueError("no feature columns found")
    missing = [column for column in selected if column not in frame.columns]
    if missing:
        raise ValueError(f"feature columns missing from frame: {missing}")
    return selected


def _contiguous_windows(frame: pd.DataFrame, length: int, bar_hours: Optional[float]) -> np.ndarray:
    """Check only edges inside a window, not the edge preceding its start."""
    if len(frame) < length:
        return np.zeros(0, dtype=bool)
    if "date" not in frame:
        return np.ones(len(frame) - length + 1, dtype=bool)
    dates = pd.to_datetime(frame["date"], utc=True, errors="coerce")
    if dates.isna().any() or not dates.is_monotonic_increasing or dates.duplicated().any():
        raise ValueError("sequence dates must be valid, unique and increasing")
    hours = bar_hours if bar_hours is not None else frame.attrs.get("bar_hours")
    duration = pd.Timedelta(hours=float(hours)) if hours is not None else dates.diff().dropna().min()
    if pd.isna(duration) or duration <= pd.Timedelta(0):
        raise ValueError("sequence bar duration must be positive")
    edges = dates.diff().iloc[1:].eq(duration).to_numpy()
    return np.lib.stride_tricks.sliding_window_view(edges, length - 1).all(axis=1)


def build_sequences(
    frame: pd.DataFrame,
    *,
    sequence_length: int,
    horizons: Mapping[str, int] | Sequence[str],
    feature_columns: Optional[Sequence[str]] = None,
    bar_hours: Optional[float] = None,
) -> SequenceData:
    """Build windows ending at ``t`` with labels strictly after ``t``.

    Missing rows stay on the original time axis. Windows crossing a missing
    row or a time gap are discarded instead of compressing the sequence.
    """

    _require_torch()
    if frame is None or frame.empty:
        raise ValueError("feature frame is empty")
    length = max(2, int(sequence_length))
    columns = _feature_columns(frame, feature_columns)
    horizon_names = tuple(horizons.keys()) if isinstance(horizons, Mapping) else tuple(horizons)
    required = []
    for name in horizon_names:
        required.extend(
            [f"target_return_{name}", f"target_volatility_{name}", f"target_direction_{name}", f"target_regime_{name}"]
        )
    clean = frame.reset_index(drop=True).copy()
    if len(clean) < length:
        raise ValueError(f"not enough complete rows for sequence_length={length}")

    values = clean[columns].to_numpy(dtype=np.float32)
    # Build the complete window tensor in one operation.  The previous
    # row-by-row iloc loop dominated long-history training time without
    # changing the leakage boundary or label alignment.
    windows = np.lib.stride_tricks.sliding_window_view(values, length, axis=0)
    windows = np.moveaxis(windows, -1, 1)
    valid = np.isfinite(values).all(axis=1)
    window_valid = np.lib.stride_tricks.sliding_window_view(valid, length, axis=0).all(axis=1)
    window_valid &= _contiguous_windows(clean, length, bar_hours)
    window_valid &= clean[required].notna().all(axis=1).to_numpy()[length - 1:]
    if not window_valid.any():
        raise ValueError(f"not enough continuous complete rows for sequence_length={length}")
    windows = windows[window_valid]
    timestamps = clean["date"].to_numpy()[length - 1 :][window_valid] if "date" in clean.columns else np.arange(len(window_valid))[window_valid]
    returns: dict[str, np.ndarray] = {}
    volatilities: dict[str, np.ndarray] = {}
    directions: dict[str, np.ndarray] = {}
    regimes: dict[str, np.ndarray] = {}
    for name in horizon_names:
        returns[name] = clean[f"target_return_{name}"].to_numpy(dtype=np.float32)[length - 1 :][window_valid]
        volatilities[name] = clean[f"target_volatility_{name}"].to_numpy(dtype=np.float32)[length - 1 :][window_valid]
        directions[name] = clean[f"target_direction_{name}"].to_numpy()[length - 1 :][window_valid].astype(np.int64) + 1  # -1/0/1 -> 0/1/2
        regime_values = clean[f"target_regime_{name}"].astype(str).to_numpy()[length - 1 :][window_valid]
        unknown = sorted(set(regime_values) - set(REGIME_TO_INDEX))
        if unknown:
            raise ValueError(f"unsupported regime label: {unknown[0]}")
        regimes[name] = np.asarray([REGIME_TO_INDEX[value] for value in regime_values], dtype=np.int64)
    return SequenceData(
        features=np.asarray(windows, dtype=np.float32),
        returns={name: np.asarray(values, dtype=np.float32) for name, values in returns.items()},
        volatilities={name: np.asarray(values, dtype=np.float32) for name, values in volatilities.items()},
        directions={name: np.asarray(values, dtype=np.int64) for name, values in directions.items()},
        regimes={name: np.asarray(values, dtype=np.int64) for name, values in regimes.items()},
        timestamps=np.asarray(timestamps),
        feature_names=tuple(columns),
        horizons=horizon_names,
    )


class SequenceDataset(Dataset):
    """Torch dataset exposing one target dictionary per sequence."""

    def __init__(self, data: SequenceData, indices: Optional[Sequence[int]] = None) -> None:
        _require_torch()
        self.data = data
        self.indices = np.arange(data.sample_count, dtype=np.int64) if indices is None else np.asarray(indices, dtype=np.int64)
        # Materialize tensors once; constructing a new tensor for every
        # __getitem__ call adds a large CPU copy cost to long GPU runs.
        self.feature_tensor = torch.from_numpy(np.asarray(data.features, dtype=np.float32))
        self.target_tensors = {
            horizon: {
                "return": torch.from_numpy(np.asarray(data.returns[horizon], dtype=np.float32)),
                "volatility": torch.from_numpy(np.asarray(data.volatilities[horizon], dtype=np.float32)),
                "direction": torch.from_numpy(np.asarray(data.directions[horizon], dtype=np.int64)),
                "regime": torch.from_numpy(np.asarray(data.regimes[horizon], dtype=np.int64)),
            }
            for horizon in data.horizons
        }

    def __len__(self) -> int:
        return int(len(self.indices))

    def __getitem__(self, index: int) -> tuple[Any, dict[str, dict[str, Any]]]:
        position = int(self.indices[index])
        targets = {
            horizon: {
                name: values[position]
                for name, values in target_values.items()
            }
            for horizon, target_values in self.target_tensors.items()
        }
        return self.feature_tensor[position], targets


def latest_sequence(
    frame: pd.DataFrame,
    *,
    sequence_length: int,
    feature_columns: Sequence[str],
    bar_hours: Optional[float] = None,
) -> tuple[np.ndarray, Any]:
    """Return the latest feature-only window for inference."""

    length = max(2, int(sequence_length))
    clean = frame.reset_index(drop=True).copy()
    contiguous = _contiguous_windows(clean, length, bar_hours)
    values = clean[list(feature_columns)].to_numpy(dtype=np.float32)[-length:]
    if len(values) < length or not contiguous[-1] or not np.isfinite(values).all():
        raise ValueError(f"latest window is not continuous and complete for sequence_length={length}")
    return values, clean.iloc[-1].get("date")


__all__ = ["REGIME_LABELS", "SequenceData", "SequenceDataset", "build_sequences", "latest_sequence"]
