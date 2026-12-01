# -*- coding: utf-8 -*-
"""
===================================
BTC 智能分析系统 - 主调度程序
===================================

职责：
1. 协调各模块完成股票分析流程
2. 实现低并发的线程池调度
3. 全局异常处理，确保单股失败不影响整体
4. 提供命令行入口

使用方式：
    python main.py              # 正常运行
    python main.py --debug      # 调试模式
    python main.py --dry-run    # 仅获取数据不分析

交易理念（已融入分析）：
- 严进策略：不追高，乖离率 > 5% 不买入
- 趋势交易：只做 MA5>MA10>MA20 多头排列
- 效率优先：关注筹码集中度好的股票
- 买点偏好：缩量回踩 MA5/MA10 支撑
"""
from __future__ import annotations

import multiprocessing
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from dotenv import dotenv_values
from src.config import setup_env

_INITIAL_PROCESS_ENV = dict(os.environ)
setup_env()

# 代理配置 - 通过 USE_PROXY 环境变量控制，默认关闭
# GitHub Actions 环境自动跳过代理配置
if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
    # 本地开发环境，启用代理（可在 .env 中配置 PROXY_HOST 和 PROXY_PORT）
    proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
    proxy_port = os.getenv("PROXY_PORT", "10809")
    proxy_url = f"http://{proxy_host}:{proxy_port}"
    os.environ["http_proxy"] = proxy_url
    os.environ["https_proxy"] = proxy_url

import argparse
import logging
import sys
import threading
import time
import uuid
from datetime import date, datetime, timezone, timedelta

from src.core.btc_only import canonical_btc_code, is_supported_btc_code
from src.webui_frontend import prepare_webui_frontend_assets
from src.config import get_config, Config
from src.logging_config import setup_logging


logger = logging.getLogger(__name__)
_RUNTIME_ENV_FILE_KEYS = set()
_PUBLIC_BIND_HOSTS = frozenset({"0.0.0.0", "::", "[::]", "*"})
_BTC_ANALYSIS_RUN_LOCK = threading.Lock()


def _format_btc_volatility_alert(stats: Dict[str, Any]) -> str:
    """Build a concise first-touch alert before the slower LLM analysis runs."""
    direction = str(stats.get("direction") or "").strip().lower()
    is_down = direction == "down"
    is_early_warning = stats.get("trigger_reason") == "early_warning"
    movement = "快速下跌" if is_down else "快速上涨"
    next_action = "等待空单确认" if is_down else "等待多单确认"
    entry_label = "空单确认价" if is_down else "多单确认价"
    invalidation_label = "空头失效价" if is_down else "多头失效价"
    price = stats.get("price", "--")
    baseline = stats.get("baseline_price", "--")
    change_pct = stats.get("change_pct", "--")
    entry_price = stats.get("entry_price", "--")
    invalidation_price = stats.get("invalidation_price", "--")
    threshold_price = stats.get("threshold_price", "--")

    trial_reason = str(stats.get("trigger_reason") or "").strip().lower()
    if trial_reason == "trial_breakdown_watch":
        return "\n".join(
            [
                "## BTC 试仓跟踪：疑似假跌破",
                "",
                f"- 当前价：{price} USDT，已短暂跌破冻结确认价 {stats.get('confirmation_price', '--')} USDT",
                f"- 状态：第 {stats.get('consecutive_break_samples', 1)}/{stats.get('confirmation_required', 2)} 次跌破采样，先按疑似假跌破处理",
                "- 动作：停止加仓，保留试仓观察；若迅速收回确认价，将提示假跌破修复",
                f"- 硬失效价：{invalidation_price} USDT，触及则试仓信号直接失效",
            ]
        )
    if trial_reason == "trial_breakdown_confirmed":
        return "\n".join(
            [
                "## BTC 试仓跟踪：短周期有效跌破",
                "",
                f"- 当前价：{price} USDT，连续 {stats.get('consecutive_break_samples', '--')} 次采样位于冻结确认价 {stats.get('confirmation_price', '--')} USDT 下方",
                "- 状态：不再按单次插针处理，急跌反弹试仓逻辑已经明显转弱",
                "- 动作：退出或至少减掉试仓，禁止继续加仓；重新收回确认价后再评估",
                f"- 硬失效价：{invalidation_price} USDT",
            ]
        )
    if trial_reason == "trial_false_break_reclaimed":
        reclaimed_from_confirmed = (
            str(stats.get("reclaimed_from_state") or "").strip().lower()
            == "breakdown_confirmed"
        )
        return "\n".join(
            [
                (
                    "## BTC 试仓跟踪：有效跌破后重新收回"
                    if reclaimed_from_confirmed
                    else "## BTC 试仓跟踪：假跌破已收回"
                ),
                "",
                f"- 当前价：{price} USDT，已重新站回冻结确认价 {stats.get('confirmation_price', '--')} USDT",
                (
                    "- 状态：此前连续采样已经确认跌破，本次收回只代表结构修复，不追溯改判为假跌破"
                    if reclaimed_from_confirmed
                    else "- 状态：首次跌破没有延续，确认属于假跌破修复"
                ),
                (
                    "- 动作：先观察重新站稳，原试仓不自动恢复；加仓仍等待闭合小时线确认"
                    if reclaimed_from_confirmed
                    else "- 动作：可继续保留试仓观察，但不会自动加仓；加仓仍等待闭合小时线确认"
                ),
                f"- 硬失效价：{invalidation_price} USDT",
            ]
        )
    if trial_reason == "trial_invalidation":
        return "\n".join(
            [
                "## BTC 试仓跟踪：信号失效",
                "",
                f"- 当前价：{price} USDT，已触及冻结失效价 {invalidation_price} USDT",
                "- 状态：这不是普通假跌破，原急跌反弹试仓逻辑正式失效",
                "- 动作：退出试仓，等待新的急跌事件与确认结构",
            ]
        )

    if is_early_warning:
        return "\n".join(
            [
                f"## BTC 启动预警：{movement}",
                "",
                f"- 当前价：{price} USDT（相对 {baseline}，{change_pct}%）",
                f"- 状态：波动正在加速，暂不下单，先关注 {threshold_price} USDT 的 1% 确认线",
                f"- {entry_label}：{entry_price} USDT",
                f"- {invalidation_label}：{invalidation_price} USDT",
            ]
        )

    if stats.get("trigger_reason") == "liquidity_sweep":
        swept_up = str(stats.get("sweep_side") or "").strip().lower() == "up"
        sweep_movement = "向上插针后回落" if swept_up else "向下插针后收回"
        runup_label = "冲高" if swept_up else "下探"
        revert_label = "回落" if swept_up else "收回"
        watch_note = "关注扫流动性后的偏空风险，不追多" if swept_up else "关注扫流动性后的反弹机会，不追空"
        return "\n".join(
            [
                f"## BTC 插针警报：{sweep_movement}",
                "",
                f"- 当前价：{price} USDT（相对 {baseline}，{change_pct}%）",
                f"- 极端价：{stats.get('swept_extreme_price', '--')} USDT"
                f"（{runup_label} {stats.get('sweep_runup_pct', '--')}%，已{revert_label} {stats.get('revert_pct', '--')}%）",
                f"- 状态：疑似流动性掠夺/假突破，{watch_note}，等待结构确认",
            ]
        )

    if stats.get("trigger_reason") == "impulse_exhausted":
        direction_is_up = str(stats.get("opportunity_direction") or stats.get("direction") or "").lower() == "up"
        movement = "冲高回落" if direction_is_up else "急跌反抽"
        return "\n".join(
            [
                f"## BTC 脉冲衰竭警报：{movement}",
                "",
                f"- 当前价：{price} USDT（相对 {baseline}，{change_pct}%）",
                f"- 脉冲极值：{stats.get('impulse_extreme_price', '--')} USDT，回撤/反抽 {stats.get('impulse_retrace_pct', '--')}%",
                "- 状态：首段脉冲未形成可执行延续，禁止追价，等待新的关键位确认。",
            ]
        )

    return "\n".join(
        [
            f"## BTC 行情警报：{movement}",
            "",
            f"- 当前价：{price} USDT（相对 {baseline}，{change_pct}%）",
            f"- 状态：{next_action}，不是泛泛观望",
            f"- {entry_label}：{entry_price} USDT",
            f"- {invalidation_label}：{invalidation_price} USDT",
            "- 连续确认后推送小时线关键点位。",
        ]
    )


