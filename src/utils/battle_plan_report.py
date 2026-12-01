# -*- coding: utf-8 -*-
"""Shared markdown rendering helpers for BTC directional battle plans.

Both the notification report and the history report renderer consume these
helpers so the two user-facing paths stay in sync. Every helper returns an
empty list when the battle plan has no BTC directional plans, so callers can
append unconditionally without affecting non-BTC reports.
"""

from typing import Any, Dict, List, Tuple

from src.core.crypto_backtest_engine import CryptoBacktestEngine
from src.utils.sniper_points import parse_sniper_value

_VALIDATION_MARKERS = {
    "passed": "✅校验通过",
    "failed": "⚠️未通过校验",
    "skipped": "⏸️等待",
}

_PLAN_SLOTS: Tuple[Tuple[str, str], ...] = (
    ("日线多单", "long_plan"),
    ("日线空单", "short_plan"),
    ("小时线日内", "intraday_plan"),
)


def clean_plan_value(value: Any) -> str:
    """Normalize plan field values for markdown table display."""
    if value is None:
        return "N/A"
    text = str(value).strip()
    if not text or text in ("-", "—", "N/A", "None"):
        return "N/A"
    return text


def has_directional_plans(battle_plan: Dict[str, Any]) -> bool:
    """Return True when the battle plan carries BTC long/short plans."""
    if not isinstance(battle_plan, dict):
        return False
    return any(isinstance(battle_plan.get(key), dict) for _, key in _PLAN_SLOTS)


def _validation_marker(plan: Dict[str, Any]) -> str:
    status = str(plan.get("validation_status") or "").strip().lower()
    return _VALIDATION_MARKERS.get(status, "—")


