"""IB per-position P&L (reqPnLSingle) on positions: options + futures (2026-12-22)."""
from __future__ import annotations

import math
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ib_trader.engine.position_pnl import (
    normalize_avg_cost, sync_pnl_subscriptions, with_ib_pnl,
)
from ib_trader.ib.insync_client import InsyncClient, _ib_pnl_value

UNSET = 1.7976931348623157e308


class TestNormalizeAvgCost:
    @pytest.mark.parametrize("sec_type", ["FUT", "OPT", "FOP"])
    def test_divides_by_multiplier(self, sec_type):
        assert normalize_avg_cost(Decimal("3385.9468"), sec_type, "100") == Decimal("33.859468")

    def test_stock_unchanged(self):
        assert normalize_avg_cost(Decimal("139.73"), "STK", "100") == Decimal("139.73")

    @pytest.mark.parametrize("mult", [None, "", "0", "abc"])
    def test_bad_multiplier_keeps_raw(self, mult):
        assert normalize_avg_cost(Decimal("3385"), "OPT", mult) == Decimal("3385")


def _pos(**kw):
    base = {"con_id": 1, "symbol": "NVDA", "sec_type": "OPT", "quantity": "4.0",
            "multiplier": "100", "market_price": None, "account_id": "A"}
    base.update(kw)
    return base


def _pnl(daily="-1306.30", unrl="-851.36", rlzd=None, value="12692.43"):
    d = lambda v: None if v is None else Decimal(v)  # noqa: E731
    return {"daily_pnl": d(daily), "unrealized_pnl": d(unrl),
            "realized_pnl": d(rlzd), "value": d(value)}


class TestWithIbPnl:
    def test_option_gets_pnl_and_price_from_value(self):
        [row] = with_ib_pnl([_pos()], lambda cid: _pnl())
        assert row["daily_pnl"] == "-1306.30"
        assert row["unrealized_pnl"] == "-851.36"
        assert row["realized_pnl"] == "0"          # IB unset sentinel -> no closes
        assert row["total_pnl"] == "-851.36"
        assert row["market_price"] == "31.7311"    # 12692.43 / (4 * 100)

    def test_future_total_is_unrealized_plus_realized(self):
        pos = _pos(sec_type="FUT", quantity="2.0", multiplier="2", market_price="27890")
        [row] = with_ib_pnl([pos], lambda cid: _pnl(daily="-1498.44", unrl="110.28",
                                                    rlzd="-1608.72", value="111529.94"))
        assert row["total_pnl"] == "-1498.44"
        assert row["market_price"] == "27890"      # streaming price is kept

    def test_option_with_streaming_price_keeps_it(self):
        [row] = with_ib_pnl([_pos(market_price="32.10")], lambda cid: _pnl())
        assert row["market_price"] == "32.10"

    def test_short_option_price_positive(self):
        [row] = with_ib_pnl([_pos(quantity="-2")], lambda cid: _pnl(value="-500"))
        assert row["market_price"] == "2.5000"

    def test_no_feed_leaves_row_untouched(self):
        pos = _pos()
        [row] = with_ib_pnl([pos], lambda cid: None)
        assert row is pos and "daily_pnl" not in row

    def test_unreported_values_stay_none(self):
        [row] = with_ib_pnl([_pos()], lambda cid: _pnl(daily=None, unrl=None, value=None))
        assert row["daily_pnl"] is None and row["unrealized_pnl"] is None
        assert row["realized_pnl"] is None and row["total_pnl"] is None
        assert row["market_price"] is None

    def test_does_not_mutate_cache(self):
        pos = _pos()
        with_ib_pnl([pos], lambda cid: _pnl())
        assert "daily_pnl" not in pos and pos["market_price"] is None


class TestSyncSubscriptions:
    async def test_subscribes_held_and_cancels_gone(self):
        ib = SimpleNamespace(subscribe_pnl_single=AsyncMock(), unsubscribe_pnl_single=AsyncMock())
        prev = [_pos(con_id=1), _pos(con_id=2)]
        cur = [_pos(con_id=1), _pos(con_id=3)]
        await sync_pnl_subscriptions(ib, prev, cur)
        assert {c.args for c in ib.subscribe_pnl_single.await_args_list} == {("A", 1), ("A", 3)}
        ib.unsubscribe_pnl_single.assert_awaited_once_with(2)

    async def test_one_failure_does_not_stop_others(self):
        ib = SimpleNamespace(
            subscribe_pnl_single=AsyncMock(side_effect=[RuntimeError("boom"), None]),
            unsubscribe_pnl_single=AsyncMock(),
        )
        await sync_pnl_subscriptions(ib, [], [_pos(con_id=1), _pos(con_id=2)])
        assert ib.subscribe_pnl_single.await_count == 2


class TestIbPnlValue:
    @pytest.mark.parametrize("raw", [None, math.nan, UNSET, -UNSET, "x"])
    def test_unset_values_are_none(self, raw):
        assert _ib_pnl_value(raw) is None

    def test_rounds_to_cents(self):
        assert _ib_pnl_value(-851.3570852539069) == Decimal("-851.36")


def _client():
    client = InsyncClient(host="127.0.0.1", port=4002, client_id=9999, account_id="DU0")
    fake_ib = MagicMock()
    fake_ib.wrapper.pnlSingleKey2ReqId = {}
    client._InsyncClient__ib = fake_ib
    client._throttle = AsyncMock()
    return client, fake_ib


class TestInsyncPnlSingle:
    async def test_subscribe_is_idempotent_and_readable(self):
        client, fake_ib = _client()
        fake_ib.reqPnLSingle.return_value = SimpleNamespace(
            dailyPnL=559.69, unrealizedPnL=706.35, realizedPnL=UNSET, value=10170.93)
        await client.subscribe_pnl_single("DU0", 847163464)
        await client.subscribe_pnl_single("DU0", 847163464)
        fake_ib.reqPnLSingle.assert_called_once_with("DU0", "", 847163464)
        assert client.get_pnl_single(847163464) == {
            "daily_pnl": Decimal("559.69"), "unrealized_pnl": Decimal("706.35"),
            "realized_pnl": None, "value": Decimal("10170.93"),
        }

    async def test_unsubscribe_cancels(self):
        client, fake_ib = _client()
        fake_ib.reqPnLSingle.return_value = SimpleNamespace()
        await client.subscribe_pnl_single("DU0", 5)
        await client.unsubscribe_pnl_single(5)
        fake_ib.cancelPnLSingle.assert_called_once_with("DU0", "", 5)
        assert client.get_pnl_single(5) is None
        await client.unsubscribe_pnl_single(5)  # no-op when absent
        assert fake_ib.cancelPnLSingle.call_count == 1

    async def test_resubscribe_drops_stale_ib_async_request(self):
        client, fake_ib = _client()
        fake_ib.wrapper.pnlSingleKey2ReqId = {("DU0", "", 5): 42}
        fake_ib.reqPnLSingle.return_value = SimpleNamespace()
        await client.subscribe_pnl_single("DU0", 5)
        fake_ib.cancelPnLSingle.assert_called_once_with("DU0", "", 5)
        fake_ib.reqPnLSingle.assert_called_once_with("DU0", "", 5)

    async def test_skips_missing_account(self):
        client, fake_ib = _client()
        await client.subscribe_pnl_single("", 5)
        fake_ib.reqPnLSingle.assert_not_called()

    def test_disconnect_drops_subscriptions(self):
        client, _ = _client()
        client._pnl_single[5] = ("DU0", SimpleNamespace())
        client._expected_disconnect = True
        client._on_disconnected()
        assert client.get_pnl_single(5) is None
