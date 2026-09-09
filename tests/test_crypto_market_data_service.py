from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pandas as pd
import json
import pytest
from sqlalchemy import text

from src.services.crypto_market_data_service import CryptoMarketDataService
from src.services.stock_service import StockService
from src.storage import DatabaseManager


def _frame(rows, **attrs):
    frame = pd.DataFrame(rows)
    frame.attrs.update(attrs)
    return frame


def test_daily_cache_refreshes_once_then_serves_local_rows() -> None:
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    fetcher = Mock()
    fetcher.get_kline_data.return_value = _frame(
        {
            "date": ["2026-08-05", "2026-08-06", "2026-08-07"],
            "open": [100.0, 101.0, 102.0],
            "high": [101.0, 102.0, 103.0],
            "low": [99.0, 100.0, 101.0],
            "close": [100.5, 101.5, 102.5],
            "volume": [10.0, 11.0, 12.0],
        },
        source="okx",
    )
    service = CryptoMarketDataService(
        db_manager=db,
        fetcher=fetcher,
        now_provider=lambda: datetime(2026, 8, 7, 12, 30, tzinfo=timezone.utc),
    )

    first = service.get_bars("BTC", period="daily", days=2)
    second = service.get_bars("BTC", period="daily", days=2)

    assert list(first["close"]) == [100.5, 101.5]
    assert list(second["close"]) == [100.5, 101.5]
    assert fetcher.get_kline_data.call_count == 1
    assert second.attrs["source"] == "local_cache"
    assert second.attrs["cached_source"] == "okx"
    DatabaseManager.reset_instance()


def test_hourly_days_is_calendar_day_lookback() -> None:
    start, end = CryptoMarketDataService._requested_window(
        datetime(2026, 8, 10, 0, 10, tzinfo=timezone.utc),
        period="hourly",
        days=7,
    )

    assert end == datetime(2026, 8, 9, 23, tzinfo=timezone.utc)
    assert start == datetime(2026, 8, 3, 0, tzinfo=timezone.utc)


def test_cached_contiguous_bars_accepts_partial_long_training_window() -> None:
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    fetcher = Mock()
    timestamps = pd.date_range("2026-08-09 00:00", periods=24, freq="h")
    fetcher.get_perpetual_kline_data.return_value = _frame(
        {
            "date": timestamps,
            "open": [100.0 + index for index in range(24)],
            "high": [101.0 + index for index in range(24)],
            "low": [99.0 + index for index in range(24)],
            "close": [100.5 + index for index in range(24)],
            "volume": [10.0 + index for index in range(24)],
            "execution_open": [100.0 + index for index in range(24)],
            "execution_high": [101.0 + index for index in range(24)],
            "execution_low": [99.0 + index for index in range(24)],
            "execution_close": [100.5 + index for index in range(24)],
            "mark_open": [100.0 + index for index in range(24)],
            "mark_high": [101.0 + index for index in range(24)],
            "mark_low": [99.0 + index for index in range(24)],
            "mark_close": [100.5 + index for index in range(24)],
        },
        source="okx_ccxt",
    )
    service = CryptoMarketDataService(
        db_manager=db,
        fetcher=fetcher,
        now_provider=lambda: datetime(2026, 8, 10, 0, 10, tzinfo=timezone.utc),
    )
    instrument = {"type": "perpetual", "venue": "okx", "margin_mode": "isolated"}

    core = service.get_bars("BTC", period="hourly", days=1, instrument=instrument)
    cached = service.get_cached_contiguous_bars(
        "BTC",
        period="hourly",
        days=2,
        instrument=instrument,
    )

    assert len(core) == 24
    assert len(cached) == 24
    assert cached.attrs["requested_window_complete"] is False
    assert fetcher.get_perpetual_kline_data.call_count == 1
    DatabaseManager.reset_instance()


def test_cache_excludes_current_partial_bar() -> None:
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    fetcher = Mock()
    fetcher.get_kline_data.return_value = _frame(
        {
            "date": ["2026-08-06 11:00", "2026-08-06 12:00"],
            "open": [100.0, 101.0],
            "high": [101.0, 102.0],
            "low": [99.0, 100.0],
            "close": [100.5, 101.5],
            "volume": [10.0, 11.0],
        },
        source="okx",
    )
    service = CryptoMarketDataService(
        db_manager=db,
        fetcher=fetcher,
        now_provider=lambda: datetime(2026, 8, 6, 12, 30, tzinfo=timezone.utc),
    )

    bars = service.get_bars("BTC", period="hourly", days=1)

    assert list(bars["date"]) == ["2026-08-06 11:00"]
    assert len(db.get_crypto_ohlcv_bars(
        code="BTCUSDT", venue="okx", instrument_type="spot", price_type="trade", period="hourly",
        start_at=datetime(2026, 8, 6, 11), end_at=datetime(2026, 8, 6, 12),
    )) == 1
    DatabaseManager.reset_instance()


