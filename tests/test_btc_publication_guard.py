from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src.analyzer import AnalysisResult
from src.core.pipeline import StockAnalysisPipeline
from src.services.btc_publication_guard import apply_btc_publication_guard


NOW = datetime(2026, 9, 7, 7, 45, tzinfo=timezone.utc)


def _case(direction="long"):
    result = AnalysisResult(
        code="BTC", name="Bitcoin", sentiment_score=60, trend_prediction="看多",
        operation_advice="买入", report_language="zh",
        dashboard={"battle_plan": {"intraday_plan": {
            "enabled": True, "direction": direction, "entry_price": 100,
            "stop_loss": 95 if direction == "long" else 105,
            "take_profit": 110 if direction == "long" else 90,
            "execution_ladder": {"current_action": "trial", "trial_entry": {"enabled": True},
                                 "confirmation_add": {"enabled": True}},
        }}},
    )
    context = {"crypto_technical": {"timeframes": {"hourly": {
        "bar_state": {"latest_closed_bar_open_time": "2026-09-07T06:00:00+00:00"},
    }}}, "trigger_context": {
        "trigger_source": "btc_volatility", "provider_timestamp": (NOW - timedelta(minutes=4)).isoformat(),
        "trade_direction": direction, "no_chase_price": 102 if direction == "long" else 98,
    }}
    quote = {"price": 100.5, "provider_timestamp": NOW.isoformat()}
    return result, context, quote


@pytest.mark.parametrize("direction,price,reason", [
    ("long", 94, "invalidation_crossed"), ("short", 106, "invalidation_crossed"),
    ("long", 103, "no_chase_crossed"), ("short", 97, "no_chase_crossed"),
    ("long", 110, "target_already_reached"), ("short", 90, "target_already_reached"),
])
def test_publication_rechecks_both_directions(direction, price, reason):
    result, context, quote = _case(direction)
    quote["price"] = price
    apply_btc_publication_guard(result, context=context, quote=quote, now=NOW,
                                max_quote_age_seconds=30, max_event_age_seconds=1200)
    plan = result.dashboard["battle_plan"]["intraday_plan"]
    assert plan["direction"] == "wait"
    assert plan["publication_check"]["reason"] == reason
    assert plan["execution_ladder"]["confirmation_add"]["enabled"] is False
    assert result.action == "watch"
    assert result.current_price == price
    assert result.get_core_conclusion() == result.analysis_summary
    from src.notification import NotificationService
    lines = []
    NotificationService._append_btc_plan(lines, "小时线日内计划", plan)
    assert lines[lines.index("**核心点位**") - 1] == ""


@pytest.mark.parametrize("failure", ["quote", "timestamp", "hourly", "event"])
def test_publication_rejects_missing_or_expired_evidence(failure):
    result, context, quote = _case()
    if failure == "quote":
        quote = None
    elif failure == "timestamp":
        quote["provider_timestamp"] = (NOW - timedelta(minutes=1)).isoformat()
    elif failure == "hourly":
        context["crypto_technical"] = {}
    else:
        context["trigger_context"]["provider_timestamp"] = (NOW - timedelta(hours=1)).isoformat()
    apply_btc_publication_guard(result, context=context, quote=quote, now=NOW,
                                max_quote_age_seconds=30, max_event_age_seconds=1200)
    assert context["publication_check"]["status"] == "blocked"
    assert result.action == "watch"


def test_fresh_quote_preserves_plan_and_keeps_analysis_snapshot():
    result, context, quote = _case()
    context["realtime"] = {"price": 100}
    apply_btc_publication_guard(result, context=context, quote=quote, now=NOW,
                                max_quote_age_seconds=30, max_event_age_seconds=1200)
    assert result.dashboard["battle_plan"]["intraday_plan"]["direction"] == "long"
    assert result.current_price == 100.5
    assert context["realtime"]["price"] == 100


def test_pipeline_fetches_a_new_quote_for_publication():
    result, context, quote = _case("short")
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.analysis_mode = "hourly"
    pipeline.config = SimpleNamespace()
    pipeline.fetcher_manager = Mock()
    pipeline.fetcher_manager.get_realtime_quote.return_value = SimpleNamespace(to_dict=lambda: quote)
    pipeline._check_btc_publication(result, context)
    pipeline.fetcher_manager.get_realtime_quote.assert_called_once_with("BTC", log_final_failure=False)
    assert "publication_check" in context


