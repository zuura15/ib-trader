"""LIFO basis carried forward through our own fills (2026-11-30 #10421)."""
from __future__ import annotations

import time
from decimal import Decimal as D
from types import SimpleNamespace

from ib_trader.data.models import LegType
from ib_trader.engine.lifo_pnl import LifoResult, Lot, lifo_basis_current
from ib_trader.engine.order import (
    _OrderContext, _carry_lifo_basis, _emit_console_close_pnl,
)


def _octx(side, qty, *, pre_qty, pre_lots, key="MGCG7"):
    return _OrderContext(
        trade_id="00000000-0000-0000-0000-000000000001", trade_serial=1,
        symbol="MGCG7", side=side, order_type="SMART_MARKET",
        qty_requested=D(str(qty)), leg_type=LegType.ENTRY, correlation_id="c",
        security_type="FUT", multiplier=D("10"),
        pre_position_qty=pre_qty, pre_position_avg_cost=D("3629.08"),
        pre_position_lifo_lots=pre_lots, lifo_key=key,
    )


def test_carry_rolls_lots_through_fill_and_passes_qty_check():
    ctx = SimpleNamespace(lifo_basis={})
    octx = _octx("SELL", 2, pre_qty=D("-2"),
                 pre_lots=[Lot(D("-2"), D("3629.08"))])
    _carry_lifo_basis(ctx, octx, D("2"), D("3644.3"), D("0"))
    res = ctx.lifo_basis["MGCG7"]
    assert res.carried and res.lots == [Lot(D("-2"), D("3629.08")),
                                        Lot(D("-2"), D("3644.3"))]
    # IB's new average cost is unknown to the carried basis: qty + age only.
    assert lifo_basis_current(res, D("-4"), D("3636.69"), time.monotonic(), 180)
    assert not lifo_basis_current(res, D("-3"), D("3636.69"), time.monotonic(), 180)
    assert not lifo_basis_current(res, D("-4"), D("3636.69"),
                                  time.monotonic() + 181, 180)
    # Order context's snapshot is untouched.
    assert octx.pre_position_lifo_lots == [Lot(D("-2"), D("3629.08"))]


async def test_sell_then_quick_buy_closes_newest_lot():
    """The #10420/#10421 sequence: sell 2 then buy 1 three seconds later."""
    ctx = SimpleNamespace(lifo_basis={})
    sell = _octx("SELL", 2, pre_qty=D("-2"), pre_lots=[Lot(D("-2"), D("3629.08"))])
    _carry_lifo_basis(ctx, sell, D("2"), D("3644.3"), D("0"))

    res = ctx.lifo_basis["MGCG7"]
    assert lifo_basis_current(res, D("-4"), D("3634.154"), time.monotonic(), 180)
    captured = []
    ctx.router = SimpleNamespace(emit=lambda msg, **_: captured.append(msg))
    ctx.redis = None
    buy = _octx("BUY", 1, pre_qty=D("-4"),
                pre_lots=[Lot(lot.qty, lot.cost) for lot in res.lots])
    buy.pre_position_avg_cost = D("3634.154")
    await _emit_console_close_pnl(ctx, buy, D("1"), D("3643.8"), D("0"))
    assert captured == ["  P&L (closed 1 MGCG7): +$5.00"]


def test_carry_without_trusted_lots_drops_old_basis():
    stale = LifoResult(method="lifo", lots=[Lot(D("-2"), D("1"))],
                       computed_at=time.monotonic(), carried=True)
    ctx = SimpleNamespace(lifo_basis={"MGCG7": stale})
    octx = _octx("SELL", 1, pre_qty=D("-2"), pre_lots=None)
    _carry_lifo_basis(ctx, octx, D("1"), D("3644.3"), D("0"))
    assert "MGCG7" not in ctx.lifo_basis


def test_carry_skips_non_futures_and_zero_fills():
    ctx = SimpleNamespace(lifo_basis={})
    _carry_lifo_basis(ctx, _octx("BUY", 1, pre_qty=D("1"),
                                 pre_lots=[Lot(D("1"), D("5"))], key=None),
                      D("1"), D("6"), D("0"))
    _carry_lifo_basis(ctx, _octx("BUY", 1, pre_qty=D("1"),
                                 pre_lots=[Lot(D("1"), D("5"))]),
                      D("0"), D("6"), D("0"))
    assert ctx.lifo_basis == {}


def test_carry_full_close_leaves_flat_basis():
    ctx = SimpleNamespace(lifo_basis={})
    octx = _octx("BUY", 2, pre_qty=D("-2"), pre_lots=[Lot(D("-2"), D("100"))])
    _carry_lifo_basis(ctx, octx, D("2"), D("99"), D("0"))
    assert ctx.lifo_basis["MGCG7"].lots == []
