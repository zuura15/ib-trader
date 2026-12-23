"""LIFO futures P&L (GH #101): lot matching, seed back-solve, rollup."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from ib_trader.engine.lifo_pnl import Lot, compute_lifo, realize_lifo
from ib_trader.engine.pnl_rollup import compute_pnl_rollup
from ib_trader.engine.internal_api import with_lifo_cost

T0 = datetime(2026, 10, 16, 16, 0, tzinfo=timezone.utc)
NOW = T0 + timedelta(hours=2)


def _ex(i, side, qty, price, *, comm="0", realized=None, sym="NQZ6", mult="20"):
    return {
        "local_symbol": sym, "sec_type": "FUT", "side": side,
        "shares": D(str(qty)), "price": D(str(price)),
        "commission": D(comm), "multiplier": mult,
        "realized_pnl": None if realized is None else D(str(realized)),
        "exec_id": f"e{i:03d}", "exec_time": T0 + timedelta(minutes=i),
    }


def _pos(qty, avg, sym="NQZ6", mult="20"):
    return {sym: {"quantity": str(qty), "avg_cost": str(avg), "multiplier": mult}}


# ---------------------------------------------------------------------------
# realize_lifo
# ---------------------------------------------------------------------------

def test_partial_sale_matches_newest_lot():
    lots = [Lot(D("1"), D("100")), Lot(D("1"), D("110"))]
    pnl = realize_lifo(lots, D("-1"), D("112"), D("0"), D("20"))
    assert pnl == D("40")                       # (112 - 110) x 20
    assert lots == [Lot(D("1"), D("100"))]      # old core keeps its cost


def test_flip_closes_then_opens_opposite_lot():
    lots = [Lot(D("2"), D("100"))]
    pnl = realize_lifo(lots, D("-3"), D("105"), D("0"), D("20"))
    assert pnl == D("200")
    assert lots == [Lot(D("-1"), D("105"))]


def test_pure_open_returns_none_and_folds_commission():
    lots: list[Lot] = []
    assert realize_lifo(lots, D("2"), D("100"), D("4"), D("20")) is None
    assert lots == [Lot(D("2"), D("100.1"))]    # 4 / (2 x 20) per point


def test_short_lot_realizes_positive_on_cover_lower():
    lots = [Lot(D("-1"), D("100"))]
    assert realize_lifo(lots, D("1"), D("98"), D("0"), D("20")) == D("40")
    assert lots == []


# ---------------------------------------------------------------------------
# compute_lifo
# ---------------------------------------------------------------------------

def test_intraday_add_and_trim_is_exact_lifo():
    """The discussion example: buy 100, add 110, sell 112."""
    execs = [_ex(1, "BOT", 1, 100), _ex(2, "BOT", 1, 110), _ex(3, "SLD", 1, 112)]
    res = compute_lifo(execs, _pos(1, 105))["NQZ6"]
    assert res.method == "lifo"
    assert res.realized_by_exec == {"e003": D("40")}
    assert res.open_qty == 1 and res.avg_cost == D("100")


def test_round_trip_total_matches_average_cost():
    """Realized + open is method-independent; with commissions too."""
    execs = [
        _ex(1, "BOT", 2, 100, comm="4"), _ex(2, "BOT", 1, 110, comm="2"),
        _ex(3, "SLD", 2, 112, comm="4"), _ex(4, "SLD", 1, 95, comm="2"),
    ]
    res = compute_lifo(execs, {})["NQZ6"]
    total = sum(res.realized_by_exec.values())
    # Cash: -(2x100 + 110) x 20 + (2x112 + 95) x 20 - 12 commissions
    assert total == D("180") - D("12")
    assert res.open_qty == 0


def test_seed_lot_back_solved_from_ib_avg_cost():
    """Held 2 @ 100 before the window; add 1 @ 110 → IB avg 103.333…;
    LIFO must recover the seed at 100 and sell the 110 add first."""
    ib_avg = (D("2") * 100 + 110) / 3
    execs = [_ex(1, "BOT", 1, 110), _ex(2, "SLD", 1, 113)]
    res = compute_lifo(execs, _pos(2, ib_avg))["NQZ6"]
    assert res.method == "lifo"
    assert res.realized_by_exec["e002"] == D("60")   # (113 - 110) x 20
    assert res.open_qty == 2
    assert abs(res.avg_cost - D("100")) < D("1e-9")


def test_seed_lot_back_solved_from_ib_realized_when_closed_out():
    """Held 1 @ 100 before the window, then sold flat: IB realized gives
    the seed cost even though no position is left to read avg from."""
    # IB avg before the sale = 105; IB realized = (108 - 105) x 2 x 20.
    execs = [_ex(1, "BOT", 1, 110), _ex(2, "SLD", 2, 108, realized="120")]
    res = compute_lifo(execs, {})["NQZ6"]
    assert res.method == "lifo"
    # LIFO: sell 110 lot at 108 (-40) + seed 100 at 108 (+160) = 120 total.
    assert res.realized_by_exec["e002"] == D("120")


def test_missing_ib_realized_falls_back_to_avg():
    execs = [_ex(1, "SLD", 1, 108)]   # seed long closed, report unpaired
    res = compute_lifo(execs, {})["NQZ6"]
    assert res.method == "avg" and res.reason == "ib_realized_missing"


def test_implausible_seed_falls_back_to_avg():
    execs = [_ex(1, "BOT", 1, 110)]
    res = compute_lifo(execs, _pos(2, "5000"))["NQZ6"]  # wrong-multiplier avg
    assert res.method == "avg" and res.reason == "seed_cost_implausible"


def test_unknown_multiplier_falls_back():
    execs = [_ex(1, "BOT", 1, 110, mult=None)]
    res = compute_lifo(execs, {})["NQZ6"]
    assert res.method == "avg" and res.reason == "unknown_multiplier"


def test_non_futures_ignored():
    ex = _ex(1, "BOT", 10, 100)
    ex["sec_type"] = "STK"
    assert compute_lifo([ex], {}) == {}


# ---------------------------------------------------------------------------
# Rollup + positions overlay
# ---------------------------------------------------------------------------

def test_rollup_uses_lifo_and_keeps_ib_figures():
    execs = [
        _ex(1, "BOT", 1, 100), _ex(2, "BOT", 1, 110),
        _ex(3, "SLD", 1, 112, realized="140"),   # IB avg: (112 - 105) x 20
    ]
    lifo = compute_lifo(execs, _pos(1, 105))
    out = compute_pnl_rollup(execs, NOW, session_start_hour=8, lifo=lifo)["NQZ6"]
    assert out["method"] == "lifo"
    assert out["pnl_24h"] == 40.0 and out["ib_pnl_24h"] == 140.0
    assert out["pnl_session"] == 40.0 and out["ib_pnl_session"] == 140.0


def test_rollup_without_lifo_is_ib_average_cost():
    execs = [_ex(1, "SLD", 1, 112, realized="140")]
    out = compute_pnl_rollup(execs, NOW, session_start_hour=8)["NQZ6"]
    assert out["method"] == "avg" and out["pnl_24h"] == 140.0


def _stamp(lifo, ib_avg, at=1000.0):
    """Stamp bases the way the engine sweep does."""
    for res in lifo.values():
        res.computed_at = at
        res.ib_avg_cost = D(str(ib_avg))
    return lifo


def test_positions_get_lifo_cost_only_when_basis_matches():
    execs = [_ex(1, "BOT", 1, 100), _ex(2, "BOT", 1, 110), _ex(3, "SLD", 1, 112)]
    lifo = _stamp(compute_lifo(execs, _pos(1, 105)), 105)
    pos = [{"sec_type": "FUT", "local_symbol": "NQZ6", "quantity": "1", "avg_cost": "105"}]
    assert with_lifo_cost(pos, lifo, now=1010.0)[0]["lifo_avg_cost"] == "100"
    assert "lifo_avg_cost" not in pos[0]            # cache not mutated
    stale = [{**pos[0], "quantity": "2"}]           # basis lags a new fill
    assert "lifo_avg_cost" not in with_lifo_cost(stale, lifo, now=1010.0)[0]


def test_positions_drop_lifo_cost_for_same_qty_new_position():
    # 2026-11-29: flat -> buy 2 at a new price. The basis still held the
    # earlier 2-lot position; qty matched, so the panel showed P&L off
    # the old lots. IB's average cost differs, so the basis is rejected.
    execs = [_ex(1, "BOT", 1, 100), _ex(2, "BOT", 1, 110), _ex(3, "SLD", 1, 112)]
    lifo = _stamp(compute_lifo(execs, _pos(1, 105)), 105)
    pos = [{"sec_type": "FUT", "local_symbol": "NQZ6", "quantity": "1", "avg_cost": "130"}]
    assert "lifo_avg_cost" not in with_lifo_cost(pos, lifo, now=1010.0)[0]


def test_positions_drop_lifo_cost_when_basis_is_old():
    execs = [_ex(1, "BOT", 1, 100), _ex(2, "BOT", 1, 110), _ex(3, "SLD", 1, 112)]
    lifo = _stamp(compute_lifo(execs, _pos(1, 105)), 105)
    pos = [{"sec_type": "FUT", "local_symbol": "NQZ6", "quantity": "1", "avg_cost": "105"}]
    assert "lifo_avg_cost" not in with_lifo_cost(
        pos, lifo, max_age_s=180, now=1000.0 + 181,
    )[0]


def test_lifo_basis_current_rules():
    from ib_trader.engine.lifo_pnl import LifoResult, Lot, lifo_basis_current

    res = LifoResult(method="lifo", lots=[Lot(qty=D("2"), cost=D("27077.5"))],
                     computed_at=0.0, ib_avg_cost=D("27078.055"))
    assert lifo_basis_current(res, D("2"), D("27078.055"), 10, 180)
    assert not lifo_basis_current(res, D("2"), D("27126.055"), 10, 180)
    assert not lifo_basis_current(res, D("1"), D("27078.055"), 10, 180)
    assert not lifo_basis_current(res, D("2"), D("27078.055"), 500, 180)
    unstamped = LifoResult(method="lifo", lots=res.lots)
    assert not lifo_basis_current(unstamped, D("2"), D("27078.055"), 10, 180)
    assert not lifo_basis_current(None, D("2"), D("1"), 10, 180)


# ---------------------------------------------------------------------------
# Console close readout
# ---------------------------------------------------------------------------

async def test_console_readout_uses_lifo_lots():
    from types import SimpleNamespace

    from ib_trader.data.models import LegType
    from ib_trader.engine.order import _OrderContext, _emit_console_close_pnl

    captured = []
    router = SimpleNamespace(emit=lambda msg, **_: captured.append(msg))
    ctx = SimpleNamespace(router=router, redis=None)
    order_ctx = _OrderContext(
        trade_id="00000000-0000-0000-0000-000000000001", trade_serial=1,
        symbol="NQZ6", side="SELL", order_type="MID",
        qty_requested=D("1"), leg_type=LegType.ENTRY, correlation_id="c",
        security_type="FUT", multiplier=D("20"),
        pre_position_qty=D("2"), pre_position_avg_cost=D("105"),
        pre_position_lifo_lots=[Lot(D("1"), D("100")), Lot(D("1"), D("110"))],
    )
    await _emit_console_close_pnl(ctx, order_ctx, D("1"), D("112"), D("0"))
    assert captured == ["  P&L (closed 1 NQZ6): +$40.00"]
    # Snapshot untouched — the lots belong to the order context.
    assert order_ctx.pre_position_lifo_lots[-1] == Lot(D("1"), D("110"))


# ---------------------------------------------------------------------------
# Pre-window lots rebuilt from the IB execution archive
# ---------------------------------------------------------------------------

def _hist(i, side, qty, price, *, comm="0", sym="GCZ6"):
    row = _ex(i, side, qty, price, comm=comm, sym=sym, mult="100")
    row["exec_time"] = T0 - timedelta(days=3) + timedelta(minutes=i)
    row["exec_id"] = f"txn:{i}"
    return row


# The 2026-11-08 GCZ6 case: three buys / two sells on Nov 5 leave 3 lots;
# nothing in the 24 h window. LIFO lots come purely from history.
_GC_HISTORY = [
    _hist(1, "BOT", 1, "4122.5"), _hist(2, "BOT", 1, "4123.9"),
    _hist(3, "SLD", 1, "4124.4"),                       # closes 4123.9
    _hist(4, "BOT", 1, "4101.7"), _hist(5, "SLD", 1, "4098.2"),  # closes 4101.7
    _hist(6, "BOT", 1, "4104.5"), _hist(7, "BOT", 1, "4110.0"),
]


def _ib_avg(fills):
    from ib_trader.engine.lifo_pnl import _fills_from_rows, _simulate_avg
    avg, _, _ = _simulate_avg(D("0"), D("0"), _fills_from_rows(fills)[0], D("100"))
    return avg


def test_history_rebuilds_lots_with_no_window_fills():
    pos = _pos(3, _ib_avg(_GC_HISTORY), sym="GCZ6", mult="100")
    res = compute_lifo([], pos, {"GCZ6": _GC_HISTORY})["GCZ6"]
    assert res.method == "lifo" and res.seed_source == "history"
    assert [lot.cost for lot in res.lots] == [D("4122.5"), D("4104.5"), D("4110.0")]
    # Selling one now matches the newest lot (4110.0), not IB's average.
    lots = [Lot(lot.qty, lot.cost) for lot in res.lots]
    assert realize_lifo(lots, D("-1"), D("4106.9"), D("0"), D("100")) == D("-310")


def test_history_with_unrecorded_fill_falls_back_to_one_lot():
    """A TWS fill the app never saw → quantities disagree → IB average."""
    pos = _pos(4, _ib_avg(_GC_HISTORY), sym="GCZ6", mult="100")
    res = compute_lifo([], pos, {"GCZ6": _GC_HISTORY})
    assert "GCZ6" not in res          # no window fills + no history → IB avg


def test_history_avg_mismatch_is_rejected():
    pos = _pos(3, "4000", sym="GCZ6", mult="100")    # IB disagrees on cost
    ex = _ex(10, "BOT", 1, "4100", sym="GCZ6", mult="100")
    res = compute_lifo([ex], {"GCZ6": {**pos["GCZ6"], "quantity": "4"}},
                       {"GCZ6": _GC_HISTORY})["GCZ6"]
    assert res.seed_source == "ib_avg"
    assert res.history_note == "history_no_flat_point"
    assert len(res.lots) == 2          # one seed lot + the window buy


def test_history_seed_under_window_fills():
    """History lots sit underneath fills from the 24 h window."""
    seed_avg = _ib_avg(_GC_HISTORY)
    window = [_ex(10, "BOT", 1, "4120", sym="GCZ6", mult="100")]
    ib_avg_now = (3 * seed_avg + D("4120")) / 4
    res = compute_lifo(
        window, _pos(4, ib_avg_now, sym="GCZ6", mult="100"),
        {"GCZ6": _GC_HISTORY},
    )["GCZ6"]
    assert res.seed_source == "history"
    assert [lot.cost for lot in res.lots] == [
        D("4122.5"), D("4104.5"), D("4110.0"), D("4120"),
    ]


def test_history_finds_latest_flat_point_when_archive_starts_mid_position():
    """The archive began while a different position was open (its
    earlier fills are missing), so a replay from the start is wrong —
    but the replay from the last flat point reproduces IB exactly."""
    prefix = [_hist(0, "SLD", 2, "4000")]          # half-recorded old short
    pos = _pos(3, _ib_avg(_GC_HISTORY), sym="GCZ6", mult="100")
    res = compute_lifo([], pos, {"GCZ6": prefix + _GC_HISTORY})["GCZ6"]
    assert res.seed_source == "history"
    assert [lot.cost for lot in res.lots] == [D("4122.5"), D("4104.5"), D("4110.0")]


def test_history_commission_folded_like_ib():
    """IB's average cost includes commission; the replay must match it."""
    hist = [_hist(1, "BOT", 1, "4100", comm="2.51"), _hist(2, "BOT", 1, "4110", comm="2.51")]
    ib_avg = (D("4100") + D("4110")) / 2 + D("2.51") / 100
    res = compute_lifo([], _pos(2, ib_avg, sym="GCZ6", mult="100"), {"GCZ6": hist})["GCZ6"]
    assert res.seed_source == "history"
    assert [lot.cost for lot in res.lots] == [D("4100.0251"), D("4110.0251")]


