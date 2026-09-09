#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the offline BTC PatchTST/iTransformer research trainer on a CSV."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Optional, Sequence

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from src.services.btc_transformer import (  # noqa: E402
    DEFAULT_RESEARCH_SEEDS,
    DEFAULT_NEUTRAL_BANDS,
    TransformerFeatureConfig,
    TransformerTrainingConfig,
    WalkForwardTransformerTrainer,
    run_research_experiment,
)
from src.services.btc_transformer.research import run_holdout_research, run_label_sweep  # noqa: E402
from src.services.btc_transformer.liquidations import merge_measured_liquidations  # noqa: E402


DEFAULT_INPUT = Path("data/btc_okx_perpetual_1h_training.csv")
DEFAULT_HOURLY_HORIZONS = {"1h": 1, "4h": 4, "24h": 24}
DEFAULT_NEUTRAL_BANDS_BPS = {name: value * 10000.0 for name, value in DEFAULT_NEUTRAL_BANDS.items()}


def _display_progress(event: dict) -> None:
    kind = event["event"]
    if kind == "training":
        message = (f"seed={event['seed']} {event['phase']} "
                   f"epoch {event['epoch']}/{event['epochs']} batch {event['batch']}/{event['batches']} "
                   f"{event['percent']:.1f}% loss={event['loss']:.6f} "
                   f"elapsed={event['elapsed_seconds']:.0f}s ETA={event['eta_seconds']:.0f}s")
    else:
        message = " ".join(f"{key}={value}" for key, value in event.items())
    print(f"[训练] {message}", file=sys.stderr, flush=True)


def _merge_binance_funding(bars: pd.DataFrame, funding_path: Path) -> pd.DataFrame:
    """Add Binance funding without overwriting any OKX-derived fields."""
    if "date" not in bars.columns:
        raise ValueError("OKX bars must include date for Binance funding alignment")
    funding = pd.read_csv(funding_path)
    timestamp = next((c for c in ("date", "fundingTime", "timestamp") if c in funding.columns), None)
    rate = next((c for c in ("fundingRate", "funding_rate") if c in funding.columns), None)
    if timestamp is None or rate is None:
        raise ValueError("funding CSV must include date/fundingTime and fundingRate/funding_rate")
    funding = funding[[timestamp, rate]].copy()
    funding["event_time"] = pd.to_datetime(funding[timestamp], utc=True, errors="coerce")
    funding["funding_rate_binance"] = pd.to_numeric(funding[rate], errors="coerce")
    funding = funding.dropna(subset=["event_time", "funding_rate_binance"]).sort_values("event_time")
    if funding.empty:
        raise ValueError("funding CSV contains no valid events")
    # Funding is treated as available one closed hourly bar after its event.
    funding["available_at"] = funding["event_time"] + pd.Timedelta(hours=1)
    result = bars.copy()
    result["date"] = pd.to_datetime(result["date"], utc=True, errors="coerce")
    if result["date"].isna().any():
        raise ValueError("OKX bars contain invalid timestamps")
    result = result.sort_values("date").reset_index(drop=True)
    result = pd.merge_asof(
        result,
        funding[["available_at", "funding_rate_binance"]].drop_duplicates("available_at"),
        left_on="date",
        right_on="available_at",
        direction="backward",
        tolerance=pd.Timedelta(hours=9),
    ).drop(columns=["available_at"])
    result.attrs.update(bars.attrs)
    result.attrs["binance_funding_source"] = str(funding_path)
    result.attrs["binance_funding_available_lag_hours"] = 1
    return result


def _parse_horizons(value: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for item in str(value or "").split(","):
        name, separator, bars = item.partition(":")
        if not separator or not name.strip():
            raise argparse.ArgumentTypeError("horizons 应为 name:bars,name:bars，例如 15m:3,1h:12,4h:48")
        try:
            result[name.strip()] = int(bars)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"无效 horizon bars: {bars}") from exc
    return result


def _parse_neutral_bands(value: str) -> dict[str, float]:
    result: dict[str, float] = {}
    for item in str(value or "").split(","):
        name, separator, bps = item.partition(":")
        if not separator or not name.strip():
            raise argparse.ArgumentTypeError("neutral bands 应为 horizon:bps,horizon:bps，例如 1h:20,4h:40,24h:100")
        try:
            result[name.strip()] = max(0.0, float(bps))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"无效 neutral band bps: {bps}") from exc
    return result


