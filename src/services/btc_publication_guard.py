"""Revalidate intraday execution after report generation, before persistence."""

from datetime import datetime, timedelta, timezone
import math

from src.core.crypto_backtest_engine import CryptoBacktestEngine
from src.report_language import localize_operation_advice, normalize_report_language


def _number(value):
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) and parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _timestamp(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def apply_btc_publication_guard(
    result, *, context, quote, now, max_quote_age_seconds, max_event_age_seconds, slippage_bps=0.0,
):
    dashboard = _mapping(result.dashboard)
    battle = _mapping(dashboard.get("battle_plan"))
    plan = battle.get("intraday_plan")
    if not isinstance(plan, dict):
        return
    quote = _mapping(quote)
    trigger = _mapping(context.get("trigger_context"))
    price = _number(quote.get("price"))
    quote_at = _timestamp(quote.get("provider_timestamp") or quote.get("fetched_at"))
    quote_age = (now - quote_at).total_seconds() if quote_at else None
    reason = None
    if price is None or quote_age is None or quote.get("is_stale") or not -max_quote_age_seconds <= quote_age <= max_quote_age_seconds:
        reason = "quote_unavailable_or_stale"
    else:
        result.current_price = price
        result.change_pct = quote.get("change_pct")
    technical = _mapping(context.get("crypto_technical"))
    hourly = _mapping(_mapping(technical.get("timeframes")).get("hourly"))
    closed_open = _timestamp(_mapping(hourly.get("bar_state")).get("latest_closed_bar_open_time"))
    if not reason and (closed_open is None or closed_open + timedelta(hours=2) <= now
                       or closed_open + timedelta(hours=1) > now):
        reason = "hourly_context_stale"
    event_at = _timestamp(trigger.get("provider_timestamp"))
    if not reason and trigger.get("trigger_source") == "btc_volatility":
        if event_at is None or not -max_quote_age_seconds <= (now - event_at).total_seconds() <= max_event_age_seconds:
            reason = "event_expired"

    direction = str(plan.get("direction") or "").lower()
    stop = _number(plan.get("stop_loss"))
    target = _number(plan.get("take_profit"))
    trigger_direction = trigger.get("trade_direction") or trigger.get("right_side_direction")
    invalidation = _number(trigger.get("invalidation_price")) if trigger_direction == direction else None
    no_chase = _number(trigger.get("no_chase_price")) if trigger_direction == direction else None
    control = _mapping(plan.get("selloff_rebound_control") or plan.get("right_side_control"))
    no_chase = _number(control.get("no_chase_price")) or no_chase
    if not reason and price is not None and direction in {"long", "short"}:
        entry = _mapping(_mapping(plan.get("execution_contract")).get("entry"))
        limits = [value for value in (no_chase, _number(entry.get("no_chase_price"))) if value is not None]
        if limits:
            no_chase = min(limits) if direction == "long" else max(limits)
        stops = [value for value in (stop, invalidation) if value is not None]
        if any(price <= value if direction == "long" else price >= value for value in stops):
            reason = "invalidation_crossed"
        elif target and (price >= target if direction == "long" else price <= target):
            reason = "target_already_reached"
        elif CryptoBacktestEngine.entry_beyond_no_chase_price(direction, price, no_chase, slippage_bps):
            reason = "no_chase_crossed"
    check = {
        "version": "btc-publication-v1", "checked_at": now.isoformat(),
        "quote_timestamp": quote_at.isoformat() if quote_at else None,
        "quote_age_seconds": quote_age, "price": price,
        "status": "blocked" if reason else "passed", "reason": reason, "no_chase_price": no_chase,
        "original_direction": direction,
    }
    context["publication_check"] = check
    plan["publication_check"] = check
    if not reason:
        return
    language = normalize_report_language(result.report_language)
    descriptions = {
        "quote_unavailable_or_stale": "发布时无法获得有效的新鲜行情",
        "hourly_context_stale": "小时线数据已过期或缺失，需重新分析",
        "event_expired": "触发事件已过期或缺少时间戳",
        "invalidation_crossed": "最新价格已触及计划止损或事件失效价",
        "target_already_reached": "最新价格已到达原目标，机会已错过",
        "no_chase_crossed": "计入滑点后已越过禁止追价线",
    }
    description = descriptions[reason]
    if reason == "no_chase_crossed":
        description += f"（复核价 {price:,.2f}，追价边界 {no_chase:,.2f} USDT）"
    note = (
        f"发布前复核：{description}；本轮日内计划暂停执行，等待重新评估。"
        if language == "zh" else f"Publication check failed ({reason}); wait for a fresh intraday assessment."
    )
    plan.update(enabled=False, direction="wait", no_trade_reason=note, reason=note,
                trigger_execution_state="publication_blocked", validation_status="skipped",
                validation_errors=[reason], validation_note=note)
    ladder = plan.get("execution_ladder")
    if isinstance(ladder, dict):
        ladder["current_action"] = "wait"
        for key in ("trial_entry", "confirmation_add", "retest_add"):
            if isinstance(ladder.get(key), dict):
                ladder[key]["enabled"] = False
    result.operation_advice = localize_operation_advice("观望", language)
    result.decision_type = "hold"
    result.action = "watch"
    result.action_label = result.operation_advice
    result.analysis_summary = note
    core = _mapping(dashboard.get("core_conclusion"))
    dashboard["core_conclusion"] = core
    core["one_sentence"] = note
    core["position_advice"] = {"empty_position": note, "holding_position": note}