# ---------------------------------------------------------------------------
# 2026-11-17 GCZ6: a pre-window short diluted by many in-window adds
# ---------------------------------------------------------------------------

# Seed: short 1 @ 3837.6, the day before. Then a day of add/cover pairs on
# the short side, ending short 3. Each add re-averages IB's cost, so the
# seed's weight in IB's average shrinks to a few percent.
_GC_SEED = [_hist(1, "SLD", 1, "3837.6")]
_GC_WINDOW_PX = [
    ("SLD", "3852.0"), ("SLD", "3878.0"), ("BOT", "3875.4"), ("SLD", "3873.8"),
    ("BOT", "3876.0"), ("SLD", "3875.2"), ("BOT", "3876.5"), ("SLD", "3885.2"),
    ("BOT", "3883.0"), ("SLD", "3879.0"),
]


def _gc_window():
    return [_ex(10 + i, s, 1, p, sym="GCZ6", mult="100")
            for i, (s, p) in enumerate(_GC_WINDOW_PX)]


def test_diluted_seed_rebuilt_from_history_against_ib_avg_now():
    window = _gc_window()
    ib_avg = _ib_avg(_GC_SEED + window) + D("0.01")  # IB rounds its average
    pos = {"GCZ6": {"quantity": "-3", "avg_cost": str(ib_avg), "multiplier": "100"}}
    res = compute_lifo(window, pos, {"GCZ6": _GC_SEED})["GCZ6"]
    assert res.method == "lifo" and res.seed_source == "history"
    assert [lot.cost for lot in res.lots] == [D("3837.6"), D("3852.0"), D("3879.0")]


