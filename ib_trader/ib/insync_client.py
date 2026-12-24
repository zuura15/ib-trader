"""ib_async concrete implementation of IBClientBase.

This is the ONLY file in the project that imports ib_async.
All IB API interaction goes through this class.
outsideRth = True is enforced here — engine code never sets IB order fields directly.
"""
import asyncio
import json
import logging
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from ib_async import (
    IB, Contract, Future, LimitOrder, MarketOrder, Option, Order, Trade, Fill, Stock,
)

from ib_trader.broker.exceptions import AmbiguousInstrument, ExpiredContractError
from ib_trader.broker.types import FutureExpiryCandidate
from ib_trader.engine.market_hours import is_overnight_session
from ib_trader.ib.base import IBClientBase
from ib_trader.ib.overnight_patch import apply as _apply_overnight_patch


# ─── Monkey-patch: extend cancelOrder to match Gateway serverVersion ──────────
#
# Operator-reported incidents 2026-06-02 (orders #867, #883, #894): every
# cancel attempt against the prod IB Gateway was rejected with error
# 10340 "The following order attribute is not supported:
# {ExternalUserId|ManualOrderIndicator}" — different field name each
# time, depending on which cancel was sent.
#
# Root cause: Gateway is on serverVersion 178 (probed). ib_async 2.1.0's
# Client.cancelOrder only sends fields through v169 (orderId +
# manualCancelOrderTime). v174 added extOperator, v175 added
# manualOrderIndicator, v176 added externalUserId + externalUserIdType.
# The Gateway parses cancelOrder positionally; when expected-position
# fields are missing it reports "{the expected field name} not supported"
# — misleading wording for "your message has fewer fields than I expect".
#
# A first hotfix (f72e1f8) STRIPPED manualCancelOrderTime, sending a
# 3-field message. That made things worse — even more fields missing,
# still 10340 rejections (different field-name each time the parser hit
# the next missing slot).
#
# Correct fix: send the FULL cancelOrder field set the Gateway's
# serverVersion expects, with empty-string defaults for the v174+
# optional ones (we have no operator-identity to attribute). Remove
# this monkey-patch once ib_async is upgraded to a version that
# handles serverVersion 174+ natively.
try:
    from ib_async.client import Client as _IBClient

    def _cancel_order_full_fields(self, orderId, manualCancelOrderTime=""):
        # Match the Gateway's cancelOrder protocol layout positionally.
        # Thresholds match IB's TWS API changelog and the field names
        # IB returns in 10340 errors. Empty strings for the optional
        # operator-identity fields — we're an automated retail account.
        fields = [4, 1, orderId]
        sv = self.serverVersion() or 0
        if sv >= 169:
            fields.append(manualCancelOrderTime or "")
        if sv >= 174:
            fields.append("")  # extOperator
        if sv >= 175:
            fields.append("")  # manualOrderIndicator (empty = default automated)
        if sv >= 176:
            fields.append("")  # externalUserId
            fields.append("")  # externalUserIdType
        self.send(*fields)

    _IBClient.cancelOrder = _cancel_order_full_fields
    logging.getLogger(__name__).info(
        '{"event": "IB_ASYNC_PATCHED_CANCELORDER_FULL_FIELDS"}',
    )
except Exception:
    # Defensive — if ib_async's internal layout changes upstream,
    # surface the failure but don't break the import. Operator sees
    # this in the engine boot log.
    logging.getLogger(__name__).exception(
        '{"event": "IB_ASYNC_CANCELORDER_PATCH_FAILED"}',
    )
# ──────────────────────────────────────────────────────────────────────────────


# Exchange → product-session timezone mapping. CME-family products settle in
# America/Chicago; unmapped exchanges fall back to UTC (with a warning at
# the call site). See Epic 1 D9.
_EXCHANGE_TZ: dict[str, ZoneInfo] = {
    "CME": ZoneInfo("America/Chicago"),
    "CBOT": ZoneInfo("America/Chicago"),
    "NYMEX": ZoneInfo("America/Chicago"),
    "COMEX": ZoneInfo("America/Chicago"),
    "GLOBEX": ZoneInfo("America/Chicago"),
}


def _product_today(exchange: str) -> date:
    """Return today's date in the exchange's session timezone.

    Falls back to UTC for unmapped exchanges; callers log a WARNING via
    the structured logger when this path is hit.
    """
    tz = _EXCHANGE_TZ.get(exchange.upper(), ZoneInfo("UTC"))
    import datetime as _dt
    return _dt.datetime.now(tz).date()


_US_EQUITY_TZ = ZoneInfo("America/New_York")
# Retry a failed daily-bar previous-close lookup at most this often.
_HIST_CLOSE_RETRY_S = 600.0


# IB's "value not set" sentinel (Double.MAX_VALUE). PnLSingle sends it
# for realized P&L on positions with no closes yet.
_IB_UNSET_THRESHOLD = 1e300


def _ib_pnl_value(v) -> Decimal | None:
    """IB P&L float -> Decimal (cents), or None for NaN / unset sentinel."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or abs(f) >= _IB_UNSET_THRESHOLD:
        return None
    return Decimal(str(round(f, 2)))


def _prev_close_from_daily_bars(bars, today: date) -> float | None:
    """Previous session's close from daily bars (oldest first): the last
    bar dated before ``today``. Today's own (partial) bar is skipped so
    the change is measured against yesterday's close, as IB's close tick
    is. Returns None when no earlier bar has a usable close."""
    for bar in reversed(list(bars or [])):
        d = bar.date.date() if isinstance(bar.date, datetime) else bar.date
        if d >= today:
            continue
        close = getattr(bar, "close", None)
        if close is None or close != close or close <= 0:
            return None
        return float(close)
    return None


def _normalize_expiry(expiry: str | None) -> str | None:
    """Return a YYYYMMDD expiry string from a YYYYMM or YYYYMMDD input.

    YYYYMM alone is ambiguous pre-qualification — we pass it through to
    IB's qualifier, which resolves it to the contract's last-trade date.
    This helper validates shape only; the authoritative value is the
    string IB returns in ``lastTradeDateOrContractMonth`` post-qualify.
    """
    if expiry is None:
        return None
    if not expiry.isdigit() or len(expiry) not in (6, 8):
        raise ValueError(f"expiry must be YYYYMM or YYYYMMDD: {expiry!r}")
    return expiry


def _expiry_as_date(expiry: str) -> date:
    """Parse a YYYYMMDD (or YYYYMM) expiry into a date.

    YYYYMM expiries are treated as the last day of that month, which is
    always >= the actual last-trade date. This is conservative for the
    expired-check in ``_qualify_future`` (we never reject a contract
    that might still be tradable).
    """
    if len(expiry) == 8:
        return date(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8]))
    if len(expiry) == 6:
        import calendar
        y, m = int(expiry[:4]), int(expiry[4:6])
        return date(y, m, calendar.monthrange(y, m)[1])
    raise ValueError(f"expiry must be YYYYMM or YYYYMMDD: {expiry!r}")


def _candidate_from_details(d, root: str) -> FutureExpiryCandidate:
    """Build a ``FutureExpiryCandidate`` from an ib_async ContractDetails."""
    c = d.contract
    return FutureExpiryCandidate(
        con_id=c.conId,
        root=root,
        expiry=c.lastTradeDateOrContractMonth,
        trading_class=c.tradingClass or root,
        exchange=c.exchange,
        multiplier=Decimal(str(c.multiplier)) if c.multiplier else Decimal("1"),
        tick_size=Decimal(str(d.minTick)) if d.minTick else Decimal("0.01"),
    )

# Patch ib_async to support includeOvernight (server version 189).
# Must run before any IB connection is established.
_apply_overnight_patch()

logger = logging.getLogger(__name__)

# IB execution-algo routing destinations. These appear as parallel
# candidates next to the real listing when reqContractDetails is called
# with empty exchange — same conId-less localSymbol, same trading_class,
# different exchange. We drop them by default when qualifying so that
# `GCQ6` (full Gold) resolves to its real COMEX listing instead of
# raising AmbiguousInstrument. Callers that genuinely want one of these
# destinations can pass it via the ``exchange`` kwarg explicitly.
_ALGO_DESTINATIONS: frozenset[str] = frozenset({"QBALGO", "IBALGO"})

# Retain references to fire-and-forget asyncio tasks so the loop's weakref
# collection doesn't cancel them mid-flight. See Python docs on create_task.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> asyncio.Task:
    """Create an asyncio task, track it, and auto-discard on completion."""
    task = asyncio.ensure_future(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


class IBOrderSnapshotTimeout(TimeoutError):
    """IB never sent the end marker for an open-orders snapshot."""



# IB's crypto venue. SMART does not route crypto; IB moved its crypto
# custody from PAXOS to ZEROHASH, which is where BTC/ETH now qualify.
CRYPTO_EXCHANGE = "ZEROHASH"

# Sec types whose market-data / bar requests must carry the contract's
# own exchange rather than SMART.
_NATIVE_EXCHANGE_SEC_TYPES = frozenset({"IND", "CRYPTO"})


def _sec_type_of(contract) -> str:
    return (getattr(contract, "secType", "") or "").upper()


def _generic_ticks_for(contract) -> str:
    """Generic tick list for ``reqMktData``.

    "165" (Misc Stats: avg volume, 52-week high/low) for stocks and
    futures. Indices and crypto get none: IB rejects tick lists an
    instrument doesn't support, which would drop the whole quote feed.
    """
    if _sec_type_of(contract) in _NATIVE_EXCHANGE_SEC_TYPES:
        return ""
    return "165"


def _bar_data_type_for(contract, what_to_show: str) -> str:
    """IB has no TRADES feed for crypto; its trade-print bars are
    AGGTRADES. Everything else keeps the caller's choice."""
    if _sec_type_of(contract) == "CRYPTO" and what_to_show.upper() == "TRADES":
        return "AGGTRADES"
    return what_to_show



def _display_symbol(contract) -> str | None:
    """``localSymbol`` when IB filled it in, else root (+ expiry for FUT).

    The order-placement contract cache doesn't carry ``localSymbol``, so
    a cached FUT reads ``GC 202702`` rather than ``GCG7``.
    """
    if contract is None:
        return None
    local = getattr(contract, "localSymbol", None)
    if local:
        return local
    sym = getattr(contract, "symbol", None)
    expiry = getattr(contract, "lastTradeDateOrContractMonth", None)
    if sym and expiry and getattr(contract, "secType", None) == "FUT":
        return f"{sym} {expiry[:6]}"
    return sym


# Statuses IB reports only after it has accepted an order. ``PendingSubmit``
# and ``ValidationError`` (ib_async's label for an order warning such as
# 2109) can arrive before IB has recorded the order, so they don't count.
_ACKED_STATUSES = frozenset({
    "PreSubmitted", "Submitted", "Filled", "Cancelled", "ApiCancelled",
    "PendingCancel", "Inactive",
})


def _order_acknowledged(trade) -> bool:
    """True once IB has accepted the order and an amend is safe to send."""
    status = trade.orderStatus.status or ""
    if status in _ACKED_STATUSES:
        return True
    if status in ("", "PendingSubmit", "ApiPending", "ValidationError"):
        # permId alone is not enough while PendingSubmit: IB assigns it
        # before the order is working, and modifies then queue up behind it.
        return False
    return bool(getattr(trade.order, "permId", 0))