def test_hourly_baseline_uses_hourly_bars_and_keeps_closed_bar_contract():
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    dates = pd.date_range("2026-01-01", periods=61, freq="h", tz="UTC")
    prices = [200 - i for i in range(60)] + [10000]
    bars = pd.DataFrame({"date": dates, "open": prices, "high": prices, "low": prices,
                         "close": prices, "volume": 1000})
    bars.attrs["fetched_at"] = dates[-1] + pd.Timedelta(minutes=10)
    trend = pipeline._btc_hourly_trend(bars, "BTC", {})
    assert trend.direction_score < -0.45
    assert trend.current_price == 141
    assert trend.signal_components["period"] == "hourly"
    result, _, _ = _case()
    pipeline._apply_local_trend_baseline(result, trend, "zh")
    assert result.trend_prediction == "看空"


def test_missing_hourly_data_does_not_fall_back_to_daily_buy_score():
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    trend = pipeline._btc_hourly_trend(None, "BTC", {})
    assert not trend.price_structure_available
    assert trend.direction_score == 0


def test_hourly_baseline_matches_multitimeframe_snapshot_on_long_history():
    import numpy as np
    from src.crypto_technical import build_crypto_technical_context, BTC_HOURLY_LOOKBACK_BARS

    prices = 100 + np.sin(np.arange(168) / 6) * 2 + np.arange(168) * 0.01
    bars = pd.DataFrame({"date": pd.date_range("2026-01-01", periods=168, freq="h", tz="UTC"),
                         "open": prices, "high": prices + 1, "low": prices - 1,
                         "close": prices, "volume": 1000})
    bars.attrs.update(period="hourly", fetched_at=bars.date.iloc[-1] + pd.Timedelta(hours=1))
    expected = build_crypto_technical_context(bars, "BTC", lookback=BTC_HOURLY_LOOKBACK_BARS)
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    actual = pipeline._btc_hourly_trend(bars, "BTC", {})
    assert actual.direction_score == expected["direction"]["score"]


@pytest.mark.parametrize("agent_mode", [False, True])
def test_both_pipeline_entries_persist_publication_check_before_signal_extraction(agent_mode):
    from unittest.mock import patch
    from src.agent.executor import AgentResult
    from src.enums import ReportType
    from tests.test_pipeline_market_phase_context import _make_pipeline

    pipeline = _make_pipeline(agent_mode=agent_mode)
    pipeline.analysis_mode = "hourly"
    pipeline._ensure_agent_history = Mock()
    pipeline.trigger_context = None
    pipeline.db.get_analysis_history.return_value = []
    pipeline.db.save_analysis_history.return_value = 123
    result, context, _ = _case()
    pipeline.analyzer.analyze.return_value = result
    pipeline.fetcher_manager.get_realtime_quote.return_value = None
    phase = {"market": "crypto", "phase": "intraday", "session_date": "2026-09-07"}
    pipeline._extract_decision_signal_after_history_save = Mock()
    if agent_mode:
        executor = Mock()
        executor.run.return_value = AgentResult(
            success=True, content="{}", provider="test",
            dashboard={"stock_name": "Bitcoin", "sentiment_score": 60, "trend_prediction": "看多",
                       "operation_advice": "买入", "decision_type": "buy", "dashboard": result.dashboard},
        )
        with patch("src.agent.factory.build_agent_executor", return_value=executor):
            actual = pipeline._analyze_with_agent(
                "BTC", ReportType.SIMPLE, "publication-agent", "Bitcoin", None, None,
                fundamental_context={"market": "crypto"}, market_phase_context=phase,
                market_phase_summary=phase, crypto_technical_context=context["crypto_technical"],
            )
    else:
        with patch("src.core.pipeline.build_market_phase_context", return_value=SimpleNamespace(to_dict=lambda: phase)):
            actual = pipeline.analyze_stock("BTC", ReportType.SIMPLE, "publication-normal")
    assert actual is not None
    saved = pipeline.db.save_analysis_history.call_args.kwargs
    assert saved["result"].action == "watch"
    assert saved["context_snapshot"]["enhanced_context"]["publication_check"]["status"] == "blocked"
    extracted = pipeline._extract_decision_signal_after_history_save.call_args.kwargs
    assert extracted["result"].dashboard["battle_plan"]["intraday_plan"]["trigger_execution_state"] == "publication_blocked"