def test_perpetual_cache_preserves_mark_and_funding_fields() -> None:
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    fetcher = Mock()
    fetcher.get_perpetual_kline_data.return_value = _frame(
        {
            "date": ["2026-08-06 11:00"],
            "open": [100.0], "high": [102.0], "low": [99.0], "close": [101.0], "volume": [10.0],
            "execution_open": [100.0], "execution_high": [102.0],
            "execution_low": [99.0], "execution_close": [101.0],
            "mark_open": [100.1], "mark_high": [101.9], "mark_low": [99.2], "mark_close": [100.8],
            "funding_rates": [(0.0001,)], "funding_complete": [True],
        },
        source="okx_ccxt", venue="okx", instrument_type="perpetual", price_type="trade_and_mark",
    )
    service = CryptoMarketDataService(
        db_manager=db,
        fetcher=fetcher,
        now_provider=lambda: datetime(2026, 8, 6, 12, 30, tzinfo=timezone.utc),
    )

    bars = service.get_bars(
        "BTC", period="hourly", days=1,
        instrument={"type": "perpetual", "venue": "okx", "margin_mode": "isolated"},
    )

    assert float(bars.iloc[0]["mark_close"]) == 100.8
    assert list(bars.iloc[0]["funding_rates"]) == [0.0001]
    assert bool(bars.iloc[0]["funding_complete"]) is True
    assert bars.attrs["instrument_type"] == "perpetual"
    assert fetcher.get_perpetual_kline_data.call_count == 1
    DatabaseManager.reset_instance()


def test_perpetual_history_backfill_is_resumable_and_exports_training_csv(tmp_path) -> None:
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    fetcher = Mock()

    def range_frame(_code, *, start_at, end_at, **_kwargs):
        timestamps = []
        cursor = start_at
        while cursor <= end_at:
            timestamps.append(cursor)
            cursor += timedelta(hours=1)
        base = list(range(len(timestamps)))
        return _frame(
            {
                "date": [value.strftime("%Y-%m-%d %H:%M") for value in timestamps],
                "open": [100.0 + value for value in base],
                "high": [101.0 + value for value in base],
                "low": [99.0 + value for value in base],
                "close": [100.5 + value for value in base],
                "volume": [10.0 + value for value in base],
                "execution_open": [100.0 + value for value in base],
                "execution_high": [101.0 + value for value in base],
                "execution_low": [99.0 + value for value in base],
                "execution_close": [100.5 + value for value in base],
                "mark_open": [100.1 + value for value in base],
                "mark_high": [100.9 + value for value in base],
                "mark_low": [99.1 + value for value in base],
                "mark_close": [100.4 + value for value in base],
                "funding_rates": [() for _value in base],
                "funding_complete": [False for _value in base],
            },
            source="okx_ccxt",
            venue="okx",
            instrument_type="perpetual",
            price_type="trade_and_mark",
            funding_complete=False,
        )

    fetcher.get_perpetual_kline_range.side_effect = range_frame
    service = CryptoMarketDataService(
        db_manager=db,
        fetcher=fetcher,
        now_provider=lambda: datetime(2020, 2, 4, 0, 30, tzinfo=timezone.utc),
    )
    start_at = datetime(2020, 2, 1, tzinfo=timezone.utc)
    end_at = datetime(2020, 2, 2, 23, tzinfo=timezone.utc)

    first = service.backfill_perpetual_history(
        start_at=start_at,
        end_at=end_at,
        chunk_days=1,
    )
    second = service.backfill_perpetual_history(
        start_at=start_at,
        end_at=end_at,
        chunk_days=1,
    )
    with db._engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE crypto_ohlcv_bars SET mark_close = NULL "
                "WHERE open_time = '2020-02-01 00:00:00.000000'"
            )
        )
    repaired = service.backfill_perpetual_history(
        start_at=start_at,
        end_at=end_at,
        chunk_days=1,
    )
    exported = service.export_history_csv(
        tmp_path / "btc_training.csv",
        code="BTC",
        start_at=start_at,
        end_at=end_at,
        period="hourly",
    )

    assert first["expected_bars"] == 48
    assert first["actual_bars"] == 48
    assert first["missing_bars"] == 0
    assert first["fetched_chunks"] == 2
    assert first["funding_complete_bars"] == 0
    assert second["fetched_chunks"] == 0
    assert second["skipped_chunks"] == 2
    assert repaired["fetched_chunks"] == 1
    assert repaired["skipped_chunks"] == 1
    assert repaired["mark_missing_bars"] == 0
    assert fetcher.get_perpetual_kline_range.call_count == 3
    exported_frame = pd.read_csv(exported)
    assert len(exported_frame) == 48
    assert exported_frame["funding_complete"].eq(False).all()
    assert exported_frame["mark_close"].notna().all()
    DatabaseManager.reset_instance()


