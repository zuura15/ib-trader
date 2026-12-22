"""Previous-close fallback from daily bars (2026-12-22).

Held GOOG / NVDA / AMZN streamed bid/ask/last all day with no close tick,
so the watchlist showed no change for them. ``get_ticker`` now falls back
to the previous session's close from IB daily bars, fetched once per
con_id per session date.
"""
from __future__ import annotations

import asyncio
import math
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ib_trader.ib import insync_client as ic
from ib_trader.ib.insync_client import InsyncClient, _prev_close_from_daily_bars


def _bar(d, close):
    return SimpleNamespace(date=d, close=close)


class TestPrevCloseFromDailyBars:
    def test_skips_todays_partial_bar(self):
        bars = [_bar(date(2026, 12, 18), 280.0), _bar(date(2026, 12, 21), 285.87),
                _bar(date(2026, 12, 22), 284.9)]
        assert _prev_close_from_daily_bars(bars, date(2026, 12, 22)) == 285.87

    def test_premarket_uses_last_bar(self):
        bars = [_bar(date(2026, 12, 18), 280.0), _bar(date(2026, 12, 21), 285.87)]
        assert _prev_close_from_daily_bars(bars, date(2026, 12, 22)) == 285.87

    def test_accepts_datetime_bar_dates(self):
        bars = [_bar(datetime(2026, 12, 21, 16, 0), 141.44)]
        assert _prev_close_from_daily_bars(bars, date(2026, 12, 22)) == 141.44

    @pytest.mark.parametrize("bad", [None, math.nan, 0.0, -1.0])
    def test_unusable_close_is_none(self, bad):
        assert _prev_close_from_daily_bars([_bar(date(2026, 12, 21), bad)], date(2026, 12, 22)) is None

    def test_no_earlier_bar_is_none(self):
        assert _prev_close_from_daily_bars([_bar(date(2026, 12, 22), 1.0)], date(2026, 12, 22)) is None
        assert _prev_close_from_daily_bars([], date(2026, 12, 22)) is None


def _client(bars) -> tuple[InsyncClient, MagicMock]:
    client = InsyncClient(host="127.0.0.1", port=4002, client_id=9999, account_id="DU0")
    fake_ib = MagicMock()
    fake_ib.reqHistoricalDataAsync = AsyncMock(return_value=bars)
    client._InsyncClient__ib = fake_ib
    client._throttle = AsyncMock()
    return client, fake_ib


def _streaming_entry(client: InsyncClient, con_id: int, sec_type: str, close=math.nan):
    ticker = SimpleNamespace(
        bid=284.8, ask=284.9, last=284.85, open=math.nan, high=math.nan, low=math.nan,
        close=close, prevClose=math.nan, volume=1000.0, avVolume=math.nan,
        high52week=math.nan, low52week=math.nan, time=None,
    )
    contract = SimpleNamespace(conId=con_id, symbol="GOOG", secType=sec_type)
    client._streaming[con_id] = {"ticker": ticker, "contract": contract, "refs": 1, "enriched": True}
    return ticker


async def test_missing_close_filled_from_daily_bars_once():
    today = datetime.now(ic._US_EQUITY_TZ).date()
    yesterday = date.fromordinal(today.toordinal() - 1)
    client, fake_ib = _client([_bar(yesterday, 285.87), _bar(today, 284.9)])
    _streaming_entry(client, 1, "STK")

    assert client.get_ticker(1)["close"] is None  # lookup starts in the background
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert client.get_ticker(1)["close"] == 285.87
    # Survives a resubscribe (entry replaced) without another IB call.
    _streaming_entry(client, 1, "STK")
    assert client.get_ticker(1)["close"] == 285.87
    assert fake_ib.reqHistoricalDataAsync.await_count == 1


async def test_failed_lookup_not_retried_within_window():
    client, fake_ib = _client(None)
    fake_ib.reqHistoricalDataAsync.side_effect = RuntimeError("no data")
    _streaming_entry(client, 2, "STK")
    assert client.get_ticker(2)["close"] is None
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert client.get_ticker(2)["close"] is None
    await asyncio.sleep(0)
    assert fake_ib.reqHistoricalDataAsync.await_count == 1


async def test_live_close_tick_wins_and_futures_skip_fallback():
    client, fake_ib = _client([])
    _streaming_entry(client, 3, "STK", close=722.49)
    assert client.get_ticker(3)["close"] == 722.49
    _streaming_entry(client, 4, "FUT")
    assert client.get_ticker(4)["close"] is None
    await asyncio.sleep(0)
    assert fake_ib.reqHistoricalDataAsync.await_count == 0
