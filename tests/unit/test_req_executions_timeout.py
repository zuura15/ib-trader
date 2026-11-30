"""Regression: req_recent_executions is bounded across a Gateway disconnect.

Incident 2026-11-29: reqExecutions was in flight when the futures
watchdog reconnected IB. IB never answered, the await never returned,
and the P&L sweep loop stopped for good — the LIFO basis froze and every
later futures close showed P&L off long-gone lots.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from ib_trader.ib.insync_client import InsyncClient


@pytest.mark.asyncio
async def test_req_recent_executions_times_out_instead_of_hanging():
    client = InsyncClient(host="127.0.0.1", port=4002, client_id=9999,
                          account_id="DU0", min_call_interval_ms=0,
                          order_snapshot_timeout=0.05)
    ib = MagicMock()

    async def _never(_filter):
        await asyncio.Event().wait()

    ib.reqExecutionsAsync = _never
    client._InsyncClient__ib = ib
    out = await asyncio.wait_for(client.req_recent_executions(24.0), timeout=2.0)
    assert out == []