def test_history_api_keeps_non_cached_crypto_periods_on_existing_fetcher() -> None:
    fetcher = Mock()
    fetcher.name = "CryptoFetcher"
    fetcher.get_kline_data.return_value = _frame(
        {
            "date": ["2026-08-03 00:00"],
            "open": [100.0], "high": [102.0], "low": [99.0], "close": [101.0], "volume": [10.0],
        }
    )
    manager = Mock()
    manager.get_stock_name.return_value = "Bitcoin"

    with patch("data_provider.crypto_fetcher.CryptoFetcher", return_value=fetcher), patch(
        "data_provider.base.DataFetcherManager", return_value=manager
    ):
        response = StockService().get_history_data("BTC", period="four_hour", days=1)

    assert response["data"][0]["close"] == 101.0
    fetcher.get_kline_data.assert_called_once_with("BTC", period="four_hour", days=1)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("sqlite_upsert", [False, True])
def test_backfill_preserves_funding_on_overlap_and_refreshes_prices(tmp_path, force, sqlite_upsert):
    DatabaseManager.reset_instance()
    db = DatabaseManager(db_url="sqlite:///:memory:")
    db._is_sqlite_engine = sqlite_upsert
    fetcher = Mock()
    service = CryptoMarketDataService(
        db_manager=db, fetcher=fetcher,
        now_provider=lambda: datetime(2026, 8, 7, tzinfo=timezone.utc),
    )
    identity = service._identity("BTC", {"type": "perpetual", "venue": "okx"})
    dates = pd.date_range("2026-08-06", periods=4, freq="h")
    frame = _frame({
        "date": dates, "open": 100., "high": 102., "low": 99., "close": 101., "volume": 10.,
        "execution_open": 100., "execution_high": 102., "execution_low": 99., "execution_close": 101.,
        "mark_open": 100., "mark_high": 102., "mark_low": 99., "mark_close": 101.,
        "funding_rates": [(0.0001,), (), (0.0002,), ()],
        "funding_complete": [True, True, False, False],
    }, source="okx_ccxt")
    now = datetime(2026, 8, 7)
    service._persist(service._closed_dataframe(frame.iloc[:3], period="hourly", fetched_at=now),
                     identity=identity, period="hourly", fetched_at=now)
    fresh = frame.copy()
    fresh["funding_rates"] = [()] * 4
    fresh["funding_complete"] = False
    fresh["close"] = 101.5
    fetcher.get_perpetual_kline_range.return_value = fresh
    start, end = dates[0].to_pydatetime(), dates[-1].to_pydatetime()
    try:
        service.backfill_perpetual_history(start_at=start, end_at=end, force=force)
        exported = service.export_history_csv(tmp_path / "bars.csv", code="BTC", start_at=start, end_at=end, period="hourly")
        result = pd.read_csv(exported)
        assert result.funding_rates.map(json.loads).tolist() == [[0.0001], [], [0.0002], []]
        assert result.funding_complete.tolist() == [True, True, False, False]
        assert result.close.tolist() == [101.5] * 4
        rows = db.get_crypto_ohlcv_bars(**identity, period="hourly", start_at=start, end_at=end)
        persisted = [{c.name: getattr(row, c.name) for c in row.__table__.columns if c.name != "id"} for row in rows]
        with db.get_session() as session:
            stored_hash = session.execute(text("SELECT content_hash FROM crypto_market_sync_state")).scalar()
        assert stored_hash == service._content_hash(persisted)
        # A genuine funding refresh can still correct an event or confirm an empty hour.
        fresh["funding_rates"] = [(0.0003,), (), (), (0.0004,)]
        fresh["funding_complete"] = True
        service._persist(service._closed_dataframe(fresh, period="hourly", fetched_at=now),
                         identity=identity, period="hourly", fetched_at=now)
        rows = db.get_crypto_ohlcv_bars(**identity, period="hourly", start_at=start, end_at=end)
        assert [json.loads(row.funding_rates) for row in rows] == [[0.0003], [], [], [0.0004]]
        assert all(row.funding_complete for row in rows)
    finally:
        DatabaseManager.reset_instance()
