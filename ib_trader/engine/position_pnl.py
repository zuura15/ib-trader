"""Per-position P&L from IB (reqPnLSingle) attached to the positions cache.

Pure helpers plus one async subscription sync. IB is the source of truth
for daily / unrealized / realized P&L; nothing here recomputes it.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Callable

from ib_trader.logging_.alerts import log_and_alert

logger = logging.getLogger(__name__)

# Security types whose IB ``avgCost`` is total cost per contract
# (price x multiplier) rather than a per-unit price.
_MULTIPLIED_COST_TYPES = frozenset({"FUT", "OPT", "FOP"})
_DERIVED_PRICE_TYPES = frozenset({"OPT", "FOP"})


def _dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def normalize_avg_cost(avg_cost_raw: Decimal, sec_type: str, multiplier) -> Decimal:
    """Per-unit average cost: IB's FUT/OPT/FOP avgCost divided by the multiplier.

    Keeps the panel's cost column in the same units as the price column
    (an option bought at 33.86 shows 33.86, not 3385.95).
    """
    if sec_type not in _MULTIPLIED_COST_TYPES:
        return avg_cost_raw
    mult = _dec(multiplier)
    if mult is None or mult <= 0:
        return avg_cost_raw
    return avg_cost_raw / mult


def with_ib_pnl(
    positions: list[dict], get_pnl: Callable[[int], dict | None],
) -> list[dict]:
    """Return copies of ``positions`` with IB's per-position P&L attached.

    Adds ``daily_pnl``, ``unrealized_pnl``, ``realized_pnl`` and
    ``total_pnl`` (unrealized + realized) as decimal strings, or None
    when IB has not reported them. Options carry no streaming quote, so
    when ``market_price`` is missing it is derived from IB's market
    value: value / (quantity x multiplier).
    """
    out: list[dict] = []
    for p in positions:
        con_id = p.get("con_id")
        pnl = get_pnl(con_id) if con_id else None
        if not pnl:
            out.append(p)
            continue
        daily = pnl.get("daily_pnl")
        unrealized = pnl.get("unrealized_pnl")
        realized = pnl.get("realized_pnl")
        # IB leaves realized unset (sentinel -> None) on positions with no
        # closes. Once it is reporting the position, that means zero.
        if realized is None and unrealized is not None:
            realized = Decimal("0")
        total = unrealized + realized if unrealized is not None else None
        row = {
            **p,
            "daily_pnl": None if daily is None else str(daily),
            "unrealized_pnl": None if unrealized is None else str(unrealized),
            "realized_pnl": None if realized is None else str(realized),
            "total_pnl": None if total is None else str(total),
        }
        sec_type = (p.get("sec_type") or "").upper()
        if sec_type in _DERIVED_PRICE_TYPES and not p.get("market_price"):
            price = _price_from_value(pnl.get("value"), p.get("quantity"), p.get("multiplier"))
            if price is not None:
                row["market_price"] = str(price)
        out.append(row)
    return out


def _price_from_value(value, quantity, multiplier) -> Decimal | None:
    val = _dec(value)
    qty = _dec(quantity)
    mult = _dec(multiplier) or Decimal("1")
    if val is None or qty is None or qty == 0 or mult <= 0:
        return None
    price = val / (qty * mult)
    if price <= 0:
        return None
    return price.quantize(Decimal("0.0001"))


async def sync_pnl_subscriptions(
    ib, previous: list[dict], current: list[dict], redis=None,
) -> None:
    """Subscribe IB P&L for every held position; cancel for ones now gone.

    ``subscribe_pnl_single`` is idempotent, so calling this on every
    positions refresh also re-establishes subscriptions after a reconnect.
    """
    held = {
        p["con_id"]: p.get("account_id") or ""
        for p in current if p.get("con_id")
    }
    for con_id, account in held.items():
        try:
            await ib.subscribe_pnl_single(account, con_id)
        except Exception:
            # Display-only data (the row shows "—" without it), so WARNING
            # rather than CATASTROPHIC; dedup so the 30 s poll can't spam.
            await log_and_alert(
                redis=redis, trigger="PNL_SINGLE_SUBSCRIBE_FAILED",
                message=f"IB P&L subscription failed for contract {con_id}",
                extra={"con_id": con_id},
                dedup_key=f"PNL_SINGLE_SUBSCRIBE_FAILED:{con_id}",
            )
    for p in previous:
        con_id = p.get("con_id")
        if con_id and con_id not in held:
            try:
                await ib.unsubscribe_pnl_single(con_id)
            except Exception:
                await log_and_alert(
                    redis=redis, trigger="PNL_SINGLE_UNSUBSCRIBE_FAILED",
                    message=f"IB P&L unsubscribe failed for contract {con_id}",
                    extra={"con_id": con_id},
                    dedup_key=f"PNL_SINGLE_UNSUBSCRIBE_FAILED:{con_id}",
                )