def _send_btc_volatility_alert(args: argparse.Namespace, stats: Dict[str, Any]) -> None:
    """Best-effort delivery: a notification failure must not stop monitoring."""
    if getattr(args, "no_notify", False):
        return
    try:
        from src.notification import NotificationService

        direction = str(stats.get("direction") or "unknown").strip().lower()
        opportunity_price = stats.get("opportunity_price") or stats.get("price") or "unknown"
        trigger_reason = str(stats.get("trigger_reason") or "volatility").strip().lower()
        trial_signal_id = stats.get("trial_signal_id")
        trial_episode = stats.get("tracking_episode")
        if stats.get("trial_tracking_event"):
            dedup_key = f"btc-trial:{trial_signal_id}:{trial_episode}:{trigger_reason}"
            cooldown_key = dedup_key
        else:
            dedup_key = f"btc-volatility:{direction}:{opportunity_price}"
            cooldown_key = "btc-volatility-alert"
        result = NotificationService().send_with_results(
            _format_btc_volatility_alert(stats),
            route_type="alert",
            severity="warning",
            dedup_key=dedup_key,
            cooldown_key=cooldown_key,
        )
        logger.info(
            "[BTCVolatility] 首次波动警报发送: status=%s success=%s",
            result.status,
            result.success,
        )
    except Exception as exc:
        logger.warning("[BTCVolatility] 首次波动警报发送失败，不影响后续确认: %s", exc)


def _get_active_env_path() -> Path:
    env_file = os.getenv("ENV_FILE")
    if env_file:
        return Path(env_file)
    return Path(__file__).resolve().parent / ".env"


def _is_public_bind_host(host: str) -> bool:
    return (host or "").strip().lower() in _PUBLIC_BIND_HOSTS


def _warn_if_public_webui_without_auth(host: str) -> None:
    if not _is_public_bind_host(host):
        return

    from src.auth import is_auth_enabled

    if is_auth_enabled():
        return
    logger.warning(
        "WEBUI_HOST=%s binds the Web UI to a public interface while "
        "ADMIN_AUTH_ENABLED=false. Keep this service behind a trusted network "
        "boundary or enable admin authentication before exposing it.",
        host,
    )


def _read_active_env_values() -> Optional[Dict[str, str]]:
    env_path = _get_active_env_path()
    if not env_path.exists():
        return {}

    try:
        values = dotenv_values(env_path)
    except Exception as exc:  # pragma: no cover - defensive branch
        logger.warning("读取配置文件 %s 失败，继续沿用当前环境变量: %s", env_path, exc)
        return None

    return {
        str(key): "" if value is None else str(value)
        for key, value in values.items()
        if key is not None
    }


_ACTIVE_ENV_FILE_VALUES = _read_active_env_values() or {}
_RUNTIME_ENV_FILE_KEYS = {
    key for key in _ACTIVE_ENV_FILE_VALUES
    if key not in _INITIAL_PROCESS_ENV
}

# setup_env() already ran at import time above.
_env_bootstrapped = True


def _bootstrap_environment() -> None:
    """Load .env and apply optional local proxy settings.

    Guarded to be idempotent so it can safely be called from lazy-import
    paths used by API / bot consumers.
    """
    global _env_bootstrapped
    if _env_bootstrapped:
        return

    from src.config import setup_env

    setup_env()

    if os.getenv("GITHUB_ACTIONS") != "true" and os.getenv("USE_PROXY", "false").lower() == "true":
        proxy_host = os.getenv("PROXY_HOST", "127.0.0.1")
        proxy_port = os.getenv("PROXY_PORT", "10809")
        proxy_url = f"http://{proxy_host}:{proxy_port}"
        os.environ["http_proxy"] = proxy_url
        os.environ["https_proxy"] = proxy_url

    _env_bootstrapped = True


def _setup_bootstrap_logging(debug: bool = False) -> None:
    """Initialize stderr-only logging before config is loaded.

    File handlers are deferred until ``config.log_dir`` is known (via the
    subsequent ``setup_logging()`` call) so that healthy runs never create
    log files in a hard-coded directory.
    """
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    if not any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stderr
        for h in root.handlers
    ):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(level)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(handler)


def _setup_runtime_logging(log_dir: str, debug: bool = False) -> bool:
    """Switch to configured logging, falling back to console on file I/O errors."""
    try:
        setup_logging(log_prefix="stock_analysis", debug=debug, log_dir=log_dir)
        return True
    except OSError as exc:
        logger.warning(
            "文件日志初始化失败，已降级为控制台日志输出；日志目录 %r 当前不可写或不可创建: %s。"
            "官方 Docker 镜像启动入口会自动修复默认挂载目录权限；若仍失败，"
            "请检查是否使用了 --user、只读挂载、rootless Docker 或 NFS 等限制写入的环境。",
            log_dir,
            exc,
        )
        return False


def _get_stock_analysis_pipeline():
    """Lazily import StockAnalysisPipeline for external consumers.

    Also ensures env/proxy bootstrap has run so that API / bot consumers
    that never call ``main()`` still get ``USE_PROXY`` applied.
    """
    _bootstrap_environment()
    from src.core.pipeline import StockAnalysisPipeline as _Pipeline

    return _Pipeline


class _LazyPipelineDescriptor:
    """Descriptor that resolves StockAnalysisPipeline on first attribute access."""

    _resolved = None

    def __set_name__(self, owner, name):
        self._name = name

    def __get__(self, obj, objtype=None):
        if self._resolved is None:
            self._resolved = _get_stock_analysis_pipeline()
        return self._resolved


class _ModuleExports:
    StockAnalysisPipeline = _LazyPipelineDescriptor()


_exports = _ModuleExports()


def __getattr__(name: str):
    if name == "StockAnalysisPipeline":
        return _exports.StockAnalysisPipeline
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _reload_env_file_values_preserving_overrides() -> None:
    """Refresh `.env`-managed env vars without clobbering process env overrides."""
    global _RUNTIME_ENV_FILE_KEYS

    latest_values = _read_active_env_values()
    if latest_values is None:
        return

    managed_keys = {
        key for key in latest_values
        if key not in _INITIAL_PROCESS_ENV
    }

    for key in _RUNTIME_ENV_FILE_KEYS - managed_keys:
        os.environ.pop(key, None)

    for key in managed_keys:
        os.environ[key] = latest_values[key]

    _RUNTIME_ENV_FILE_KEYS = managed_keys


