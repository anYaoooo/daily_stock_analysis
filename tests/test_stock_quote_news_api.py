# -*- coding: utf-8 -*-
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from api.v1.endpoints.stocks import _build_stock_news_items
from api.v1.endpoints.stocks import _btc_news_zh_title_and_summary
from api.v1.endpoints.stocks import FutureTimeoutError
from src.search_service import SearchResponse, SearchResult


def test_build_stock_news_items_maps_rss_results() -> None:
    news_response = SearchResponse(
        query="Bitcoin BTC latest news",
        provider="CryptoRSS",
        success=True,
        results=[
            SearchResult(
                title="Fed rate-cut odds lift Bitcoin liquidity",
                snippet="BTC moved as markets repriced rates and CPI expectations.",
                url="https://example.com/btc-fed-rates",
                source="CoinDesk",
                published_date="2026-06-18",
                relevance_score=88,
                relevance_category="direct_company_news",
                relevance_reasons=["标题命中加密货币标识 Bitcoin"],
            )
        ],
    )
    search_service = SimpleNamespace(search_stock_news=MagicMock(return_value=news_response))

    with patch("src.search_service.get_search_service", return_value=search_service):
        items = _build_stock_news_items("BTC", "Bitcoin")

    assert len(items) == 1
    assert items[0].title == "Fed rate-cut odds lift Bitcoin liquidity"
    assert items[0].translated_title == "利率预期变化影响比特币流动性"
    assert items[0].summary_zh == "关注点：降息/利率预期重新定价；影响：可能改变资金对加密资产的配置意愿。"
    assert items[0].source == "CoinDesk"
    search_service.search_stock_news.assert_called_once_with(
        stock_code="BTC",
        stock_name="Bitcoin",
        max_results=3,
    )


def test_build_stock_news_items_timeout_returns_empty_payload() -> None:
    class TimeoutFuture:
        def result(self, timeout=None):
            raise FutureTimeoutError()

    class TimeoutExecutor:
        def __init__(self, *args, **kwargs):
            self.shutdown_called = False

        def submit(self, fn):
            return TimeoutFuture()

        def shutdown(self, *, wait=True, cancel_futures=False):
            self.shutdown_called = True
            assert wait is False
            assert cancel_futures is True

    with patch("api.v1.endpoints.stocks.ThreadPoolExecutor", TimeoutExecutor):
        assert _build_stock_news_items("BTC", "Bitcoin") == []