def _parse_seeds(value: str) -> list[int]:
    try:
        seeds = [int(item.strip()) for item in str(value or "").split(",") if item.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("seeds 应为逗号分隔的整数，例如 7,13,29,43,71") from exc
    if len(set(seeds)) < 5:
        raise argparse.ArgumentTypeError("研究模式至少需要 5 个不同 seed")
    return list(dict.fromkeys(seeds))


def _parse_band_multipliers(value: str) -> list[float]:
    try:
        values = list(dict.fromkeys(float(item.strip()) for item in value.split(",")))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("中性带倍数应为逗号分隔的正数，例如 0.5,1,2") from exc
    if len(values) < 2 or not all(math.isfinite(v) and v > 0 for v in values):
        raise argparse.ArgumentTypeError("至少需要两个不同的有限正数倍数")
    return values


def _parse_ablation_features(value: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in str(value or "").split(",") if item.strip()))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="离线训练 BTC PatchTST/iTransformer 多任务研究模型。")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="OHLCV CSV 路径。")
    parser.add_argument("--funding-csv", type=Path, help="可选 Binance 永续资金费率事件 CSV；按事件时间+1小时向后合并，不覆盖 OKX 字段。")
    parser.add_argument("--liquidation-csv", type=Path, help="实测清算区间 CSV：date,available_at,liquidation_long,liquidation_short,complete,source,symbol,unit；unit=quote_notional，date 是区间开始。使用前一根区间，迟于决策 bar 收盘发布的数据标记缺失。")
    parser.add_argument("--liquidation-symbol", help="清算 CSV 必须匹配的训练标的完整代码；用于阻止其他标的数据混入。")
    parser.add_argument("--holdout-start", help="正式研究的独立留出集 UTC 起点（预先确定）；至少 20 epochs、5 seeds、2 开发折，必须提供清算 CSV 并启用状态特征。只在开发折选中性带，选定后评估留出集。")
    parser.add_argument("--min-liquidation-coverage", type=float, default=0.9, help="正式研究要求开发段、留出段实测清算覆盖率均达到此值，默认 0.9。")
    parser.add_argument("--progress", action=argparse.BooleanOptionalAction, default=True, help="向 stderr 展示候选/seed/折/epoch/loss/本次拟合 ETA；--no-progress 可关闭。")
    parser.add_argument("--output", type=Path, help="可选 JSON 输出路径。")
    parser.add_argument("--architecture", choices=("patchtst", "itransformer", "fusion"), default="patchtst")
    parser.add_argument("--horizons", type=_parse_horizons, default=dict(DEFAULT_HOURLY_HORIZONS), help="例如小时线 1h:1,4h:4,24h:24；5 分钟线可用 15m:3,1h:12,4h:48。")
    parser.add_argument("--sequence-length", type=int, default=256)
    parser.add_argument("--patch-length", type=int, default=16)
    parser.add_argument("--stride", type=int, default=8)
    parser.add_argument("--d-model", type=int, default=128)
    parser.add_argument("--heads", type=int, default=8)
    parser.add_argument("--layers", type=int, default=3)
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--learning-rate", type=float, default=1e-4)
    parser.add_argument("--min-train-samples", type=int, default=5000)
    parser.add_argument("--validation-samples", type=int, default=168)
    parser.add_argument("--purge-samples", type=int, default=48)
    parser.add_argument("--folds", type=int, default=12)
    parser.add_argument("--bar-hours", type=float, default=1.0, help="每根 K 线覆盖小时数，5m 数据为 0.0833333。")
    parser.add_argument("--state-features", action="store_true", help="加入 1/4/24/168 小时波动、OI、资金费率与清算状态特征。")
    parser.add_argument("--neutral-band-multipliers", type=_parse_band_multipliers, help="多组中性带对照，例如 0.5,1,2；固定模型与交易阈值，至少两折，不拟合最新模型。")
    parser.add_argument("--neutral-band-bps", type=float, default=35.0, help="方向标签的中性区间（基点），区间内不产生多空标签。")
    parser.add_argument(
        "--neutral-band-bps-by-horizon",
        type=_parse_neutral_bands,
        default=dict(DEFAULT_NEUTRAL_BANDS_BPS),
        help="按 horizon 覆盖中性区间，例如 1h:35,4h:70,24h:100；未列出的 horizon 使用 --neutral-band-bps。",
    )
    parser.add_argument(
        "--class-weighted-loss",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="启用方向/regime 逆频率类别权重；默认开启以降低中性类别塌缩，可用 --no-class-weighted-loss 关闭。",
    )
    parser.add_argument(
        "--class-weight-power",
        type=float,
        default=0.5,
        help="类别逆频率权重的幂次；0.5 为平方根权重，降低少数类过补偿，0 可关闭权重差异。",
    )
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--device", default="cpu", help="PyTorch 设备，例如 cpu、cuda 或 cuda:0；默认 cpu。")
    parser.add_argument("--target-clip-sigma", type=float, default=5.0, help="回归目标按训练折稳健缩放后的裁剪范围，默认 ±5。")
    parser.add_argument("--trading-cost-bps", type=float, default=10.0, help="交易成本（往返基点），仅用于交易信号过滤和评估。")
    parser.add_argument("--min-signal-edge-bps", type=float, default=5.0, help="除交易成本外要求的最小预期收益缓冲（基点）。")
    parser.add_argument("--signal-confidence-threshold", type=float, default=0.55, help="方向概率进入交易信号所需的最低置信度。")
    parser.add_argument("--direction-consistency-weight", type=float, default=0.0, help="收益回归与方向概率一致性损失的权重；默认关闭，避免长周期噪声压制方向分类。")
    parser.add_argument("--return-loss-weight", type=float, default=1.0, help="收益回归损失权重。")
    parser.add_argument("--volatility-loss-weight", type=float, default=0.3, help="波动率回归损失权重。")
    parser.add_argument("--direction-loss-weight", type=float, default=1.0, help="方向分类损失权重。")
    parser.add_argument("--regime-loss-weight", type=float, default=0.0, help="regime 分类损失权重，默认仅输出诊断不反向训练。")
    parser.add_argument("--research", action="store_true", help="运行至少 5 个 seed 的固定窗口研究并保存 OOF 预测。")
    parser.add_argument("--seeds", type=_parse_seeds, default=list(DEFAULT_RESEARCH_SEEDS), help="研究模式 seed 列表，至少 5 个不同值。")
    parser.add_argument("--ablation-features", type=_parse_ablation_features, default=[], help="研究模式下按逗号指定单变量消融特征。")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    try:
        if args.holdout_start and (args.research or args.ablation_features):
            raise ValueError("--holdout-start 请勿与 --research/--ablation-features 同用")
        if args.holdout_start and (args.epochs < 20 or args.folds < 2 or not args.state_features or not args.liquidation_csv):
            raise ValueError("正式研究要求 --epochs >=20、--folds >=2、--state-features、--liquidation-csv")
        if args.research and args.neutral_band_multipliers and not args.holdout_start:
            raise ValueError("--research 与 --neutral-band-multipliers 请分别运行")
        progress = _display_progress if args.progress else None
        bars = pd.read_csv(args.input)
        if args.funding_csv:
            bars = _merge_binance_funding(bars, args.funding_csv)
        if args.liquidation_csv:
            if not args.state_features:
                raise ValueError("--liquidation-csv 需要 --state-features，防止旧特征逻辑前向填充清算事件")
            if not args.liquidation_symbol:
                raise ValueError("--liquidation-csv 需要 --liquidation-symbol 明确训练标的")
            bars = merge_measured_liquidations(bars, args.liquidation_csv, bar_hours=args.bar_hours,
                                              expected_symbol=args.liquidation_symbol)
            if progress:
                progress({"event": "liquidations_loaded", **bars.attrs["measured_liquidations"]})
        feature_config = TransformerFeatureConfig(
            horizons=args.horizons,
            sequence_length=args.sequence_length,
            bar_hours=args.bar_hours,
            state_features=args.state_features,
            neutral_band=max(0.0, args.neutral_band_bps) / 10000.0,
            neutral_bands={name: value / 10000.0 for name, value in args.neutral_band_bps_by_horizon.items()}
            if args.neutral_band_bps_by_horizon
            else {},
        )
        config = TransformerTrainingConfig(
            feature=feature_config,
            architecture=args.architecture,
            patch_length=args.patch_length,
            stride=args.stride,
            d_model=args.d_model,
            n_heads=args.heads,
            layers=args.layers,
            epochs=args.epochs,
            batch_size=args.batch_size,
            learning_rate=args.learning_rate,
            min_train_samples=args.min_train_samples,
            validation_samples=args.validation_samples,
            purge_samples=args.purge_samples,
            folds=args.folds,
            seed=args.seed,
            device=args.device,
            class_weighted_loss=args.class_weighted_loss,
            class_weight_power=args.class_weight_power,
            target_clip_sigma=args.target_clip_sigma,
            trading_cost_bps=args.trading_cost_bps,
            min_signal_edge_bps=args.min_signal_edge_bps,
            signal_confidence_threshold=args.signal_confidence_threshold,
            direction_consistency_weight=args.direction_consistency_weight,
            return_loss_weight=args.return_loss_weight,
            volatility_loss_weight=args.volatility_loss_weight,
            direction_loss_weight=args.direction_loss_weight,
            regime_loss_weight=args.regime_loss_weight,
        )
        if args.holdout_start:
            result = run_holdout_research(
                bars, config=config, holdout_start=args.holdout_start,
                multipliers=args.neutral_band_multipliers or (0.5, 1.0, 2.0), seeds=args.seeds,
                min_liquidation_coverage=args.min_liquidation_coverage, progress=progress,
            )
        elif args.neutral_band_multipliers:
            result = run_label_sweep(bars, config=config, multipliers=args.neutral_band_multipliers, progress=progress)
        elif args.research:
            result = run_research_experiment(
                bars,
                config=config,
                architectures=(args.architecture,),
                seeds=args.seeds,
                ablation_features=args.ablation_features,
                progress=progress,
            )
        else:
            result = WalkForwardTransformerTrainer(config, progress=progress).build(bars)
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(payload + "\n", encoding="utf-8")
        else:
            print(payload)
    except (OSError, ValueError, RuntimeError, pd.errors.ParserError) as exc:
        print(f"Transformer 训练失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