class InsyncClient(IBClientBase):
    """IB API client implemented via ib_async.

    Connects to TWS or IB Gateway over TCP.
    Manages a single IB() connection and registers event callbacks.
    All orders enforce outsideRth=True for extended-hours trading.
    """

    def __init__(
        self,
        host: str,
        port: int,
        client_id: int,
        account_id: str,
        min_call_interval_ms: int = 100,
        connect_timeout: int = 10,
        market_data_type: int = 3,
        order_snapshot_timeout: float = 15.0,
        completed_orders_cooldown: float = 300.0,
    ) -> None:
        """Initialize with connection parameters.

        Args:
            host: TWS/Gateway hostname or IP.
            port: TWS/Gateway port (7497 live, 7496 paper, 4001 GW live, 4002 GW paper).
            client_id: Unique client ID for this connection.
            account_id: IB account ID (e.g. U1234567 or DU1234567 for paper).
                Set on every order to satisfy IB error 435 "You must specify an
                account" when the client is connected to multiple accounts.
            min_call_interval_ms: Minimum ms between IB API calls.
            connect_timeout: Seconds to wait for connection.
            market_data_type: IB market data type (1=live, 2=frozen, 3=delayed,
                4=delayed-frozen).  Paper accounts require 3 to avoid error 10197
                (competing live session); live accounts with real-time subscriptions
                should use 1.
            order_snapshot_timeout: Seconds to wait for each order-snapshot
                request's end marker (reqOpenOrders / reqAllOpenOrders /
                reqCompletedOrders) before giving up.
            completed_orders_cooldown: Seconds to skip the (best-effort)
                completed-orders request after it times out.
        """
        super().__init__(min_call_interval_ms=min_call_interval_ms)
        self._order_snapshot_timeout = order_snapshot_timeout
        self._completed_orders_cooldown = completed_orders_cooldown
        self._completed_orders_retry_at = 0.0
        self._host = host
        self._port = port
        self._client_id = client_id
        self._account_id = account_id
        self._connect_timeout = connect_timeout
        self._market_data_type = market_data_type
        self.__ib = IB()
        # Callbacks keyed by ib_order_id.  Each value is a list (usually one
        # entry) of async callables.  A special key _GLOBAL holds callbacks that
        # fire for every order and are never auto-removed.
        self._fill_callbacks: dict[str, list] = {}
        self._status_callbacks: dict[str, list] = {}
        # Tracks the last NON-CANCELLED status we saw for each ib_order_id.
        # When ib_async synthesizes a fake Cancelled (see _on_order_status),
        # we patch trade.orderStatus.status back to this previous clean
        # value while reqOpenOrdersAsync verifies. Defaults to "Submitted"
        # on lookup miss — every order ib_async tracks as alive must be
        # at least Submitted by the time a synthesized cancel could fire.
        self._previous_clean_status_map: dict[str, str] = {}
        # Commission callbacks fire when IB delivers a CommissionReport
        # (typically slightly after the matching execDetails). Same
        # keying convention as _fill_callbacks: per-ib_order_id scoped
        # callbacks + a _GLOBAL bucket that fires for all orders.
        # Non-gating — handlers only update persisted state.
        self._commission_callbacks: dict[str, list] = {}
        # Seen exec_ids for commission-dedup: IB occasionally re-delivers
        # the same CommissionReport on reconnect.
        self._seen_commission_execs: set[str] = set()
        # Order-placed callbacks: fire synchronously inside place_*_order
        # right after ib_async returns the Trade. Used by the engine to
        # snapshot the broker-side position *before* any fill events can
        # arrive, then register the order with the OrderLedger including
        # the snapshot. Single-threaded asyncio guarantees no fill
        # callback runs between placeOrder() and our callback dispatch
        # below, so the snapshot is genuinely pre-fill.
        self._order_placed_callbacks: list = []
        # Serializes order-snapshot requests (reqOpenOrders /
        # reqAllOpenOrders / reqCompletedOrders). ib_async keys these
        # pending requests globally, not per-call: a second concurrent
        # call replaces the first call's future, which then waits on an
        # end-marker that will never resolve it. Observed live
        # 2026-10-01: the startup reconciler and the #98 orders sweep
        # collided and wedged engine startup indefinitely.
        self._order_snapshot_lock = asyncio.Lock()
        # Per-order asyncio locks. Every dispatched callback (fill,
        # status, commission) for a given ib_order_id acquires this
        # lock before running, so IB events for the same order are
        # processed strictly in arrival order even when individual
        # handlers yield mid-flight. Different orders remain parallel.
        # asyncio.Lock serves waiters FIFO, so tasks created in IB's
        # dispatch order acquire in IB's dispatch order. Locks are
        # retained for the life of the engine — per-order memory
        # overhead is negligible and late events (e.g. a commission
        # arriving after terminal) must find the same lock to
        # maintain ordering against any fills that were still in
        # flight when the status flipped.
        self._order_locks: dict[str, asyncio.Lock] = {}
        # Maps ib_order_id -> Trade object for amendment support
        self.__active_trades: dict[str, Trade] = {}
        # Maps con_id -> fully-qualified Contract ready for order placement.
        # Populated by qualify_contract(); reused by place_* methods so that
        # symbol, secType, exchange, and currency are all present in the IB
        # API message.  A bare Contract(conId=...) omits these fields and
        # causes IB to reject orders with "Missing order exchange".
        self._contract_cache: dict[int, Contract] = {}
        # Previous close from daily bars, for stocks whose live ticker never
        # got IB's close tick (2026-12-22: held GOOG/NVDA/AMZN streamed
        # bid/ask/last all day with close=None, so the watchlist showed no
        # change). con_id -> (session date it applies to, close).
        self._hist_close: dict[int, tuple[date, float]] = {}
        # con_id -> monotonic time of the last lookup attempt (in flight or
        # failed), so a lookup is never repeated more than once per retry
        # window.
        self._hist_close_tried: dict[int, float] = {}
        # Symbol-keyed memoization of qualify_contract() return values.
        # ``_contract_cache`` (above) is keyed by con_id and is consulted
        # by *callers* — but qualify_contract itself, when invoked with
        # only a symbol, has no con_id yet, so it has to go to IB to
        # discover one. Result: chart/SR polling loops that pass
        # ``symbol=...`` re-fetch the SAME contract every 15-30 s and
        # saturate the global IB throttle queue, blocking unrelated
        # order calls behind hundreds of redundant lookups
        # (2026-06-03 chart-bot storm: ~6 qualifies/contract/minute
        # for 21 min on two FUT contracts, ~280 wasted IB calls).
        #
        # Key is the full qualify arg-tuple so calls with different
        # (sec_type, exchange, currency, expiry, trading_class) still
        # round-trip — IB may legitimately resolve differently across
        # those combinations. Cache is monotonic to match
        # ``_contract_cache`` semantics; futures roll naturally to new
        # symbols so stale entries are harmless.
        self._qualify_result_cache: dict[tuple, dict] = {}
        # Negative cache for expired contracts, keyed like
        # ``_qualify_result_cache``. A contract past its last-trade date
        # never comes back, so the answer is permanent. Without this, a
        # chart still pointed at a rolled contract re-asked IB on every
        # history poll — 2026-11-22 CLZ6: ~9 reqContractDetails/s holding
        # the global throttle that order placement shares.
        self._expired_qualify_cache: dict[tuple, ExpiredContractError] = {}
        # Tracks last successful CONTRACT_FETCHED timestamp per con_id
        # for the CONTRACT_FETCH_BURST regression detector below.
        self._last_fetch_ts: dict[int, float] = {}
        self._process_start_ts: float = time.monotonic()
        # Short-lived price cache to avoid hammering the IB API on every
        # reprice step when live market data is unavailable (e.g. error 10197).
        # Keyed by con_id; value is (bid, ask, last, expiry_monotonic).
        # This is NOT order/trade/position state — it is ephemeral pricing data
        # that is acceptable to cache in memory and safe to lose on crash.
        self._snapshot_cache: dict[int, tuple[Decimal, Decimal, Decimal, float]] = {}
        self._snapshot_cache_ttl: float = 60.0  # seconds
        # IB order-rejection errors captured by the errorEvent callback.
        # Keyed by ib_order_id (str).  The PendingSubmit wait loop in the engine
        # polls this so it can surface the real IB rejection reason instead of
        # a generic timeout message.  Safe to lose on crash (in-flight orders
        # are recovered from SQLite as ABANDONED on next startup).
        self._order_errors: dict[str, str] = {}
        # In-flight cancel requests, keyed by ib_order_id. Populated when
        # cancel_order dispatches a cancelOrder call and cleared once the
        # order reaches a terminal status. Used by _on_error to recognise
        # when IB error 10340 ("ManualOrderIndicator not supported") is
        # rejecting our cancel — versus the unrelated background notice
        # IB sends on some place-order flows — so we can auto-retry with
        # a cleaned payload exactly once. See _retry_cancel_clean.
        self._pending_cancel_ids: set[str] = set()
        # ib_order_ids for which we've already attempted one clean retry.
        # Prevents an infinite retry loop if IB still rejects after the
        # strip. Cleared along with _pending_cancel_ids on terminal status.
        self._cancel_retry_attempted: set[str] = set()
        # IB error codes that indicate an order was rejected or has a price/
        # validation problem.  110 = price doesn't conform to min tick.
        # 200-299 = order/account-level errors (201=rejected, 203=no shorting…).
        self._order_error_codes: frozenset[int] = frozenset({110}) | frozenset(range(200, 300))
        # Ref-counted streaming market data subscriptions.
        # Key: con_id, Value: {"ticker": Ticker, "refs": int, "contract": Contract}
        self._streaming: dict[int, dict] = {}
        # con_ids whose stream has ticked at least once this process.
        # Survives the subscription clear on disconnect, so the futures
        # watchdog can tell a stream that came back dead after a
        # reconnect (ticked before, silent since resubscribe) from an
        # illiquid contract that never ticks.
        self._ever_ticked: set[int] = set()
        # Ref-counted 5-second real-time bar subscriptions.
        self._realtime_bars: dict[int, dict] = {}
        # con_id -> (account, ib_async PnLSingle); see subscribe_pnl_single.
        self._pnl_single: dict[int, tuple[str, object]] = {}
        # Snapshots captured at disconnect so that bot-owned subscriptions
        # (chart-bot's quote+5s-bar feed, not on the watchlist and not
        # tied to an open position) survive across an IB Gateway
        # reconnect. The engine's post-reconnect routine only re-subs
        # watchlist + positions; without this snapshot, any symbol
        # outside those two sets was silently orphaned at the 02:30 PT
        # scheduled reconnect on 2026-06-01.
        # Stored as lists of (con_id, symbol, refs[, what_to_show, callbacks]).
        self._pending_resub_streaming: list[tuple[int, str, int]] = []
        self._pending_resub_rt_bars: list[tuple[int, str, str, list, int]] = []
        # Disconnect handling. _expected_disconnect is set True before we
        # intentionally call disconnect() so the disconnectedEvent handler
        # knows not to scream about it. _on_unexpected_disconnect is an
        # optional callback the engine wires up to write a CATASTROPHIC
        # alert when the IB Gateway dies under us. Decoupled this way so
        # InsyncClient stays free of repository imports.
        self._expected_disconnect: bool = False
        self._on_unexpected_disconnect = None  # type: ignore[assignment]
        self._on_connected_callback = None  # type: ignore[assignment]
        # Event-handler binding is idempotent across reconnects. ib_async
        # ``Event`` objects are += accumulators with no built-in dedup,
        # so a naïve re-bind on reconnect would fire every handler N
        # times after N drops.
        self._handlers_bound: bool = False

    def set_disconnect_callback(self, cb) -> None:
        """Register a callback fired on unexpected IB disconnect.

        The callback receives no arguments and is called synchronously from
        the ib_async event loop. It MUST be fast and non-blocking — schedule
        any DB work via asyncio.create_task or call repository methods that
        complete quickly.
        """
        self._on_unexpected_disconnect = cb

    def set_connect_callback(self, cb) -> None:
        """Register a callback fired on every successful IB connect.

        Used by the engine to auto-resolve the IB_GATEWAY_DISCONNECTED
        alert on reconnect. Same contract as ``set_disconnect_callback``
        — synchronous, fast, non-blocking.
        """
        self._on_connected_callback = cb

    async def connect(self) -> None:
        """Connect to TWS or IB Gateway."""
        # Silence ib_async's own logger — it logs every IB error message at
        # ERROR level before our errorEvent callback fires, producing duplicates.
        # We handle all error-level reporting ourselves in _on_error.
        import logging as _logging
        _logging.getLogger("ib_async").setLevel(_logging.CRITICAL)

        # Any intentional disconnect is over once we reconnect. A flag
        # left True here makes every later Gateway drop look "expected",
        # so the engine never starts its reconnect loop (2026-10-05/06:
        # the 02:30 PT scheduled reconnect left it set, and the 14:45 PT
        # Gateway drop wedged the engine until a manual restart).
        self._expected_disconnect = False
        await self._throttle()
        await self.__ib.connectAsync(
            self._host,
            self._port,
            clientId=self._client_id,
            timeout=self._connect_timeout,
        )
        # Client 0 auto-bind (#100 follow-up): orders owned by TWS —
        # placed there, or API orders the operator modified there —
        # get real API order ids assigned, which makes them modifiable
        # from this session (drag-to-amend on TWS-managed stops).
        # Client-0-only per IB; re-applied on every reconnect since
        # binding is session-scoped.
        if self._client_id == 0:
            try:
                self.__ib.reqAutoOpenOrders(True)
                logger.info('{"event": "AUTO_OPEN_ORDERS_BIND", "client_id": 0}')
            except Exception as e:
                logger.warning(
                    '{"event": "AUTO_OPEN_ORDERS_BIND_FAILED", "error": "%s"}',
                    str(e),
                )
        # Bind ib_async events exactly once per process. Re-calling
        # ``connect()`` after an unexpected drop (the engine's reconnect
        # loop) would otherwise stack a duplicate handler each cycle.
        if not self._handlers_bound:
            self.__ib.disconnectedEvent += self._on_disconnected
            self.__ib.connectedEvent += self._on_connected
            self.__ib.execDetailsEvent += self._on_exec_details
            self.__ib.orderStatusEvent += self._on_order_status
            self.__ib.commissionReportEvent += self._on_commission_report
            self.__ib.errorEvent += self._on_error
            self._handlers_bound = True
        self.__ib.reqMarketDataType(self._market_data_type)
        logger.info(
            '{"event": "IB_CONNECTED", "host": "%s", "port": %d, "client_id": %d}',
            self._host, self._port, self._client_id,
        )

    async def disconnect(self) -> None:
        """Disconnect from TWS or IB Gateway."""
        # Mark this as an intentional disconnect so _on_disconnected does
        # not raise a CATASTROPHIC alert during normal shutdown.
        self._expected_disconnect = True
        self.__ib.disconnect()
        logger.info('{"event": "IB_DISCONNECTED"}')

    def is_connected(self) -> bool:
        """Return True if the underlying IB connection is alive."""
        return self.__ib.isConnected()

    def managed_accounts(self) -> list[str]:
        """Return the IB account IDs attached to this Gateway session."""
        return list(self.__ib.managedAccounts())

    async def qualify_contract(
        self,
        symbol: str,
        sec_type: str = "STK",
        exchange: str = "SMART",
        currency: str = "USD",
        *,
        expiry: str | None = None,
        trading_class: str | None = None,
    ) -> dict:
        """Qualify an IB contract and return its details.

        For STK the original single-step behaviour is preserved. For
        FUT the caller must supply ``expiry`` (YYYYMM or YYYYMMDD); the
        method builds an ``ib_async.Future`` with optional
        ``trading_class``. When IB returns >1 candidate we raise
        ``AmbiguousInstrument`` (ES vs MES etc). Past-expiry contracts
        raise ``ExpiredContractError``. The returned dict grows
        ``trading_class`` and ``tick_size`` fields for FUT.
        """
        sec_type_u = sec_type.upper()
        if sec_type_u == "CRYPTO" and exchange.upper() == "SMART":
            exchange = CRYPTO_EXCHANGE
        # Symbol-level memoization. Skip throttle + IB roundtrip when
        # we've already resolved this (symbol, sec_type, exchange,
        # currency, expiry, trading_class) tuple. See
        # ``_qualify_result_cache`` docstring in __init__ for the
        # 2026-06-03 chart-bot storm context that drove this.
        cache_key = (
            symbol, sec_type_u, exchange, currency, expiry, trading_class,
        )
        cached = self._qualify_result_cache.get(cache_key)
        if cached is not None:
            return cached
        expired = self._expired_qualify_cache.get(cache_key)
        if expired is not None:
            raise ExpiredContractError(expired.root, expired.expiry)

        await self._throttle()
        if sec_type_u == "FUT":
            # When `expiry` is supplied, caller has explicit (root,
            # YYYYMM) — use the standard symbol+expiry path. Otherwise
            # treat `symbol` as the IB-paste localSymbol (``MESM6``)
            # and qualify by that. Both paths land on the same dict
            # response and seed the contract cache identically.
            try:
                if expiry:
                    result = await self._qualify_future(
                        root=symbol, exchange=exchange, currency=currency,
                        expiry=_normalize_expiry(expiry), trading_class=trading_class,
                    )
                else:
                    result = await self._qualify_future_by_local_symbol(
                        local_symbol=symbol, exchange=exchange, currency=currency,
                    )
            except ExpiredContractError as e:
                self._expired_qualify_cache[cache_key] = e
                logger.warning(
                    '{"event": "QUALIFY_EXPIRED_CACHED", "symbol": "%s", "expiry": "%s"}',
                    symbol, e.expiry,
                )
                raise
            self._record_qualify_result(symbol, cache_key, result)
            return result

        contract = Contract(symbol=symbol, secType=sec_type, exchange=exchange, currency=currency)
        results = await self.__ib.qualifyContractsAsync(contract)
        # ib-async returns ``[None]`` (not an empty list) when IB can't
        # match the contract — destructuring would silently bind None
        # and we'd crash on the next ``.conId`` access. Raise a clear
        # error so callers can decide to retry with a different
        # sec_type / fall back to a FUT-localSymbol path.
        qualified = results[0] if results else None
        if qualified is None or not getattr(qualified, "conId", 0):
            raise ValueError(
                f"qualify_contract: IB returned no match for "
                f"{symbol!r} (sec_type={sec_type})",
            )
        raw = json.dumps({
            "conId": qualified.conId,
            "symbol": qualified.symbol,
            "secType": qualified.secType,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": qualified.multiplier,
        })
        # Build a fully-specified contract for order placement.  We keep the
        # symbol and secType from the qualified result so that ib_async
        # includes them in the serialised API message.  exchange is forced to
        # 'SMART' regardless of what IB reports as the primary exchange —
        # SMART is the correct routing value for order submission.
        # Indices and crypto are the exception: they don't route via
        # SMART, so requests need the contract's own exchange (CBOE,
        # ZEROHASH…).
        self._contract_cache[qualified.conId] = Contract(
            conId=qualified.conId,
            symbol=qualified.symbol,
            secType=qualified.secType,
            exchange=(
                qualified.exchange
                if sec_type_u in _NATIVE_EXCHANGE_SEC_TYPES else "SMART"
            ),
            currency=qualified.currency,
        )
        logger.info(
            '{"event": "CONTRACT_FETCHED", "symbol": "%s", "con_id": %d}',
            symbol, qualified.conId,
        )
        result = {
            "con_id": qualified.conId,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": qualified.multiplier or None,
            "raw": raw,
        }
        self._record_qualify_result(symbol, cache_key, result)
        return result

    def _record_qualify_result(
        self, symbol: str, cache_key: tuple, result: dict,
    ) -> None:
        """Memoize a successful qualify result and fire the
        ``CONTRACT_FETCH_BURST`` regression detector if the same con_id
        has been re-qualified through a different cache key within the
        last 5 min (process uptime > 2 min — startup warm is exempt).

        With ``_qualify_result_cache`` populated, repeat qualifies for
        the same arg-tuple skip IB entirely. A WARNING here therefore
        means some caller bypassed the cache contract — e.g. passes
        different kwargs each time for the same symbol, or someone
        added a new code path that hits ``reqContractDetailsAsync``
        directly. Surfaces the regression class that drove the
        2026-06-03 chart-bot storm before it can rot in production.
        """
        con_id = int(result.get("con_id") or 0)
        if not con_id:
            return
        self._qualify_result_cache[cache_key] = result
        now = time.monotonic()
        prev = self._last_fetch_ts.get(con_id)
        self._last_fetch_ts[con_id] = now
        if prev is None:
            return
        if (now - self._process_start_ts) <= 120:
            return  # startup warm — multiple resolves are expected
        elapsed = now - prev
        if elapsed > 300:
            return
        logger.warning(
            '{"event": "CONTRACT_FETCH_BURST", "con_id": %d, '
            '"symbol": "%s", "seconds_since_last_fetch": %.1f, '
            '"uptime_s": %.1f, "note": "cache bypass — investigate '
            'caller passing different kwargs or hitting IB directly"}',
            con_id, symbol, elapsed, now - self._process_start_ts,
        )

    async def _qualify_future(
        self,
        root: str,
        exchange: str,
        currency: str,
        expiry: str | None,
        trading_class: str | None,
    ) -> dict:
        """Qualify a single futures contract via ``reqContractDetailsAsync``.

        ``reqContractDetails`` gives us both the con_id and the
        tick_size (minTick) in a single round-trip; ``qualifyContracts``
        would require a second call for tick metadata.
        """
        if not expiry:
            raise ValueError("FUT qualify requires expiry (YYYYMM or YYYYMMDD)")

        future = Future(
            symbol=root,
            lastTradeDateOrContractMonth=expiry,
            exchange=exchange,
            currency=currency,
            tradingClass=trading_class or "",
        )
        details = await self.__ib.reqContractDetailsAsync(future)
        if not details:
            raise ValueError(f"no IB contract matched {root} {expiry} on {exchange}")

        # Filter to non-expired candidates in the exchange's tz.
        today = _product_today(exchange)
        if exchange.upper() not in _EXCHANGE_TZ:
            logger.warning(
                '{"event": "UNKNOWN_EXCHANGE_TZ", "exchange": "%s", "fallback": "UTC"}',
                exchange,
            )
        fresh = [d for d in details if _expiry_as_date(d.contract.lastTradeDateOrContractMonth) >= today]
        if not fresh:
            # Every candidate is expired — flag with the first one's date.
            raise ExpiredContractError(root, details[0].contract.lastTradeDateOrContractMonth)

        if len(fresh) > 1:
            candidates = [_candidate_from_details(d, root) for d in fresh]
            raise AmbiguousInstrument(root=root, candidates=candidates)

        d = fresh[0]
        qualified = d.contract
        tick = Decimal(str(d.minTick)) if d.minTick else Decimal("0.01")
        multiplier = qualified.multiplier or None
        raw = json.dumps({
            "conId": qualified.conId,
            "symbol": qualified.symbol,
            "secType": qualified.secType,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": multiplier,
            "tradingClass": qualified.tradingClass,
            "lastTradeDateOrContractMonth": qualified.lastTradeDateOrContractMonth,
            "minTick": str(tick),
        })
        # Order-placement cache: futures route to their primary exchange
        # (not SMART) since futures use a single exchange per product.
        self._contract_cache[qualified.conId] = Contract(
            conId=qualified.conId,
            symbol=qualified.symbol,
            secType=qualified.secType,
            exchange=qualified.exchange,
            currency=qualified.currency,
            lastTradeDateOrContractMonth=qualified.lastTradeDateOrContractMonth,
            tradingClass=qualified.tradingClass,
            multiplier=qualified.multiplier,
        )
        logger.info(
            '{"event": "CONTRACT_FETCHED", "symbol": "%s", "con_id": %d, "sec_type": "FUT",'
            ' "expiry": "%s", "trading_class": "%s", "tick": "%s"}',
            root, qualified.conId, qualified.lastTradeDateOrContractMonth,
            qualified.tradingClass, tick,
        )
        return {
            "con_id": qualified.conId,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": multiplier,
            "trading_class": qualified.tradingClass or None,
            "expiry": qualified.lastTradeDateOrContractMonth,
            "tick_size": str(tick),
            "raw": raw,
        }

    async def _qualify_future_by_local_symbol(
        self,
        local_symbol: str,
        exchange: str,
        currency: str,
    ) -> dict:
        """Qualify a futures contract by its IB-paste localSymbol.

        ``local_symbol`` is the form IB displays in TWS / order tickets:
        root + month-letter + 1-2 digit year (e.g. ``ESM6``, ``MESM6``,
        ``GCM26``). IB resolves the contract uniquely from this string
        — no need for the caller to pre-split into (root, expiry).

        ``exchange`` is an optional disambiguator. We pass empty to IB
        so the response carries every listing, then narrow the set in
        two passes: drop algo-router pseudo-exchanges (``QBALGO`` /
        ``IBALGO``) which IB returns alongside the real listing for many
        full-size futures, then apply the caller's exchange if it leaves
        at least one survivor. An empty filter falls back to the full
        set so a wrong default doesn't strand a previously-working call.
        """
        contract = Future(
            localSymbol=local_symbol,
            exchange="",
            currency=currency,
        )
        details = await self.__ib.reqContractDetailsAsync(contract)
        if not details:
            raise ValueError(f"no IB contract matched localSymbol {local_symbol!r}")

        # Filter expired (in product-local tz, falling back to UTC).
        # We don't know the exchange yet — IB's response carries it on
        # each candidate. Pick the freshest non-expired candidate.
        candidates: list = []
        for d in details:
            ex = (d.contract.exchange or "").upper()
            today = _product_today(ex)
            if _expiry_as_date(d.contract.lastTradeDateOrContractMonth) >= today:
                candidates.append(d)

        if not candidates:
            raise ExpiredContractError(
                local_symbol, details[0].contract.lastTradeDateOrContractMonth,
            )

        # Drop IB's algo-execution destinations (QBALGO / IBALGO) unless
        # the caller explicitly asked for one. They're routing pseudo-
        # exchanges, not real listings — IB returns them as parallel
        # candidates for every full-size CME/COMEX/NYMEX future, which
        # is the proximate cause of `ambiguous GCQ6` for full-size gold
        # while the micro (MGCQ6) qualifies unambiguously.
        caller_ex = (exchange or "").upper()
        if caller_ex not in _ALGO_DESTINATIONS:
            non_algo = [
                d for d in candidates
                if (d.contract.exchange or "").upper() not in _ALGO_DESTINATIONS
            ]
            if non_algo:
                candidates = non_algo

        # Honor caller's explicit exchange when it narrows to >= 1.
        # An empty filter falls back to the unfiltered set (preserves
        # behavior when the parser's CME default doesn't match — e.g.
        # MGCQ6 with default exchange="CME" still resolves on COMEX).
        if caller_ex:
            filtered = [
                d for d in candidates
                if (d.contract.exchange or "").upper() == caller_ex
            ]
            if filtered:
                candidates = filtered

        if len(candidates) > 1:
            cands = [_candidate_from_details(d, d.contract.symbol) for d in candidates]
            raise AmbiguousInstrument(root=local_symbol, candidates=cands)

        d = candidates[0]
        qualified = d.contract
        tick = Decimal(str(d.minTick)) if d.minTick else Decimal("0.01")
        multiplier = qualified.multiplier or None
        raw = json.dumps({
            "conId": qualified.conId,
            "symbol": qualified.symbol,
            "secType": qualified.secType,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": multiplier,
            "tradingClass": qualified.tradingClass,
            "lastTradeDateOrContractMonth": qualified.lastTradeDateOrContractMonth,
            "localSymbol": qualified.localSymbol,
            "minTick": str(tick),
        })
        # Cache a fully-qualified contract for downstream placement.
        # Futures route to their primary exchange (not SMART).
        self._contract_cache[qualified.conId] = Contract(
            conId=qualified.conId,
            symbol=qualified.symbol,
            secType=qualified.secType,
            exchange=qualified.exchange,
            currency=qualified.currency,
            lastTradeDateOrContractMonth=qualified.lastTradeDateOrContractMonth,
            tradingClass=qualified.tradingClass,
            multiplier=qualified.multiplier,
            localSymbol=qualified.localSymbol,
        )
        logger.info(
            '{"event": "CONTRACT_FETCHED", "local_symbol": "%s", "con_id": %d,'
            ' "sec_type": "FUT", "root": "%s", "expiry": "%s",'
            ' "trading_class": "%s", "tick": "%s"}',
            local_symbol, qualified.conId, qualified.symbol,
            qualified.lastTradeDateOrContractMonth, qualified.tradingClass, tick,
        )
        return {
            "con_id": qualified.conId,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": multiplier,
            "trading_class": qualified.tradingClass or None,
            "expiry": qualified.lastTradeDateOrContractMonth,
            "tick_size": str(tick),
            "raw": raw,
        }

    # ------------------------------------------------------------------
    # Options
    # ------------------------------------------------------------------

    async def qualify_option(
        self,
        root: str,
        expiry: str,
        strike: Decimal,
        right: str,
        exchange: str = "SMART",
        currency: str = "USD",
        trading_class: str | None = None,
    ) -> dict:
        """Qualify an option to a fully-specified IB contract.

        Uses ``reqContractDetailsAsync`` so we receive ``minTick`` in the
        same round-trip — important for option pricing where ticks can be
        $0.05 above $3, $0.01 below.
        """
        from ib_trader.utils.symbol import (
            format_option_localsymbol, normalize_option_right,
        )
        await self._throttle()
        right_c = normalize_option_right(right)
        if not expiry.isdigit() or len(expiry) != 8:
            raise ValueError(f"option expiry must be YYYYMMDD: {expiry!r}")

        option = Option(
            symbol=root,
            lastTradeDateOrContractMonth=expiry,
            strike=float(strike),
            right=right_c,
            exchange=exchange,
            currency=currency,
            tradingClass=trading_class or "",
        )
        details = await self.__ib.reqContractDetailsAsync(option)
        if not details:
            raise ValueError(
                f"no IB contract matched OPT {root} {expiry} {strike} {right_c}",
            )
        # SMART can return one row per child exchange (CBOE, AMEX, etc.).
        # Caller passed SMART for routing, so we keep the first SMART-routed
        # candidate; if none are SMART, fall back to the first.
        smart = [d for d in details if (d.contract.exchange or "").upper() == "SMART"]
        d = smart[0] if smart else details[0]
        qualified = d.contract
        tick = Decimal(str(d.minTick)) if d.minTick else Decimal("0.01")
        multiplier = qualified.multiplier or "100"
        local_symbol = (
            qualified.localSymbol
            or format_option_localsymbol(root, expiry, strike, right_c)
        )
        raw = json.dumps({
            "conId": qualified.conId,
            "symbol": qualified.symbol,
            "secType": qualified.secType,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": multiplier,
            "tradingClass": qualified.tradingClass,
            "lastTradeDateOrContractMonth": qualified.lastTradeDateOrContractMonth,
            "strike": str(qualified.strike),
            "right": qualified.right,
            "localSymbol": local_symbol,
            "minTick": str(tick),
        })
        self._contract_cache[qualified.conId] = Contract(
            conId=qualified.conId,
            symbol=qualified.symbol,
            secType=qualified.secType,
            exchange=qualified.exchange,
            currency=qualified.currency,
            lastTradeDateOrContractMonth=qualified.lastTradeDateOrContractMonth,
            strike=qualified.strike,
            right=qualified.right,
            multiplier=qualified.multiplier,
            tradingClass=qualified.tradingClass,
            localSymbol=local_symbol,
        )
        logger.info(
            '{"event": "CONTRACT_FETCHED", "local_symbol": "%s", "con_id": %d,'
            ' "sec_type": "OPT", "root": "%s", "expiry": "%s",'
            ' "strike": "%s", "right": "%s", "tick": "%s"}',
            local_symbol, qualified.conId, root,
            qualified.lastTradeDateOrContractMonth, qualified.strike,
            qualified.right, tick,
        )
        return {
            "con_id": qualified.conId,
            "exchange": qualified.exchange,
            "currency": qualified.currency,
            "multiplier": multiplier,
            "trading_class": qualified.tradingClass or None,
            "expiry": qualified.lastTradeDateOrContractMonth,
            "strike": Decimal(str(qualified.strike)),
            "right": qualified.right,
            "tick_size": str(tick),
            "local_symbol": local_symbol,
            "raw": raw,
        }

    async def get_option_chain(
        self,
        root: str,
        exchange: str = "SMART",
        currency: str = "USD",
    ) -> dict:
        """Fetch full chain metadata for ``root`` via ``reqSecDefOptParams``.

        Two-step: qualify the underlying STK to get its con_id, then ask
        IB for the option-chain parameters. The chain endpoint returns
        one entry per (exchange, tradingClass); we prefer the SMART
        entry if present.
        """
        await self._throttle()
        # Qualify the underlying — reuse the STK qualify path. This also
        # populates _contract_cache for any downstream quote fetch on the
        # underlying.
        stock = Stock(symbol=root, exchange=exchange, currency=currency)
        results = await self.__ib.qualifyContractsAsync(stock)
        qualified = results[0] if results else None
        if qualified is None or not getattr(qualified, "conId", 0):
            raise ValueError(f"option chain: underlying {root!r} did not qualify")
        underlying_con_id = qualified.conId

        await self._throttle()
        chains = await self.__ib.reqSecDefOptParamsAsync(
            underlyingSymbol=root,
            futFopExchange="",
            underlyingSecType="STK",
            underlyingConId=underlying_con_id,
        )
        if not chains:
            raise ValueError(f"option chain: IB returned no chain for {root!r}")

        smart = [c for c in chains if (c.exchange or "").upper() == "SMART"]
        chain = smart[0] if smart else chains[0]
        # IB returns strikes as floats; convert to Decimal at the wrapper
        # edge so engine code never sees a float.
        strikes = sorted(Decimal(str(s)) for s in chain.strikes)
        expirations = sorted(str(e) for e in chain.expirations)
        exchanges = sorted({(c.exchange or "").upper() for c in chains if c.exchange})

        logger.info(
            '{"event": "OPTION_CHAIN_FETCHED", "root": "%s", "con_id": %d,'
            ' "trading_class": "%s", "multiplier": "%s",'
            ' "expirations": %d, "strikes": %d}',
            root, underlying_con_id, chain.tradingClass, chain.multiplier,
            len(expirations), len(strikes),
        )
        return {
            "underlying_con_id": underlying_con_id,
            "trading_class": chain.tradingClass,
            "multiplier": str(chain.multiplier),
            "expirations": expirations,
            "strikes": strikes,
            "exchanges": exchanges,
        }

    async def get_option_snapshot(self, con_id: int) -> dict:
        """Fetch bid/ask/last + model greeks for an option contract.

        Uses streaming ``reqMktData`` with no extra generic ticks: IB
        delivers ``modelGreeks`` automatically for OPT contracts. We poll
        up to 5 s for both a quote AND a greeks computation, breaking
        early once both arrive.
        """
        await self._throttle()
        contract = self._contract_cache.get(con_id)
        if contract is None:
            # We don't have a fully-specified Option in cache — IB still
            # accepts a bare conId+exchange for market data.
            contract = Contract(conId=con_id, exchange="SMART", currency="USD")

        ticker = self.__ib.reqMktData(contract, "", False, False)
        for _ in range(50):  # up to 5 s in 100 ms steps
            await asyncio.sleep(0.1)
            have_quote = (
                (ticker.bid and ticker.bid > 0 and ticker.ask and ticker.ask > 0)
                or (ticker.last and ticker.last > 0)
            )
            have_greeks = ticker.modelGreeks is not None and (
                ticker.modelGreeks.delta is not None
            )
            if have_quote and have_greeks:
                break
        self.__ib.cancelMktData(contract)

        def _d(x) -> Decimal | None:
            # ib_async represents missing values as NaN floats (x != x is
            # the NaN check) or None. Map both to None so callers don't
            # silently get NaN in Decimal arithmetic.
            if x is None or (isinstance(x, float) and x != x):
                return None
            try:
                return Decimal(str(x))
            except Exception:
                return None

        bid = _d(ticker.bid) if ticker.bid and ticker.bid > 0 else Decimal("0")
        ask = _d(ticker.ask) if ticker.ask and ticker.ask > 0 else Decimal("0")
        last = _d(ticker.last) if ticker.last and ticker.last > 0 else Decimal("0")
        mg = ticker.modelGreeks
        result = {
            "bid": bid or Decimal("0"),
            "ask": ask or Decimal("0"),
            "last": last or Decimal("0"),
            "implied_vol": _d(mg.impliedVol) if mg else None,
            "delta": _d(mg.delta) if mg else None,
            "gamma": _d(mg.gamma) if mg else None,
            "vega": _d(mg.vega) if mg else None,
            "theta": _d(mg.theta) if mg else None,
            "underlying_price": _d(mg.undPrice) if mg else None,
            "model_price": _d(mg.optPrice) if mg else None,
        }
        logger.debug(
            '{"event": "OPTION_SNAPSHOT", "con_id": %d, "bid": "%s",'
            ' "ask": "%s", "delta": "%s", "iv": "%s"}',
            con_id, result["bid"], result["ask"],
            result["delta"], result["implied_vol"],
        )
        return result

    async def list_future_expiries(
        self,
        root: str,
        exchange: str,
        trading_class: str | None = None,
        currency: str = "USD",
    ) -> list[FutureExpiryCandidate]:
        """Return upcoming futures expiries for ``root``.

        One round-trip to ``reqContractDetails`` with no expiry supplied
        returns every listed contract. Expired entries are filtered,
        and results are sorted ascending by last-trade date.
        """
        await self._throttle()
        if exchange.upper() not in _EXCHANGE_TZ:
            logger.warning(
                '{"event": "UNKNOWN_EXCHANGE_TZ", "exchange": "%s", "fallback": "UTC"}',
                exchange,
            )
        future = Future(
            symbol=root,
            exchange=exchange,
            currency=currency,
            tradingClass=trading_class or "",
        )
        details = await self.__ib.reqContractDetailsAsync(future)
        today = _product_today(exchange)
        fresh = [d for d in details if _expiry_as_date(d.contract.lastTradeDateOrContractMonth) >= today]
        candidates = [_candidate_from_details(d, root) for d in fresh]
        candidates.sort(key=lambda c: c.expiry)
        return candidates

    async def get_market_snapshot(self, con_id: int) -> dict:
        """Fetch a bid/ask/last snapshot for a contract.

        Primary path: reqMktData snapshot.  Polls up to 5 s for valid data
        and breaks early once bid+ask or last arrive.

        Fallback path: reqHistoricalData MIDPOINT.  Used when reqMktData
        returns zeros — this happens on paper accounts that share credentials
        with a live account (IB error 10197 'competing live session').
        Historical data uses a separate IB data pathway not subject to the
        competing-session restriction, so it succeeds where reqMktData fails.
        When falling back, bid and ask are both set to the midpoint so that
        calc_mid() returns the same value, keeping order pricing consistent.

        Cache: results are cached for snapshot_cache_ttl seconds.  Without
        this, every reprice step triggers the full 5 s reqMktData polling loop,
        burning the entire reprice window on a single step.
        """
        cached = self._snapshot_cache.get(con_id)
        if cached is not None:
            bid, ask, last, expiry = cached
            if time.monotonic() < expiry:
                logger.debug(
                    '{"event": "SNAPSHOT_CACHE_HIT", "con_id": %d}', con_id
                )
                return {"bid": bid, "ask": ask, "last": last}

        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, exchange="SMART", currency="USD"
        )
        # Use streaming mode (snapshot=False) so IB delivers the next
        # available quote even if nothing is cached right now.  Snapshot
        # mode returns zeros immediately during overnight when the data
        # farm has no warm quote for the symbol.
        ticker = self.__ib.reqMktData(contract, "", False, False)
        for _ in range(50):  # up to 5 s in 100 ms steps
            await asyncio.sleep(0.1)
            if ticker.bid and ticker.bid > 0 and ticker.ask and ticker.ask > 0:
                break
            if ticker.last and ticker.last > 0:
                break
        # Cancel the streaming subscription — we only needed one quote.
        self.__ib.cancelMktData(contract)
        bid = Decimal(str(ticker.bid)) if ticker.bid and ticker.bid == ticker.bid and ticker.bid > 0 else Decimal("0")
        ask = Decimal(str(ticker.ask)) if ticker.ask and ticker.ask == ticker.ask and ticker.ask > 0 else Decimal("0")
        last = Decimal(str(ticker.last)) if ticker.last and ticker.last == ticker.last and ticker.last > 0 else Decimal("0")

        # When bid/ask unavailable but last price exists (common with delayed data),
        # create a synthetic spread so the engine can calculate mid price.
        if bid == 0 and ask == 0 and last > 0:
            half_spread = max(
                (last * Decimal("0.001") / 2).quantize(Decimal("0.01")),
                Decimal("0.01"),
            )
            bid = last - half_spread
            ask = last + half_spread
            logger.info(
                '{"event": "NO_BID_ASK_USING_LAST", "con_id": %d, '
                '"last": "%s", "synthetic_bid": "%s", "synthetic_ask": "%s"}',
                con_id, last, bid, ask,
            )

        if bid == 0 and ask == 0 and last == 0:
            ref = await self._historical_midpoint(contract)
            if ref > 0:
                # Create a synthetic spread (~0.1% of price, min $0.02) so
                # the reprice loop has room to walk toward a fill.  Without
                # this, bid=ask=mid and calc_step_price returns the same
                # price for every step — the order never becomes more
                # aggressive and expires unfilled.
                half_spread = max(
                    (ref * Decimal("0.001") / 2).quantize(Decimal("0.01")),
                    Decimal("0.01"),
                )
                bid = ref - half_spread
                ask = ref + half_spread
                last = ref
                logger.info(
                    '{"event": "SNAPSHOT_HIST_FALLBACK", "con_id": %d, '
                    '"mid": "%s", "synthetic_bid": "%s", "synthetic_ask": "%s"}',
                    con_id, ref, bid, ask,
                )

        if bid > 0 or ask > 0 or last > 0:
            expiry = time.monotonic() + self._snapshot_cache_ttl
            self._snapshot_cache[con_id] = (bid, ask, last, expiry)

        logger.debug(
            '{"event": "SNAPSHOT_RESULT", "con_id": %d, '
            '"bid": "%s", "ask": "%s", "last": "%s"}',
            con_id, bid, ask, last,
        )
        return {"bid": bid, "ask": ask, "last": last}

    async def _historical_midpoint(self, contract: Contract) -> Decimal:
        """Return the most recent MIDPOINT price from historical data.

        Uses a 1-hour lookback with 1-minute bars.  Historical data requests
        use a separate IB pathway that is not blocked by error 10197
        (competing live session), making this a reliable fallback when
        reqMktData is unavailable.

        Returns Decimal("0") on any error so callers can handle it uniformly.
        """
        await self._throttle()
        try:
            bars = await self.__ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr="3600 S",
                barSizeSetting="1 min",
                whatToShow="MIDPOINT",
                useRTH=False,
                formatDate=1,
            )
            if bars:
                return Decimal(str(bars[-1].close))
        except Exception as e:
            logger.warning(
                '{"event": "SNAPSHOT_HIST_FALLBACK_FAILED", "error": "%s"}', str(e)
            )
        return Decimal("0")

    async def place_limit_order(
        self,
        con_id: int,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        outside_rth: bool = True,
        tif: str = "GTC",
        order_ref: str | None = None,
        oca_group: str | None = None,
    ) -> str:
        """Place a limit order. Returns IB order ID as string.

        ``oca_group`` (One-Cancels-All): when supplied, IB cancels every
        other order with the same OCA tag once any of them fills.
        Caller pairs this LMT with a TRAIL/STP that shares the tag so
        the broker handles the exit-leg cancellation atomically.
        """
        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, exchange="SMART", currency="USD"
        )
        order = LimitOrder(side, float(qty), float(price))
        order.account = self._account_id
        order.outsideRth = outside_rth
        order.tif = tif
        if order_ref:
            order.orderRef = order_ref
        if oca_group:
            order.ocaGroup = oca_group
            order.ocaType = 1  # CANCEL_WITH_BLOCK
        # Overnight-venue tagging is a US-equity (Blue Ocean ATS) feature.
        # IB rejects includeOvernight on FUT/OPT/FOP with error 10362.
        overnight = is_overnight_session() and (contract.secType or "STK") == "STK"
        if overnight:
            # During overnight session (8 PM – 3:50 AM ET), set includeOvernight
            # so SMART routing participates in the overnight venue (Blue Ocean ATS).
            # Requires server version >= 189 (Gateway 10.26+), enabled by
            # overnight_patch.py bumping MaxClientVersion to 189.
            # IB requires tif=DAY (not GTC) with includeOvernight — the order
            # spans the overnight session and the following trading day.
            order.includeOvernight = True
            order.tif = "DAY"
        trade = self.__ib.placeOrder(contract, order)
        ib_order_id = str(trade.order.orderId)
        self.__active_trades[ib_order_id] = trade
        # Fire pre-fill snapshot callback (engine wires this to the
        # OrderLedger so the position-diff reconcile has a baseline).
        self._fire_order_placed(
            ib_order_id, symbol, contract.secType or "STK",
            int(contract.conId or 0), side, qty, order_ref or "",
        )
        logger.info(
            '{"event": "ORDER_PLACED", "symbol": "%s", "side": "%s", '
            '"qty": "%s", "price": "%s", "ib_order_id": "%s", "includeOvernight": %s}',
            symbol, side, qty, price, ib_order_id,
            "true" if overnight else "false",
        )
        logger.debug(
            '{"event": "ORDER_PLACED_DETAIL", "ib_order_id": "%s", '
            '"exchange": "%s", "tif": "%s", "outsideRth": %s, '
            '"orderType": "%s", "account": "%s", "conId": %s}',
            ib_order_id, contract.exchange, order.tif,
            "true" if order.outsideRth else "false",
            order.orderType, order.account, contract.conId,
        )
        return ib_order_id

    async def place_market_order(
        self,
        con_id: int,
        symbol: str,
        side: str,
        qty: Decimal,
        outside_rth: bool = True,
        order_ref: str | None = None,
    ) -> str:
        """Place a market order. Returns IB order ID as string."""
        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, exchange="SMART", currency="USD"
        )
        order = MarketOrder(side, float(qty))
        order.account = self._account_id
        order.outsideRth = outside_rth
        if order_ref:
            order.orderRef = order_ref
        overnight = is_overnight_session() and (contract.secType or "STK") == "STK"
        if overnight:
            order.includeOvernight = True
            order.tif = "DAY"
        trade = self.__ib.placeOrder(contract, order)
        ib_order_id = str(trade.order.orderId)
        self.__active_trades[ib_order_id] = trade
        self._fire_order_placed(
            ib_order_id, symbol, contract.secType or "STK",
            int(contract.conId or 0), side, qty, order_ref or "",
        )
        logger.info(
            '{"event": "ORDER_PLACED", "symbol": "%s", "side": "%s", '
            '"qty": "%s", "type": "MARKET", "ib_order_id": "%s", "includeOvernight": %s}',
            symbol, side, qty, ib_order_id,
            "true" if overnight else "false",
        )
        logger.debug(
            '{"event": "ORDER_PLACED_DETAIL", "ib_order_id": "%s", '
            '"exchange": "%s", "tif": "%s", "outsideRth": %s, '
            '"orderType": "%s", "account": "%s", "conId": %s}',
            ib_order_id, contract.exchange, order.tif,
            "true" if order.outsideRth else "false",
            order.orderType, order.account, contract.conId,
        )
        return ib_order_id

    async def place_stop_order(
        self,
        con_id: int,
        symbol: str,
        side: str,
        qty: Decimal,
        stop_price: Decimal,
        outside_rth: bool = True,
        tif: str = "GTC",
        order_ref: str | None = None,
        oca_group: str | None = None,
    ) -> str:
        """Place a native IB STP order. Returns the IB order id.

        ``auxPrice`` carries the trigger: BUY stops trigger at/above it,
        SELL stops at/below. On FUT this is a native Globex stop and
        runs ~24h with the exchange session. On STK it is IB-simulated;
        with ``outsideRth=True`` it can trigger in pre/post market
        (4am–8pm ET) but NOT overnight — the IBEOS venue accepts limit
        orders only, so unlike place_limit_order / place_market_order
        this method deliberately never tags ``includeOvernight`` (IB
        rejects it on STP). See issue #97.
        """
        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, exchange="SMART", currency="USD",
        )
        order = Order()
        order.action = side.upper()
        order.totalQuantity = float(qty)
        order.orderType = "STP"
        order.auxPrice = float(stop_price)
        order.tif = tif
        # STK: allow trigger in pre/post market. FUT: the attribute is
        # ignored by the exchange (harmless), same as our TRAIL orders.
        order.outsideRth = outside_rth
        if oca_group:
            order.ocaGroup = oca_group
            order.ocaType = 1  # CANCEL_WITH_BLOCK
        if order_ref:
            order.orderRef = order_ref
        if self._account_id:
            order.account = self._account_id

        trade = self.__ib.placeOrder(contract, order)
        ib_order_id = str(trade.order.orderId)
        self.__active_trades[ib_order_id] = trade
        self._fire_order_placed(
            ib_order_id, symbol, contract.secType or "STK",
            int(contract.conId or 0), side, qty, order_ref or "",
        )
        logger.info(
            '{"event": "STOP_ORDER_PLACED", "symbol": "%s", "side": "%s", '
            '"qty": "%s", "stop_price": "%s", "tif": "%s", "oca_group": "%s", '
            '"ib_order_id": "%s"}',
            symbol, side, qty, stop_price, order.tif, oca_group or "", ib_order_id,
        )
        logger.debug(
            '{"event": "ORDER_PLACED_DETAIL", "ib_order_id": "%s", '
            '"exchange": "%s", "tif": "%s", "outsideRth": %s, '
            '"orderType": "%s", "account": "%s", "conId": %s}',
            ib_order_id, contract.exchange, order.tif,
            "true" if order.outsideRth else "false",
            order.orderType, order.account, contract.conId,
        )
        return ib_order_id

    async def place_trailing_stop_order(
        self,
        con_id: int,
        symbol: str,
        side: str,
        qty: Decimal,
        *,
        trailing_percent: Decimal | None = None,
        aux_price: Decimal | None = None,
        oca_group: str | None = None,
        order_ref: str | None = None,
        tif: str = "GTC",
    ) -> str:
        """Place an IB-server-managed TRAIL stop. Returns the IB order id.

        Exactly one of ``trailing_percent`` or ``aux_price`` should be
        set. ``trailing_percent=Decimal("0.5")`` produces a 0.5%
        trailing stop; ``aux_price=Decimal("2.0")`` produces a $2 (or
        2-point) fixed-offset trail.

        ``oca_group`` links this order with a profit-target LMT under
        the same OCA tag so IB cancels one when the other fills.
        Caller should reuse the same OCA string across the linked
        orders for a single trade group. ``ocaType=1`` = cancel all
        remaining orders with block.

        TRAIL on FUT runs 24h on Globex. Caller should not place this
        on STK — IB-simulated STK trails are RTH-only.
        """
        if (trailing_percent is None) == (aux_price is None):
            raise ValueError(
                "place_trailing_stop_order: pass exactly one of "
                "trailing_percent or aux_price",
            )
        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, exchange="SMART", currency="USD",
        )
        order = Order()
        order.action = side.upper()
        order.totalQuantity = float(qty)
        order.orderType = "TRAIL"
        order.tif = tif
        order.outsideRth = True
        if trailing_percent is not None:
            order.trailingPercent = float(trailing_percent)
        if aux_price is not None:
            order.auxPrice = float(aux_price)
        if oca_group:
            order.ocaGroup = oca_group
            order.ocaType = 1  # CANCEL_WITH_BLOCK
        if order_ref:
            order.orderRef = order_ref
        if self._account_id:
            order.account = self._account_id

        trade = self.__ib.placeOrder(contract, order)
        ib_order_id = str(trade.order.orderId)
        self.__active_trades[ib_order_id] = trade
        self._fire_order_placed(
            ib_order_id, symbol, contract.secType or "FUT",
            int(contract.conId or 0), side, qty, order_ref or "",
        )
        logger.info(
            '{"event": "TRAIL_STOP_PLACED", "symbol": "%s", "side": "%s", '
            '"qty": "%s", "trailing_percent": %s, "aux_price": %s, '
            '"oca_group": "%s", "ib_order_id": "%s"}',
            symbol, side, qty,
            float(trailing_percent) if trailing_percent is not None else "null",
            float(aux_price) if aux_price is not None else "null",
            oca_group or "", ib_order_id,
        )
        return ib_order_id

    async def amend_order(self, ib_order_id: str, new_price: Decimal) -> None:
        """Amend a working order's price in place.

        LMT moves ``lmtPrice``; STP (and STP LMT) move the trigger
        ``auxPrice``. TRAIL is server-managed and refuses. Orders bound
        to another client (orderId=0 — TWS-placed/modified) refuse:
        IB only accepts modifications from the owning client. #99
        """
        await self._throttle()
        trade = self.__active_trades.get(ib_order_id)
        if trade is None:
            # Engine restarted, or the caller keys by permId (orders:open
            # sweep rows) — find it in the live open-trades store.
            for t in self.__ib.openTrades():
                oid = str(t.order.orderId or "")
                pid = str(getattr(t.order, "permId", 0) or "")
                if ib_order_id in (oid, pid) and ib_order_id not in ("", "0"):
                    trade = t
                    break
        if trade is None:
            logger.warning(
                '{"event": "ORDER_AMENDED", "warning": "trade not in active cache", '
                '"ib_order_id": "%s"}', ib_order_id
            )
            return
        otype = (trade.order.orderType or "").upper()
        if "TRAIL" in otype:
            raise RuntimeError(
                "TRAIL orders are IB-server-managed — the trigger walks on "
                "its own and cannot be price-amended",
            )
        if not trade.order.orderId:
            logger.warning(
                '{"event": "ORDER_AMEND_FOREIGN_UNSUPPORTED", "ib_order_id": "%s"}',
                ib_order_id,
            )
            raise RuntimeError(
                "IB rejects amends from a non-owning client — this order "
                "is bound to another session (TWS); modify it there",
            )
        # Wait for IB to acknowledge the order before amending.
        # Amending an unacknowledged order causes error 103 (duplicate order
        # id) or, worse, queues a burst of modifies IB must chew through
        # before the order ever reaches the exchange. Every FUT order draws
        # warning 2109 (outsideRth ignored), which ib_async records as status
        # ``ValidationError`` with permId 0 — that is NOT an acknowledgement.
        # When IB was slow to ack, the walker sent ~50 blind amends and the
        # order sat 30-70s before filling several ticks worse.
        for _ in range(50):  # up to 5 s in 100 ms steps
            if _order_acknowledged(trade):
                break
            await asyncio.sleep(0.1)
        else:
            logger.warning(
                '{"event": "ORDER_AMENDED", "warning": "order not acknowledged by IB after 5s, skipping", '
                '"ib_order_id": "%s", "status": "%s"}',
                ib_order_id, trade.orderStatus.status,
            )
            return
        if otype.startswith("STP"):
            # Stop / stop-limit: the drag target is the TRIGGER.
            trade.order.auxPrice = float(new_price)
            if otype == "STP LMT":
                trade.order.lmtPrice = float(new_price)
        else:
            trade.order.lmtPrice = float(new_price)
        trade.order.outsideRth = True  # ib_async resets this on TWS echo-back (GitHub #141)
        # Preserve includeOvernight + DAY tif on amendments during overnight.
        # STK only — IB rejects includeOvernight on FUT/OPT/FOP (error 10362).
        overnight = is_overnight_session() and (
            getattr(trade.contract, "secType", "STK") or "STK"
        ) == "STK"
        if overnight:
            trade.order.includeOvernight = True
            trade.order.tif = "DAY"
        self.__ib.placeOrder(trade.contract, trade.order)
        logger.info(
            '{"event": "ORDER_AMENDED", "ib_order_id": "%s", "new_price": "%s"}',
            ib_order_id, new_price,
        )
        logger.debug(
            '{"event": "ORDER_AMENDED_DETAIL", "ib_order_id": "%s", '
            '"tif": "%s", "outsideRth": true, "includeOvernight": %s, '
            '"exchange": "%s", "status_before_amend": "%s"}',
            ib_order_id, trade.order.tif,
            "true" if overnight else "false",
            trade.contract.exchange,
            trade.orderStatus.status,
        )

    async def cancel_order(self, ib_order_id: str) -> None:
        """Cancel an open order."""
        await self._throttle()
        trade = self.__active_trades.get(ib_order_id)
        if trade is None:
            # Not in this session's placement cache — engine restarted,
            # or the caller keys by permId (orders:open sweep rows).
            # Find it in the live open-trades store by either identity.
            for t in self.__ib.openTrades():
                oid = str(t.order.orderId or "")
                pid = str(getattr(t.order, "permId", 0) or "")
                if ib_order_id in (oid, pid) and ib_order_id not in ("", "0"):
                    trade = t
                    break
        if trade is None:
            logger.warning(
                '{"event": "ORDER_CANCELED", "warning": "trade not in active cache", '
                '"ib_order_id": "%s"}', ib_order_id
            )
            return
        if not trade.order.orderId:
            # IB only accepts a cancel from the owning client. An
            # unbound (orderId=0) order — TWS-placed or TWS-modified —
            # cannot be cancelled from this session; raise so callers
            # (close-symbol sweep) surface it instead of counting a
            # phantom CANCELLED.
            logger.warning(
                '{"event": "ORDER_CANCEL_FOREIGN_UNSUPPORTED", "ib_order_id": "%s"}',
                ib_order_id,
            )
            raise RuntimeError(
                "IB rejects cancels from a non-owning client — this order "
                "is bound to another session (TWS); cancel it there",
            )
        # Skip if order is already in a terminal state — sending a cancel in that
        # case causes IB error 10147 "OrderId not found for cancellation".
        terminal = {"Cancelled", "Filled", "Inactive"}
        if trade.orderStatus.status in terminal:
            logger.info(
                '{"event": "ORDER_CANCEL_SKIPPED", "reason": "already terminal", '
                '"status": "%s", "ib_order_id": "%s"}',
                trade.orderStatus.status, ib_order_id,
            )
            return
        # Mark this id as having a cancel in flight. _on_error consults
        # this set to recognise when error 10340 is rejecting our
        # cancel (vs the same code firing as a benign place-order notice
        # on an unrelated request). Cleared on terminal status by
        # _on_order_status.
        self._pending_cancel_ids.add(ib_order_id)
        self._cancel_retry_attempted.discard(ib_order_id)
        self.__ib.cancelOrder(trade.order)
        logger.info('{"event": "ORDER_CANCELED", "ib_order_id": "%s"}', ib_order_id)

    async def _retry_cancel_clean(
        self, ib_order_id: str, *, original_code: int, original_msg: str,
    ) -> None:
        """Retry a cancel after stripping attributes IB rejected.

        Triggered by ``_on_error`` when IB code 10340 ("ManualOrderIndicator
        not supported") fires for an in-flight cancel. ib_async sometimes
        sets ``Order.manualOrderIndicator`` on the cancel payload; newer
        TWS API builds reject it. Strip it, retry once. Capped at one
        retry per cancel attempt — if the second attempt also fails, the
        engine's existing reqOpenOrders verification in _handle_partial
        catches the still-live order and escalates CATASTROPHIC.

        Best-effort: a failure here logs and returns without raising —
        the caller (an _on_error callback) cannot meaningfully recover.
        """
        if ib_order_id in self._cancel_retry_attempted:
            logger.warning(
                '{"event": "ORDER_CANCEL_RETRY_SKIPPED", '
                '"reason": "already retried once", "ib_order_id": "%s", '
                '"original_code": %d, "original_msg": "%s"}',
                ib_order_id, original_code, original_msg,
            )
            return
        self._cancel_retry_attempted.add(ib_order_id)
        trade = self.__active_trades.get(ib_order_id)
        if trade is None:
            logger.warning(
                '{"event": "ORDER_CANCEL_RETRY_SKIPPED", '
                '"reason": "trade not in active cache", "ib_order_id": "%s"}',
                ib_order_id,
            )
            return
        terminal = {"Cancelled", "Filled", "Inactive"}
        if trade.orderStatus.status in terminal:
            logger.info(
                '{"event": "ORDER_CANCEL_RETRY_SKIPPED", '
                '"reason": "already terminal", "status": "%s", "ib_order_id": "%s"}',
                trade.orderStatus.status, ib_order_id,
            )
            return
        try:
            await self._throttle()
            order = trade.order
            # Strip the attribute IB just rejected. Setting to UNSET_INTEGER
            # would be ideal but ib_async uses a sentinel that's not stable
            # across versions; falsy/empty is the safer cross-version idiom
            # and matches what ib_async treats as "unset" on outbound serialise.
            if hasattr(order, "manualOrderIndicator"):
                try:
                    order.manualOrderIndicator = None
                except Exception as e:
                    logger.debug("clear manualOrderIndicator failed",
                                 exc_info=e)
            self.__ib.cancelOrder(order)
            logger.warning(
                '{"event": "IB_CANCEL_RETRY_AFTER_10340", '
                '"ib_order_id": "%s", "original_code": %d, '
                '"original_msg": "%s"}',
                ib_order_id, original_code, original_msg,
            )
        except Exception:
            logger.exception(
                '{"event": "IB_CANCEL_RETRY_FAILED", "ib_order_id": "%s"}',
                ib_order_id,
            )

    async def is_order_open_at_ib(self, ib_order_id: str) -> bool | None:
        """Authoritative check: does IB still have this order working?

        Calls ``reqOpenOrdersAsync`` and looks for the id in the result.
        Used by the engine's partial-fill cancel path as a final verify
        before writing TransactionAction.CANCELLED — if the cancel was
        silently rejected by IB (e.g. error 10340 path), the order is
        still alive and we must NOT record it as cancelled.

        Returns:
            True  — IB confirms the order is still in its open-orders list
            False — IB confirms the order is gone (terminal at IB)
            None  — query failed (network blip, throttle, etc.); caller
                    must fail-SAFE (treat as 'might still be open')
        """
        try:
            await self._throttle()
            open_trades = await self.__ib.reqOpenOrdersAsync()
            return any(
                str(getattr(t.order, "orderId", "")) == ib_order_id
                for t in open_trades
            )
        except Exception:
            logger.exception(
                '{"event": "IB_OPEN_ORDERS_PROBE_FAILED", '
                '"ib_order_id": "%s"}',
                ib_order_id,
            )
            return None

    async def get_order_status(self, ib_order_id: str) -> dict:
        """Get current status of an order from IB."""
        await self._throttle()
        trade = self.__active_trades.get(ib_order_id)
        if trade is None:
            return {
                "status": "UNKNOWN",
                "qty_filled": Decimal("0"),
                "avg_fill_price": None,
                "commission": None,
                "why_held": None,
            }
        status = trade.orderStatus.status
        qty_filled = Decimal(str(trade.orderStatus.filled))
        avg_price = (
            Decimal(str(trade.orderStatus.avgFillPrice))
            if trade.orderStatus.avgFillPrice
            else None
        )
        commission = None
        if trade.fills:
            total_commission = sum(
                Decimal(str(f.commissionReport.commission))
                for f in trade.fills
                if f.commissionReport
            )
            commission = total_commission if total_commission else None
        why_held = getattr(trade.orderStatus, "whyHeld", None) or None
        return {
            "status": status,
            "qty_filled": qty_filled,
            "avg_fill_price": avg_price,
            "commission": commission,
            "why_held": why_held,
        }

    async def get_open_orders(self) -> list[dict]:
        """Get all currently open orders from IB.

        Filters out terminal statuses (Cancelled, Filled, Inactive) since
        IB keeps them in the open orders list until session reset.

        Serialized via ``_order_snapshot_lock`` — concurrent snapshot
        requests orphan each other's ib_async futures (see the lock's
        comment in ``__init__``).
        """
        async with self._order_snapshot_lock:
            return await self._get_open_orders_unlocked()

    async def _get_open_orders_unlocked(self) -> list[dict]:
        # Bind THIS client's orders from prior sessions first: after a
        # reconnect reqOpenOrders re-delivers them with their real
        # orderIds. Orders owned by another client — TWS-placed, or
        # TWS-MODIFIED (a replace re-binds ownership to TWS; observed
        # live 2026-09-17 on a resting MNQZ6 stop) — still arrive from
        # reqAllOpenOrders with orderId=0 and are keyed by permId below.
        #
        # Every request is time-bound. IB can drop the end marker when the
        # connection blips mid-request (code 1100 → 1102); unbounded, the
        # await never returns and holds _order_snapshot_lock forever, so
        # every later snapshot — the Orders view, ``close SYMBOL`` — hangs
        # behind it (live 2026-11-13: wedged from 03:46 until a restart).
        timeout = self._order_snapshot_timeout
        await self._throttle()
        try:
            await asyncio.wait_for(self.__ib.reqOpenOrdersAsync(), timeout)
        except Exception as e:
            logger.warning(
                '{"event": "REQ_OPEN_ORDERS_BIND_FAILED", "error": "%s"}',
                str(e) or type(e).__name__,
            )
        await self._throttle()
        try:
            open_trades = await asyncio.wait_for(
                self.__ib.reqAllOpenOrdersAsync(), timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                '{"event": "REQ_ALL_OPEN_ORDERS_TIMEOUT", "timeout_s": %s}', timeout,
            )
            raise IBOrderSnapshotTimeout(
                f"IB did not answer the open-orders request within {timeout:g}s"
            ) from None
        # Gateway staleness cross-check (#98): the Gateway session never
        # receives cancels for orders it doesn't own, so an order
        # cancelled from ANOTHER client (TWS) keeps being re-reported
        # here as open with a non-terminal status (observed live
        # 2026-09-17: a TWS-cancelled MNQZ6 stop stayed "PreSubmitted"
        # in every snapshot for hours). Completed orders are
        # authoritative — any permId that shows up there is done,
        # whatever the open-orders snapshot claims.
        completed_perms: set[int] = set()
        # Best-effort. After an IB connection blip the Gateway can stop
        # answering this request entirely (live 2026-11-13); paying the
        # full timeout on every snapshot would add it to every
        # ``close SYMBOL``. After a timeout, skip it for a cooldown.
        if time.monotonic() >= self._completed_orders_retry_at:
            await self._throttle()
            try:
                completed = await asyncio.wait_for(
                    self.__ib.reqCompletedOrdersAsync(apiOnly=False), timeout,
                )
                for t in completed:
                    pid = int(getattr(t.order, "permId", 0) or 0)
                    if pid:
                        completed_perms.add(pid)
            except asyncio.TimeoutError:
                self._completed_orders_retry_at = (
                    time.monotonic() + self._completed_orders_cooldown
                )
                logger.warning(
                    '{"event": "REQ_COMPLETED_ORDERS_TIMEOUT", "timeout_s": %s, '
                    '"skip_for_s": %s}', timeout, self._completed_orders_cooldown,
                )
            except Exception as e:
                logger.warning(
                    '{"event": "REQ_COMPLETED_ORDERS_FAILED", "error": "%s"}',
                    str(e) or type(e).__name__,
                )
        logger.debug(
            '{"event": "OPEN_ORDERS_RAW", "count": %d, "orders": [%s]}',
            len(open_trades),
            ", ".join(
                '{"id": %s, "symbol": "%s", "status": "%s"}'
                % (trade.order.orderId, trade.contract.symbol, trade.orderStatus.status)
                for trade in open_trades
            ),
        )
        def _cleanf(v: object) -> float | None:
            """UNSET_DOUBLE-guarded float: IB uses ~1.8e308 for unset."""
            try:
                f = float(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None
            if f == 0.0 or f > 1e300:
                return None
            return f

        result = []
        for trade in open_trades:
            status = trade.orderStatus.status
            if status in self._TERMINAL_STATUSES:
                continue
            # IB Gateway keeps stale rejected/cancelled orders from previous
            # client sessions with non-terminal statuses (e.g. PreSubmitted
            # with empty string status).  Filter out orders with no status.
            if not status or status == "":
                continue
            # ib_async uses UNSET_DOUBLE sentinels (~1.8e308) for absent
            # prices; treat those as None. Benign parse — fall back to
            # None, never raise.
            try:
                _lmt = trade.order.lmtPrice
                limit_price = (
                    Decimal(str(_lmt))
                    if _lmt and 0 < float(_lmt) < 1e300 else None
                )
            except (TypeError, ValueError, ArithmeticError):
                limit_price = None
            oid_int = int(trade.order.orderId or 0)
            perm_id = int(getattr(trade.order, "permId", 0) or 0)
            if not oid_int and not perm_id:
                continue  # nothing stable to key on
            if perm_id and perm_id in completed_perms:
                logger.debug(
                    '{"event": "OPEN_ORDER_GHOST_FILTERED", "perm_id": %d, '
                    '"symbol": "%s"}', perm_id, trade.contract.symbol,
                )
                continue  # cancelled/filled at IB — Gateway ghost
            result.append({
                # Stable key: client orderId when bound; else IB's
                # session-stable permId (foreign / unbound orders).
                "ib_order_id": str(oid_int or perm_id),
                "perm_id": perm_id or None,
                "symbol": trade.contract.symbol,
                # localSymbol is authoritative for the contract month
                # (GCV6 vs root GC) — the close-by-ticker sweep matches
                # on it. Falls back to the root symbol for STK.
                "local_symbol": (
                    getattr(trade.contract, "localSymbol", "")
                    or trade.contract.symbol
                ),
                "side": trade.order.action,
                "qty": Decimal(str(trade.order.totalQuantity)),
                "order_type": trade.order.orderType,
                "limit_price": limit_price,
                "status": status,
                "qty_filled": Decimal(str(trade.orderStatus.filled)),
                "avg_fill_price": (
                    Decimal(str(trade.orderStatus.avgFillPrice))
                    if trade.orderStatus.avgFillPrice
                    else None
                ),
                # Contract + stop metadata for the orders:open IB-truth
                # sweep and the chart order markers (#98). TRAIL surfaces
                # the live trailStopPrice as IB walks it; STP/STP LMT
                # carry the trigger in auxPrice.
                "order_ref": getattr(trade.order, "orderRef", "") or "",
                "sec_type": getattr(trade.contract, "secType", "") or "STK",
                "con_id": int(getattr(trade.contract, "conId", 0) or 0),
                "expiry": getattr(
                    trade.contract, "lastTradeDateOrContractMonth", None,
                ) or None,
                "trading_class": getattr(trade.contract, "tradingClass", None) or None,
                "multiplier": getattr(trade.contract, "multiplier", None) or None,
                # Stop trigger, ORDER-TYPE AWARE — the stale-SL root
                # cause (2026-09-22): ib_async's openOrder merge
                # refreshes auxPrice on every re-report but NEVER
                # trailStopPrice, so preferring trailStopPrice froze
                # TWS-edited stops at the engine's first sight of the
                # order. (The Gateway was innocent — every engine
                # restart snapshotted the then-correct price.) TRAIL
                # is the one type whose live trigger genuinely walks
                # in trailStopPrice.
                "stop_price": (
                    (_cleanf(getattr(trade.order, "trailStopPrice", None))
                     or _cleanf(getattr(trade.order, "auxPrice", None)))
                    if "TRAIL" in (trade.order.orderType or "").upper()
                    else (_cleanf(getattr(trade.order, "auxPrice", None))
                          or _cleanf(getattr(trade.order, "trailStopPrice", None)))
                ),
                "trailing_percent": _cleanf(
                    getattr(trade.order, "trailingPercent", None),
                ),
            })
        # The same order can appear twice across the bind + all-clients
        # snapshots (bound with its orderId, and foreign with 0). Keep
        # one row per permId, preferring the bound copy.
        seen_perm: dict[int, dict] = {}
        deduped: list[dict] = []
        for row in result:
            pid = row.get("perm_id")
            if not pid:
                deduped.append(row)
                continue
            prior = seen_perm.get(pid)
            if prior is None:
                seen_perm[pid] = row
                deduped.append(row)
            elif (str(prior["ib_order_id"]) == str(pid)
                  and str(row["ib_order_id"]) != str(pid)):
                prior.clear()
                prior.update(row)  # replace foreign copy with bound copy
        return deduped

    async def req_recent_executions(self, lookback_hours: float) -> list[dict]:
        """Account-wide executions over the last ``lookback_hours``.

        Source for the chart-pane realized-P&L rollup, including trades the
        operator placed directly in TWS (those carry ib_order_id 0 / empty
        orderRef and never enter our order tables). See base.py docstring.
        """
        from ib_async import ExecutionFilter

        await self._throttle()
        # IB's ExecutionFilter.time is "executions at or after this time",
        # formatted ``yyyymmdd HH:MM:SS`` in the server-local tz. IB only
        # retains roughly the current session regardless, so this is a
        # best-effort floor, not a guarantee of a full N-hour window.
        from datetime import datetime, timedelta
        since = datetime.now() - timedelta(hours=lookback_hours)
        exec_filter = ExecutionFilter(time=since.strftime("%Y%m%d %H:%M:%S"))
        try:
            # reqExecutions backfills today's executions into ib_async's
            # maintained fills store (incl. pre-restart + manual TWS) and
            # triggers IB to (re)send their CommissionReports. We do NOT
            # use the return value: IB delivers commission reports as a
            # SEPARATE event that hasn't paired onto the returned Fills
            # yet, so their ``realizedPNL`` reads as the default 0.0 (the
            # 2026-06-11 "all P&L shows zero" bug). Instead we read
            # ``ib.fills()`` below, where ib_async pairs the reports into
            # the stored Fill objects in place as they arrive.
            # Bounded: across a Gateway disconnect IB never answers, and an
            # unbounded await hung the P&L sweep for good (2026-11-29), so
            # the LIFO basis froze and every later close used stale lots.
            await asyncio.wait_for(
                self.__ib.reqExecutionsAsync(exec_filter),
                self._order_snapshot_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                '{"event": "REQ_EXECUTIONS_TIMEOUT", "timeout_s": %s}',
                self._order_snapshot_timeout,
            )
            return []
        except Exception as e:
            logger.warning(
                '{"event": "REQ_EXECUTIONS_FAILED", "error": "%s"}', str(e),
            )
            return []

        # Give the commission-report burst a moment to pair into the
        # store. Even if some are still unpaired this run, the next loop
        # (60 s later) reads a fully-paired store — the paired-check below
        # keeps unpaired rows from counting as a real 0.0 in the meantime.
        await asyncio.sleep(3.0)

        out: list[dict] = []
        for fill in self.__ib.fills():
            con = fill.contract
            execu = fill.execution
            report = getattr(fill, "commissionReport", None)
            # Only trust realizedPNL once the CommissionReport has actually
            # paired — an unpaired default report has an empty ``execId``
            # and realizedPNL 0.0, which would otherwise masquerade as a
            # real scratch trade. realizedPNL on a paired report is the
            # real value on closing fills; opening fills carry the
            # ~1.8e308 sentinel (DBL_MAX) = "not applicable".
            realized: Decimal | None = None
            report_paired = bool(report and getattr(report, "execId", ""))
            raw_pnl = getattr(report, "realizedPNL", None) if report_paired else None
            if raw_pnl is not None:
                try:
                    if abs(float(raw_pnl)) < 1e15:
                        realized = Decimal(str(raw_pnl))
                except (ValueError, TypeError):
                    pass
            commission = Decimal("0")
            raw_comm = getattr(report, "commission", None) if report else None
            if raw_comm is not None:
                try:
                    commission = Decimal(str(raw_comm))
                except (ValueError, TypeError):
                    pass
            # ``time`` on the execution is tz-aware UTC in ib_async.
            exec_time = getattr(execu, "time", None)
            # Price + filled qty for chart execution markers. Decimal per
            # the money-handling rule; both are benign-parse (fall back to
            # None on a bad value — the marker just omits that fill).
            price: Decimal | None = None
            raw_price = getattr(execu, "price", None)
            if raw_price is not None:
                try:
                    price = Decimal(str(raw_price))
                except (ValueError, TypeError):
                    pass
            shares: Decimal | None = None
            raw_shares = getattr(execu, "shares", None)
            if raw_shares is not None:
                try:
                    shares = Decimal(str(raw_shares))
                except (ValueError, TypeError):
                    pass
            out.append({
                "local_symbol": getattr(con, "localSymbol", "") or getattr(con, "symbol", ""),
                "symbol": getattr(con, "symbol", "") or "",
                "sec_type": getattr(con, "secType", "") or "",
                # Contract multiplier (e.g. "20" for NQ) — needed to turn
                # price diffs into dollars for LIFO P&L (GH #101).
                "multiplier": getattr(con, "multiplier", "") or None,
                "realized_pnl": realized,
                "commission": commission,
                "exec_time": exec_time,
                "exec_id": getattr(execu, "execId", "") or "",
                "side": getattr(execu, "side", "") or "",
                "price": price,
                "shares": shares,
                # permId groups partial fills of one order into a single
                # marker; 0 for some foreign/old orders, in which case the
                # marker falls back to the unique execId (no aggregation).
                "perm_id": getattr(execu, "permId", 0) or 0,
            })
        return out

    def get_order_error(self, ib_order_id: str) -> str | None:
        """Return the stored IB rejection message for this order, or None."""
        return self._order_errors.get(ib_order_id)

    def get_live_order_status(self, ib_order_id: str) -> str | None:
        """Return the live IB status string for an order, or None if unknown."""
        trade = self.__active_trades.get(ib_order_id)
        if trade is None:
            return None
        return trade.orderStatus.status or None

    def get_order_meta(self, ib_order_id: str) -> dict | None:
        """Return basic order metadata (symbol, side, qty, orderRef) from the
        live trade cache. Used by the engine's global commission callback to
        decide whether an order is console-originated (empty orderRef) and
        to format the console P&L emit. None if the trade isn't cached.
        """
        trade = self.__active_trades.get(ib_order_id)
        if trade is None:
            return None
        contract = getattr(trade, "contract", None)
        order = getattr(trade, "order", None)
        return {
            "symbol": getattr(contract, "symbol", None) if contract else None,
            "local_symbol": (
                getattr(contract, "localSymbol", None) if contract else None
            ),
            "side": getattr(order, "action", None) if order else None,
            "order_ref": (getattr(order, "orderRef", None) or "") if order else "",
        }

    async def subscribe_market_data(
        self, con_id: int, symbol: str, *, count_ref: bool = True,
    ) -> None:
        """Subscribe to streaming market data.

        ``count_ref=True`` (default): bump the per-symbol ref count.
        Paired with ``unsubscribe_market_data(con_id)`` from the same
        caller. Used by the bot start/stop lifecycle which needs
        multi-bot accounting on the same symbol.

        ``count_ref=False``: idempotent ambient subscription. First
        call creates the subscription with refs=1; subsequent calls
        for the same con_id are no-ops (NO refs increment). Used by
        long-lived subscriptions that have no paired unsubscribe —
        watchlist startup, ``_refresh_positions_cache`` seed, and
        ``positionEvent`` handler. Without this flag, positionEvent
        was bumping refs on every IB position push (every minor
        avg-cost adjustment), leaking 2700+ refs per session and
        slowing the chart over hours (2026-05-21 incident).
        """
        if con_id in self._streaming:
            entry = self._streaming[con_id]
            if count_ref:
                entry["refs"] += 1

            # If the existing subscription was created without enriched ticks
            # (e.g. by position loop before watchlist loop), upgrade it by
            # cancelling and re-subscribing with generic ticks.
            if not entry.get("enriched"):
                try:
                    self.__ib.cancelMktData(entry["contract"])
                except Exception as e:
                    logger.debug("cancelMktData failed during upgrade", exc_info=e)
                ticker = self.__ib.reqMktData(
                    entry["contract"], _generic_ticks_for(entry["contract"]),
                    False, False,
                )
                entry["ticker"] = ticker
                entry["enriched"] = True
                logger.info(
                    '{"event": "STREAMING_SUB_UPGRADED", "con_id": %d, "symbol": "%s"}',
                    con_id, symbol,
                )

            if count_ref:
                logger.debug(
                    '{"event": "STREAMING_REF_INC", "con_id": %d, "symbol": "%s", "refs": %d}',
                    con_id, symbol, entry["refs"],
                )
            return

        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, symbol=symbol, secType="STK",
            exchange="SMART", currency="USD",
        )
        ticker = self.__ib.reqMktData(
            contract, _generic_ticks_for(contract), False, False,
        )
        self._streaming[con_id] = {
            "ticker": ticker, "refs": 1, "contract": contract, "enriched": True,
            "subscribed_at": datetime.now(timezone.utc),
        }
        logger.info(
            '{"event": "STREAMING_SUB_ADDED", "con_id": %d, "symbol": "%s"}',
            con_id, symbol,
        )

    async def unsubscribe_market_data(
        self, con_id: int, *, count_ref: bool = True,
    ) -> None:
        """Unsubscribe from streaming market data (ref-counted).

        ``count_ref=True`` (default): mirror of the paired subscribe.
        Decrement the per-symbol ref count; cancel only when refs reach
        zero. Used by the bot start/stop lifecycle.

        ``count_ref=False``: no-op. Mirrors ``subscribe_market_data(
        count_ref=False)`` for ambient subscriptions that have no
        symmetric tear-down — the watchlist startup, position-cache
        seed, and positionEvent handler all subscribe ambiently and
        must not be torn down by a paired unsubscribe call from a
        different caller (bot stop cycling the same con_id would
        otherwise zero-out the watchlist's ambient slot).
        """
        if not count_ref:
            return
        entry = self._streaming.get(con_id)
        if entry is None:
            return
        entry["refs"] -= 1
        if entry["refs"] <= 0:
            try:
                self.__ib.cancelMktData(entry["contract"])
            except Exception as e:
                logger.debug("cancelMktData failed on unsubscribe", exc_info=e)
            del self._streaming[con_id]
            logger.info(
                '{"event": "STREAMING_SUB_CANCELLED", "con_id": %d}', con_id,
            )
        else:
            logger.debug(
                '{"event": "STREAMING_REF_DEC", "con_id": %d, "refs": %d}',
                con_id, entry["refs"],
            )

    async def resubscribe_pending(self) -> tuple[int, int, int, int]:
        """Replay every market-data and RT-bar subscription captured by
        ``_on_disconnected`` so bot-owned feeds survive an IB reconnect.

        Returns ``(mkt_ok, mkt_fail, bar_ok, bar_fail)``. Drains the
        pending lists so re-running is a no-op. Best-effort: a single
        failure is logged but doesn't abort the rest. Called by the
        engine's post-reconnect routine BEFORE its watchlist/positions
        re-sub, so the watchlist pass becomes a cheap no-op for any
        symbol that was already streaming pre-disconnect.
        """
        mkt_pending = self._pending_resub_streaming
        bar_pending = self._pending_resub_rt_bars
        self._pending_resub_streaming = []
        self._pending_resub_rt_bars = []

        mkt_ok = mkt_fail = bar_ok = bar_fail = 0

        for con_id, symbol, refs in mkt_pending:
            try:
                # First call creates the sub with refs=1; remaining
                # refs-1 calls bump the ref count to match the
                # pre-disconnect total.
                await self.subscribe_market_data(con_id, symbol, count_ref=True)
                for _ in range(max(0, refs - 1)):
                    await self.subscribe_market_data(con_id, symbol, count_ref=True)
                mkt_ok += 1
            except Exception:
                mkt_fail += 1
                logger.warning(
                    '{"event": "RESUB_MKTDATA_FAILED", "con_id": %d, "symbol": "%s"}',
                    con_id, symbol,
                )

        for con_id, symbol, what_to_show, callbacks, refs in bar_pending:
            try:
                primary = callbacks[0] if callbacks else None
                await self.subscribe_realtime_bars(
                    con_id, symbol, what_to_show=what_to_show, callback=primary,
                )
                # Re-attach any additional callbacks beyond the primary.
                entry = self._realtime_bars.get(con_id)
                if entry is not None:
                    for cb in callbacks[1:]:
                        if cb not in entry["callbacks"]:
                            entry["callbacks"].append(cb)
                    # Bump refs to match the pre-disconnect total.
                    for _ in range(max(0, refs - 1)):
                        await self.subscribe_realtime_bars(
                            con_id, symbol, what_to_show=what_to_show,
                        )
                bar_ok += 1
            except Exception:
                bar_fail += 1
                logger.warning(
                    '{"event": "RESUB_RT_BARS_FAILED", "con_id": %d, "symbol": "%s"}',
                    con_id, symbol,
                )

        if mkt_pending or bar_pending:
            logger.info(
                '{"event": "RESUB_PENDING_DONE", "mkt_ok": %d, "mkt_fail": %d, '
                '"bar_ok": %d, "bar_fail": %d}',
                mkt_ok, mkt_fail, bar_ok, bar_fail,
            )

        return (mkt_ok, mkt_fail, bar_ok, bar_fail)

    async def prophylactic_resubscribe_all(
        self, *, stagger_s: float = 2.0,
    ) -> dict[str, int]:
        """Cancel + re-issue every live market-data and RT-bar subscription.

        Operator-facing recovery primitive for the "IB silently parks
        idle subscriptions" failure mode: the TCP socket stays open,
        no error fires, the engine's dicts still say "subscribed", but
        IB stops pushing ticks for some symbols. A fresh ``reqMktData``
        unsticks IB's parked state because from its side this is a
        brand-new subscription. We mimic what restarting the Gateway
        does, but per-symbol and without dropping the socket.

        Per-symbol procedure: ``cancelMktData(contract)`` → 250 ms IB
        settle → drop the dict entry → ``subscribe_market_data`` to
        re-issue with the same refs. Then sleep ``stagger_s`` before
        moving to the next symbol so the rate-limit and the per-symbol
        data gap stay bounded (one symbol at a time has a ~250 ms hole,
        not the whole watchlist at once).

        Returns ``{mkt_ok, mkt_fail, mkt_total, bar_ok, bar_fail,
        bar_total}``. Best-effort: a single symbol's failure is logged
        and skipped without aborting the rest.

        Called by the engine's hourly ``prophylactic_resubscribe_loop``;
        also reusable by a manual ``/api/system/ib/resub`` if we add one
        later.
        """
        # Snapshot keys + per-entry restore info BEFORE mutating either
        # dict, so the iteration is deterministic and concurrent
        # subscribe/unsubscribe from other paths (e.g. bot start) can't
        # cause RuntimeError: dict changed size.
        mkt_items: list[tuple[int, str, int]] = [
            (
                con_id,
                (entry["contract"].localSymbol or entry["contract"].symbol),
                int(entry.get("refs", 1)),
            )
            for con_id, entry in self._streaming.items()
        ]
        bar_items: list[tuple[int, str, str, list, int]] = [
            (
                con_id,
                entry.get("symbol")
                or (entry["contract"].localSymbol or entry["contract"].symbol),
                entry.get("what_to_show", "TRADES"),
                list(entry.get("callbacks") or []),
                int(entry.get("refs", 1)),
            )
            for con_id, entry in self._realtime_bars.items()
        ]

        mkt_ok = mkt_fail = 0
        for con_id, symbol, refs in mkt_items:
            entry = self._streaming.get(con_id)
            try:
                if entry is not None:
                    try:
                        self.__ib.cancelMktData(entry["contract"])
                    except Exception as e:
                        logger.debug("cancelMktData failed during prophylactic",
                                     exc_info=e)
                    self._streaming.pop(con_id, None)
                # Brief IB-side settle so the cancel is acknowledged
                # before the re-issue. 250 ms is empirically enough on
                # CME / SMART feeds without observable price gaps.
                await asyncio.sleep(0.25)
                await self.subscribe_market_data(con_id, symbol, count_ref=True)
                for _ in range(max(0, refs - 1)):
                    await self.subscribe_market_data(con_id, symbol, count_ref=True)
                mkt_ok += 1
            except Exception:
                mkt_fail += 1
                logger.warning(
                    '{"event": "PROPHYLACTIC_MKTDATA_FAILED", '
                    '"con_id": %d, "symbol": "%s"}',
                    con_id, symbol,
                )
            if stagger_s > 0:
                await asyncio.sleep(stagger_s)

        bar_ok = bar_fail = 0
        for con_id, symbol, what_to_show, callbacks, refs in bar_items:
            entry = self._realtime_bars.get(con_id)
            try:
                if entry is not None:
                    try:
                        self.__ib.cancelRealTimeBars(entry["bars"])
                    except Exception as e:
                        logger.debug("cancelRealTimeBars failed during prophylactic",
                                     exc_info=e)
                    self._realtime_bars.pop(con_id, None)
                await asyncio.sleep(0.25)
                primary = callbacks[0] if callbacks else None
                await self.subscribe_realtime_bars(
                    con_id, symbol, what_to_show=what_to_show, callback=primary,
                )
                new_entry = self._realtime_bars.get(con_id)
                if new_entry is not None:
                    for cb in callbacks[1:]:
                        if cb not in new_entry["callbacks"]:
                            new_entry["callbacks"].append(cb)
                    for _ in range(max(0, refs - 1)):
                        await self.subscribe_realtime_bars(
                            con_id, symbol, what_to_show=what_to_show,
                        )
                bar_ok += 1
            except Exception:
                bar_fail += 1
                logger.warning(
                    '{"event": "PROPHYLACTIC_RT_BARS_FAILED", '
                    '"con_id": %d, "symbol": "%s"}',
                    con_id, symbol,
                )
            if stagger_s > 0:
                await asyncio.sleep(stagger_s)

        return {
            "mkt_ok": mkt_ok, "mkt_fail": mkt_fail, "mkt_total": len(mkt_items),
            "bar_ok": bar_ok, "bar_fail": bar_fail, "bar_total": len(bar_items)
        }

    def _note_ticked(self) -> None:
        """Record every streaming con_id whose ticker has ticked."""
        for con_id, entry in list(self._streaming.items()):
            ticker = entry.get("ticker")
            if ticker is not None and getattr(ticker, "time", None) is not None:
                self._ever_ticked.add(con_id)

    def streaming_activity(self) -> list[dict]:
        """Last-tick time per live streaming subscription (see base)."""
        self._note_ticked()
        ever_ticked = self._ever_ticked
        rows: list[dict] = []
        for con_id, entry in list(self._streaming.items()):
            contract = entry.get("contract")
            ticker = entry.get("ticker")
            ts = getattr(ticker, "time", None) if ticker is not None else None
            if ts is not None and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            rows.append({
                "con_id": con_id,
                "symbol": _display_symbol(contract),
                "sec_type": getattr(contract, "secType", None),
                "last_tick_at": ts,
                "subscribed_at": entry.get("subscribed_at"),
                "ticked_before": con_id in ever_ticked,
            })
        return rows

    def get_ticker(self, con_id: int) -> dict | None:
        """Return current streaming ticker data, or None."""
        entry = self._streaming.get(con_id)
        if entry is None:
            return None
        t = entry["ticker"]

        def _val(v):
            """Return float if valid, else None. NaN check: v != v."""
            if v is None or v != v or v <= 0:
                return None
            return float(v)

        bid = _val(t.bid)
        ask = _val(t.ask)
        last = _val(t.last)
        close = _val(t.close)

        # IB often doesn't stream previous close for ETFs (QQQ, GLD, SPY)
        # outside regular hours. Fall back to prevClose or halted last price
        # from the ticker's misc fields, then to cached close from previous
        # successful reads.
        if close is None:
            close = _val(getattr(t, 'prevClose', None))
        if close is None and last is not None:
            # Store and reuse the first valid close we ever compute.
            # Once we see a close, it stays valid for the session.
            cached_close = entry.get("_cached_close")
            if cached_close is not None:
                close = cached_close
        if close is None and _sec_type_of(entry.get("contract")) == "STK":
            close = self._daily_bar_close(con_id, entry["contract"])
        if close is not None:
            entry["_cached_close"] = close

        # Expose the ticker's last-update timestamp so callers can detect
        # stale data (Ticker.time stops advancing when IB stops pushing).
        ticker_time = getattr(t, 'time', None)

        return {
            "bid": bid,
            "ask": ask,
            "last": last,
            "open": _val(t.open),
            "high": _val(t.high),
            "low": _val(t.low),
            "close": close,
            "volume": _val(t.volume),
            "avg_volume": _val(getattr(t, 'avVolume', None)),
            "high_52w": _val(getattr(t, 'high52week', None)),
            "low_52w": _val(getattr(t, 'low52week', None)),
            "ticker_time": ticker_time,
        }

    def _daily_bar_close(self, con_id: int, contract) -> float | None:
        """Previous close for a stock from IB daily bars, or None while the
        lookup is pending. Starts at most one background lookup per con_id
        per retry window; the result is kept for the rest of the session
        date, across resubscribes."""
        today = datetime.now(_US_EQUITY_TZ).date()
        cached = self._hist_close.get(con_id)
        if cached is not None and cached[0] == today:
            return cached[1]
        now = time.monotonic()
        tried = self._hist_close_tried.get(con_id)
        if tried is not None and now - tried < _HIST_CLOSE_RETRY_S:
            return None
        self._hist_close_tried[con_id] = now
        try:
            asyncio.get_running_loop().create_task(
                self._fetch_daily_bar_close(con_id, contract, today),
            )
        except RuntimeError:
            # No running loop (sync caller outside the engine) — the next
            # call from inside the loop starts the lookup.
            self._hist_close_tried.pop(con_id, None)
        return None

    async def _fetch_daily_bar_close(self, con_id: int, contract, today: date) -> None:
        """Fill ``_hist_close`` for ``con_id`` from the last few daily bars."""
        await self._throttle()
        try:
            bars = await self.__ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr="5 D",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
            )
        except Exception:
            logger.warning(
                '{"event": "PREV_CLOSE_HIST_FAILED", "con_id": %d, "symbol": "%s"}',
                con_id, getattr(contract, "symbol", ""), exc_info=True,
            )
            return
        close = _prev_close_from_daily_bars(bars, today)
        if close is None:
            logger.warning(
                '{"event": "PREV_CLOSE_HIST_EMPTY", "con_id": %d, "symbol": "%s", "bars": %d}',
                con_id, getattr(contract, "symbol", ""), len(bars or []),
            )
            return
        self._hist_close[con_id] = (today, close)
        logger.info(
            '{"event": "PREV_CLOSE_HIST_FALLBACK", "con_id": %d, "symbol": "%s", "close": %s}',
            con_id, getattr(contract, "symbol", ""), close,
        )

    def has_contract_cached(self, con_id: int) -> bool:
        """Return True if the in-memory contract cache has a fully-specified
        Contract for this con_id."""
        return con_id in self._contract_cache

    # ------------------------------------------------------------------
    # Wrapper public APIs that absorb direct ib-async access from outside
    # the wrapper. Added so external modules don't reach into ``self.__ib``
    # (which is class-level name-mangled to ``_InsyncClient__ib`` and not
    # accessible by convention) or ``self.__active_trades``.
    #
    # See ib_trader/ib/__init__.py architectural note. Import-linter
    # contract "ib_async direct imports forbidden outside the wrapper"
    # catches static drift on the import path; these methods absorb the
    # attribute-access drift on the runtime path.
    # ------------------------------------------------------------------

    async def req_positions_async(self, timeout: float = 10.0) -> None:
        """Request positions from IB. Returns when IB acknowledges. The
        position event stream pushes individual positions to whatever
        callback is registered via ``register_position_event_callback``.
        """
        try:
            await asyncio.wait_for(self.__ib.reqPositionsAsync(), timeout=timeout)
        except asyncio.TimeoutError:
            raise

    def get_raw_positions(self) -> list:
        """Return ib-async Position objects currently held at the broker.

        The returned list contains ib-async Position instances; callers
        should treat them as opaque except for documented attributes
        (``contract``, ``position``, ``avgCost``, ``account``).
        """
        return list(self.__ib.positions())

    async def subscribe_pnl_single(self, account: str, con_id: int) -> None:
        """Start IB's streaming P&L for one position (reqPnLSingle).

        Idempotent per con_id. IB pushes daily / unrealized / realized
        P&L and market value about once a second; ib_async keeps the
        returned PnLSingle object current, read via get_pnl_single.
        """
        if not account or not con_id or con_id in self._pnl_single:
            return
        await self._throttle()
        # Across a reconnect ib_async can still hold the old request's key
        # (we cleared ours on disconnect); reqPnLSingle then asserts. Drop
        # the stale request first (2026-12-24: 39 failed resubscribes).
        if (account, "", con_id) in self.__ib.wrapper.pnlSingleKey2ReqId:
            self.__ib.cancelPnLSingle(account, "", con_id)
            logger.info('{"event": "PNL_SINGLE_STALE_DROPPED", "con_id": %d}', con_id)
        pnl = self.__ib.reqPnLSingle(account, "", con_id)
        self._pnl_single[con_id] = (account, pnl)
        logger.info('{"event": "PNL_SINGLE_SUBSCRIBED", "con_id": %d}', con_id)

    async def unsubscribe_pnl_single(self, con_id: int) -> None:
        """Cancel the streaming P&L for one position, if subscribed."""
        entry = self._pnl_single.pop(con_id, None)
        if entry is None:
            return
        account, _ = entry
        await self._throttle()
        try:
            self.__ib.cancelPnLSingle(account, "", con_id)
        except Exception:
            # Already gone IB-side (e.g. across a reconnect). Log, don't
            # raise: the local entry is removed either way.
            logger.warning(
                '{"event": "PNL_SINGLE_CANCEL_FAILED", "con_id": %d}', con_id,
                exc_info=True,
            )
        logger.info('{"event": "PNL_SINGLE_UNSUBSCRIBED", "con_id": %d}', con_id)

    def get_pnl_single(self, con_id: int) -> dict | None:
        """Latest IB P&L for one position, or None when not subscribed."""
        entry = self._pnl_single.get(con_id)
        if entry is None:
            return None
        pnl = entry[1]
        return {
            "daily_pnl": _ib_pnl_value(getattr(pnl, "dailyPnL", None)),
            "unrealized_pnl": _ib_pnl_value(getattr(pnl, "unrealizedPnL", None)),
            "realized_pnl": _ib_pnl_value(getattr(pnl, "realizedPnL", None)),
            "value": _ib_pnl_value(getattr(pnl, "value", None)),
        }

    def get_tickers(self) -> list:
        """Return ib-async Ticker objects for currently subscribed contracts.

        Snapshot of whatever ``ib.tickers()`` reports. Callers should
        treat each Ticker as opaque except for documented attributes
        (``contract``, ``bid``, ``ask``, ``last``, ``time``).
        """
        return list(self.__ib.tickers())

    def register_position_event_callback(self, callback) -> None:
        """Subscribe to ib-async ``positionEvent``. Callback receives a
        single ``Position`` object on every position change pushed by IB.
        """
        self.__ib.positionEvent += callback

    def unregister_position_event_callback(self, callback) -> None:
        """Reverse of ``register_position_event_callback``."""
        try:
            self.__ib.positionEvent -= callback
        except Exception as e:
            logger.debug(
                '{"event": "POSITION_EVENT_UNWIRE_FAILED", "error": "%s"}',
                str(e),
            )

    def register_pending_tickers_callback(self, callback) -> None:
        """Subscribe to ib-async ``pendingTickersEvent``. Callback fires
        synchronously whenever ib-async has new tick data on one or more
        of our subscribed tickers; receives a set of Ticker objects.
        """
        self.__ib.pendingTickersEvent += callback

    def unregister_pending_tickers_callback(self, callback) -> None:
        """Reverse of ``register_pending_tickers_callback``."""
        try:
            self.__ib.pendingTickersEvent -= callback
        except Exception as e:
            logger.debug(
                '{"event": "PENDING_TICKERS_UNWIRE_FAILED", "error": "%s"}',
                str(e),
            )

    async def req_historical_data_async(
        self,
        contract,
        *,
        end_date_time: str = "",
        duration_str: str,
        bar_size: str,
        what_to_show: str = "TRADES",
        use_rth: bool = False,
        format_date: int = 2,
    ) -> list:
        """Fetch historical bars for a contract via ib-async.

        Wraps ib-async's ``reqHistoricalDataAsync`` with the rate-limit
        throttle applied. ``contract`` should be a fully-qualified ib-
        async Contract (use ``qualify_contract`` first if you only have
        a symbol).
        """
        await self._throttle()
        return await self.__ib.reqHistoricalDataAsync(
            contract,
            endDateTime=end_date_time,
            durationStr=duration_str,
            barSizeSetting=bar_size,
            whatToShow=_bar_data_type_for(contract, what_to_show),
            useRTH=use_rth,
            formatDate=format_date,
        )

    def get_trade_meta(self, ib_order_id: str) -> dict | None:
        """Return a snapshot of a tracked Trade's metadata, or None if
        we don't have the order in our active-trades cache.

        Returned shape:
            {
                "order_ref": str,
                "symbol": str,
                "sec_type": str,
                "con_id": int,
                "side": str,           # "BUY" or "SELL"
                "total_qty": Decimal,  # original totalQuantity (static)
                "remaining": Decimal,  # IB's current remaining (volatile)
                "contract": Contract,  # ib-async Contract object
                "order": Order,        # ib-async Order object (live)
            }

        Callers that only need a subset can pick fields off the dict.
        ``contract`` and ``order`` are the live ib-async objects — exposed
        because consumers (orders-open enrichment in engine/main.py) need
        contract fields (``expiry`` / ``trading_class`` / ``multiplier``)
        for display, and order fields (``orderType`` / ``lmtPrice`` /
        ``auxPrice`` / ``trailingPercent`` / ``trailStopPrice``) to render
        the Type and Price columns correctly. The ``order`` object is
        live — IB mutates ``trailStopPrice`` server-side as the stop
        walks, so re-reading on every status event surfaces the current
        trigger. Treat both as opaque-with-documented-attributes.
        """
        trade = self.__active_trades.get(str(ib_order_id))
        if trade is None:
            return None
        order = getattr(trade, "order", None)
        contract = getattr(trade, "contract", None)
        order_status = getattr(trade, "orderStatus", None)

        order_ref = getattr(order, "orderRef", "") or "" if order else ""
        side = getattr(order, "action", "") or "" if order else ""
        symbol = getattr(contract, "symbol", "") or "" if contract else ""
        sec_type = getattr(contract, "secType", "STK") or "STK" if contract else "STK"
        con_id = getattr(contract, "conId", 0) or 0 if contract else 0

        total_qty = Decimal("-1")
        if order is not None:
            tq = getattr(order, "totalQuantity", None)
            if tq is not None:
                total_qty = Decimal(str(tq))

        remaining = Decimal("-1")
        if order_status is not None:
            rem = getattr(order_status, "remaining", -1)
            if rem >= 0:
                remaining = Decimal(str(rem))

        return {
            "order_ref": order_ref,
            "symbol": symbol,
            "sec_type": sec_type,
            "con_id": con_id,
            "side": side,
            "total_qty": total_qty,
            "remaining": remaining,
            "contract": contract,
            "order": order,
        }

    def register_fill_callback(self, callback, ib_order_id: str | None = None) -> None:
        """Register a callback for fill events.

        Args:
            callback: Async callable dispatched on fill.
            ib_order_id: Scope callback to this order (auto-removed on terminal
                state).  None means fire for all orders, never auto-removed.
        """
        key = ib_order_id or "_GLOBAL"
        self._fill_callbacks.setdefault(key, []).append(callback)

    def register_order_placed_callback(self, callback) -> None:
        """Register a synchronous callback fired right after every order
        placement. Receives ``(ib_order_id, symbol, sec_type, con_id,
        side, qty, order_ref)``. Used by the engine to snapshot
        broker-side position *before* any fill events can arrive."""
        self._order_placed_callbacks.append(callback)

    def _fire_order_placed(
        self, ib_order_id: str, symbol: str, sec_type: str,
        con_id: int, side: str, qty: Decimal, order_ref: str,
    ) -> None:
        for cb in self._order_placed_callbacks:
            try:
                cb(ib_order_id, symbol, sec_type, con_id, side, qty, order_ref)
            except Exception:
                logger.exception(
                    '{"event": "ORDER_PLACED_CALLBACK_FAILED", '
                    '"ib_order_id": "%s"}',
                    ib_order_id,
                )

    def register_status_callback(self, callback, ib_order_id: str | None = None) -> None:
        """Register a callback for order status change events.

        Args:
            callback: Async callable dispatched on status change.
            ib_order_id: Scope callback to this order (auto-removed on terminal
                state).  None means fire for all orders, never auto-removed.
        """
        key = ib_order_id or "_GLOBAL"
        self._status_callbacks.setdefault(key, []).append(callback)

    def unregister_callbacks(self, ib_order_id: str) -> None:
        """Remove all fill and status callbacks registered for an order.

        Also cleans up _order_errors and _active_trades entries to prevent
        unbounded memory growth over long sessions.
        """
        removed = False
        if ib_order_id in self._fill_callbacks:
            del self._fill_callbacks[ib_order_id]
            removed = True
        if ib_order_id in self._status_callbacks:
            del self._status_callbacks[ib_order_id]
            removed = True
        self._order_errors.pop(ib_order_id, None)
        self._previous_clean_status_map.pop(ib_order_id, None)
        # Clear cancel-retry state too — terminal status (filled,
        # cancelled, inactive) means there's nothing left to retry.
        self._pending_cancel_ids.discard(ib_order_id)
        self._cancel_retry_attempted.discard(ib_order_id)
        if removed:
            logger.debug(
                '{"event": "CALLBACKS_UNREGISTERED", "ib_order_id": "%s"}',
                ib_order_id,
            )

    # ------------------------------------------------------------------
    # Real-time bars (5-second streaming)
    # ------------------------------------------------------------------

    async def subscribe_realtime_bars(
        self, con_id: int, symbol: str,
        what_to_show: str = "TRADES",
        callback=None,
    ) -> None:
        """Subscribe to 5-second real-time bars (ref-counted)."""
        if con_id in self._realtime_bars:
            entry = self._realtime_bars[con_id]
            entry["refs"] += 1
            if callback and callback not in entry["callbacks"]:
                entry["callbacks"].append(callback)
            logger.debug(
                '{"event": "RT_BARS_REF_INC", "con_id": %d, "symbol": "%s", "refs": %d}',
                con_id, symbol, entry["refs"],
            )
            return

        await self._throttle()
        contract = self._contract_cache.get(con_id) or Contract(
            conId=con_id, symbol=symbol, secType="STK",
            exchange="SMART", currency="USD",
        )
        bars = self.__ib.reqRealTimeBars(
            contract, barSize=5,
            whatToShow=_bar_data_type_for(contract, what_to_show),
            useRTH=False,
        )
        callbacks = [callback] if callback else []
        self._realtime_bars[con_id] = {
            "bars": bars, "refs": 1, "contract": contract,
            "callbacks": callbacks, "symbol": symbol,
            "what_to_show": what_to_show,
        }

        # Register update handler
        def on_bar_update(bars, has_new_bar):
            if has_new_bar and bars:
                bar = bars[-1]
                bar_data = {
                    "time": bar.time,
                    "open": float(bar.open_),
                    "high": float(bar.high),
                    "low": float(bar.low),
                    "close": float(bar.close),
                    "volume": int(bar.volume),
                }
                entry = self._realtime_bars.get(con_id)
                if entry:
                    for cb in entry["callbacks"]:
                        try:
                            import asyncio
                            if asyncio.iscoroutinefunction(cb):
                                _spawn_background(cb(bar_data))
                            else:
                                cb(bar_data)
                        except Exception as exc:
                            logger.warning(
                                '{"event": "RT_BAR_CALLBACK_ERROR", "error": "%s"}',
                                exc,
                            )

        bars.updateEvent += on_bar_update
        logger.info(
            '{"event": "RT_BARS_SUBSCRIBED", "con_id": %d, "symbol": "%s", "what": "%s"}',
            con_id, symbol, what_to_show,
        )

    async def unsubscribe_realtime_bars(self, con_id: int) -> None:
        """Cancel real-time bar subscription (ref-counted)."""
        entry = self._realtime_bars.get(con_id)
        if entry is None:
            return
        entry["refs"] -= 1
        if entry["refs"] <= 0:
            try:
                self.__ib.cancelRealTimeBars(entry["bars"])
            except Exception as e:
                logger.debug("cancelRealTimeBars failed", exc_info=e)
            del self._realtime_bars[con_id]
            logger.info(
                '{"event": "RT_BARS_CANCELLED", "con_id": %d}', con_id,
            )
        else:
            logger.debug(
                '{"event": "RT_BARS_REF_DEC", "con_id": %d, "refs": %d}',
                con_id, entry["refs"],
            )

    # IB codes that are purely informational — connectivity/farm status notices.
    # Logged at INFO level; never treated as errors.
    _INFO_CODES: frozenset[int] = frozenset({
        1100,  # Connectivity between IB and TWS lost
        1101,  # Connectivity restored — data lost
        1102,  # Connectivity restored — data maintained
        2104,  # Market data farm connection OK
        2106,  # HMDS data farm connection OK
        2107,  # HMDS data farm connection inactive (not an error)
        2108,  # Market data farm connection inactive (not an error)
        2109,  # "Order Event Warning: Attribute 'Outside RTH' is ignored
               # based on the order type and destination. PlaceOrder is
               # now being processed." — IB's informational notice when
               # we submit during ETH; the order proceeds normally.
        2158,  # Sec-def data farm connection OK
        10340, # ManualOrderIndicator not supported (delayed warning, not an error)
    })

    # Benign order-race codes — the order already terminalized by the
    # time our code tried to amend/cancel. The engine's walker and
    # close paths catch these cleanly (e.g. SMART_MARKET_AMEND_RACE),
    # so they're noise, not failures. Logged at WARNING; NOT written
    # to _order_errors so the PendingSubmit wait loop and bid/ask
    # rejection detector don't surface a spurious rejection.
    _BENIGN_ORDER_RACE_CODES: frozenset[int] = frozenset({
        104,    # Cannot modify a filled order
        105,    # Order does not match any existing order
        135,    # Can't find order with id
        201,    # Order rejected - reason: Order is already filled (amend-race)
        10147,  # OrderId is not an active order
    })

    def _on_error(self, reqId: int, errorCode: int, errorString: str, *_) -> None:
        """Handle IB error events.

        Any error referencing an active order is stored in _order_errors keyed
        by ib_order_id so the PendingSubmit wait loop and bid/ask rejection
        detection in the engine can surface the real rejection reason (including
        after-hours rejections, extended-hours errors, or any other IB error
        code) instead of a generic message.

        Connectivity/farm status codes (1100-1102, 2104-2158) are logged at
        INFO level — they are notifications, not errors.

        The *_ absorbs the optional advancedOrderRejectJson argument present in
        newer ib_async versions without breaking older ones.
        """
        ib_order_id = str(reqId)
        is_info = errorCode in self._INFO_CODES
        is_benign_race = errorCode in self._BENIGN_ORDER_RACE_CODES
        if ib_order_id in self.__active_trades:
            # INFO-class codes (e.g. 10340 ManualOrderIndicator) still
            # reference an active order but must NOT be treated as a
            # rejection — log at INFO and skip the _order_errors write
            # so downstream code doesn't surface a false failure.
            if is_info:
                logger.info(
                    '{"event": "IB_NOTICE", "ib_order_id": "%s", "code": %d, "msg": "%s"}',
                    ib_order_id, errorCode, errorString,
                )
                # 10340 is informational on a place-order flow but a
                # SILENT REJECT on a cancel — IB drops the cancel and
                # the order keeps working. If we just dispatched a
                # cancel for this id, retry once with manualOrderIndicator
                # cleared. See _retry_cancel_clean for the rationale.
                if (errorCode == 10340
                        and ib_order_id in self._pending_cancel_ids):
                    _spawn_background(self._retry_cancel_clean(
                        ib_order_id,
                        original_code=errorCode,
                        original_msg=errorString,
                    ))
            elif is_benign_race:
                # Expected race when our walker/close path amends or
                # cancels an order that IB just terminalized. The engine
                # side handles these via SMART_MARKET_AMEND_RACE (or the
                # close-path guard) and returns cleanly — this is a
                # diagnostic, not an error.
                logger.warning(
                    '{"event": "IB_ORDER_RACE", "ib_order_id": "%s", '
                    '"code": %d, "msg": "%s"}',
                    ib_order_id, errorCode, errorString,
                )
            else:
                logger.error(
                    '{"event": "IB_ORDER_ERROR", "ib_order_id": "%s", "code": %d, "msg": "%s"}',
                    ib_order_id, errorCode, errorString,
                )
                self._order_errors[ib_order_id] = f"[{errorCode}] {errorString}"
        elif is_info:
            logger.info(
                '{"event": "IB_NOTICE", "reqId": %d, "code": %d, "msg": "%s"}',
                reqId, errorCode, errorString,
            )
        else:
            logger.warning(
                '{"event": "IB_ERROR", "reqId": %d, "code": %d, "msg": "%s"}',
                reqId, errorCode, errorString,
            )

    def _on_connected(self) -> None:
        """Fire the engine's connect callback (if registered). Used to
        auto-resolve the IB_GATEWAY_DISCONNECTED alert so the UI clears
        the CATASTROPHIC banner the moment the Gateway comes back."""
        if self._on_connected_callback is not None:
            try:
                self._on_connected_callback()
            except Exception:
                logger.exception('{"event": "IB_CONNECT_CALLBACK_FAILED"}')

    def _on_disconnected(self) -> None:
        """Handle IB disconnect event.

        ib_async fires this for BOTH intentional shutdowns (we called
        ``disconnect()``) and unexpected drops (Gateway killed, network
        died, TWS crashed). We distinguish the two via ``_expected_disconnect``
        and only escalate the unexpected case to the engine via the
        registered callback.

        Either way, we clear ``_streaming`` and ``_realtime_bars`` so the
        local subscription bookkeeping matches reality: IB-side, every
        subscription is dropped on disconnect. Keeping our dicts in sync
        means the next ``subscribe_market_data`` call actually issues a
        fresh ``reqMktData`` instead of short-circuiting on a stale entry
        (the bug that left the engine with 0 tickers across the IB Gateway
        02:15 PT self-restart on 2026-05-28).
        """
        stream_count = len(self._streaming)
        bar_count = len(self._realtime_bars)
        self._note_ticked()

        # Snapshot pre-clear so resubscribe_pending() can replay every
        # subscription on the next connect, preserving ref counts and
        # bar callbacks. Resolve symbol from the cached contract.
        self._pending_resub_streaming = [
            (
                con_id,
                (entry["contract"].localSymbol or entry["contract"].symbol),
                int(entry.get("refs", 1)),
            )
            for con_id, entry in self._streaming.items()
        ]
        self._pending_resub_rt_bars = [
            (
                con_id,
                entry.get("symbol")
                or (entry["contract"].localSymbol or entry["contract"].symbol),
                entry.get("what_to_show", "TRADES"),
                list(entry.get("callbacks") or []),
                int(entry.get("refs", 1)),
            )
            for con_id, entry in self._realtime_bars.items()
        ]

        self._streaming.clear()
        self._realtime_bars.clear()
        # IB drops reqPnLSingle subscriptions with the connection; the
        # positions poll re-subscribes after reconnect.
        self._pnl_single.clear()
        if stream_count or bar_count:
            logger.info(
                '{"event": "IB_SUBSCRIPTIONS_CLEARED_ON_DISCONNECT", '
                '"streaming_dropped": %d, "realtime_bars_dropped": %d, '
                '"pending_resub_streaming": %d, "pending_resub_rt_bars": %d}',
                stream_count, bar_count,
                len(self._pending_resub_streaming),
                len(self._pending_resub_rt_bars),
            )

        if self._expected_disconnect:
            # One intentional disconnect() covers exactly one drop.
            self._expected_disconnect = False
            logger.info('{"event": "IB_DISCONNECTED", "expected": true}')
            return
        # Print to stdout so it shows up in `make dev` output even when
        # nobody is tailing the JSON log file. The engine's
        # disconnect callback kicks off the reconnect-with-backoff
        # loop; CATASTROPHIC only fires after 5 minutes of failures
        # (see ``_reconnect_with_backoff``).
        print(
            "[ENGINE] IB Gateway connection lost. Reconnecting with "
            "exponential backoff (CATASTROPHIC after 5 minutes if not "
            "restored)...",
            flush=True,
        )
        logger.warning('{"event": "IB_DISCONNECTED", "unexpected": true}')
        if self._on_unexpected_disconnect is not None:
            try:
                self._on_unexpected_disconnect()
            except Exception:
                logger.exception('{"event": "IB_DISCONNECT_CALLBACK_FAILED"}')

    # Terminal IB order statuses — callbacks are auto-removed after dispatch.
    # ApiCancelled is used by some IB Gateway versions as an alternative to Cancelled.
    _TERMINAL_STATUSES: frozenset[str] = frozenset({
        "Filled", "Cancelled", "Inactive", "ApiCancelled",
    })

    # Verify-cancel scope used to be gated on a known-error-code allowlist
    # (originally just 462). Now generalised: every Cancelled / ApiCancelled
    # the wrapper sees is verified against IB's open-orders list before
    # propagating to callbacks (see ``_on_order_status``). The allowlist
    # was a reactive trust model — only suppress when we'd already
    # observed the false-cancel pattern. The wrapper-as-gate architecture
    # (no allowlist, always verify) closes the door on unknown error
    # codes that produce the same false-cancel shape.

    def _get_order_lock(self, ib_order_id: str) -> asyncio.Lock:
        """Return the per-order asyncio.Lock for ``ib_order_id``, creating
        it lazily on first use. Lazy creation avoids loop-binding issues
        during construction and only pays for orders that actually see
        traffic."""
        lock = self._order_locks.get(ib_order_id)
        if lock is None:
            lock = asyncio.Lock()
            self._order_locks[ib_order_id] = lock
        return lock

    async def _dispatch_ordered(
        self, ib_order_id: str, cb, *args,
    ) -> None:
        """Run ``cb(*args)`` under the per-order lock.

        Every IB-event callback (fill / status / commission) for a given
        ``ib_order_id`` funnels through this wrapper, so they execute
        strictly in the order they were scheduled — which is IB's
        dispatch order, since ib_async invokes our sync event handlers
        in arrival order and each handler wraps callbacks via
        ``_spawn_background`` immediately. Without this lock, a handler
        that yields (e.g. ``await order_writer.add(...)``) can be
        overtaken by the next event's handler, letting a status=Filled
        terminalize the ledger before a still-queued fill has
        accumulated — which left orphan positions in IB in live trading.
        """
        async with self._get_order_lock(ib_order_id):
            await cb(*args)

    def _on_exec_details(self, trade: Trade, fill: Fill) -> None:
        """Handle fill event from IB and dispatch to registered callbacks.

        Uses fill.execution data (this specific fill) rather than
        trade.orderStatus (cumulative, lags behind on partial fills).
        """
        ib_order_id = str(trade.order.orderId)
        # Use fill-level data — orderStatus.filled/avgFillPrice lag behind
        qty_filled = Decimal(str(fill.execution.shares))
        avg_price = Decimal(str(fill.execution.price))
        commission = Decimal("0")
        if fill.commissionReport:
            commission = Decimal(str(fill.commissionReport.commission))

        logger.debug(
            '{"event": "IB_FILL_RECEIVED", "ib_order_id": "%s", '
            '"symbol": "%s", "side": "%s", "qty_filled": "%s", '
            '"avg_price": "%s", "commission": "%s", '
            '"fill_price": "%s", "fill_qty": "%s", "exchange": "%s"}',
            ib_order_id, trade.contract.symbol, trade.order.action,
            qty_filled, avg_price, commission,
            fill.execution.price, fill.execution.shares,
            fill.execution.exchange,
        )

        # Dispatch to order-specific callbacks, then global callbacks.
        # Every dispatch for this ib_order_id funnels through the
        # per-order lock so fills/statuses for the same order run in
        # IB's arrival order even when individual handlers yield.
        for cb in self._fill_callbacks.get(ib_order_id, []):
            _spawn_background(self._dispatch_ordered(
                ib_order_id, cb, ib_order_id, qty_filled, avg_price, commission,
            ))
        for cb in self._fill_callbacks.get("_GLOBAL", []):
            _spawn_background(self._dispatch_ordered(
                ib_order_id, cb, ib_order_id, qty_filled, avg_price, commission,
            ))

    def _on_commission_report(self, trade, fill, report) -> None:
        """Handle CommissionReport from IB (fires shortly AFTER execDetails).

        IB delivers commission info on a separate event because the
        number is computed server-side after the fill is booked. If
        ``execDetailsEvent`` already had ``fill.commissionReport`` set,
        our ``_on_exec_details`` captured the commission inline and the
        handlers here are "extra" — dedup via ``exec_id`` to avoid
        double-posting.
        """
        try:
            ib_order_id = str(trade.order.orderId)
        except Exception:
            return
        exec_id = getattr(fill.execution, "execId", "") or ""
        commission_raw = getattr(report, "commission", 0) or 0
        try:
            commission = Decimal(str(commission_raw))
        except Exception:
            return
        # CommissionReport.realizedPNL is the position's cumulative realized
        # P&L at this execution, set by IB. Opening fills carry a sentinel
        # ~1.7976931348623157e308 ("not applicable" — Python: sys.float_info.max).
        # Filter that and pass real values through so the engine can record
        # IB-authoritative P&L on closes (GH #48 follow-up).
        realized_pnl: Decimal | None = None
        pnl_raw = getattr(report, "realizedPNL", None)
        if pnl_raw is not None:
            try:
                pnl_f = float(pnl_raw)
                if abs(pnl_f) < 1e15:
                    realized_pnl = Decimal(str(pnl_raw))
            except (ValueError, TypeError):
                pass
        # Dedup. On reconnect IB sometimes redelivers the same report.
        if exec_id and exec_id in self._seen_commission_execs:
            logger.debug(
                '{"event": "IB_COMMISSION_REPORT_DEDUPED", '
                '"ib_order_id": "%s", "exec_id": "%s"}',
                ib_order_id, exec_id,
            )
            return
        if exec_id:
            self._seen_commission_execs.add(exec_id)

        logger.info(
            '{"event": "IB_COMMISSION_REPORT", "ib_order_id": "%s", '
            '"exec_id": "%s", "commission": "%s", "realized_pnl": "%s"}',
            ib_order_id, exec_id, commission,
            realized_pnl if realized_pnl is not None else "",
        )

        # Fire per-order callbacks then global. Handlers do DB updates
        # only — never gate anything waiting for commission. Funnel
        # through the per-order lock so commission writes stay ordered
        # relative to any still-in-flight fill/status handlers for the
        # same ib_order_id.
        for cb in self._commission_callbacks.get(ib_order_id, []):
            _spawn_background(self._dispatch_ordered(
                ib_order_id, cb, ib_order_id, exec_id, commission, realized_pnl,
            ))
        for cb in self._commission_callbacks.get("_GLOBAL", []):
            _spawn_background(self._dispatch_ordered(
                ib_order_id, cb, ib_order_id, exec_id, commission, realized_pnl,
            ))

    def register_commission_callback(
        self, callback, ib_order_id: str | None = None,
    ) -> None:
        """Register a callback for CommissionReport events.

        Args:
            callback: async callable taking (ib_order_id, exec_id, commission).
            ib_order_id: Scope to a single order, or None for the _GLOBAL
                bucket that fires for every order. Per-order callbacks are
                NOT auto-removed on terminal — commission can arrive after
                the order is marked Filled.
        """
        key = ib_order_id or "_GLOBAL"
        self._commission_callbacks.setdefault(key, []).append(callback)

    def _previous_clean_status(self, ib_order_id: str) -> str:
        """Return the last non-Cancelled status this wrapper saw for the
        order. Used to patch trade.orderStatus.status during verify-pending
        so direct readers (get_order_status, walker polls) don't see
        ib_async's mutated 'Cancelled' field.

        Default of 'Submitted' is the safe lower bound: ib_async only
        synthesizes Cancelled events for orders it tracks as live, and
        such orders are by definition past PendingSubmit / PreSubmitted.
        """
        return self._previous_clean_status_map.get(ib_order_id, "Submitted")

    def _on_order_status(self, trade: Trade) -> None:
        """Handle order status change event from IB and dispatch to callbacks.

        When the status is terminal (Filled, Cancelled, Inactive), callbacks
        for that order are dispatched and then removed to prevent unbounded
        growth over long sessions.
        """
        ib_order_id = str(trade.order.orderId)
        status = trade.orderStatus.status
        why_held = getattr(trade.orderStatus, "whyHeld", "") or ""
        remaining = trade.orderStatus.remaining
        perm_id = trade.order.permId
        filled = trade.orderStatus.filled

        logger.debug(
            '{"event": "IB_STATUS_CHANGE", "ib_order_id": "%s", '
            '"symbol": "%s", "status": "%s", "filled": %s, '
            '"remaining": %s, "why_held": "%s", "perm_id": %s}',
            ib_order_id, trade.contract.symbol, status,
            filled, remaining, why_held, perm_id,
        )

        # IB sometimes fires a spurious `Cancelled` status with perm_id=0 when
        # it rejects some order attribute (e.g. unsupported TIF combined with
        # a destination) and re-routes the order with a corrected attribute.
        # The resulting sequence is:
        #   Cancelled (perm_id=0, filled=0, remaining=0, ValidationError)
        #   → PreSubmitted → Submitted → Filled (with a real perm_id)
        # Treating that first Cancelled as terminal removes the per-order
        # fill callback, which then never fires on the real fill. Skip the
        # auto-cleanup when perm_id is 0 and nothing filled — the order has
        # not actually reached the exchange yet.
        is_prerouting_cancel = (
            status == "Cancelled"
            and perm_id == 0
            and (filled or 0) == 0
        )

        if is_prerouting_cancel:
            # Swallow — the order has not reached the exchange yet and will be
            # reissued momentarily. Propagating a "Cancelled" here would make
            # status listeners mark the order dead.
            logger.debug(
                '{"event": "IB_PREROUTING_CANCEL_IGNORED", "ib_order_id": "%s"}',
                ib_order_id,
            )
            return

        # Universal verify-cancel gate. ib_async synthesizes a Cancelled
        # status (and mutates trade.orderStatus.status="Cancelled") from
        # any non-warning error on a live trade — including modify-
        # rejection errors where IB's actual behavior is "modify failed,
        # order still live" (wrapper.py:1657-1668; ib_insync issue #502;
        # GH #48). The wrapper acts as the gate: every Cancelled goes to
        # IB authoritatively via reqOpenOrdersAsync. If still open at IB,
        # we suppress callback dispatch AND patch trade.orderStatus.status
        # back to the last clean value so direct readers (get_order_status,
        # walker polls) don't see ib_async's mutated field. ib_async will
        # overwrite the patched value on the next real wire status; if
        # verify confirms the cancel was real, we restore "Cancelled" and
        # dispatch.
        if status in ("Cancelled", "ApiCancelled"):
            err_code = (
                getattr(trade.log[-1], "errorCode", None)
                if trade.log else None
            )
            patched_to = self._previous_clean_status(ib_order_id)
            trade.orderStatus.status = patched_to
            logger.info(
                '{"event": "IB_CANCEL_VERIFY_DEFERRED", '
                '"ib_order_id": "%s", "code": %s, "patched_to": "%s"}',
                ib_order_id, err_code, patched_to,
            )
            _spawn_background(self._verify_cancel(trade, ib_order_id, err_code))
            return

        # Non-Cancelled status: record it as the last clean value for
        # this order, so a future synthesized Cancelled can patch back
        # to the right "alive" state (PreSubmitted vs Submitted vs ...).
        self._previous_clean_status_map[ib_order_id] = status

        self._dispatch_status_to_callbacks(trade, ib_order_id, status)

    def _dispatch_status_to_callbacks(
        self, trade: Trade, ib_order_id: str, status: str,
    ) -> None:
        """Dispatch an order-status update to registered callbacks.

        Funnel through the per-order lock — critical here, because a terminal
        status that overtakes a still-queued fill would terminalize the
        ledger with under-counted fills and leave orphan position in IB
        (PSQ incident, 2026-04-21).
        """
        for cb in self._status_callbacks.get(ib_order_id, []):
            _spawn_background(self._dispatch_ordered(
                ib_order_id, cb, ib_order_id, status,
            ))
        for cb in self._status_callbacks.get("_GLOBAL", []):
            _spawn_background(self._dispatch_ordered(
                ib_order_id, cb, ib_order_id, status,
            ))

        # Auto-cleanup after terminal status dispatch.
        if status in self._TERMINAL_STATUSES:
            self.unregister_callbacks(ib_order_id)

    async def _verify_cancel(
        self, trade: Trade, ib_order_id: str, err_code: int | None,
    ) -> None:
        """Verify a suspect Cancelled status against IB's open-orders list.

        ib_async manufactures Cancelled status events for some modify-rejection
        errors that leave the underlying order live on the exchange (see
        ``_on_order_status``). This routine asks IB authoritatively whether
        the order is still open. If yes, the synthetic Cancelled is suppressed
        — the trade.orderStatus.status was already patched back to the
        previous clean value in _on_order_status before this verify was
        scheduled. If no, we restore "Cancelled" on the Trade field and
        dispatch as terminal.

        On query failure we default to suppress: a missed cancel surfaces via
        the engine's existing 120s active+passive timeout with no orphan
        position, while a missed fill leaves money exposed (GH #48).
        """
        try:
            await self._throttle()
            open_trades = await self.__ib.reqOpenOrdersAsync()
            still_open = any(
                str(t.order.orderId) == ib_order_id for t in open_trades
            )
        except Exception:
            logger.exception(
                '{"event": "IB_CANCEL_VERIFY_FAILED", '
                '"ib_order_id": "%s", "code": %s, "default": "suppress"}',
                ib_order_id, err_code,
            )
            still_open = True

        if still_open:
            logger.warning(
                '{"event": "IB_CANCEL_SUPPRESSED_OPEN_AT_IB", '
                '"ib_order_id": "%s", "code": %s}',
                ib_order_id, err_code,
            )
            return  # patch stays — ib_async will overwrite on next real status

        # Race: the real terminal may have landed via _on_order_status during
        # the IB round-trip. Filled goes through this same method and
        # dispatches synchronously, so trade.orderStatus.status reflects it.
        # Re-check before propagating a stale Cancelled that would re-fire
        # callbacks on an already-Filled order.
        current = trade.orderStatus.status
        if current == "Filled":
            logger.info(
                '{"event": "IB_CANCEL_SUPERSEDED_BY_FILL", '
                '"ib_order_id": "%s", "code": %s}',
                ib_order_id, err_code,
            )
            return

        # Verified: cancel was real. Restore "Cancelled" on the Trade
        # field (we patched it to the previous clean status earlier) so
        # direct readers see the truth, then dispatch as terminal.
        trade.orderStatus.status = "Cancelled"
        logger.info(
            '{"event": "IB_CANCEL_VERIFIED_TERMINAL", '
            '"ib_order_id": "%s", "code": %s}',
            ib_order_id, err_code,
        )
        self._dispatch_status_to_callbacks(trade, ib_order_id, "Cancelled")
