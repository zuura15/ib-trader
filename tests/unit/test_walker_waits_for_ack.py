"""Regression: the SMART_MARKET walker and amend_order wait for IB's ack.

Incident 2026-11-29: every FUT order draws IB warning 2109 ("outsideRth
ignored"), which ib_async records as status ``ValidationError`` with
permId 0. When IB was slow to acknowledge, the walker treated that as a
live order and sent ~50 amends in 12 s, walking an MNQZ6 sell 7 points
below the quote. The order sat 73 s before filling at the walked price.
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ib_async import Contract, Order, OrderStatus, Trade

from ib_trader.engine.order import _walk_limit_aggressive
from ib_trader.ib.insync_client import InsyncClient, _order_acknowledged

MNQ_TICK = Decimal("0.25")


def _ctx(statuses: list[str], bid: Decimal, ask: Decimal, fill_after: int):
    """Stub ctx: status sequence per poll (last repeats); fill after N polls."""
    calls = {"n": 0}

    async def _get_order_status(_oid):
        i = calls["n"]
        calls["n"] += 1
        st = statuses[min(i, len(statuses) - 1)]
        filled = Decimal("1") if i >= fill_after else Decimal("0")
        return {"qty_filled": filled, "status": st}

    async def _snap(_cid):
        return {"bid": bid, "ask": ask, "last": bid}

    amend = AsyncMock(return_value=None)
    ctx = SimpleNamespace(
        ib=SimpleNamespace(get_order_status=_get_order_status,
                           get_market_snapshot=_snap, amend_order=amend),
        tracker=SimpleNamespace(get=lambda _: None),
        redis=None,
    )
    return ctx, amend


@pytest.mark.asyncio
@pytest.mark.parametrize("unacked", ["ValidationError", "PendingSubmit", "ApiPending"])
async def test_walker_holds_until_ack_then_resumes_from_trigger(unacked):
    trigger = Decimal("27047.00")
    ctx, amend = _ctx(
        [unacked] * 30 + ["Submitted"],
        bid=Decimal("27047.00"), ask=Decimal("27047.25"), fill_after=40,
    )
    await _walk_limit_aggressive(
        ctx, con_id=1, ib_order_id="1", symbol="MNQZ6", side="SELL",
        trigger_price=trigger, interval_seconds=0.001,
        total_duration_seconds=None, floor_price=None,
        target_qty=Decimal("1"), tick_size=MNQ_TICK,
    )
    prices = [c.args[1] for c in amend.call_args_list]
    assert prices, "walker should amend once IB acks"
    # No blind walking while unacked: first amend is one tick off the trigger.
    assert prices[0] == trigger - MNQ_TICK


@pytest.mark.asyncio
async def test_walker_never_amends_an_order_ib_never_acks():
    ctx, amend = _ctx(["ValidationError"], bid=Decimal("27047.00"),
                      ask=Decimal("27047.25"), fill_after=25)
    await _walk_limit_aggressive(
        ctx, con_id=1, ib_order_id="1", symbol="MNQZ6", side="SELL",
        trigger_price=Decimal("27047.00"), interval_seconds=0.001,
        total_duration_seconds=None, floor_price=None,
        target_qty=Decimal("1"), tick_size=MNQ_TICK,
    )
    amend.assert_not_called()


def _trade(status: str, perm_id: int) -> Trade:
    contract = Contract(symbol="MNQ", secType="FUT", exchange="CME", currency="USD")
    return Trade(
        contract=contract,
        order=Order(orderId=196507, permId=perm_id, orderType="LMT", lmtPrice=27047.0),
        orderStatus=OrderStatus(orderId=196507, status=status, permId=perm_id),
        fills=[], log=[],
    )


@pytest.mark.parametrize("status,perm_id,expected", [
    ("ValidationError", 0, False),
    ("ValidationError", 1186240231, False),
    ("PendingSubmit", 1186240231, False),
    ("", 0, False),
    ("PreSubmitted", 1186240231, True),
    ("Submitted", 1186240231, True),
    ("Filled", 1186240231, True),
])
def test_order_acknowledged(status, perm_id, expected):
    assert _order_acknowledged(_trade(status, perm_id)) is expected


@pytest.mark.asyncio
async def test_amend_order_skips_validation_error_order(monkeypatch):
    client = InsyncClient(host="127.0.0.1", port=4002, client_id=9999,
                          account_id="DU0", min_call_interval_ms=0)
    trade = _trade("ValidationError", 0)
    client._InsyncClient__active_trades["196507"] = trade
    ib = MagicMock()
    client._InsyncClient__ib = ib

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr("ib_trader.ib.insync_client.asyncio.sleep", _no_sleep)
    await client.amend_order("196507", Decimal("27046.75"))
    ib.placeOrder.assert_not_called()
    assert trade.order.lmtPrice == 27047.0


# ---------------------------------------------------------------------------
# Console notice when IB is slow to accept (2026-12-02 #10638, 87 s)
# ---------------------------------------------------------------------------

def _with_router(ctx, notice_after):
    msgs: list[tuple[str, str]] = []
    ctx.router = SimpleNamespace(
        emit=lambda text, **kw: msgs.append((kw.get("event"), text)))
    ctx.settings = {"order_ack_notice_seconds": notice_after}
    return msgs


@pytest.mark.asyncio
async def test_slow_ack_tells_operator_then_confirms_acceptance():
    ctx, _ = _ctx(["PendingSubmit"] * 20 + ["Submitted"],
                  bid=Decimal("51162"), ask=Decimal("51164"), fill_after=25)
    msgs = _with_router(ctx, notice_after=0)
    await _walk_limit_aggressive(
        ctx, con_id=1, ib_order_id="1", symbol="MYMZ6", side="SELL",
        trigger_price=Decimal("51163"), interval_seconds=0.001,
        total_duration_seconds=None, floor_price=None,
        target_qty=Decimal("1"), tick_size=Decimal("1"),
    )
    events = [e for e, _ in msgs]
    # One notice (the repeat interval is 15 s), then one acceptance line.
    assert events == ["ORDER_ACK_SLOW", "ORDER_ACK_RECEIVED"]
    assert "waiting on IB" in msgs[0][1]
    assert "PendingSubmit" in msgs[0][1]


@pytest.mark.asyncio
async def test_normal_ack_is_silent():
    ctx, _ = _ctx(["ValidationError", "Submitted"],
                  bid=Decimal("51162"), ask=Decimal("51164"), fill_after=10)
    msgs = _with_router(ctx, notice_after=5)
    await _walk_limit_aggressive(
        ctx, con_id=1, ib_order_id="1", symbol="MYMZ6", side="SELL",
        trigger_price=Decimal("51163"), interval_seconds=0.001,
        total_duration_seconds=None, floor_price=None,
        target_qty=Decimal("1"), tick_size=Decimal("1"),
    )
    assert msgs == []