def _iter_plans(battle_plan: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    if not isinstance(battle_plan, dict):
        return []
    return [
        (label, battle_plan.get(key))
        for label, key in _PLAN_SLOTS
        if isinstance(battle_plan.get(key), dict) and battle_plan.get(key)
    ]


def describe_btc_execution(plan: Dict[str, Any], *, hourly: bool, chinese: bool = True) -> List[str]:
    """Show the same predicates and windows that the backtest consumes."""
    direction = plan.get("direction")
    if direction not in {"long", "short"} or plan.get("enabled") is False or plan.get("validation_status") == "failed":
        return []
    contract, errors = CryptoBacktestEngine._validated_contract(plan.get("execution_contract"), direction=direction)
    if errors:
        return []
    entry = contract["entry"]
    period = ("小时线" if hourly else "日线") if chinese else ("hourly bars" if hourly else "daily bars")
    comparisons = {
        "close_above": ("收盘 >", "close >"),
        "close_below": ("收盘 <", "close <"),
        "low_lte": ("最低价 ≤", "low ≤"),
        "high_gte": ("最高价 ≥", "high ≥"),
        "volume_ratio_gte": ("量比 ≥", "volume ratio ≥"),
        "volume_ratio_lte": ("量比 ≤", "volume ratio ≤"),
        "close_above_vwap": ("收盘 > VWAP", "close > VWAP"),
        "close_below_vwap": ("收盘 < VWAP", "close < VWAP"),
    }
    conditions = []
    for condition in entry["conditions"]:
        label = comparisons[condition["type"]][0 if chinese else 1]
        if "value" in condition:
            label = f"{label} {condition['value']:,.8f}".rstrip("0").rstrip(".")
        conditions.append(label)
    joined = (" 且 " if chinese else " and ").join(conditions)
    wait, confirm, hold = entry["max_wait_bars"], entry["confirmation_bars"], contract["exit"]["max_holding_bars"]
    price_type = contract["instrument"].get("trigger_price_type")
    if chinese:
        trigger_source = "收盘使用标记价" if price_type == "mark" else "收盘使用成交价"
        lines = [
            f"发布后 {wait} 根{period}内，连续 {confirm} 根闭合 K 线满足以下条件（{trigger_source}）才触发。{joined}",
            f"下一根开盘价计入滑点模拟入场，最长持有 {hold} 根{period}。",
        ]
    else:
        trigger_source = "mark close" if price_type == "mark" else "trade close"
        lines = [
            f"Within {wait} {period} after publication, require {confirm} consecutive closed bars ({trigger_source}). {joined}.",
            f"Simulate entry at the next open with slippage and hold for up to {hold} {period}.",
        ]
    no_chase = entry.get("no_chase_price")
    if no_chase is not None:
        if chinese:
            bound = "超过" if direction == "long" else "低于"
            lines.append(f"计入滑点后{bound} {no_chase:,.4f} USDT，取消入场。")
        else:
            bound = "above" if direction == "long" else "below"
            lines.append(f"Cancel entry {bound} {no_chase:,.4f} USDT after slippage.")
    return lines


def render_directional_plan_overview(battle_plan: Dict[str, Any]) -> List[str]:
    """Render the long/short/intraday overview table plus validation notes."""
    plans = _iter_plans(battle_plan)
    if not plans:
        return []

    lines = [
        "**🧭 BTC 双向计划概览**",
        "",
        "| 计划 | 方向 | 入场参考 | 止损 | 目标 | 触发条件 | 执行校验 |",
        "|------|------|------|------|------|----------|----------|",
    ]
    for label, plan in plans:
        execution = describe_btc_execution(plan, hourly=label == "小时线日内")
        entry = clean_plan_value(plan.get("entry_price") or plan.get("entry_zone"))
        lines.append(
            "| {label} | {direction} | {entry} | {stop} | {target} | {trigger} | {validation} |".format(
                label=label,
                direction=clean_plan_value(plan.get("direction")),
                entry=entry,
                stop=clean_plan_value(plan.get("stop_loss")),
                target=clean_plan_value(plan.get("take_profit")),
                trigger=execution[0] if execution else clean_plan_value(plan.get("trigger_condition")),
                validation=_validation_marker(plan),
            )
        )
    lines.append("")

    for label, plan in plans:
        for detail in describe_btc_execution(plan, hourly=label == "小时线日内")[1:]:
            lines.append(f"- {label}：{detail}")
        status = str(plan.get("validation_status") or "").strip().lower()
        note = clean_plan_value(plan.get("validation_note"))
        if status in {"failed", "skipped"} and note != "N/A":
            lines.append(f"- {label}：{note}")
        elif status == "skipped" and plan.get("no_trade_reason"):
            lines.append(f"- {label}：{clean_plan_value(plan['no_trade_reason'])}")
        risk_overlay = plan.get("risk_overlay") if isinstance(plan.get("risk_overlay"), dict) else {}
        risk_note = clean_plan_value(risk_overlay.get("note"))
        if risk_note != "N/A":
            lines.append(f"- {label}波动风控：{risk_note}")
    if len(lines) > 5 and lines[-1].startswith("- "):
        lines.append("")
    return lines


def render_intraday_plan_detail(intraday: Dict[str, Any]) -> List[str]:
    """Render the detailed hourly intraday plan block (constraints & reason)."""
    if not isinstance(intraday, dict) or not intraday:
        return []
    execution = describe_btc_execution(intraday, hourly=True)
    lines = [
        "**⏱️ 小时线日内计划**",
        "",
        "| 项目 | 计划 |",
        "|------|------|",
        f"| 方向 | {clean_plan_value(intraday.get('direction'))} |",
        f"| 入场参考 | {clean_plan_value(intraday.get('entry_price'))} |",
        f"| 止损 | {clean_plan_value(intraday.get('stop_loss'))} |",
        f"| 目标 | {clean_plan_value(intraday.get('take_profit'))} |",
        f"| 触发 | {execution[0] if execution else clean_plan_value(intraday.get('trigger_condition'))} |",
        f"| 日线约束 | {clean_plan_value(intraday.get('daily_constraint'))} |",
        f"| 执行校验 | {_validation_marker(intraday)} |",
        f"| 依据 | {clean_plan_value(intraday.get('reason'))} |",
        "",
    ]
    market_range = describe_btc_hourly_range(intraday)
    if market_range:
        lines.extend([f"- 近 6 根小时线区间：{market_range}", ""])
    return lines


def describe_btc_hourly_range(plan: Dict[str, Any]) -> str:
    context = plan.get("range_context")
    if not isinstance(context, dict):
        return ""
    low = parse_sniper_value(context.get("low"))
    high = parse_sniper_value(context.get("high"))
    if low is None or high is None:
        return ""
    return f"{low:,.2f}–{high:,.2f} USDT"


def render_execution_ladders(battle_plan: Dict[str, Any]) -> List[str]:
    """Render optional staged BTC execution ladders (trial/add/invalidation)."""
    ladders = [
        (label, plan.get("execution_ladder"))
        for label, plan in _iter_plans(battle_plan)
        if isinstance(plan.get("execution_ladder"), dict)
    ]
    if not ladders:
        return []

    lines = [
        "**🪜 BTC 分步执行**",
        "",
        "| 计划 | 阶段 | 价格/区间 | 触发条件 | 仓位/动作 |",
        "|------|------|-----------|----------|-----------|",
    ]
    for plan_label, ladder in ladders:
        scenario = clean_plan_value(ladder.get("scenario"))
        current_action = clean_plan_value(ladder.get("current_action"))
        trial = ladder.get("trial_entry") if isinstance(ladder.get("trial_entry"), dict) else {}
        confirm = ladder.get("confirmation_add") if isinstance(ladder.get("confirmation_add"), dict) else {}
        invalidation = ladder.get("invalidation") if isinstance(ladder.get("invalidation"), dict) else {}

        trial_price = trial.get("entry_price") or trial.get("entry_zone")
        trial_action = trial.get("position_hint") or ("未启用" if trial.get("enabled") is False else "试仓")
        confirm_action = confirm.get("position_hint") or ("未启用" if confirm.get("enabled") is False else "确认后加仓")
        invalidation_action = invalidation.get("action") or "撤销/退出"

        lines.extend([
            f"| {plan_label}（{scenario}；当前={current_action}） | 试仓 | {clean_plan_value(trial_price)} | {clean_plan_value(trial.get('trigger_condition'))} | {clean_plan_value(trial_action)} |",
            f"| {plan_label} | 确认加仓 | {clean_plan_value(confirm.get('entry_price'))} | {clean_plan_value(confirm.get('trigger_condition'))} | {clean_plan_value(confirm_action)} |",
            f"| {plan_label} | 失效 | {clean_plan_value(invalidation.get('price'))} | {clean_plan_value(invalidation.get('condition'))} | {clean_plan_value(invalidation_action)} |",
        ])
    lines.append("")
    return lines