def parse_arguments() -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description='BTC 智能分析系统',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
示例:
  python main.py                    # 正常运行
  python main.py --debug            # 调试模式
  python main.py --dry-run          # 仅获取数据，不进行 AI 分析
  python main.py --stocks BTC            # 指定 BTC 分析
  python main.py --no-notify        # 不发送推送通知
  python main.py --check-notify     # 检查通知配置，不发送通知
  python main.py --single-notify    # 启用单股推送模式（每分析完一只立即推送）
  python main.py --schedule         # 启用定时任务模式
        '''
    )

    parser.add_argument(
        '--debug',
        action='store_true',
        help='启用调试模式，输出详细日志'
    )

    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='仅获取数据，不进行 AI 分析'
    )

    parser.add_argument(
        '--stocks',
        type=str,
        help='指定要分析的 BTC 代码/别名（支持 BTC、BTCUSDT、BTC-USD、BTC/USD）'
    )

    parser.add_argument(
        '--no-notify',
        action='store_true',
        help='不发送推送通知'
    )

    parser.add_argument(
        '--check-notify',
        action='store_true',
        help='只读检查通知渠道配置，不发送通知'
    )

    parser.add_argument(
        '--single-notify',
        action='store_true',
        help='启用单标的推送模式：BTC 分析完成后立即推送，而不是汇总推送'
    )

    parser.add_argument(
        '--workers',
        type=int,
        default=None,
        help='并发线程数（默认使用配置值）'
    )

    parser.add_argument(
        '--schedule',
        action='store_true',
        help='启用定时任务模式：北京时间 08:00 执行 BTC 日线分析，小时线每小时 05 分执行'
    )

    parser.add_argument(
        '--no-run-immediately',
        action='store_true',
        help='定时任务启动时不立即执行一次'
    )

    parser.add_argument(
        '--market-review',
        action='store_true',
        help='已移除：BTC-only 模式不再支持股票大盘复盘'
    )

    parser.add_argument(
        '--no-market-review',
        action='store_true',
        help='兼容旧参数：BTC-only 模式默认不运行股票大盘复盘'
    )

    parser.add_argument(
        '--force-run',
        action='store_true',
        help='跳过交易日检查，强制执行全量分析（Issue #373）'
    )

    parser.add_argument(
        '--webui',
        action='store_true',
        help='启动 Web 管理界面'
    )

    parser.add_argument(
        '--webui-only',
        action='store_true',
        help='仅启动 Web 服务，不执行自动分析'
    )

    parser.add_argument(
        '--serve',
        action='store_true',
        help='启动 FastAPI 后端服务（同时执行分析任务）'
    )

    parser.add_argument(
        '--serve-only',
        action='store_true',
        help='仅启动 FastAPI 后端服务，不自动执行分析'
    )

    parser.add_argument(
        '--port',
        type=int,
        default=8000,
        help='FastAPI 服务端口（默认 8000）'
    )

    parser.add_argument(
        '--host',
        type=str,
        default='0.0.0.0',
        help='FastAPI 服务监听地址（默认 0.0.0.0）'
    )

    parser.add_argument(
        '--no-context-snapshot',
        action='store_true',
        help='不保存分析上下文快照'
    )

    # === Backtest ===
    parser.add_argument(
        '--backtest',
        action='store_true',
        help='运行回测（对历史分析结果进行评估）'
    )

    parser.add_argument(
        '--backtest-code',
        type=str,
        default=None,
        help='仅回测指定 BTC 代码/别名'
    )

    parser.add_argument(
        '--backtest-days',
        type=int,
        default=None,
        help='回测评估窗口（交易日数，默认使用配置）'
    )

    parser.add_argument(
        '--backtest-force',
        action='store_true',
        help='强制回测（即使已有回测结果也重新计算）'
    )

    return parser.parse_args()


def _compute_trading_day_filter(
    config: Config,
    args: argparse.Namespace,
    stock_codes: List[str],
) -> Tuple[List[str], Optional[str], bool]:
    """
    Compute filtered stock list and effective market review region (Issue #373).

    Returns:
        (filtered_codes, effective_region, should_skip_all)
        - effective_region None = use config default (check disabled)
        - effective_region '' = all relevant markets closed, skip market review
        - should_skip_all: skip entire run when no stocks and no market review to run
    """
    return (stock_codes, "crypto", False)


def _run_market_review_with_shared_lock(
    config: Config,
    run_market_review_func: Callable[..., Any],
    **kwargs: Any,
) -> Any:
    from src.core.market_review_lock import (
        release_market_review_lock,
        try_acquire_market_review_lock,
    )

    lock_token = try_acquire_market_review_lock(config)
    if lock_token is None:
        logger.warning("大盘复盘正在执行中，跳过本次大盘复盘")
        return None

    try:
        params = dict(kwargs)
        params.setdefault("config", config)
        return run_market_review_func(**params)
    finally:
        release_market_review_lock(lock_token)


def _is_multi_market_region(region: str) -> bool:
    normalized = str(region or "").strip().lower()
    if not normalized:
        return False
    if normalized == "both":
        return True
    parts = {item.strip() for item in normalized.split(",") if item.strip()}
    return len(parts) > 1


def _refresh_stock_index_cache_for_analysis(config: Config) -> None:
    """Best-effort stock-index refresh for CLI/scheduled analysis paths."""
    logger.debug("[stock-index] BTC-only 模式已禁用股票索引刷新")


def _prime_daily_market_context(
    config: Config,
    pipeline: Any,
    *,
    region: str,
    no_market_review: bool,
    allow_generate: bool,
    force_refresh: bool = False,
    target_date: Optional[date] = None,
    return_full_report: bool = False,
    require_current_query_match: bool = False,
) -> Union[str, Tuple[str, str]]:
    """Load/reuse the run's market context, avoiding unbounded background generation."""
    if no_market_review or not region:
        return ("", "") if return_full_report else ""

    from src.services.daily_market_context import DailyMarketContextService

    if not _is_multi_market_region(region):
        service = getattr(pipeline, "_daily_market_context_service", None)
        if service is None:
            service = DailyMarketContextService(db_manager=pipeline.db)
            pipeline._daily_market_context_service = service
    else:
        service = DailyMarketContextService(db_manager=pipeline.db)

    get_context_kwargs = {
        "region": region,
        "config": config,
        "notifier": pipeline.notifier,
        "analyzer": pipeline.analyzer,
        "search_service": pipeline.search_service,
        "force_refresh": force_refresh,
        "allow_generate": allow_generate,
        "persist_market_review_history": False,
        "target_date": target_date,
        "require_query_id_match": require_current_query_match,
    }
    current_query_id = getattr(pipeline, "query_id", None)
    if isinstance(current_query_id, str) and current_query_id.strip():
        get_context_kwargs["current_query_id"] = current_query_id

    context = service.get_context(**get_context_kwargs)
    if context is None:
        return ("", "") if return_full_report else ""

    # Runtime context generation is preload-only and must not replace the full
    # market review run, except the query-scoped fallback after that run fails.
    if context.source != "analysis_history" and not (
        require_current_query_match and context.source == "market_review_runtime"
    ):
        return ("", "") if return_full_report else ""

    summary = str(getattr(context, "summary", ""))
    full_report = str(getattr(context, "full_report", "") or "")
    if return_full_report:
        return summary, full_report
    return summary


def _can_reuse_market_context_for_review(summary: str, region: str) -> bool:
    if not summary:
        return False
    normalized = str(region or "").strip().lower()
    if normalized == "both":
        return False
    parts = {item.strip() for item in normalized.split(",") if item.strip()}
    return len(parts) <= 1


def _resolve_daily_market_context_target_date(
    region: str,
    current_time: datetime,
) -> date:
    normalized_region = str(region or "cn").strip().lower()
    market = normalized_region if normalized_region in {"cn", "hk", "us"} else "cn"

    from src.core.trading_calendar import get_effective_trading_date

    return get_effective_trading_date(market, current_time=current_time)


def _market_review_report_text(review_result: Any) -> str:
    if review_result is None:
        return ""
    report = getattr(review_result, "report", None)
    if isinstance(report, str):
        return report
    return review_result if isinstance(review_result, str) else ""


def _save_reused_market_review_report(
    notifier: Any,
    market_report: str,
    *,
    config: Config,
    trigger_source: str,
    region: str,
) -> None:
    body = str(market_report or "").strip()
    if not body:
        return
    title = (
        "# 🎯 Market Review"
        if str(getattr(config, "report_language", "zh")).strip().lower() == "en"
        else "# 🎯 大盘复盘"
    )
    if not any(body.startswith(item) for item in ("# 🎯 大盘复盘", "# 🎯 Market Review")):
        body = f"{title}\n\n{body}"
    try:
        date_str = datetime.now().strftime('%Y%m%d')
        report_filename = f"market_review_{date_str}.md"
        filepath = notifier.save_report_to_file(body, report_filename)
        logger.info(
            "[MarketReview] component=market_review action=save_reused_report "
            "trigger_source=%s region=%s path=%s",
            trigger_source,
            region,
            filepath,
        )
    except Exception as exc:
        logger.warning("复用大盘上下文保存大盘复盘报告失败: %s", exc)


def run_full_analysis(
    config: Config,
    args: argparse.Namespace,
    stock_codes: Optional[List[str]] = None,
    analysis_mode: str = "daily",
    trigger_source: str = "cli",
    trigger_context: Optional[Dict[str, Any]] = None,
):
    """
    执行完整的 BTC 分析流程

    这是定时任务调用的主函数
    """
    # Import pipeline modules outside the broad try/except so that import-time
    # failures propagate to the caller instead of being silently swallowed.
    from src.core.pipeline import StockAnalysisPipeline

    try:
        _refresh_stock_index_cache_for_analysis(config)
        normalized_analysis_mode = str(analysis_mode or "daily").strip().lower()
        if normalized_analysis_mode not in {"daily", "hourly"}:
            normalized_analysis_mode = "daily"

        # Issue #529: Hot-reload STOCK_LIST from .env on each scheduled run
        if stock_codes is None:
            config.refresh_stock_list()

        # Issue #373: Trading day filter (per-stock, per-market)
        effective_codes = stock_codes if stock_codes is not None else config.stock_list
        filtered_codes, effective_region, should_skip = _compute_trading_day_filter(
            config, args, effective_codes
        )
        if should_skip:
            logger.info(
                "今日所有相关市场均为非交易日，跳过执行。可使用 --force-run 强制执行。"
            )
            return
        if set(filtered_codes) != set(effective_codes):
            skipped = set(effective_codes) - set(filtered_codes)
            logger.info("非 BTC 或不可交易标的已跳过: %s", skipped)
        stock_codes = filtered_codes

        # 命令行参数 --single-notify 覆盖配置（#55）
        if getattr(args, 'single_notify', False):
            config.single_stock_notify = True

        # Issue #190: 个股与大盘复盘合并推送
        merge_notification = (
            getattr(config, 'merge_email_notification', False)
            and config.market_review_enabled
            and not getattr(args, 'no_market_review', False)
            and not config.single_stock_notify
        )

        # 创建调度器
        save_context_snapshot = None
        if getattr(args, 'no_context_snapshot', False):
            save_context_snapshot = False
        query_id = uuid.uuid4().hex
        market_review_region = (
            effective_region
            if effective_region is not None
            else (getattr(config, 'market_review_region', 'cn') or 'cn')
        )
        should_run_market_review = (
            config.market_review_enabled
            and not args.no_market_review
            and (market_review_region or '') != ''
        )
        should_use_daily_market_context = (
            should_run_market_review
            and getattr(config, 'daily_market_context_enabled', True)
        )
        analysis_reference_time = datetime.now(timezone.utc)
        daily_market_context_target_date = None
        if should_use_daily_market_context:
            daily_market_context_target_date = _resolve_daily_market_context_target_date(
                market_review_region,
                analysis_reference_time,
            )
        market_report = ""
        market_context_summary = ""
        market_context_full_report = ""
        market_context_generated_during_stock = False
        pipeline = StockAnalysisPipeline(
            config=config,
            max_workers=args.workers,
            query_id=query_id,
            query_source=trigger_source or "cli",
            save_context_snapshot=save_context_snapshot,
            daily_market_context_enabled=should_use_daily_market_context,
            daily_market_context_allow_generate=should_use_daily_market_context,
            analysis_mode=normalized_analysis_mode,
            trigger_context=trigger_context,
        )
        if should_use_daily_market_context:
            # Prompt-side context can reuse historical summaries, while full-merge
            # content must avoid silently reusing unrelated historical reports.
            _prime_daily_market_context(
                config,
                pipeline=pipeline,
                region=market_review_region,
                no_market_review=args.no_market_review,
                allow_generate=False,
                target_date=daily_market_context_target_date,
                return_full_report=False,
            )
            (
                market_context_summary,
                market_context_full_report,
            ) = _prime_daily_market_context(
                config,
                pipeline=pipeline,
                region=market_review_region,
                no_market_review=args.no_market_review,
                allow_generate=False,
                target_date=daily_market_context_target_date,
                return_full_report=True,
                require_current_query_match=True,
            )

        # 1. 运行个股分析
        results = pipeline.run(
            stock_codes=stock_codes,
            dry_run=args.dry_run,
            send_notification=not args.no_notify,
            merge_notification=merge_notification,
            current_time=analysis_reference_time,
        )

        if should_use_daily_market_context and not market_context_summary:
            (
                market_context_summary,
                market_context_full_report,
            ) = _prime_daily_market_context(
                config,
                pipeline=pipeline,
                region=market_review_region,
                no_market_review=args.no_market_review,
                allow_generate=False,
                target_date=daily_market_context_target_date,
                return_full_report=True,
                require_current_query_match=True,
            )
            market_context_generated_during_stock = bool(market_context_summary)

        # Issue #128: 分析间隔 - 在个股分析和大盘分析之间添加延迟
        analysis_delay = getattr(config, 'analysis_delay', 0)

        # 2. 运行大盘复盘（如果启用且不是仅个股模式）
        if should_run_market_review:
            from src.core.market_review import run_market_review

            schedule_mode = bool(
                getattr(args, 'schedule', False)
                or getattr(config, 'schedule_enabled', False)
            )
            review_trigger_source = "schedule" if schedule_mode else "cli"
            can_reuse_market_context = (
                _can_reuse_market_context_for_review(
                    market_context_summary,
                    market_review_region,
                )
                if should_use_daily_market_context
                else False
            )

            can_skip_market_review = (
                (merge_notification or market_context_generated_during_stock)
                and can_reuse_market_context
                and bool(market_context_full_report or market_context_summary)
            )
            if can_skip_market_review:
                market_report = market_context_full_report or market_context_summary
                logger.info(
                    "复盘上下文可复用，跳过重复大盘复盘并复用上下文内容。"
                )
                _save_reused_market_review_report(
                    pipeline.notifier,
                    market_report,
                    config=config,
                    trigger_source=review_trigger_source,
                    region=market_review_region,
                )
                if (
                    market_context_generated_during_stock
                    and not merge_notification
                    and not args.no_notify
                    and pipeline.notifier.is_available()
                ):
                    if pipeline.notifier.send(
                        f"# 📈 大盘复盘\n\n{market_report}",
                        email_send_to_all=True,
                        route_type="report",
                    ):
                        logger.info("复用本轮大盘上下文推送大盘复盘成功")
                    else:
                        logger.warning("复用本轮大盘上下文推送大盘复盘失败")

            review_result = None
            if not can_skip_market_review:
                if analysis_delay > 0:
                    logger.info(f"等待 {analysis_delay} 秒后执行大盘复盘（避免API限流）...")
                    time.sleep(analysis_delay)

                review_result = _run_market_review_with_shared_lock(
                    config,
                    run_market_review,
                    notifier=pipeline.notifier,
                    analyzer=pipeline.analyzer,
                    search_service=pipeline.search_service,
                    send_notification=not args.no_notify,
                    merge_notification=merge_notification,
                    override_region=market_review_region,
                    query_id=query_id,
                    trigger_source=review_trigger_source,
                )
                # 如果复盘仍未执行成功，再做一次复用历史/缓存读取（防止与并发运行竞态）。
                if not review_result and should_use_daily_market_context:
                    (
                        market_context_summary,
                        market_context_full_report,
                    ) = _prime_daily_market_context(
                        config,
                        pipeline=pipeline,
                        region=market_review_region,
                        no_market_review=args.no_market_review,
                        allow_generate=False,
                        target_date=daily_market_context_target_date,
                        return_full_report=True,
                        require_current_query_match=True,
                    )
                    can_reuse_market_context = _can_reuse_market_context_for_review(
                        market_context_summary,
                        market_review_region,
                    )
                elif not review_result:
                    can_reuse_market_context = False

            # 如果有结果，赋值给 market_report 用于后续飞书文档生成
            if review_result:
                market_report = _market_review_report_text(review_result)
            elif can_reuse_market_context:
                market_report = market_context_full_report or market_context_summary

        # Issue #190: 合并推送（BTC + 大盘复盘；BTC-only 默认不会进入大盘复盘）
        if merge_notification and (results or market_report) and not args.no_notify:
            parts = []
            if market_report:
                parts.append(f"# 📈 大盘复盘\n\n{market_report}")
            if len(results) == 1 and is_supported_btc_code(getattr(results[0], "code", "")):
                parts.append(pipeline.notifier.generate_btc_push(results[0]))
            elif results:
                dashboard_content = pipeline.notifier.generate_aggregate_report(
                    results,
                    getattr(config, 'report_type', 'simple'),
                )
                parts.append(f"# 🚀 个股决策仪表盘\n\n{dashboard_content}")
            if parts:
                combined_content = "\n\n---\n\n".join(parts)
                if pipeline.notifier.is_available():
                    if pipeline.notifier.send(combined_content, email_send_to_all=True, route_type="report"):
                        logger.info("已合并推送（个股+大盘复盘）")
                    else:
                        logger.warning("合并推送失败")

        # 输出摘要
        if results:
            logger.info("\n===== 分析结果摘要 =====")
            for r in sorted(results, key=lambda x: x.sentiment_score, reverse=True):
                emoji = r.get_emoji()
                logger.info(
                    f"{emoji} {r.name}({r.code}): {r.operation_advice} | "
                    f"评分 {r.sentiment_score} | {r.trend_prediction}"
                )

        logger.info("\n任务执行完成")

        # === 新增：生成飞书云文档 ===
        try:
            from src.feishu_doc import FeishuDocManager

            feishu_doc = FeishuDocManager()
            if feishu_doc.is_configured() and (results or market_report):
                logger.info("正在创建飞书云文档...")

                # 1. 准备标题
                tz_cn = timezone(timedelta(hours=8))
                now = datetime.now(tz_cn)
                doc_title = f"{now.strftime('%Y-%m-%d %H:%M')} BTC 分析"

                # 2. 准备内容 (拼接个股分析和大盘复盘)
                full_content = ""

                # 添加大盘复盘内容（如果有）
                if market_report:
                    full_content += f"# 📈 大盘复盘\n\n{market_report}\n\n---\n\n"

                # 添加个股决策仪表盘（使用 NotificationService 生成，按 report_type 分支）
                if results:
                    dashboard_content = pipeline.notifier.generate_aggregate_report(
                        results,
                        getattr(config, 'report_type', 'simple'),
                    )
                    full_content += f"# 🚀 个股决策仪表盘\n\n{dashboard_content}"

                # 3. 创建文档
                doc_url = feishu_doc.create_daily_doc(doc_title, full_content)
                if doc_url:
                    logger.info(f"飞书云文档创建成功: {doc_url}")
                    # 可选：将文档链接也推送到群里
                    if not args.no_notify:
                        pipeline.notifier.send(
                            f"[{now.strftime('%Y-%m-%d %H:%M')}] 复盘文档创建成功: {doc_url}",
                            route_type="report",
                        )

        except Exception as e:
            logger.error(f"飞书文档生成失败: {e}")

        # === Auto backtest ===
        if getattr(config, 'backtest_enabled', False):
            try:
                from src.services.backtest_service import BacktestService
                logger.info("开始自动回测...")
                service = BacktestService()
                stats = service.run_backtest(
                    force=False,
                    eval_window_days=getattr(config, 'backtest_eval_window_days', 10),
                    min_age_days=getattr(config, 'backtest_min_age_days', 14),
                    limit=200,
                )
                logger.info(
                    f"自动回测完成: processed={stats.get('processed')} saved={stats.get('saved')} "
                    f"completed={stats.get('completed')} insufficient={stats.get('insufficient')} errors={stats.get('errors')}"
                )
            except Exception as e:
                logger.warning(f"自动回测失败（已忽略）: {e}")

            try:
                from src.services.crypto_backtest_service import CryptoBacktestService

                crypto_service = CryptoBacktestService()
                crypto_stats = crypto_service.run_backtest(
                    force=False,
                    min_age_hours=getattr(config, 'crypto_backtest_min_age_hours', 24),
                    limit=200,
                )
                logger.info(
                    f"BTC 计划回测完成: processed={crypto_stats.get('processed')} saved={crypto_stats.get('saved')} "
                    f"completed={crypto_stats.get('completed')} insufficient={crypto_stats.get('insufficient')} "
                    f"skipped={crypto_stats.get('skipped')} errors={crypto_stats.get('errors')}"
                )
            except Exception as e:
                logger.warning(f"BTC 计划回测失败（已忽略）: {e}")

    except Exception as e:
        logger.exception(f"分析流程执行失败: {e}")


def _run_btc_analysis_with_runtime_lock(
    config: Config,
    args: argparse.Namespace,
    stock_codes: Optional[List[str]],
    *,
    analysis_mode: str,
    trigger_source: str,
    trigger_context: Optional[Dict[str, Any]] = None,
) -> bool:
    if not _BTC_ANALYSIS_RUN_LOCK.acquire(blocking=False):
        logger.info("[BTCAnalysis] %s 触发的 %s 分析已跳过：已有分析正在运行", trigger_source, analysis_mode)
        return False
    try:
        run_full_analysis(
            config,
            args,
            stock_codes,
            analysis_mode=analysis_mode,
            trigger_source=trigger_source,
            trigger_context=trigger_context,
        )
        return True
    finally:
        _BTC_ANALYSIS_RUN_LOCK.release()


def start_api_server(host: str, port: int, config: Config) -> None:
    """
    在后台线程启动 FastAPI 服务

    Args:
        host: 监听地址
        port: 监听端口
        config: 配置对象
    """
    import socket
    import threading
    import uvicorn

    probe = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, port))
    except OSError as exc:
        raise RuntimeError(f"FastAPI port is not available: {host}:{port}") from exc
    finally:
        probe.close()

    def run_server():
        level_name = (config.log_level or "INFO").lower()
        uvicorn.run(
            "api.app:app",
            host=host,
            port=port,
            log_level=level_name,
            log_config=None,
        )

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    logger.info(f"FastAPI 服务已启动: http://{host}:{port}")


def _is_truthy_env(var_name: str, default: str = "true") -> bool:
    """Parse common truthy / falsy environment values."""
    value = os.getenv(var_name, default).strip().lower()
    return value not in {"0", "false", "no", "off"}


def start_bot_stream_clients(config: Config) -> None:
    """Start bot stream clients when enabled in config."""
    # 启动钉钉 Stream 客户端
    if config.dingtalk_stream_enabled:
        try:
            from bot.platforms import start_dingtalk_stream_background, DINGTALK_STREAM_AVAILABLE
            if DINGTALK_STREAM_AVAILABLE:
                if start_dingtalk_stream_background():
                    logger.info("[Main] Dingtalk Stream client started in background.")
                else:
                    logger.warning("[Main] Dingtalk Stream client failed to start.")
            else:
                logger.warning("[Main] Dingtalk Stream enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install dingtalk-stream")
        except Exception as exc:
            logger.error(f"[Main] Failed to start Dingtalk Stream client: {exc}")

    # 启动飞书 Stream 客户端
    if getattr(config, 'feishu_stream_enabled', False):
        try:
            from bot.platforms import start_feishu_stream_background, FEISHU_SDK_AVAILABLE
            if FEISHU_SDK_AVAILABLE:
                if start_feishu_stream_background():
                    logger.info("[Main] Feishu Stream client started in background.")
                else:
                    logger.warning("[Main] Feishu Stream client failed to start.")
            else:
                logger.warning("[Main] Feishu Stream enabled but SDK is missing.")
                logger.warning("[Main] Run: pip install lark-oapi")
        except Exception as exc:
            logger.error(f"[Main] Failed to start Feishu Stream client: {exc}")


def _resolve_scheduled_stock_codes(stock_codes: Optional[List[str]]) -> Optional[List[str]]:
    """Scheduled runs should always read the latest persisted watchlist."""
    if stock_codes is not None:
        logger.warning(
            "定时模式下检测到 --stocks 参数；计划执行将忽略启动时 BTC 快照，并在每次运行前重新读取最新的 STOCK_LIST。"
        )
    return None


def _reload_runtime_config() -> Config:
    """Reload config from the latest persisted `.env` values for scheduled runs."""
    _reload_env_file_values_preserving_overrides()
    Config.reset_instance()
    return get_config()


def _build_schedule_time_provider(default_schedule_time: str):
    """Read the latest schedule time directly from the active config file.

    Fallback order:
    1. Process-level env override (set before launch) → honour it.
    2. Persisted config file value (written by WebUI) → use it.
    3. Documented system default ``"18:00"`` → always fall back here so
       that clearing SCHEDULE_TIME in WebUI correctly resets the schedule.
    """
    from src.core.config_manager import ConfigManager

    _SYSTEM_DEFAULT_SCHEDULE_TIME = "18:00"
    manager = ConfigManager()

    def _provider() -> str:
        if "SCHEDULE_TIME" in _INITIAL_PROCESS_ENV:
            return os.getenv("SCHEDULE_TIME", default_schedule_time)

        config_map = manager.read_config_map()
        schedule_time = (config_map.get("SCHEDULE_TIME", "") or "").strip()
        if schedule_time:
            return schedule_time
        return _SYSTEM_DEFAULT_SCHEDULE_TIME

    return _provider


def main() -> int:
    """
    主入口函数

    Returns:
        退出码（0 表示成功）
    """
    # 解析命令行参数
    args = parse_arguments()

    # 在配置加载前先初始化 bootstrap 日志，确保早期失败也能落盘
    try:
        _setup_bootstrap_logging(debug=args.debug)
    except Exception as exc:
        logging.basicConfig(
            level=logging.DEBUG if getattr(args, "debug", False) else logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stderr,
        )
        logger.warning("Bootstrap 日志初始化失败，已回退到 stderr: %s", exc)

    # 加载配置（在 bootstrap logging 之后执行，确保异常有日志）
    try:
        config = get_config()
    except Exception as exc:
        logger.exception("加载配置失败: %s", exc)
        return 1

    # 配置日志（输出到控制台和文件）
    try:
        _setup_runtime_logging(config.log_dir, debug=args.debug)
    except Exception as exc:
        logger.exception("切换到配置日志目录失败: %s", exc)
        return 1

    logger.info("=" * 60)
    logger.info("BTC 智能分析系统 启动")
    logger.info(f"运行时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # 验证配置
    warnings = config.validate()
    for warning in warnings:
        logger.warning(warning)

    if getattr(args, "check_notify", False):
        from src.services.notification_diagnostics import (
            format_notification_diagnostics,
            run_notification_diagnostics,
        )

        result = run_notification_diagnostics(config)
        print(format_notification_diagnostics(result))
        return 0 if result.ok else 1

    # 解析 BTC 列表
    stock_codes = None
    if args.stocks:
        if args.schedule or config.schedule_enabled:
            logger.warning(
                "定时模式下检测到 --stocks 参数；计划执行将忽略启动时股票快照，并在每次运行前重新读取最新的 STOCK_LIST。"
            )
        else:
            try:
                stock_codes = [canonical_btc_code(c) for c in args.stocks.split(',') if (c or "").strip()]
            except ValueError as exc:
                logger.error("%s", exc)
                return 1
            logger.info(f"使用命令行指定的 BTC 列表: {stock_codes}")

    # === 处理 --webui / --webui-only 参数，映射到 --serve / --serve-only ===
    if args.webui:
        args.serve = True
    if args.webui_only:
        args.serve_only = True

    # 兼容旧版 WEBUI_ENABLED 环境变量
    if config.webui_enabled and not (args.serve or args.serve_only):
        args.serve = True

    # === 启动 Web 服务 (如果启用) ===
    start_serve = (args.serve or args.serve_only) and os.getenv("GITHUB_ACTIONS") != "true"

    # 兼容旧版 WEBUI_HOST/WEBUI_PORT：如果用户未通过 --host/--port 指定，则使用旧变量
    if start_serve:
        if args.host == '0.0.0.0' and os.getenv('WEBUI_HOST'):
            args.host = os.getenv('WEBUI_HOST')
        if args.port == 8000 and os.getenv('WEBUI_PORT'):
            args.port = int(os.getenv('WEBUI_PORT'))
        _warn_if_public_webui_without_auth(args.host)

    bot_clients_started = False
    if start_serve:
        if not prepare_webui_frontend_assets():
            logger.warning("前端静态资源未就绪，继续启动 FastAPI 服务（Web 页面可能不可用）")
        try:
            start_api_server(host=args.host, port=args.port, config=config)
            bot_clients_started = True
        except Exception as e:
            logger.error(f"启动 FastAPI 服务失败: {e}")
            if args.serve_only:
                return 1
            start_serve = False

    if bot_clients_started:
        start_bot_stream_clients(config)

    # === 仅 Web 服务模式：不自动执行分析 ===
    if args.serve_only:
        logger.info("模式: 仅 Web 服务")
        logger.info(f"Web 服务运行中: http://{args.host}:{args.port}")
        logger.info("通过 /api/v1/analysis/analyze 接口触发分析")
        logger.info(f"API 文档: http://{args.host}:{args.port}/docs")
        logger.info("按 Ctrl+C 退出...")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            logger.info("\n用户中断，程序退出")
        return 0

    try:
        # 模式0: 回测
        if getattr(args, 'backtest', False):
            logger.info("模式: 回测")
            try:
                from src.services.backtest_service import BacktestService

                service = BacktestService()
                stats = service.run_backtest(
                    code=getattr(args, 'backtest_code', None),
                    force=getattr(args, 'backtest_force', False),
                    eval_window_days=getattr(args, 'backtest_days', None),
                )
                logger.info(
                    f"回测完成: processed={stats.get('processed')} saved={stats.get('saved')} "
                    f"completed={stats.get('completed')} insufficient={stats.get('insufficient')} errors={stats.get('errors')}"
                )
            except Exception as e:
                logger.warning(f"回测失败（继续尝试 BTC 计划回测）: {e}")

            from src.services.crypto_backtest_service import CryptoBacktestService

            crypto_service = CryptoBacktestService()
            crypto_stats = crypto_service.run_backtest(
                code=getattr(args, 'backtest_code', None),
                force=getattr(args, 'backtest_force', False),
                limit=200,
            )
            logger.info(
                f"BTC 计划回测完成: processed={crypto_stats.get('processed')} saved={crypto_stats.get('saved')} "
                f"completed={crypto_stats.get('completed')} insufficient={crypto_stats.get('insufficient')} "
                f"skipped={crypto_stats.get('skipped')} errors={crypto_stats.get('errors')}"
            )
            return 0

        if args.market_review:
            logger.info("BTC-only 模式已移除股票大盘复盘任务，跳过 --market-review。")
            return 0

        # 模式2: 定时任务模式
        if args.schedule or config.schedule_enabled:
            logger.info("模式: 定时任务")
            logger.info("BTC 日线分析执行时间: 北京时间 08:00")
            btc_hourly_interval_hours = max(1, int(getattr(config, 'btc_hourly_analysis_interval_hours', 4) or 4))
            btc_hourly_at_minute = min(
                59,
                max(0, int(getattr(config, 'btc_hourly_analysis_at_minute', 5) or 5)),
            )
            logger.info(
                "BTC 小时线基线分析执行时间: 每 %d 小时第 %02d 分",
                btc_hourly_interval_hours,
                btc_hourly_at_minute,
            )

            # Determine whether to run immediately:
            # Command line arg --no-run-immediately overrides config if present.
            # Otherwise use config (defaults to True).
            should_run_immediately = config.schedule_run_immediately
            if getattr(args, 'no_run_immediately', False):
                should_run_immediately = False

            logger.info(f"启动时立即执行: {should_run_immediately}")

            from src.scheduler import run_with_schedule
            scheduled_stock_codes = _resolve_scheduled_stock_codes(stock_codes)
            btc_daily_schedule_time = "08:00"
            schedule_time_provider = _build_schedule_time_provider(btc_daily_schedule_time)

            def scheduled_daily_task():
                runtime_config = _reload_runtime_config()
                _run_btc_analysis_with_runtime_lock(
                    runtime_config,
                    args,
                    scheduled_stock_codes,
                    analysis_mode="daily",
                    trigger_source="daily_schedule",
                )

            def scheduled_hourly_task():
                runtime_config = _reload_runtime_config()
                _run_btc_analysis_with_runtime_lock(
                    runtime_config,
                    args,
                    scheduled_stock_codes,
                    analysis_mode="hourly",
                    trigger_source="hourly_schedule",
                )

            background_tasks = []
            background_tasks.append({
                "task": scheduled_hourly_task,
                "interval_seconds": 60 * 60,
                "hourly_at_minute": btc_hourly_at_minute,
                "hourly_interval_hours": btc_hourly_interval_hours,
                "run_immediately": False,
                "name": "btc_hourly_analysis",
            })
            if getattr(config, 'agent_event_monitor_enabled', False):
                from src.services.alert_worker import AlertWorker

                interval_minutes = max(1, getattr(config, 'agent_event_monitor_interval_minutes', 5))
                alert_worker = AlertWorker(config_provider=_reload_runtime_config)

                def event_monitor_task():
                    stats = alert_worker.run_once()
                    triggered_count = stats.get("triggered", 0)
                    if triggered_count:
                        logger.info("[EventMonitor] 本轮触发 %d 条提醒", triggered_count)

                background_tasks.append({
                    "task": event_monitor_task,
                    "interval_seconds": interval_minutes * 60,
                    "run_immediately": True,
                    "name": "agent_event_monitor",
                })

            if getattr(config, 'btc_volatility_monitor_enabled', False):
                from src.services.btc_analysis_dispatcher import BtcAnalysisDispatcher
                from src.services.btc_volatility_monitor import (
                    BTCVolatilityMonitor,
                    trial_tracking_plan_from_decision_signal,
                )
                from src.services.decision_signal_service import DecisionSignalService

                trial_signal_service = None

                def get_trial_signal_service():
                    nonlocal trial_signal_service
                    if trial_signal_service is None:
                        trial_signal_service = DecisionSignalService()
                    return trial_signal_service

                def load_active_trial_plan():
                    active_signals = get_trial_signal_service().get_latest_active(
                        stock_code="BTC",
                        market="crypto",
                        limit=20,
                    ).get("items", [])
                    for signal in active_signals:
                        plan = trial_tracking_plan_from_decision_signal(signal)
                        if plan is not None:
                            return plan
                    return None

                def update_trial_tracking_state(signal_id: int, tracking: Dict[str, Any]):
                    service = get_trial_signal_service()
                    signal = service.get_signal(signal_id)
                    metadata = dict(signal.get("metadata") or {})
                    metadata["post_entry_tracking"] = {
                        "state": tracking.get("trial_tracking_state"),
                        "reason": tracking.get("trigger_reason"),
                        "price": tracking.get("price"),
                        "confirmation_price": tracking.get("confirmation_price"),
                        "invalidation_price": tracking.get("invalidation_price"),
                        "consecutive_break_samples": tracking.get("consecutive_break_samples"),
                        "confirmation_required": tracking.get("confirmation_required"),
                        "episode": tracking.get("tracking_episode"),
                        "provider_timestamp": tracking.get("provider_timestamp"),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                    service.update_status(
                        signal_id,
                        status=(
                            "invalidated"
                            if tracking.get("signal_status") == "invalidated"
                            else "active"
                        ),
                        metadata=metadata,
                        replace_metadata=True,
                    )

                quote_fetcher = None
                if getattr(config, 'btc_volatility_monitor_use_websocket', False):
                    from data_provider.crypto_ws_quote import OKXTickerWebSocketQuoteFetcher

                    quote_fetcher = OKXTickerWebSocketQuoteFetcher(
                        stale_after_seconds=getattr(
                            config,
                            'btc_volatility_monitor_ws_stale_seconds',
                            30,
                        )
                    )
                volatility_monitor = (
                    BTCVolatilityMonitor(
                        quote_fetcher=quote_fetcher,
                        trial_plan_provider=load_active_trial_plan,
                        trial_state_updater=update_trial_tracking_state,
                    )
                    if quote_fetcher is not None
                    else BTCVolatilityMonitor(
                        trial_plan_provider=load_active_trial_plan,
                        trial_state_updater=update_trial_tracking_state,
                    )
                )

                def consume_btc_event(trigger_context):
                    return _run_btc_analysis_with_runtime_lock(
                        _reload_runtime_config(),
                        args,
                        scheduled_stock_codes,
                        analysis_mode="hourly",
                        trigger_source="btc_volatility",
                        trigger_context=trigger_context,
                    )

                analysis_dispatcher = BtcAnalysisDispatcher(consume_btc_event)

                def btc_volatility_monitor_task():
                    runtime_config = _reload_runtime_config()
                    stats = volatility_monitor.run_once(runtime_config)
                    if stats.get("early_warning_detected") or stats.get("event_detected"):
                        _send_btc_volatility_alert(args, stats)
                    # A liquidity sweep is not an entry by itself, but it is a
                    # state-machine event that needs an immediate hourly analysis.
                    # Keep ``triggered=0`` so execution metrics do not count it as
                    # a filled/confirmed entry signal.
                    event_reason = stats.get("trigger_reason") or stats.get("reason")
                    analyze_on_event = bool(
                        getattr(runtime_config, "btc_volatility_monitor_analyze_on_event", True)
                    )
                    # Re-evaluate at the first confirmed volatility event,
                    # before entry confirmation, so fast moves receive a
                    # current conditional plan instead of waiting for the
                    # move to finish.
                    if (
                        not stats.get("triggered")
                        and not (
                            analyze_on_event
                            and stats.get("event_detected")
                            and event_reason in {"volatility_spike", "liquidity_sweep"}
                        )
                    ):
                        if stats.get("suppressed"):
                            logger.info(
                                "[BTCVolatility] 触发被冷却抑制: change=%s%% threshold=%s%%",
                                stats.get("change_pct"),
                                stats.get("threshold_pct"),
                            )
                        return
                    trigger_reason = event_reason or "entry_signal"
                    trigger_context = {
                        "trigger_source": "btc_volatility",
                        "trigger_reason": trigger_reason,
                        "monitor": "btc_volatility_monitor",
                        "analysis_mode": "hourly",
                        "symbol": getattr(runtime_config, 'btc_volatility_monitor_symbol', 'BTC'),
                        "price": stats.get("price"),
                        "baseline_price": stats.get("baseline_price"),
                        "change_pct": stats.get("change_pct"),
                        "threshold_pct": stats.get("threshold_pct"),
                        "direction": stats.get("direction"),
                        "opportunity_direction": stats.get("opportunity_direction"),
                        "trade_direction": stats.get("trade_direction"),
                        "suggested_trade_action": stats.get("suggested_trade_action"),
                        "opportunity_price": stats.get("opportunity_price"),
                        "entry_price": stats.get("entry_price"),
                        "entry_confirmation_pct": stats.get("entry_confirmation_pct"),
                        "invalidation_price": stats.get("invalidation_price"),
                        "invalidation_pct": stats.get("invalidation_pct"),
                        "watched_seconds": stats.get("watched_seconds"),
                        "window_seconds": stats.get("window_seconds"),
                        "provider_timestamp": stats.get("provider_timestamp"),
                        "confirmation_count": stats.get("confirmation_count"),
                        "confirmation_required": stats.get("confirmation_required"),
                        "tier_window_seconds": stats.get("tier_window_seconds"),
                        "cooldown_bypassed": stats.get("cooldown_bypassed"),
                        "velocity_trigger": stats.get("velocity_trigger"),
                        "fast_path": stats.get("fast_path"),
                        "impulse_stage": stats.get("impulse_stage"),
                        "entry_executable_now": stats.get("entry_executable_now"),
                        "entry_overshoot_pct": stats.get("entry_overshoot_pct"),
                        "max_entry_overshoot_pct": stats.get("max_entry_overshoot_pct"),
                        "no_chase_price": stats.get("no_chase_price"),
                        "impulse_extreme_price": stats.get("impulse_extreme_price"),
                        "impulse_retrace_pct": stats.get("impulse_retrace_pct"),
                        "exhaustion_retrace_pct": stats.get("exhaustion_retrace_pct"),
                        "sweep_side": stats.get("sweep_side"),
                        "swept_extreme_price": stats.get("swept_extreme_price"),
                        "sweep_runup_pct": stats.get("sweep_runup_pct"),
                        "revert_pct": stats.get("revert_pct"),
                        "opportunity_state": stats.get("opportunity_state"),
                        "right_side_state": stats.get("right_side_state"),
                        "right_side_direction": stats.get("right_side_direction"),
                        "right_side_trial_position_pct": stats.get("right_side_trial_position_pct"),
                        "right_side_retest_required": stats.get("right_side_retest_required"),
                        "right_side_confirmation_add_requires_retest": stats.get(
                            "right_side_confirmation_add_requires_retest"
                        ),
                        "poll_interval_seconds": getattr(runtime_config, 'btc_volatility_monitor_interval_seconds', 60),
                    }
                    trigger_context = {
                        key: value
                        for key, value in trigger_context.items()
                        if value is not None
                    }
                    logger.info(
                        "[BTCVolatility] 事件触发小时线分析: reason=%s trade_direction=%s change=%s%% price=%s entry=%s invalidation=%s",
                        trigger_reason,
                        stats.get("trade_direction") or stats.get("direction"),
                        stats.get("change_pct"),
                        stats.get("price"),
                        stats.get("entry_price"),
                        stats.get("invalidation_price"),
                    )
                    analysis_dispatcher.submit(
                        trigger_context,
                        max_age_seconds=max(1, getattr(runtime_config, 'btc_volatility_monitor_max_watch_minutes', 20)) * 60,
                    )

                background_tasks.append({
                    "task": btc_volatility_monitor_task,
                    "interval_seconds": getattr(config, 'btc_volatility_monitor_interval_seconds', 60),
                    "run_immediately": True,
                    "name": "btc_volatility_monitor",
                })
                background_tasks.append({
                    "task": analysis_dispatcher.run_once,
                    "interval_seconds": 5,
                    "run_immediately": False,
                    "name": "btc_event_analysis",
                })

            if getattr(config, 'backtest_enabled', False):
                def crypto_backtest_task():
                    runtime_config = _reload_runtime_config()
                    if not getattr(runtime_config, 'backtest_enabled', False):
                        return
                    from src.services.crypto_backtest_service import CryptoBacktestService

                    service = CryptoBacktestService()
                    stats = service.run_backtest(
                        force=False,
                        min_age_hours=getattr(runtime_config, 'crypto_backtest_min_age_hours', 24),
                        limit=200,
                    )
                    logger.info(
                        "[BTCBacktest] processed=%s saved=%s completed=%s insufficient=%s skipped=%s errors=%s",
                        stats.get("processed"),
                        stats.get("saved"),
                        stats.get("completed"),
                        stats.get("insufficient"),
                        stats.get("skipped"),
                        stats.get("errors"),
                    )

                background_tasks.append({
                    "task": crypto_backtest_task,
                    "interval_seconds": 60 * 60,
                    "run_immediately": False,
                    "name": "btc_plan_backtest",
                })

            run_with_schedule(
                task=scheduled_daily_task,
                schedule_time=btc_daily_schedule_time,
                run_immediately=should_run_immediately,
                background_tasks=background_tasks,
                schedule_time_provider=schedule_time_provider,
                schedule_mode="daily",
            )
            return 0

        # 模式3: 正常单次运行
        if config.run_immediately:
            run_full_analysis(config, args, stock_codes)
        else:
            logger.info("配置为不立即运行分析 (RUN_IMMEDIATELY=false)")

        logger.info("\n程序执行完成")

        # 如果启用了服务且是非定时任务模式，保持程序运行
        keep_running = start_serve and not (args.schedule or config.schedule_enabled)
        if keep_running:
            logger.info("API 服务运行中 (按 Ctrl+C 退出)...")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass

        return 0

    except KeyboardInterrupt:
        logger.info("\n用户中断，程序退出")
        return 130

    except Exception as e:
        logger.exception(f"程序执行失败: {e}")
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