def test_diluted_seed_without_history_falls_back_to_ib_avg():
    """No archive: back-solving the seed would amplify IB's rounding (the
    live case produced 3551 for a 3837.6 short), so show IB's average."""
    window = _gc_window()
    ib_avg = _ib_avg(_GC_SEED + window) + D("0.01")  # IB rounds its average
    pos = {"GCZ6": {"quantity": "-3", "avg_cost": str(ib_avg), "multiplier": "100"}}
    res = compute_lifo(window, pos)["GCZ6"]
    assert res.method == "avg" and res.reason == "seed_ill_conditioned"


class TestKeepVerifiedBasis:
    """2026-12-23 MNQH7: across IB's nightly reset the rebuild seeded one
    lot at 27,774.56 for a lot really bought at 28,176."""

    from ib_trader.engine.lifo_pnl import LifoResult as _R

    def _prev(self, seed="history", carried=False, qty="1", cost="28176.305"):
        return self._R(method="lifo", seed_source=seed, carried=carried,
                       lots=[Lot(D(qty), D(cost))], realized_by_exec={"e1": D("-43.94")})

    def _degraded(self):
        return self._R(method="lifo", seed_source="ib_avg",
                       history_note="history_no_flat_point",
                       lots=[Lot(D("1"), D("27774.555"))])

    def _keep(self, new, prev, qty="1.0"):
        from ib_trader.engine.lifo_pnl import keep_verified_basis
        return keep_verified_basis(new, prev, {"MNQH7": {"quantity": qty}})["MNQH7"]

    def test_degraded_rebuild_keeps_verified_lots(self):
        res = self._keep({"MNQH7": self._degraded()}, {"MNQH7": self._prev()})
        assert res.avg_cost == D("28176.305")
        assert res.seed_source == "kept" and res.history_note == "history_no_flat_point"
        assert res.realized_by_exec == {"e1": D("-43.94")}

    def test_symbol_dropped_from_rebuild_keeps_verified_lots(self):
        from ib_trader.engine.lifo_pnl import keep_verified_basis
        out = keep_verified_basis({}, {"MNQH7": self._prev()}, {"MNQH7": {"quantity": "1"}})
        assert out["MNQH7"].avg_cost == D("28176.305")

    def test_carried_basis_is_kept(self):
        res = self._keep({"MNQH7": self._degraded()}, {"MNQH7": self._prev(seed=None, carried=True)})
        assert res.avg_cost == D("28176.305")

    def test_quantity_change_lets_rebuild_win(self):
        res = self._keep({"MNQH7": self._degraded()}, {"MNQH7": self._prev()}, qty="2.0")
        assert res.avg_cost == D("27774.555")

    def test_verified_rebuild_wins(self):
        fresh = self._R(method="lifo", seed_source="history", lots=[Lot(D("1"), D("28000"))])
        assert self._keep({"MNQH7": fresh}, {"MNQH7": self._prev()}).avg_cost == D("28000")

    def test_unverified_previous_not_kept(self):
        res = self._keep({"MNQH7": self._degraded()}, {"MNQH7": self._prev(seed="ib_avg")})
        assert res.avg_cost == D("27774.555")

    def test_flat_position_not_kept(self):
        from ib_trader.engine.lifo_pnl import keep_verified_basis
        assert keep_verified_basis({}, {"MNQH7": self._prev()}, {}) == {}
