"""Engine service CLI entry point.

The engine is the sole process with an IB broker connection. All other
processes (bot runner, API, REPL) communicate via Redis streams/keys
and the engine's internal HTTP API.

The engine:
  1. Receives IB push callbacks (ticks, fills, status, positions)
  2. Publishes to Redis streams + sets Redis keys (immediate)
  3. Writes to SQLite for audit (observational, not gating)
  4. Runs the reconciler for startup recovery and sanity checks
  5. Hosts the internal HTTP API for order placement

Usage:
    ib-engine                      # auto-detect paper vs live from Gateway
    ib-engine --force-mode live    # assert the Gateway must be live, else exit
    ib-engine --db trader.db
"""
import asyncio
import json
import logging
import os
import signal
from pathlib import Path

# Module-level event signaling that a command completed and positions should refresh.
position_refresh_event = asyncio.Event()

import click

from ib_trader.config.loader import load_env, load_settings, load_symbols, check_file_permissions
from ib_trader.config.context import AppContext
from ib_trader.data.repository import (
    TradeRepository, RepriceEventRepository,
    ContractRepository, HeartbeatRepository, AlertRepository,
    create_db_engine, create_session_factory, init_db,
)
from ib_trader.data.repositories.transaction_repository import TransactionRepository
from ib_trader.data.repositories.pending_command_repository import PendingCommandRepository
from ib_trader.data.repositories.bot_repository import BotRepository, BotEventRepository
from ib_trader.data.repositories.bot_trade_repository import BotTradeRepository
from ib_trader.data.repositories.template_repository import OrderTemplateRepository
from ib_trader.data.repositories.execution_archive_repository import ExecutionArchiveRepository
from ib_trader.engine.tracker import OrderTracker
from ib_trader.engine.position_pnl import normalize_avg_cost, sync_pnl_subscriptions
from ib_trader.logging_.logger import setup_logging

logger = logging.getLogger(__name__)

# Retain references to fire-and-forget asyncio tasks so the loop's weakref
# collection doesn't cancel them mid-flight. See Python docs on create_task.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro) -> asyncio.Task:
    """Create an asyncio task, track it, and auto-discard on completion."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


@click.command()
@click.option("--db", default="trader.db", help="SQLite database path")
@click.option("--env", default=".env", help="Environment file path")
@click.option("--settings", "settings_path", default="config/settings.yaml",
              help="Settings YAML path")
@click.option("--symbols", "symbols_path", default="config/symbols.yaml",
              help="Symbols whitelist path")
@click.option(
    "--force-mode",
    type=click.Choice(["paper", "live"]),
    default=None,
    help=(
        "Assert the detected Gateway mode must match this value. "
        "Without this flag the engine auto-detects from the Gateway's "
        "managedAccounts (DU*=paper, else live)."
    ),
)
def main(db: str, env: str, settings_path: str, symbols_path: str,
         force_mode: str | None):
    """IB Trader Engine Service — central command execution loop."""
    setup_logging()
    # Mirror trade-relevant JSON events into the log_events SQLite
    # table on a background thread. See ib_trader/logging_/db_sink.py.
    from ib_trader.logging_.db_sink import install_db_sink
    install_db_sink(db)

    # Load configuration (same pattern as REPL and daemon)
    env_vars = load_env(env)
    # .env secrets must also reach os.environ — the direction
    # providers (and anything else reading the process env) never saw
    # keys that lived only in the env_vars dict. Process env wins.
    from ib_trader.config.loader import export_env_to_process
    export_env_to_process(env_vars)
    settings = load_settings(settings_path)
    symbols = load_symbols(symbols_path)

    settings["ib_host"] = env_vars.get("IB_HOST", settings.get("ib_host", "127.0.0.1"))
    # Default client ID is hostname-derived (1 for prod box, 2 for dev)
    # so two boxes connecting to the same Gateway don't collide on the
    # client-ID slot. IB_CLIENT_ID env var still overrides if set.
    from ib_trader.config import environment
    settings["ib_client_id"] = int(env_vars.get(
        "IB_CLIENT_ID", environment.default_client_id(),
    ))

    # Probe the Gateway and detect paper/live from managedAccounts before
    # the engine enters its main loop. This sets settings["ib_port"],
    # settings["ib_market_data_type"], settings["account_mode"], and
    # returns the account_id to trade under.
    from ib_trader.ib.gateway_probe import (
        load_candidates, probe_gateway, pick_account, pick_market_data_type,
    )
    candidates = load_candidates(settings)
    probe_timeout = float(settings.get("ib_probe_timeout", 2.0))
    try:
        result = asyncio.run(probe_gateway(
            settings["ib_host"], candidates, settings["ib_client_id"],
            timeout=probe_timeout,
        ))
    except RuntimeError as e:
        raise SystemExit(str(e)) from e

    if force_mode and result.mode != force_mode:
        raise SystemExit(
            f"--force-mode={force_mode!r} but Gateway reports mode={result.mode!r} "
            f"(accounts={result.accounts}). Refusing to start."
        )

    account_id = pick_account(result.mode, env_vars, result.accounts)
    settings["ib_port"] = result.port
    settings["ib_market_data_type"] = pick_market_data_type(result.mode, env_vars, settings)
    settings["account_mode"] = result.mode
    logger.info(
        '{"event": "ENGINE_MODE_DETECTED", "mode": "%s", "port": %d, '
        '"label": "%s", "account_id": "%s"}',
        result.mode, result.port, result.label, account_id,
    )
    print(
        f"[ENGINE] Detected {result.mode} mode on {result.label} "
        f"(port {result.port}), account {account_id}."
    )

    # Check DB permissions
    if Path(db).exists():
        try:
            check_file_permissions(db, 0o600, "SQLite database")
        except Exception as e:
            logger.warning('{"event": "DB_PERMISSION_WARNING", "error": "%s"}', str(e))

    # Create engine and session factory
    db_url = f"sqlite:///{db}"
    engine = create_db_engine(db_url)
    init_db(engine)
    session_factory = create_session_factory(engine)

    # Create IB client
    from ib_trader.ib.insync_client import InsyncClient
    ib_client = InsyncClient(
        host=settings["ib_host"],
        port=settings["ib_port"],
        client_id=settings["ib_client_id"],
        account_id=account_id,
        min_call_interval_ms=settings["ib_min_call_interval_ms"],
        market_data_type=settings["ib_market_data_type"],
        order_snapshot_timeout=settings.get("ib_order_snapshot_timeout", 15),
        completed_orders_cooldown=settings.get("ib_completed_orders_cooldown", 300),
    )

    # Assemble AppContext
    ctx = AppContext(
        ib=ib_client,
        trades=TradeRepository(session_factory),
        reprice_events=RepriceEventRepository(session_factory),
        contracts=ContractRepository(session_factory),
        heartbeats=HeartbeatRepository(session_factory),
        alerts=AlertRepository(session_factory),
        tracker=OrderTracker(),
        settings=settings,
        account_id=account_id,
        transactions=TransactionRepository(session_factory),
        pending_commands=PendingCommandRepository(session_factory),
        bots=BotRepository(session_factory),
        bot_events=BotEventRepository(session_factory),
        bot_trades=BotTradeRepository(session_factory),
        templates=OrderTemplateRepository(session_factory),
        executions_archive=ExecutionArchiveRepository(session_factory),
    )

    asyncio.run(run_engine(ctx, symbols))


async def run_engine(ctx: AppContext, symbols: list[str]) -> None:
    """Main engine service coroutine."""
    pid = os.getpid()
    retry_interval = ctx.settings.get("ib_connect_retry_seconds", 10)

    # Write heartbeat
    ctx.heartbeats.upsert("ENGINE", pid)
    logger.info('{"event": "ENGINE_STARTED", "pid": %d}', pid)
    print(f"[ENGINE] Started (pid={pid}). Connecting to IB Gateway...")

    # Graceful shutdown: cancel only the main task (not all tasks) so
    # CancelledError propagates through whatever await is active and the
    # finally block runs. Idempotent guard prevents duplicate signals
    # from re-cancelling during cleanup.
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    shutting_down = False

    def request_shutdown():
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        print("[ENGINE] Shutting down gracefully...")
        logger.info('{"event": "SHUTDOWN_REQUESTED"}')
        main_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, request_shutdown)

    bg_tasks: list[asyncio.Task] = []
    try:
        # Connect to IB with retry loop
        await _connect_with_retry(ctx, retry_interval)

        # Wire the IB-disconnect callback so a dead Gateway is surfaced
        # as a CATASTROPHIC alert (visible in the frontend Alerts pane and
        # console pane via the existing WebSocket alerts channel).
        # The connect callback auto-resolves the alert on reconnect.
        if hasattr(ctx.ib, "set_disconnect_callback"):
            ctx.ib.set_disconnect_callback(lambda: _raise_ib_disconnect_alert(ctx))
        if hasattr(ctx.ib, "set_connect_callback"):
            # Chain two on-connect actions:
            #   1. Clear the IB_GATEWAY_RECONNECTING alert (legacy behaviour).
            #   2. Re-issue every market-data subscription. The engine's local
            #      _streaming dict was wiped at disconnect (see
            #      insync_client._on_disconnected); without re-subscribing
            #      here, the engine reconnects with 0 tickers and the
            #      tick-publisher silently goes dormant — the failure we
            #      saw across the IB Gateway 02:15 PT self-restart.
            ctx.ib.set_connect_callback(
                lambda: (
                    _resolve_ib_disconnect_alert(ctx),
                    _spawn_background(_resubscribe_all_after_reconnect(ctx)),
                ),
            )

        # Fail fast if the configured account_id isn't one the Gateway
        # can actually trade. IB authenticates at the session level, so
        # a connect() success alone doesn't confirm we can place orders
        # on the account we think we're using.
        _validate_account_id(ctx)

        print("[ENGINE] Connected to IB Gateway.")

        # Warm contract cache
        for symbol in symbols:
            try:
                await ctx.ib.qualify_contract(symbol)
            except Exception:
                logger.warning('{"event": "CONTRACT_WARM_FAILED", "symbol": "%s"}', symbol)

        print(f"[ENGINE] Warmed {len(symbols)} contracts. Processing commands...")

        # --- Crash recovery for pending_commands audit rows ---
        # execute_single_command writes RUNNING audit rows that would otherwise
        # stay RUNNING forever if the engine died mid-command. Clean them up
        # before the internal HTTP API starts accepting new commands.
        from ib_trader.engine.service import recover_stale_commands
        stale_count = recover_stale_commands(ctx)
        if stale_count:
            print(f"[ENGINE] Recovered {stale_count} stale command(s) from previous crash.")
            logger.warning(json.dumps({
                "event": "STALE_COMMANDS_FOUND", "count": stale_count,
            }))

        # --- Redis setup (required) ---
        redis_url = ctx.settings.get("redis_url", "redis://localhost:6379/0")
        from ib_trader.redis.client import get_redis
        redis = await get_redis(redis_url)
        ctx.redis = redis
        print("[ENGINE] Connected to Redis.")

        # Clear stale IB-reconnect alerts from a PREVIOUS engine
        # process. The connect callback only resolves these on a
        # reconnect within one process lifetime, so an alert raised by
        # an engine that was killed mid-reconnect (e.g. the Gateway was
        # restarted, then ``make prod`` restarted the stack) survived
        # in alerts:active forever and kept the frontend's "Gateway
        # disconnected — trading paused" banner up while everything was
        # actually healthy (live 2026-10-01, banner stale since the
        # morning Gateway restarts). We are IB-connected by this point
        # in startup, so any reconnect alert is stale by definition.
        _resolve_ib_disconnect_alert(ctx)

        # --- Publish engine session metadata ---
        # /api/status reads this so the UI header reports what the engine
        # is actually connected to (paper vs live) rather than parsing
        # .env. The account_mode flag was set from the CLI --paper/--live
        # choice; account_id was picked from the matching env key.
        from datetime import datetime as _dt, timezone as _tz
        from ib_trader.redis.state import StateStore, StateKeys
        _store = StateStore(redis)
        await _store.set(StateKeys.engine_session(), {
            "account_id": ctx.account_id,
            "account_mode": ctx.settings.get("account_mode", "unknown"),
            "port": ctx.settings.get("ib_port"),
            "host": ctx.settings.get("ib_host"),
            "connected_at": _dt.now(_tz.utc).isoformat(),
        })
        logger.info(
            '{"event": "ENGINE_SESSION_PUBLISHED", "account_mode": "%s", '
            '"port": %s, "account_id": "%s"}',
            ctx.settings.get("account_mode"), ctx.settings.get("ib_port"),
            ctx.account_id,
        )

        # --- Subscribe to watchlist symbols for tick publishing ---
        # Live watchlist comes from Redis (seeded from YAML on first run);
        # chart-bot contracts are auto-anchored so their quote subs never
        # lapse regardless of the operator watchlist.
        from ib_trader.config.watchlist_runtime import (
            resolve_watchlist_symbols, chart_anchor_sec_types,
        )
        from ib_trader.repl.commands import watch_contract_spec
        _operator_syms = await resolve_watchlist_symbols(ctx.redis)
        anchor_types = chart_anchor_sec_types()
        watchlist_symbols = list(dict.fromkeys(_operator_syms + list(anchor_types)))
        watchlist_subscribed = 0
        for sym in watchlist_symbols:
            try:
                # Detect IB-paste FUT form (e.g. ``MESM6``) so MES futures
                # in the watchlist qualify as FUT instead of failing the
                # default STK qualify path.
                sec_type, exchange, currency = watch_contract_spec(
                    sym, anchor_types.get(sym),
                )
                info = await ctx.ib.qualify_contract(
                    sym, sec_type=sec_type, exchange=exchange, currency=currency,
                )
                # count_ref=False — watchlist is an ambient lifetime
                # subscription (no paired unsubscribe), so don't take
                # a refcount slot.
                await ctx.ib.subscribe_market_data(info["con_id"], sym, count_ref=False)
                watchlist_subscribed += 1
            except Exception:
                logger.warning('{"event": "WATCHLIST_SUB_FAILED", "symbol": "%s"}', sym)
        print(f"[ENGINE] Subscribed to {watchlist_subscribed} watchlist symbols.")

        # --- Load current IB positions into in-memory cache ---
        count = await _refresh_positions_cache(ctx, subscribe_mktdata=True)
        print(f"[ENGINE] Published {count} IB positions to Redis.")

        # --- Start background tasks ---
        from ib_trader.engine.ib_resilience import (
            tick_silence_watchdog_loop, prophylactic_resubscribe_loop,
            futures_quote_watchdog_loop,
        )
        bg_tasks = [
            asyncio.create_task(_heartbeat_loop(ctx, pid)),

            # Event relay: IB callbacks → Redis streams + keys
            asyncio.create_task(_event_relay_loop(ctx)),

            # Tick publisher: streaming ticks → Redis
            asyncio.create_task(_tick_publisher_loop(ctx)),

            # Position poll: 30s fallback for when positionEvent stops
            asyncio.create_task(_position_poll_loop(ctx)),
            # orders:open ⇄ IB truth sweep (#98): catches missed status
            # events, TWS-placed orders, and purges zombie rows.
            asyncio.create_task(_orders_open_ib_sync_loop(ctx)),
            # Directional callout pilot (#100) — no-ops unless
            # direction_symbols is configured.
            asyncio.create_task(_direction_callout_loop(ctx)),

            # Realized-P&L rollup: per-contract 24h + today figures for the
            # chart panes, swept from IB executions (incl. manual TWS).
            asyncio.create_task(_pnl_rollup_loop(ctx)),

            # Tick-silence watchdog: detect quote-stream stalls within ~60 s
            # instead of waking up hours later to discover stale prices.
            asyncio.create_task(tick_silence_watchdog_loop(ctx)),
            # Per-contract futures watchdog: the heartbeat above stays fresh
            # while stocks tick, so it misses futures-only stalls. This one
            # alerts and reconnects IB once when a FUT stream goes dark.
            asyncio.create_task(futures_quote_watchdog_loop(ctx)),

            # Hourly prophylactic resubscribe: cancels + re-issues every
            # market-data subscription to unstick IB-side parked symbols
            # during idle periods. Mimics what a Gateway restart does
            # per-symbol, without dropping the socket. See
            # prophylactic_resubscribe_loop docstring for the failure
            # mode it addresses.
            asyncio.create_task(prophylactic_resubscribe_loop(ctx)),
        ]

        # Internal HTTP API — bind BEFORE the startup reconcile so a
        # slow or wedged IB snapshot can't keep the API/UI/bots locked
        # out (2026-10-01: reconcile hung on a snapshot collision and
        # 8081 never bound; everything downstream showed
        # connect_refused until the engine was killed).
        from ib_trader.engine.internal_api import start_internal_api
        internal_port = ctx.settings.get("engine_internal_port", 8081)
        api_task = await start_internal_api(ctx, port=internal_port)
        bg_tasks.append(api_task)
        # Give uvicorn time to bind the socket before bots try to connect
        await asyncio.sleep(1)
        print(f"[ENGINE] Internal API on 127.0.0.1:{internal_port}")

        # Reconciler: startup recovery + sanity checks
        from ib_trader.engine.reconciler import Reconciler
        reconciler = Reconciler(
            ctx.ib, redis,
            sanity_interval=ctx.settings.get("reconciler_sanity_interval", 60),
            snapshot_timeout=ctx.settings.get("reconciler_snapshot_timeout", 30),
        )
        await reconciler.startup_reconcile()
        bg_tasks.append(asyncio.create_task(reconciler.run_sanity_loop()))
        print("[ENGINE] Reconciler started.")

        # All command producers (bots, API, REPL) use the HTTP API.
        # No more polling loop. Keep the engine alive.
        print("[ENGINE] Ready. All commands via HTTP API.")
        await asyncio.Event().wait()  # Block forever until cancelled

    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        for t in bg_tasks:
            t.cancel()
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        ctx.heartbeats.delete("ENGINE")
        try:
            await asyncio.shield(ctx.ib.disconnect())
        except Exception as e:
            logger.debug("IB disconnect failed during cleanup", exc_info=e)
        try:
            from ib_trader.redis.client import close_redis
            await close_redis()
        except Exception as e:
            logger.debug("redis close failed during cleanup", exc_info=e)
        print("[ENGINE] Stopped.")
        logger.info('{"event": "ENGINE_STOPPED"}')


async def _connect_with_retry(ctx: AppContext, retry_interval: int = 10) -> None:
    """Keep trying to connect to IB Gateway until successful.

    Prints a clear message every retry so the operator knows what's happening.
    """
    attempt = 0
    host = ctx.settings.get("ib_host", "127.0.0.1")
    port = ctx.settings.get("ib_port", 4001)

    while True:
        attempt += 1
        try:
            await ctx.ib.connect()
            logger.info('{"event": "IB_CONNECTED", "attempt": %d}', attempt)
            return
        except (KeyboardInterrupt, asyncio.CancelledError):
            raise  # Let shutdown propagate — don't retry on deliberate stop
        except Exception as e:
            msg = (
                f"[ENGINE] IB Gateway not reachable at {host}:{port} "
                f"(attempt {attempt}). Retrying in {retry_interval}s... "
                f"({e})"
            )
            print(msg)
            logger.warning(
                '{"event": "IB_CONNECT_RETRY", "attempt": %d, "host": "%s", '
                '"port": %d, "error": "%s"}',
                attempt, host, port, str(e),
            )
            await asyncio.sleep(retry_interval)


def _validate_account_id(ctx: AppContext) -> None:
    """Fail fast if the configured account_id isn't in the Gateway's
    managed-accounts list.

    IB Gateway authenticates per-session (the user logs in through the
    Gateway UI). A successful connect() proves the Gateway is reachable
    but says nothing about whether our configured account_id matches.
    If it doesn't, orders get rejected on submission — sometimes with
    a useful error, sometimes silently routed to the logged-in account.
    Either way it's a footgun. Catch it here instead.
    """
    try:
        managed = list(ctx.ib.managed_accounts())
    except Exception as e:
        logger.error(
            '{"event": "MANAGED_ACCOUNTS_READ_FAILED", "error": "%s"}', str(e),
        )
        raise SystemExit(
            f"Could not read managedAccounts from IB: {e}. Refusing to start."
        ) from e
    if not managed:
        raise SystemExit(
            "Gateway reported no managed accounts. Check that Gateway is "
            "logged in and the API client has account permissions."
        )
    if ctx.account_id not in managed:
        logger.error(
            '{"event": "ACCOUNT_ID_MISMATCH", "configured": "%s", '
            '"gateway_managed": %s}',
            ctx.account_id, json.dumps(managed),
        )
        raise SystemExit(
            f"Configured account_id {ctx.account_id!r} is NOT in the "
            f"Gateway's managed accounts {managed}. Fix IB_ACCOUNT_ID / "
            f"IB_ACCOUNT_ID_PAPER in .env or switch Gateway accounts. "
            f"Refusing to start — orders would otherwise be silently "
            f"rejected or mis-routed."
        )
    logger.info(
        '{"event": "ACCOUNT_ID_VALIDATED", "account_id": "%s", '
        '"managed_accounts": %s}',
        ctx.account_id, json.dumps(managed),
    )


# Reconnect policy on an unexpected IB Gateway drop.
# Backoff schedule (seconds between attempts): 2, 4, 8, 16, 30, 60, 60, 60...
# After ``_RECONNECT_CATASTROPHIC_AFTER_SEC`` of unsuccessful retries the
# WARNING is escalated to CATASTROPHIC; retries continue every 60s until
# the connection comes back or the engine shuts down.
_RECONNECT_INITIAL_BACKOFF_SEC: float = 2.0
_RECONNECT_MAX_BACKOFF_SEC: float = 60.0
_RECONNECT_CATASTROPHIC_AFTER_SEC: float = 300.0  # 5 minutes


def _raise_ib_disconnect_alert(ctx: AppContext) -> None:
    """Kick off the reconnect-with-backoff loop on an unexpected drop.

    Called synchronously from the ib_async event-loop callback in
    InsyncClient (so it must be fast: spawn a task, return). The loop
    publishes a WARNING ``IB_GATEWAY_RECONNECTING`` alert immediately so
    the UI shows a non-blocking "reconnecting…" indicator, then tries
    ``ctx.ib.connect()`` with exponential backoff. If the connection
    doesn't come back within 5 minutes, the alert is escalated to a
    CATASTROPHIC ``IB_GATEWAY_DISCONNECTED`` (which the UI overlays as
    a blocking modal) and retries continue.

    Dedupe: a single live reconnect task at a time. A flapping
    connection re-enters the callback but the in-flight task remains.
    """
    if getattr(ctx, "_ib_reconnect_task", None) is not None:
        existing = ctx._ib_reconnect_task
        if existing is not None and not existing.done():
            return
    # ``ctx`` is a plain dataclass-like object (``AppContext``); use
    # setattr to stash a private attribute without touching its schema.
    ctx._ib_reconnect_task = _spawn_background(_reconnect_with_backoff(ctx))


async def _reconnect_with_backoff(ctx: AppContext) -> None:
    """Reconnect loop with exponential backoff + escalating severity.

    Publishes the WARNING ``IB_GATEWAY_RECONNECTING`` alert up front,
    retries ``ctx.ib.connect()`` with backoff 2s → 4s → ... → 60s, and
    after ``_RECONNECT_CATASTROPHIC_AFTER_SEC`` of failures fires the
    CATASTROPHIC ``IB_GATEWAY_DISCONNECTED`` on top. Both alerts are
    cleared on successful reconnect via the connectedEvent callback
    (``_resolve_ib_disconnect_alert``).
    """
    from ib_trader.logging_.alerts import fire_and_forget_alert
    redis = ctx.redis

    async def _fire_reconnecting_alert():
        import json as _json
        try:
            from ib_trader.redis.state import StateKeys as _SK
            active = await redis.hgetall(_SK.alerts_active()) if redis else {}
        except Exception:
            logger.exception('{"event": "IB_DISCONNECT_ALERT_DEDUPE_FAILED"}')
            active = {}
        for _aid, raw in (active or {}).items():
            try:
                if _json.loads(raw).get("trigger") == "IB_GATEWAY_RECONNECTING":
                    return
            except (TypeError, ValueError):
                continue
        fire_and_forget_alert(
            redis=redis,
            trigger="IB_GATEWAY_RECONNECTING",
            severity="WARNING",
            message=(
                "IB Gateway disconnected. Reconnecting with backoff — "
                "trading is paused until the connection is restored."
            ),
        )
        logger.warning(
            '{"event": "SYSTEM_ALERT_RAISED", "severity": "WARNING", '
            '"trigger": "IB_GATEWAY_RECONNECTING"}'
        )

    async def _fire_catastrophic_alert():
        import json as _json
        try:
            from ib_trader.redis.state import StateKeys as _SK
            active = await redis.hgetall(_SK.alerts_active()) if redis else {}
        except Exception:
            logger.exception('{"event": "IB_DISCONNECT_ALERT_DEDUPE_FAILED"}')
            active = {}
        for _aid, raw in (active or {}).items():
            try:
                if _json.loads(raw).get("trigger") == "IB_GATEWAY_DISCONNECTED":
                    return
            except (TypeError, ValueError):
                continue
        fire_and_forget_alert(
            redis=redis,
            trigger="IB_GATEWAY_DISCONNECTED",
            severity="CATASTROPHIC",
            message=(
                "IB Gateway connection has been down for over 5 minutes. "
                "The engine cannot place or track orders. Restart IB "
                "Gateway / TWS to reconnect."
            ),
        )
        logger.error(
            '{"event": "SYSTEM_ALERT_RAISED", "severity": "CATASTROPHIC", '
            '"trigger": "IB_GATEWAY_DISCONNECTED"}'
        )

    if redis is not None:
        await _fire_reconnecting_alert()
    else:
        logger.error(
            '{"event": "SYSTEM_ALERT_RAISED", "severity": "WARNING", '
            '"trigger": "IB_GATEWAY_RECONNECTING", '
            '"note": "redis unavailable; UI signal skipped"}'
        )

    start = asyncio.get_event_loop().time()
    backoff = _RECONNECT_INITIAL_BACKOFF_SEC
    attempt = 0
    catastrophic_fired = False

    while True:
        attempt += 1
        try:
            await asyncio.sleep(backoff)
            await ctx.ib.connect()
            logger.info(
                '{"event": "IB_RECONNECT_SUCCEEDED", "attempt": %d, '
                '"elapsed_sec": %.1f}',
                attempt, asyncio.get_event_loop().time() - start,
            )
            return  # ``_on_connected`` will clear both alerts
        except asyncio.CancelledError:
            logger.info('{"event": "IB_RECONNECT_LOOP_CANCELLED"}')
            raise
        except Exception as e:  # pylint: disable=broad-except
            elapsed = asyncio.get_event_loop().time() - start
            logger.warning(
                '{"event": "IB_RECONNECT_FAILED", "attempt": %d, '
                '"elapsed_sec": %.1f, "next_backoff_sec": %.1f, "error": %s}',
                attempt, elapsed, min(backoff * 2, _RECONNECT_MAX_BACKOFF_SEC),
                json.dumps(str(e)),
            )
            if (
                not catastrophic_fired
                and elapsed >= _RECONNECT_CATASTROPHIC_AFTER_SEC
                and redis is not None
            ):
                await _fire_catastrophic_alert()
                catastrophic_fired = True
            backoff = min(backoff * 2, _RECONNECT_MAX_BACKOFF_SEC)


_IB_RECONNECT_TRIGGERS: frozenset[str] = frozenset({
    "IB_GATEWAY_DISCONNECTED",   # CATASTROPHIC, fired after 5 min
    "IB_GATEWAY_RECONNECTING",   # WARNING, fired immediately
})


async def _resubscribe_all_after_reconnect(ctx: AppContext) -> None:
    """Re-issue every market-data subscription after an IB reconnect.

    Mirrors the startup sequence: watchlist symbols first, then held
    positions. count_ref=False everywhere so we don't bump refs we
    didn't bump originally. Best-effort — a single failed re-subscribe
    is logged but doesn't abort the rest.

    Required because ib_async loses all its subscriptions on socket
    drop and never re-issues them on its own. Without this, the engine
    reconnects but ends up holding zero tickers — the tick publisher
    silently goes dormant and the watchdog fires "no quote ticks for
    infinite" hours later.

    Idempotent — safe to call multiple times (subscribe_market_data
    short-circuits when the symbol is already in _streaming).
    """
    from ib_trader.repl.commands import watch_contract_spec

    started = asyncio.get_event_loop().time()
    watchlist_ok = watchlist_fail = 0
    pos_count = 0
    resub_mkt_ok = resub_mkt_fail = resub_bar_ok = resub_bar_fail = 0

    # Replay any subscriptions captured at disconnect FIRST. This covers
    # bot-owned feeds (e.g. chart-bot's quote + 5s bars) that aren't on
    # the watchlist and aren't tied to an open position, and would
    # otherwise be silently orphaned across the daily reconnect.
    if hasattr(ctx.ib, "resubscribe_pending"):
        try:
            (
                resub_mkt_ok, resub_mkt_fail,
                resub_bar_ok, resub_bar_fail,
            ) = await ctx.ib.resubscribe_pending()
        except Exception:
            logger.exception('{"event": "POSTRECONNECT_RESUB_PENDING_FAILED"}')

    anchor_types: dict[str, str] = {}
    try:
        # Redis watchlist + chart anchors — the same authoritative list
        # the startup loop uses. Previously read the YAML SEED, which
        # goes stale the moment the operator edits the list in the UI.
        from ib_trader.config.watchlist_runtime import (
            resolve_watchlist_symbols, chart_anchor_sec_types,
        )
        _operator_syms = await resolve_watchlist_symbols(ctx.redis)
        anchor_types = chart_anchor_sec_types()
        symbols = list(dict.fromkeys(_operator_syms + list(anchor_types)))
    except Exception:
        logger.exception('{"event": "POSTRECONNECT_WATCHLIST_LOAD_FAILED"}')
        symbols = []
    for sym in symbols:
        try:
            sec_type, exchange, currency = watch_contract_spec(
                sym, anchor_types.get(sym),
            )
            info = await ctx.ib.qualify_contract(
                sym, sec_type=sec_type, exchange=exchange, currency=currency,
            )
            await ctx.ib.subscribe_market_data(info["con_id"], sym, count_ref=False)
            watchlist_ok += 1
        except Exception:
            watchlist_fail += 1
            logger.warning(
                '{"event": "POSTRECONNECT_WATCHLIST_SUB_FAILED", "symbol": "%s"}',
                sym,
            )

    try:
        pos_count = await _refresh_positions_cache(ctx, subscribe_mktdata=True)
    except Exception:
        logger.exception('{"event": "POSTRECONNECT_POSITION_REFRESH_FAILED"}')

    elapsed = asyncio.get_event_loop().time() - started
    logger.info(
        '{"event": "POSTRECONNECT_RESUBSCRIBE_DONE", "duration_s": %.2f, '
        '"watchlist_ok": %d, "watchlist_failed": %d, "positions_touched": %d, '
        '"resub_mkt_ok": %d, "resub_mkt_failed": %d, '
        '"resub_bars_ok": %d, "resub_bars_failed": %d}',
        elapsed, watchlist_ok, watchlist_fail, pos_count,
        resub_mkt_ok, resub_mkt_fail, resub_bar_ok, resub_bar_fail,
    )


def _resolve_ib_disconnect_alert(ctx: AppContext) -> None:
    """Auto-resolve live reconnect alerts when the Gateway comes back.

    Clears BOTH the WARNING ``IB_GATEWAY_RECONNECTING`` (fired
    immediately on a drop) and the CATASTROPHIC ``IB_GATEWAY_DISCONNECTED``
    (escalation after 5 min). Called from the ib_async connectedEvent
    via InsyncClient. Stale SQLite rows are left as-is (archival only;
    the UI never reads them)."""
    redis = ctx.redis
    if redis is None:
        return

    async def _resolve():
        import json as _json
        from ib_trader.redis.state import StateKeys as _SK
        try:
            active = await redis.hgetall(_SK.alerts_active())
        except Exception:
            logger.exception('{"event": "IB_CONNECT_ALERT_RESOLVE_FAILED"}')
            return
        to_remove: list[str] = []
        for aid, raw in (active or {}).items():
            try:
                if _json.loads(raw).get("trigger") in _IB_RECONNECT_TRIGGERS:
                    to_remove.append(aid)
            except (TypeError, ValueError):
                continue
        if not to_remove:
            return
        try:
            await redis.hdel(_SK.alerts_active(), *to_remove)
            from ib_trader.redis.streams import publish_activity
            await publish_activity(redis, "alerts")
            logger.info(
                '{"event": "SYSTEM_ALERT_RESOLVED", '
                '"triggers": %s, "count": %d}',
                _json.dumps(sorted(_IB_RECONNECT_TRIGGERS)),
                len(to_remove),
            )
        except Exception:
            logger.exception('{"event": "IB_CONNECT_ALERT_RESOLVE_FAILED"}')

    _spawn_background(_resolve())


async def _refresh_positions_cache(ctx: AppContext, *, subscribe_mktdata: bool = False) -> int:
    """Fetch current IB positions into the in-memory cache.

    Returns the count of non-zero positions. On first call (startup) set
    ``subscribe_mktdata=True`` to subscribe to quotes for position symbols.
    """
    from decimal import Decimal
    from datetime import datetime, timezone
    import asyncio as _asyncio

    try:
        # Bumped to 30s — after FUT requalifies and FUT market-data
        # subscribes started piling up on startup, IB sometimes takes
        # longer than 10s to send the reqPositions END marker. The
        # cache stays fresh from positionEvent in the meantime, so a
        # late END is cosmetic.
        await ctx.ib.req_positions_async(timeout=30)
    except _asyncio.TimeoutError:
        # positionEvent keeps the cache live; the next 30s refresh
        # tick will retry. Demote to a warning so the operator sees
        # it without the full stack trace from the raised exception.
        logger.warning(
            '{"event": "POSITION_REFRESH_TIMEOUT", "note": '
            '"reqPositions END not received in 30s; positionEvent stream '
            'continues to keep the cache live"}',
        )
        return len(ctx.positions_cache)
    except Exception:
        logger.exception('{"event": "POSITION_REFRESH_FAILED"}')
        return len(ctx.positions_cache)

    positions = []
    for p in ctx.ib.get_raw_positions():
        sym = p.contract.symbol
        qty = Decimal(str(p.position))
        if qty == 0:
            continue
        avg_cost_raw = Decimal(str(p.avgCost))
        con_id = p.contract.conId
        sec_type = p.contract.secType

        # Seed the wrapper's contract cache. For FUT, re-qualify via
        # localSymbol so the cached contract has a populated exchange
        # field — IB's reqPositions hands back FUT contracts with empty
        # exchange (positions are account-wide, not exchange-specific),
        # which then makes reqMktData reject with code 321 ("Please
        # enter exchange"). STK position contracts arrive with
        # exchange=SMART already, so they go straight into the cache.
        try:
            if con_id not in ctx.ib._contract_cache:
                if sec_type == "FUT":
                    local_sym = getattr(p.contract, "localSymbol", "") or ""
                    if local_sym:
                        try:
                            await ctx.ib.qualify_contract(local_sym, sec_type="FUT")
                        except Exception as e:
                            logger.debug(
                                "FUT requalify-by-localSymbol failed for %s",
                                local_sym, exc_info=e,
                            )
                if con_id not in ctx.ib._contract_cache:
                    ctx.ib._contract_cache[con_id] = p.contract
        except Exception as e:
            logger.debug("seed contract cache failed", exc_info=e)
        expiry = getattr(p.contract, "lastTradeDateOrContractMonth", None) or None
        trading_class = getattr(p.contract, "tradingClass", None) or None
        multiplier = getattr(p.contract, "multiplier", None) or None

        # IB's `Position.avgCost` for FUT is the total cost including
        # the contract multiplier (e.g. MES filled at 6000 reports
        # avgCost=30000 because multiplier=5). Normalize to the per-unit
        # price so the UI value lines up directly with chart prices and
        # IB's order-ticket display. STK keeps avgCost as-is (multiplier
        # = 1 there).
        # OPT/FOP report the same total-per-contract figure.
        avg_cost = normalize_avg_cost(avg_cost_raw, sec_type, multiplier)

        # Enrich with live market price from the in-memory ticker
        market_price = None
        try:
            ticker_data = ctx.ib.get_ticker(con_id)
            if ticker_data:
                bid = ticker_data.get("bid")
                ask = ticker_data.get("ask")
                last = ticker_data.get("last")
                # Prefer last-trade so the positions market price matches
                # what the chart polyline and watchlist display. Fall back
                # to mid only when no trade has printed (illiquid symbols).
                if last:
                    market_price = str(last)
                elif bid and ask:
                    market_price = str(round((float(bid) + float(ask)) / 2, 4))
        except Exception as e:
            logger.debug("ticker price enrichment failed", exc_info=e)

        # IB's localSymbol (e.g. ``CLQ6``) is authoritative for the
        # contract month; deriving from the expiry date is wrong for
        # energy futures (Aug crude trades in July). Prefer it for both
        # the display and the exact-match key the chart panes use.
        local_symbol = getattr(p.contract, "localSymbol", "") or ""
        display_symbol = sym
        if sec_type == "FUT":
            try:
                from ib_trader.utils.symbol import (
                    display_from_local_symbol, format_display_symbol,
                )
                display_symbol = (
                    display_from_local_symbol(local_symbol)
                    or (format_display_symbol(sym, "FUT", expiry) if expiry else sym)
                )
            except Exception:
                display_symbol = f"{sym} {expiry}" if expiry else sym

        positions.append({
            "id": f"{sym}_{sec_type}_{con_id}",
            "account_id": p.account,
            "symbol": sym,
            "sec_type": sec_type,
            "quantity": str(qty),
            "avg_cost": str(avg_cost),
            "market_price": market_price,
            "con_id": con_id,
            "broker": "ib",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            # Epic 1 additions
            "expiry": expiry,
            "trading_class": trading_class,
            "multiplier": multiplier,
            "display_symbol": display_symbol,
            "local_symbol": local_symbol,
        })

        if subscribe_mktdata and sec_type in ("STK", "FUT"):
            try:
                # count_ref=False — positions-cache seed is one-shot
                # at startup; positionEvent handler keeps the ambient
                # subscription alive afterwards. No paired unsub.
                await ctx.ib.subscribe_market_data(con_id, sym, count_ref=False)
            except Exception as e:
                logger.debug("market data subscribe failed for %s", sym, exc_info=e)

    # Atomic swap — readers see the old list or the new list, never partial.
    previous = ctx.positions_cache
    ctx.positions_cache = positions
    # IB per-position P&L (daily / unrealized / realized). Idempotent, so
    # this poll also restores the subscriptions after a reconnect.
    await sync_pnl_subscriptions(ctx.ib, previous, positions, ctx.redis)
    return len(positions)


async def sync_orders_open_from_ib(ctx: AppContext, redis) -> tuple[int, int]:
    """Reconcile the ``orders:open`` Redis hash against IB's live open
    orders (``reqAllOpenOrders``). IB is the source of truth for
    broker-held state — the event-driven updater gives low latency, and
    this sweep corrects any drift it misses: dropped status events,
    orders placed directly in TWS, engine restarts, and zombie rows
    whose terminal event never landed (observed on prod: rows from
    June still "open" in September). #98

    Returns ``(upserts, removals)``.
    """
    import json as _json
    from datetime import datetime, timezone
    from ib_trader.redis.state import StateKeys

    key = StateKeys.orders_open()
    ib_orders = await ctx.ib.get_open_orders()
    raw = await redis.hgetall(key)
    existing: dict[str, dict] = {}
    for k, v in raw.items():
        oid_s = k.decode() if isinstance(k, bytes) else str(k)
        try:
            existing[oid_s] = _json.loads(v)
        except (_json.JSONDecodeError, TypeError):
            existing[oid_s] = {}

    def _f(v: object) -> float | None:
        """Benign numeric coercion — sentinel/None-safe."""
        if v is None:
            return None
        try:
            f = float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return f if 0 < f < 1e300 else None

    # permId → hash-key map for cross-session identity. After an engine
    # restart IB can deliver the same working order under a different —
    # or zero — client orderId (observed live 2026-09-17: a resting
    # MNQZ6 stop came back as id 0 and the sweep purged its row).
    # permId is IB's stable order identity; when a live order matches
    # an existing row's perm_id under a different key, migrate the row
    # instead of duplicating + purging.
    perm_to_key: dict[str, str] = {}
    for k2, v2 in existing.items():
        pid = v2.get("perm_id")
        if pid:
            perm_to_key[str(pid)] = k2

    upserts = 0
    seen: set[str] = set()
    for o in ib_orders:
        oid = str(o.get("ib_order_id") or "")
        sym = (o.get("local_symbol") or o.get("symbol") or "").upper()
        if not oid or oid == "0" or not sym:
            continue
        seen.add(oid)
        pid = o.get("perm_id")
        old_key = perm_to_key.get(str(pid)) if pid else None
        if old_key and old_key != oid:
            # Same order, new key (restart re-bind) — carry the old
            # row's enrichment over and drop the stale key.
            prev = existing.pop(old_key, None) or {}
            await redis.hdel(key, old_key)
        else:
            prev = existing.get(oid) or {}
        # Merge over the event-path row so enrichment keys it added
        # (orderRef, fill telemetry) survive; IB values win.
        row = dict(prev)
        sec_type = o.get("sec_type") or row.get("sec_type") or "STK"
        expiry = o.get("expiry") or row.get("expiry")
        display = row.get("display_symbol")
        if not display:
            display = sym
            if sec_type == "FUT" and expiry:
                try:
                    from ib_trader.utils.symbol import format_display_symbol
                    display = format_display_symbol(
                        o.get("symbol") or sym, "FUT", str(expiry),
                    )
                except Exception:
                    display = f"{o.get('symbol') or sym} {expiry}"
        row.update({
            "ib_order_id": oid,
            "symbol": sym,
            "side": (o.get("side") or "").upper(),
            "status": o.get("status") or "Submitted",
            "terminal": False,
            "target_qty": str(o.get("qty") or "0"),
            "filled_qty": str(o.get("qty_filled") or "0"),
            "avg_price": (
                str(o["avg_fill_price"]) if o.get("avg_fill_price") else None
            ),
            "order_type": o.get("order_type") or row.get("order_type"),
            "limit_price": _f(o.get("limit_price")),
            "stop_price": _f(o.get("stop_price")),
            "trailing_percent": _f(o.get("trailing_percent")),
            "sec_type": sec_type,
            "con_id": o.get("con_id") or row.get("con_id"),
            "expiry": expiry,
            "trading_class": o.get("trading_class") or row.get("trading_class"),
            "multiplier": o.get("multiplier") or row.get("multiplier"),
            "display_symbol": display,
            "ts": row.get("ts") or datetime.now(timezone.utc).isoformat(),
        })
        row.setdefault("orderRef", o.get("order_ref") or "")
        if pid:
            row["perm_id"] = pid
        if row != prev:
            await redis.hset(key, oid, _json.dumps(row))
            upserts += 1

    removals = 0
    for oid in list(existing):
        if oid not in seen:
            await redis.hdel(key, oid)
            removals += 1
    return upserts, removals


async def _orders_open_ib_sync_loop(ctx: AppContext) -> None:
    """Periodic orders:open ⇄ IB reconcile. Interval is the
    ``orders_open_sync_seconds`` tunable (default 20s). One
    reqAllOpenOrders per cycle, behind the global rate limiter."""
    redis = ctx.redis
    if redis is None:
        return
    interval = float(ctx.settings.get("orders_open_sync_seconds", 20))
    from ib_trader.redis.streams import publish_activity
    while True:
        try:
            upserts, removals = await sync_orders_open_from_ib(ctx, redis)
            if upserts or removals:
                await publish_activity(redis, "orders")
                logger.info(
                    '{"event": "ORDERS_OPEN_IB_SYNC", "upserts": %d, '
                    '"removals": %d}', upserts, removals,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('{"event": "ORDERS_OPEN_IB_SYNC_ERROR"}')
        await asyncio.sleep(interval)


async def _direction_callout_loop(ctx: AppContext) -> None:
    """Directional callout pilot (#100). Samples the ticker cache for
    each configured symbol, classifies slope/curvature locally every
    pass, asks the configured LLM providers once per completed bucket,
    and publishes the merged payload to Redis for the chart-header
    chips. Advisory display only — nothing order-gating reads this.
    """
    import json as _json
    import os
    import time as _time
    from collections import deque
    from datetime import datetime, timezone

    from ib_trader.redis.state import StateKeys
    from ib_trader.signals import direction as dsig

    redis = ctx.redis
    symbols = [str(x).upper() for x in (ctx.settings.get("direction_symbols") or [])]
    if redis is None or not symbols:
        return
    sample_s = float(ctx.settings.get("direction_sample_seconds", 2))
    lookback_s = float(ctx.settings.get("direction_lookback_minutes", 30)) * 60
    flat_tpm = float(ctx.settings.get("direction_flat_ticks_per_min", 0.5))
    grok_on = bool(os.environ.get("XAI_API_KEY", ""))
    jev_on = bool(
        os.environ.get("JEV_API_KEY", "")
        and ctx.settings.get("direction_jev_base_url")
        and ctx.settings.get("direction_jev_model")
    )
    if not grok_on:
        logger.warning('{"event": "DIRECTION_PROVIDER_OFF", "provider": "grok", '
                       '"reason": "XAI_API_KEY not set"}')
    if not jev_on:
        logger.warning('{"event": "DIRECTION_PROVIDER_OFF", "provider": "jev", '
                       '"reason": "JEV_API_KEY / direction_jev_base_url / '
                       'direction_jev_model not all set"}')

    # Qualify each symbol once (retry until IB is reachable). Local
    # imports to keep engine.main's import graph acyclic.
    from ib_trader.engine.order import _get_contract
    from ib_trader.repl.commands import _is_futures_local_symbol
    contracts: dict[str, dict] = {}
    while len(contracts) < len(symbols):
        for sym in symbols:
            if sym in contracts:
                continue
            try:
                sec_type = "FUT" if _is_futures_local_symbol(sym) else "STK"
                contracts[sym] = await _get_contract(sym, ctx, sec_type=sec_type)
            except Exception:
                logger.exception(
                    '{"event": "DIRECTION_QUALIFY_FAILED", "symbol": "%s"}', sym)
        if len(contracts) < len(symbols):
            await asyncio.sleep(15)

    samples: dict[str, deque] = {sym: deque() for sym in symbols}
    # Shared with /engine/direction/compute (#100 iteration 2 — the
    # Direction Lab button): the endpoint reads the live sample buffer
    # and records its last LLM verdicts here so the loop keeps
    # republishing them between invocations. LLM providers are ONLY
    # called from the button path now — the loop itself never spends.
    ctx._direction_samples = samples
    ctx._direction_contracts = contracts
    last_llm: dict[str, dict] = {
        sym: {"grok": {"status": "idle" if grok_on else "off"},
              "jev": {"status": "idle" if jev_on else "off"}}
        for sym in symbols
    }
    ctx._direction_last_llm = last_llm

    while True:
        try:
            wall = _time.time()
            for sym in symbols:
                info = contracts[sym]
                t = ctx.ib.get_ticker(int(info["con_id"]))
                px = None
                if t:
                    px = t.get("last") or (
                        (t["bid"] + t["ask"]) / 2
                        if t.get("bid") and t.get("ask") else None
                    )
                dq = samples[sym]
                if px:
                    dq.append((wall, float(px)))
                    while dq and dq[0][0] < wall - lookback_s:
                        dq.popleft()
                tick_size = float(info.get("tick_size") or 0.01)
                local = dsig.compute_local_direction(
                    list(dq), tick_size=tick_size, flat_ticks_per_min=flat_tpm)

                payload = {
                    "symbol": sym,
                    "local": local,
                    "grok": last_llm[sym]["grok"],
                    "jev": last_llm[sym]["jev"],
                    "asof": datetime.now(timezone.utc).isoformat(),
                }
                await redis.set(
                    StateKeys.direction_callout(sym), _json.dumps(payload))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('{"event": "DIRECTION_LOOP_ERROR"}')
        await asyncio.sleep(sample_s)


async def _position_poll_loop(ctx: AppContext) -> None:
    """Refresh the in-memory positions cache periodically as a fallback.

    positionEvent is the real-time path; this is the safety net for when
    the callback silently stops firing (reconnect, nightly reset, etc.).
    Interval is ``position_poll_interval_seconds`` in settings.yaml (default 60).
    """
    interval = ctx.settings.get("position_poll_interval_seconds", 60)
    timeout = float(ctx.settings.get("order_terminal_timeout_seconds", 300))
    while True:
        await asyncio.sleep(interval)
        try:
            count = await _refresh_positions_cache(ctx)
            # Watchdog — surface orders that IB has not terminalized
            # within the timeout as a user-acknowledgeable panic alert.
            # The ledger itself never self-derives a terminal; that's
            # IB's job. This loop is the escalation path when IB stalls.
            if hasattr(ctx, '_order_ledger'):
                stuck = ctx._order_ledger.check_stuck(timeout_seconds=timeout)
                for entry in stuck:
                    _alert_stuck_order(ctx, entry, timeout)
            logger.debug('{"event": "POSITION_POLL", "count": %d}', count)
        except Exception:
            logger.exception('{"event": "POSITION_POLL_ERROR"}')


async def _pnl_rollup_loop(ctx: AppContext) -> None:
    """Periodically sweep IB executions → per-contract realized-P&L rollup.

    Feeds the chart panes' 24h + today figures. Account-wide (includes
    manual TWS trades), IB-authoritative. Read-only — deliberately off the
    order/fill/commission money path, so a failure here degrades a display
    number and never touches trading. Interval + session boundary are
    settings tunables (``pnl_rollup_interval_seconds``,
    ``futures_session_start_hour``).
    """
    from datetime import datetime
    from ib_trader.engine.pnl_rollup import compute_pnl_rollup
    from ib_trader.engine.exec_markers import compute_exec_markers
    from ib_trader.engine.exec_accumulator import (
        merge_executions, records_to_execs,
    )
    from ib_trader.redis.state import StateKeys

    import time
    from decimal import Decimal, InvalidOperation
    from ib_trader.engine.lifo_pnl import compute_lifo, keep_verified_basis
    from ib_trader.logging_.alerts import log_and_alert

    # Archived fills per contract, keyed by the executions window's start:
    # history only changes when a fill ages out of the window, so most
    # sweeps reuse it without touching SQLite.
    history_cache: dict[str, tuple[object, list[dict]]] = {}
    # exec_id → (commission, realized_pnl, multiplier) last archived, so a
    # sweep only writes executions that are new or gained late fields.
    archived: dict[str, tuple] = {}

    def _archived_fills(sym: str, window_start) -> list[dict]:
        hit = history_cache.get(sym)
        if hit is not None and hit[0] == window_start:
            return hit[1]
        before = None
        if window_start is not None:
            from datetime import timezone as _tz
            before = window_start.astimezone(_tz.utc).replace(tzinfo=None)
        rows = [
            {
                "local_symbol": sym, "sec_type": e.sec_type or "FUT",
                "side": e.side, "shares": e.shares, "price": e.price,
                "commission": e.commission, "realized_pnl": e.realized_pnl,
                "exec_id": e.exec_id, "exec_time": e.exec_time,
            }
            for e in ctx.executions_archive.get_for_symbol(sym, before=before)
        ]
        history_cache[sym] = (window_start, rows)
        return rows

    interval = float(ctx.settings.get("pnl_rollup_interval_seconds", 60))
    session_hour = int(ctx.settings.get("futures_session_start_hour", 15))
    wake = asyncio.Event()
    ctx.pnl_rollup_wake = wake
    fallback_reasons: dict[str, object] = {}
    while True:
        try:
            # Current-session executions (IB drops pre-Gateway-restart
            # fills, so this snapshot can be short of 24 h).
            sweep_started = time.monotonic()
            fresh = await ctx.ib.req_recent_executions(24.0)
            # tz-aware server-local "now" — session boundary is computed
            # in this tz (3 PM PT for the operator's Pacific box).
            now = datetime.now().astimezone()

            # Merge into the durable accumulator so executions seen in
            # earlier sweeps survive IB's daily Gateway restart instead of
            # silently dropping out of the 24 h window.
            stored: dict = {}
            if ctx.redis is not None:
                raw = await ctx.redis.get(StateKeys.chart_exec_accum())
                if raw:
                    try:
                        stored = json.loads(raw)
                    except (ValueError, TypeError):
                        stored = {}
            stored = merge_executions(stored, fresh, now, window_hours=24.0)
            execs = records_to_execs(stored)

            # Archive every execution durably (GH #101): IB forgets fills
            # after ~24 h; LIFO rebuilds older lots from this table.
            if ctx.executions_archive is not None:
                pending = [
                    rec for eid, rec in stored.items()
                    if archived.get(eid) != (
                        rec.get("commission"), rec.get("realized_pnl"),
                        rec.get("multiplier"),
                    )
                ]
                if pending:
                    try:
                        ctx.executions_archive.upsert(pending)
                        for rec in pending:
                            archived[rec["exec_id"]] = (
                                rec.get("commission"), rec.get("realized_pnl"),
                                rec.get("multiplier"),
                            )
                        history_cache.clear()
                    except Exception:
                        await log_and_alert(
                            redis=ctx.redis, trigger="EXEC_ARCHIVE_WRITE_FAILED",
                            message="Couldn't archive IB executions; retrying "
                                    "next sweep",
                            dedup_key="EXEC_ARCHIVE_WRITE_FAILED",
                        )

            # Futures LIFO (GH #101). Positions are read AFTER the
            # executions sweep so a fill in the sweep has normally already
            # landed in the cache via positionEvent; a position change also
            # wakes this loop, so any residual race self-corrects in seconds.
            fut_positions = {
                p.get("local_symbol"): p for p in ctx.positions_cache
                if (p.get("sec_type") or "").upper() == "FUT" and p.get("local_symbol")
            }
            # Pre-window lots come from the execution archive, which
            # compute_lifo accepts only if it reproduces IB's numbers.
            window_start = min((e["exec_time"] for e in execs), default=None)
            history: dict[str, list[dict]] = {}
            try:
                if ctx.executions_archive is not None:
                    for sym in fut_positions:
                        history[sym] = _archived_fills(sym, window_start)
            except Exception:
                history = {}
                await log_and_alert(
                    redis=ctx.redis, trigger="LIFO_HISTORY_READ_FAILED",
                    message="LIFO: couldn't read archived fills; pre-window "
                            "positions use IB average cost",
                    dedup_key="LIFO_HISTORY_READ_FAILED",
                )
            lifo = compute_lifo(execs, fut_positions, history)
            # Across IB's nightly reset the rebuild can degrade to an
            # unverified seed; keep the last verified lots instead.
            lifo = keep_verified_basis(
                lifo, getattr(ctx, "lifo_basis", None) or {}, fut_positions,
            )
            # Stamp each basis with when it was built and the IB average
            # cost it was built against, so consumers can tell a basis
            # that no longer matches the live position (lifo_basis_current).
            stamped_at = time.monotonic()
            for sym, res in lifo.items():
                res.computed_at = stamped_at
                _pos = fut_positions.get(sym) or {}
                try:
                    res.ib_avg_cost = (
                        Decimal(str(_pos["avg_cost"]))
                        if _pos.get("avg_cost") is not None else None
                    )
                except (InvalidOperation, ValueError, TypeError):
                    res.ib_avg_cost = None
            # A fill that landed while this sweep ran carried the basis
            # forward (order._carry_lifo_basis); this sweep may predate it,
            # so keep the carried basis and let the next sweep replace it.
            for sym, prev in (getattr(ctx, "lifo_basis", None) or {}).items():
                if prev.carried and (prev.computed_at or 0) > sweep_started:
                    lifo[sym] = prev
                    wake.set()
            ctx.lifo_basis = lifo
            for sym, res in lifo.items():
                state = (res.reason, res.seed_source, res.history_note)
                if fallback_reasons.get(sym, "unset") != state:
                    fallback_reasons[sym] = state
                    if res.method != "lifo":
                        logger.warning(
                            '{"event": "LIFO_PNL_FALLBACK", "symbol": "%s", '
                            '"reason": "%s"}', sym, res.reason,
                        )
                    else:
                        logger.info(
                            '{"event": "LIFO_SEED", "symbol": "%s", '
                            '"seed_source": "%s", "history_note": "%s", '
                            '"open_lots": %d}',
                            sym, res.seed_source, res.history_note, len(res.lots),
                        )

            rollup = compute_pnl_rollup(execs, now, session_hour, lifo=lifo)
            # Per-contract execution markers (B/S + lot size), account-wide
            # so manual TWS fills show on the chart. ``now`` lets it correct
            # ib_async's future-shifted backfill times.
            markers = compute_exec_markers(execs, now)
            if ctx.redis is not None:
                await ctx.redis.set(
                    StateKeys.chart_exec_accum(), json.dumps(stored),
                )
                await ctx.redis.set(
                    StateKeys.chart_pnl_rollup(), json.dumps(rollup),
                )
                await ctx.redis.set(
                    StateKeys.chart_exec_markers(), json.dumps(markers),
                )
            logger.debug(
                '{"event": "PNL_ROLLUP_UPDATED", "contracts": %d, '
                '"executions": %d, "fresh": %d, "marker_contracts": %d}',
                len(rollup), len(execs), len(fresh), len(markers),
            )
        except Exception:
            logger.exception('{"event": "PNL_ROLLUP_ERROR"}')
        try:
            await asyncio.wait_for(wake.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
        wake.clear()


def _alert_stuck_order(ctx: AppContext, entry, timeout_seconds: float) -> None:
    """Fire a WARNING alert for an order IB hasn't terminalized in time."""
    import time
    from ib_trader.logging_.alerts import fire_and_forget_alert

    age_s = int(time.monotonic() - entry.created_at)
    msg = (
        f"IB has not sent a terminal status for order {entry.ib_order_id} "
        f"({entry.symbol} {entry.side}, filled {entry.filled_qty}/"
        f"{entry.target_qty}) after {age_s}s. Reconcile manually — the "
        f"ledger will not self-terminate."
    )
    fire_and_forget_alert(
        redis=ctx.redis,
        trigger="ORDER_TERMINAL_TIMEOUT",
        message=msg,
        severity="WARNING",
        symbol=entry.symbol,
        ib_order_id=entry.ib_order_id,
        extra={
            "order_ref": entry.order_ref,
            "side": entry.side,
            "target_qty": str(entry.target_qty),
            "filled_qty": str(entry.filled_qty),
            "last_status": entry.last_status,
            "age_seconds": age_s,
            "timeout_seconds": int(timeout_seconds),
        },
    )


async def _event_relay_loop(ctx: AppContext) -> None:
    """Relay IB fill/status/position events to Redis streams and keys.

    Registers global callbacks on the IB client. When IB fires an event,
    the callback publishes to the appropriate Redis stream and updates
    the Redis position state key.

    This is the PRIMARY update path — the reconciler is just a safety net.
    """
    from decimal import Decimal
    from ib_trader.redis.streams import StreamWriter, StreamNames
    from ib_trader.redis.state import StateKeys
    from ib_trader.engine.order_ledger import OrderLedger

    redis = ctx.redis
    if redis is None:
        return

    def _live_position_qty(symbol: str, sec_type: str = "STK") -> Decimal:
        """Look up the broker's current net position for ``symbol`` from
        ib_async's in-memory state. Used by the order ledger at terminal
        time to reconcile against the pre-place snapshot when our tracked
        fills fall short of the order target."""
        for p in ctx.ib.get_raw_positions():
            if (
                getattr(p.contract, 'symbol', None) == symbol
                and getattr(p.contract, 'secType', 'STK') == sec_type
            ):
                return Decimal(str(p.position))
        return Decimal("0")

    ledger = OrderLedger(position_getter=_live_position_qty)
    # Expose on ctx so the position poll loop can sweep stale entries
    ctx._order_ledger = ledger

    def on_order_placed(
        ib_order_id: str, symbol: str, sec_type: str, con_id: int,
        side: str, qty: Decimal, order_ref: str,
    ) -> None:
        """Fired synchronously by insync_client right after every place_*
        returns. Snapshots the broker's net position *before* any fill
        events can run (asyncio is single-threaded; no fill callback can
        slip in between placeOrder() and this dispatch), then registers
        the order with the ledger including the snapshot. The ledger uses
        the snapshot at terminal-emit time to reconcile any fills IB
        dropped during venue re-routes against the broker-truth diff."""
        try:
            pre_qty = _live_position_qty(symbol, sec_type)
            events = ledger.register(
                ib_order_id=ib_order_id,
                order_ref=order_ref,
                symbol=symbol,
                sec_type=sec_type,
                con_id=con_id,
                side=side,
                target_qty=Decimal(str(qty)),
                pre_position=pre_qty,
            )

            # Relay the register event (status=Submitted) into the
            # order-updates stream + orders:open hash. Previously the
            # return value was DROPPED — a resting order that never got
            # another status transition (a parked GTC stop, exactly)
            # never appeared in orders:open at all. #98
            async def _relay_register(evts: list[dict] = events) -> None:
                try:
                    for event in evts:
                        await order_writer.add(event)
                    await _update_orders_open(evts)
                    from ib_trader.redis.streams import publish_activity
                    await publish_activity(redis, "orders")
                except Exception:
                    logger.exception(
                        '{"event": "REGISTER_RELAY_ERROR", "ib_order_id": "%s"}',
                        ib_order_id,
                    )
            asyncio.create_task(_relay_register())
        except Exception:
            logger.exception(
                '{"event": "LEDGER_REGISTER_FAILED", "ib_order_id": "%s"}',
                ib_order_id,
            )

    if hasattr(ctx.ib, "register_order_placed_callback"):
        ctx.ib.register_order_placed_callback(on_order_placed)
    order_writer = StreamWriter(redis, StreamNames.order_updates(), maxlen=5000)
    orders_open_key = StateKeys.orders_open()

    async def _update_orders_open(events: list[dict]) -> None:
        """Maintain the orders:open Redis hash from emitted events.

        Non-terminal events upsert; terminal events remove. Epic 1:
        non-terminal events are enriched with expiry/trading_class/
        multiplier/display_symbol pulled from the active IB Trade so the
        Orders panel can render futures natively.
        """
        for evt in events:
            oid = evt.get("ib_order_id")
            if not oid:
                continue
            # Defensive zombie guard: phantom ib_order_id="0" and empty-
            # symbol events have leaked into orders:open historically (a
            # status arrives before contract resolution / from a rejected
            # validation). They never get a terminal so they linger
            # forever as "Submitted" rows with NaN qty in the UI. The
            # ledger upstream guards against most of these, but defending
            # at the hash boundary too is cheap.
            if oid == "0" or not evt.get("symbol"):
                await redis.hdel(orders_open_key, oid)
                continue
            if evt.get("terminal"):
                await redis.hdel(orders_open_key, oid)
            else:
                import json as _json
                enriched = dict(evt)
                meta = ctx.ib.get_trade_meta(str(oid))
                if meta is not None and meta.get("contract") is not None:
                    c = meta["contract"]
                    expiry = getattr(c, "lastTradeDateOrContractMonth", None) or None
                    trading_class = getattr(c, "tradingClass", None) or None
                    multiplier = getattr(c, "multiplier", None) or None
                    sym = meta["symbol"]
                    sec_type_c = meta["sec_type"]
                    enriched.setdefault("expiry", expiry)
                    enriched.setdefault("trading_class", trading_class)
                    enriched.setdefault("multiplier", multiplier)
                    display = sym
                    if sec_type_c == "FUT" and expiry:
                        try:
                            from ib_trader.utils.symbol import format_display_symbol
                            display = format_display_symbol(sym, "FUT", expiry)
                        except Exception:
                            display = f"{sym} {expiry}"
                    enriched.setdefault("display_symbol", display)
                # Order-side enrichment: orderType + price fields are
                # what makes the frontend Orders panel actually readable.
                # IB mutates trailStopPrice on the live Order object as
                # the trail walks, so we re-read on every status event
                # — the panel surfaces the current trigger price without
                # any extra polling on our side.
                if meta is not None and meta.get("order") is not None:
                    o_obj = meta["order"]
                    order_type = getattr(o_obj, "orderType", None) or None
                    lmt = getattr(o_obj, "lmtPrice", None)
                    aux = getattr(o_obj, "auxPrice", None)
                    trail_pct = getattr(o_obj, "trailingPercent", None)
                    trail_stop = getattr(o_obj, "trailStopPrice", None)
                    # IB uses sentinel 1.7976931348623157e+308 for "unset".
                    def _clean(v: object) -> object:
                        if v is None:
                            return None
                        try:
                            f = float(v)  # type: ignore[arg-type]
                        except (TypeError, ValueError):
                            return v
                        if f == 0.0 or f > 1e300:
                            return None
                        return f
                    enriched.setdefault("order_type", order_type)
                    enriched.setdefault("limit_price", _clean(lmt))
                    # ORDER-TYPE AWARE (stale-SL root cause 2026-09-22):
                    # the cached trailStopPrice never refreshes on
                    # re-reports, auxPrice does — prefer trailStopPrice
                    # only for TRAIL, whose live trigger walks there.
                    _is_trail = "TRAIL" in (order_type or "").upper()
                    enriched.setdefault(
                        "stop_price",
                        (_clean(trail_stop) or _clean(aux)) if _is_trail
                        else (_clean(aux) or _clean(trail_stop)),
                    )
                    enriched.setdefault("trailing_percent", _clean(trail_pct))
                await redis.hset(orders_open_key, oid, _json.dumps(enriched))

    def _get_trade_meta(ib_order_id: str) -> tuple[str, str, str, int, str]:
        """Extract (orderRef, symbol, sec_type, con_id, side) from the active trade."""
        meta = ctx.ib.get_trade_meta(ib_order_id)
        if meta is None:
            return "", "", "STK", 0, ""
        return (
            meta["order_ref"],
            meta["symbol"],
            meta["sec_type"],
            meta["con_id"],
            meta["side"],
        )

    # --- Global fill callback ---
    async def on_fill(ib_order_id: str, qty_filled: Decimal,
                      avg_price: Decimal, commission: Decimal) -> None:
        """Handle fill from IB — record in ledger, publish to order:updates."""
        try:
            order_ref, symbol, sec_type, con_id, side = _get_trade_meta(ib_order_id)

            # Read the ORIGINAL order total qty (not the live-updated
            # remaining) so the ledger can compute target_qty correctly
            # even when multiple execDetailsEvents fire in quick
            # succession. Using `qty + orderStatus.remaining` races
            # because IB updates orderStatus.remaining to 0 for ALL
            # fills of a SMART-split order before any on_fill task gets
            # to read it — which caused the ledger to evict the entry
            # mid-order and emit a second terminal event with only the
            # second fill's per-fill qty. totalQuantity is static once
            # the order is placed, so it's always correct.
            meta = ctx.ib.get_trade_meta(ib_order_id)
            total_qty = meta["total_qty"] if meta else Decimal("-1")
            remaining = meta["remaining"] if meta else Decimal("-1")

            events = ledger.record_fill(
                ib_order_id,
                qty=qty_filled,
                price=avg_price,
                commission=commission,
                order_ref=order_ref,
                symbol=symbol,
                sec_type=sec_type,
                con_id=con_id,
                side=side,
                remaining=remaining,
                total_qty=total_qty,
            )

            for event in events:
                await order_writer.add(event)
            await _update_orders_open(events)

            logger.info(
                '{"event": "FILL_RELAYED", "ib_order_id": "%s", '
                '"orderRef": "%s", "symbol": "%s", "qty": "%s", "price": "%s"}',
                ib_order_id, order_ref, symbol, qty_filled, avg_price,
            )
            from ib_trader.redis.streams import publish_activity
            await publish_activity(redis, "orders")
            await publish_activity(redis, "trades")

            # Autonomous PT / SL fill: when IB fires a resting profit-
            # taker or stop-loss limit, no scoped close callback is
            # alive (the original ``execute_order`` coroutine returned
            # long ago). Without this hop the operator's console saw
            # no "CLOSED via PT" message, ``trade_group.realized_pnl``
            # never got written by the engine, and only the daemon
            # reconciler eventually patched things up (with a
            # multiplier-less P&L number, until the same-PR fix). The
            # helper is idempotent — it no-ops on entry / manual-close
            # legs where the scoped path already wrote the FILLED row.
            try:
                from ib_trader.engine.order import handle_autonomous_close_fill
                await handle_autonomous_close_fill(
                    ctx, ib_order_id, qty_filled, avg_price, commission,
                )
            except Exception:
                logger.exception(
                    '{"event": "AUTONOMOUS_CLOSE_FILL_ERROR", '
                    '"ib_order_id": "%s"}', ib_order_id,
                )
        except Exception:
            logger.exception('{"event": "FILL_RELAY_ERROR", "ib_order_id": "%s"}', ib_order_id)

    # --- Global status callback ---
    async def on_status(ib_order_id: str, status: str) -> None:
        """Handle order status change from IB — record in ledger, publish."""
        try:
            order_ref, symbol, sec_type, con_id, side = _get_trade_meta(ib_order_id)

            events = ledger.record_status(
                ib_order_id,
                status=status,
                order_ref=order_ref,
                symbol=symbol,
                sec_type=sec_type,
                con_id=con_id,
                side=side,
            )

            for event in events:
                await order_writer.add(event)
            await _update_orders_open(events)

            logger.debug(
                '{"event": "STATUS_RELAYED", "ib_order_id": "%s", '
                '"status": "%s", "events": %d}',
                ib_order_id, status, len(events),
            )
            from ib_trader.redis.streams import publish_activity
            await publish_activity(redis, "orders")
        except Exception:
            logger.exception('{"event": "STATUS_RELAY_ERROR", "ib_order_id": "%s"}', ib_order_id)

    # --- Global commission callback ---
    # IB delivers CommissionReport on a separate event that fires
    # shortly after execDetails but often BEFORE the engine's own
    # _handle_fill coroutine has written the FILLED TransactionEvent
    # row (observed ~14 ms skew in live PSQ trades). Naively calling
    # add_commission at that moment finds 0 rows and loses the value.
    # Retry with small backoff — the row almost always shows up
    # within a few hundred ms. Non-gating: this runs as its own
    # background task; bot FSM flow never waits for it.
    async def on_commission(
        ib_order_id: str, exec_id: str, commission: Decimal,
        realized_pnl: Decimal | None = None,
    ) -> None:
        if (commission is None or commission == 0) and (
            realized_pnl is None or realized_pnl == 0
        ):
            return
        try:
            order_id_int = int(ib_order_id)
        except (TypeError, ValueError):
            return
        if order_id_int <= 0:
            # Client-0 side effect (2026-09-22): manual/TWS fills now
            # stream commission reports to us too — ib_order_id 0, or
            # negative for bound TWS orders. They never have FILLED
            # transaction rows (the account-wide executions pull owns
            # their P&L), so skip the retry dance and the per-fill
            # COMMISSION_UNMATCHED warning spam they were causing.
            logger.debug(
                '{"event": "COMMISSION_FOREIGN_FILL_SKIPPED", '
                '"ib_order_id": "%s", "exec_id": "%s", "commission": "%s"}',
                ib_order_id, exec_id, commission,
            )
            return
        try:
            txn_rows = 0
            # Backoff: 50, 100, 200, 400, 800, 1600 ms (~3.15 s total).
            # Covers the normal 10–50 ms race and tolerates a stalled
            # DB write without exhausting the event loop.
            delays = [0.05, 0.1, 0.2, 0.4, 0.8, 1.6]
            if commission and commission != 0:
                for delay in [0.0, *delays]:
                    if delay:
                        await asyncio.sleep(delay)
                    txn_rows = ctx.transactions.add_commission(order_id_int, commission)
                    if txn_rows > 0:
                        break
                if txn_rows == 0:
                    logger.warning(
                        '{"event": "COMMISSION_UNMATCHED", "ib_order_id": "%s", '
                        '"exec_id": "%s", "commission": "%s", "reason": '
                        '"no_FILLED_transaction_row_after_retry"}',
                        ib_order_id, exec_id, commission,
                    )
                    return
            # Resolve trade_serial + trade_id via any transaction row for
            # this order. Used both for bot-trade commission and for
            # writing IB-authoritative realized P&L on the trade group.
            trade_serial = None
            trade_id = None
            try:
                from ib_trader.data.models import (
                    TransactionEvent, TransactionAction,
                )
                s = ctx.transactions._session_factory()
                ev = (
                    s.query(TransactionEvent)
                    .filter(
                        TransactionEvent.ib_order_id == order_id_int,
                        TransactionEvent.action.in_([
                            TransactionAction.FILLED,
                            TransactionAction.PARTIAL_FILL,
                        ]),
                    )
                    .first()
                )
                if ev is not None:
                    trade_serial = ev.trade_serial
                    trade_id = ev.trade_id
            except Exception:
                logger.debug("commission serial lookup failed", exc_info=True)
            bt_rows = 0
            if trade_serial is not None and ctx.bot_trades is not None and commission:
                bt_rows = ctx.bot_trades.add_commission_by_serial(
                    trade_serial, commission,
                )
            # Write IB's authoritative realized P&L (additive across
            # multi-execution closes; opening fills filtered upstream).
            ib_pnl_written = False
            if (
                realized_pnl is not None and realized_pnl != 0
                and trade_id is not None
            ):
                try:
                    ctx.trades.add_ib_realized_pnl(trade_id, realized_pnl)
                    ib_pnl_written = True
                except Exception:
                    logger.exception(
                        '{"event": "IB_REALIZED_PNL_WRITE_FAILED", '
                        '"ib_order_id": "%s", "trade_id": "%s"}',
                        ib_order_id, trade_id,
                    )
            logger.info(
                '{"event": "COMMISSION_APPLIED", "ib_order_id": "%s", '
                '"exec_id": "%s", "commission": "%s", '
                '"txn_rows": %d, "bot_trade_rows": %d, '
                '"ib_realized_pnl": "%s", "ib_pnl_written": %s}',
                ib_order_id, exec_id, commission, txn_rows, bt_rows,
                realized_pnl if realized_pnl is not None else "",
                "true" if ib_pnl_written else "false",
            )

            # Note: console-side close-P&L was previously emitted here,
            # but CommissionReport arrives after the command's WS stream
            # has closed — the emit logged but never reached the console
            # pane. The disclosure is now computed synchronously in
            # ``engine.order._emit_console_close_pnl`` during the
            # command's lifetime using the pre-order avg_cost snapshot.
        except Exception:
            logger.exception(
                '{"event": "COMMISSION_APPLY_FAILED", "ib_order_id": "%s"}',
                ib_order_id,
            )

    # Register global callbacks (fire for ALL orders)
    ctx.ib.register_fill_callback(on_fill)
    ctx.ib.register_status_callback(on_status)
    if hasattr(ctx.ib, "register_commission_callback"):
        ctx.ib.register_commission_callback(on_commission)

    # --- Position event callback ---
    # Wire up positionEvent if the IB client supports it.
    # Use a semaphore to prevent connection pool exhaustion when IB fires
    # positionEvent for all positions simultaneously on startup.
    _position_sem = asyncio.Semaphore(5)

    def on_position_event(position) -> None:
        """Handle position change from IB (any source, including manual TWS closes)."""
        _spawn_background(_handle_position_event(ctx, position, _position_sem))

    ctx.ib.register_position_event_callback(on_position_event)
    # Subscribe to position updates
    try:
        await ctx.ib.req_positions_async()
    except Exception as e:
        logger.debug("reqPositionsAsync failed during wire-up", exc_info=e)
    logger.info('{"event": "POSITION_EVENT_WIRED"}')

    # Keep the task alive — this is a daemonic loop, cancelled at shutdown.
    while True:  # noqa: ASYNC110 — not waiting on an event; it's a sleep-forever keepalive
        await asyncio.sleep(3600)


async def _handle_position_event(ctx, position, sem=None) -> None:
    """Process a positionEvent from IB.

    Updates the in-memory positions cache and publishes a change event
    to the ``position:changes`` Redis stream (for WS diffs). No
    ``ibpos:*`` Redis keys — positions are served via the engine HTTP
    endpoint directly from memory.
    """
    from decimal import Decimal
    from datetime import datetime, timezone
    from ib_trader.redis.streams import StreamWriter, StreamNames

    redis = ctx.redis

    if sem:
        await sem.acquire()
    try:
        symbol = position.contract.symbol
        qty = Decimal(str(position.position))
        avg_price_raw = Decimal(str(position.avgCost))
        con_id = position.contract.conId
        sec_type = position.contract.secType
        expiry = getattr(position.contract, "lastTradeDateOrContractMonth", None) or None
        trading_class = getattr(position.contract, "tradingClass", None) or None
        multiplier = getattr(position.contract, "multiplier", None) or None

        # Same avgCost normalization as _refresh_positions_cache: IB
        # reports total cost (price × multiplier) for FUT; we want the
        # per-unit price so the UI matches chart prices. STK is a
        # multiplier-of-1 no-op.
        avg_price = normalize_avg_cost(avg_price_raw, sec_type, multiplier)

        # Seed the wrapper's contract cache. For FUT, re-qualify via
        # localSymbol so the cached contract has a populated exchange
        # field (see _refresh_positions_cache for the same dance and
        # the IB-321 reasoning).
        try:
            if con_id not in ctx.ib._contract_cache:
                if sec_type == "FUT":
                    local_sym = getattr(position.contract, "localSymbol", "") or ""
                    if local_sym:
                        try:
                            await ctx.ib.qualify_contract(local_sym, sec_type="FUT")
                        except Exception as e:
                            logger.debug(
                                "FUT requalify-by-localSymbol failed (positionEvent) for %s",
                                local_sym, exc_info=e,
                            )
                if con_id not in ctx.ib._contract_cache:
                    ctx.ib._contract_cache[con_id] = position.contract
        except Exception as e:
            logger.debug("seed contract cache (positionEvent) failed", exc_info=e)

        # Subscribe to live ticks for STK and FUT so subsequent ticker
        # reads here and chart updates have a price to show. count_ref=
        # False because positionEvent fires on every IB position push
        # (every minor avg-cost adjustment, hundreds of times an hour),
        # and it has no paired unsubscribe — refcounting here was the
        # root cause of the 2026-05-21 chart-slowdown leak (2700+
        # leaked refs over a session).
        if qty != 0 and sec_type in ("STK", "FUT"):
            try:
                await ctx.ib.subscribe_market_data(con_id, symbol, count_ref=False)
            except Exception as e:
                logger.debug(
                    "market data subscribe (positionEvent) failed for %s",
                    symbol, exc_info=e,
                )

        # Update in-memory cache (atomic list rebuild)
        now = datetime.now(timezone.utc).isoformat()
        market_price = None
        try:
            ticker_data = ctx.ib.get_ticker(con_id)
            if ticker_data:
                bid = ticker_data.get("bid")
                ask = ticker_data.get("ask")
                last = ticker_data.get("last")
                # Prefer last-trade so the positions market price matches
                # what the chart polyline and watchlist display. Fall back
                # to mid only when no trade has printed (illiquid symbols).
                if last:
                    market_price = str(last)
                elif bid and ask:
                    market_price = str(round((float(bid) + float(ask)) / 2, 4))
        except Exception as e:
            logger.debug("ticker price enrichment failed", exc_info=e)

        # localSymbol authoritative for contract month (see
        # _refresh_positions_cache for the energy-futures rationale).
        local_symbol = getattr(position.contract, "localSymbol", "") or ""
        display_symbol = symbol
        if sec_type == "FUT":
            try:
                from ib_trader.utils.symbol import (
                    display_from_local_symbol, format_display_symbol,
                )
                display_symbol = (
                    display_from_local_symbol(local_symbol)
                    or (format_display_symbol(symbol, "FUT", expiry) if expiry else symbol)
                )
            except Exception:
                display_symbol = f"{symbol} {expiry}" if expiry else symbol

        entry = {
            "id": f"{symbol}_{sec_type}_{con_id}",
            "account_id": position.account,
            "symbol": symbol,
            "sec_type": sec_type,
            "quantity": str(qty),
            "avg_cost": str(avg_price),
            "market_price": market_price,
            "con_id": con_id,
            "broker": "ib",
            "updated_at": now,
            "expiry": expiry,
            "trading_class": trading_class,
            "multiplier": multiplier,
            "display_symbol": display_symbol,
            "local_symbol": local_symbol,
        }
        prev_qty = next(
            (p.get("quantity") for p in ctx.positions_cache
             if p.get("con_id") == con_id and p.get("sec_type") == sec_type),
            "0",
        )
        new_cache = [p for p in ctx.positions_cache
                     if not (p.get("symbol") == symbol
                             and p.get("sec_type") == sec_type
                             and p.get("con_id") == con_id)]
        if qty != 0:
            new_cache.append(entry)
        previous_cache = ctx.positions_cache
        ctx.positions_cache = new_cache
        await sync_pnl_subscriptions(ctx.ib, previous_cache, new_cache, redis)
        wake = getattr(ctx, "pnl_rollup_wake", None)
        if sec_type == "FUT" and wake is not None and Decimal(str(prev_qty)) != qty:
            # A fill changed the position: rebuild the LIFO basis now
            # rather than up to a rollup interval later.
            wake.set()

        # Publish position change to stream (for WS diffs)
        if redis is not None:
            writer = StreamWriter(redis, StreamNames.position_changes(), maxlen=1000)
            await writer.add({
                "symbol": symbol,
                "sec_type": sec_type,
                "qty": str(qty),
                "avg_price": str(avg_price),
                "con_id": con_id,
                "account": position.account,
                "ts": now,
            })

    except Exception:
        logger.exception('{"event": "POSITION_EVENT_ERROR"}')
    finally:
        if sem:
            sem.release()


def _make_bar_publisher(redis, symbol: str):
    """Create an async callback that publishes 5s bars to bar:{symbol}:5s.

    Returned callback matches the signature expected by
    InsyncClient.subscribe_realtime_bars (receives bar_data dict).
    Consumer format (short keys) matches bots.runtime._dispatch_event.
    """
    from ib_trader.redis.streams import StreamWriter, StreamNames

    writer = StreamWriter(redis, StreamNames.bar(symbol, "5s"), maxlen=5000)

    async def publish(bar_data: dict) -> None:
        ts = bar_data.get("time")
        ts_str = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        try:
            await writer.add({
                "ts": ts_str,
                "o": bar_data.get("open", 0.0),
                "h": bar_data.get("high", 0.0),
                "l": bar_data.get("low", 0.0),
                "c": bar_data.get("close", 0.0),
                "v": bar_data.get("volume", 0),
            })
        except Exception:
            logger.exception('{"event": "BAR_PUBLISH_ERROR", "symbol": "%s"}', symbol)

    return publish


async def _tick_publisher_loop(ctx: AppContext) -> None:
    """Publish streaming tick data from IB to Redis — event-driven.

    Wires into ib_async's pendingTickersEvent so publishes fire on the tick
    itself, not on a poll interval. Quotes are the project's fundamental
    clock; this closes the loop end-to-end.

    Stays alive (awaits forever) so caller can manage lifecycle via
    task cancellation — the finally block unregisters the handler.
    """
    from datetime import datetime, timezone
    from ib_trader.redis.streams import StreamWriter, StreamNames
    from ib_trader.redis.state import StateStore, StateKeys

    redis = ctx.redis
    if redis is None:
        return

    # Wrapper exposes register_pending_tickers_callback as the public
    # surface for ib-async's pendingTickersEvent. The old guard checked
    # for the private ``_ib`` attribute, which was name-mangled when the
    # wrapper was sealed — silently disabling the entire quote pipeline.
    if not hasattr(ctx.ib, 'register_pending_tickers_callback'):
        logger.warning('{"event": "TICK_PUBLISHER_NO_REGISTER_API"}')
        return

    state = StateStore(redis)
    writers: dict[str, StreamWriter] = {}

    async def _publish_one(ticker) -> None:
        try:
            contract = getattr(ticker, "contract", None)
            if contract is None:
                return
            sec_type = getattr(contract, "secType", None)
            # Skip OPT — option tickers share the underlying's `symbol`
            # (e.g. AAPL puts/calls all set ``contract.symbol = "AAPL"``)
            # and would overwrite the equity quote on `quote:AAPL`. STK
            # publishes by symbol; FUT publishes by localSymbol (e.g.
            # `quote:MESM6`) so chart subscribers get live updates.
            if sec_type not in ("STK", "FUT"):
                return
            con_id = getattr(contract, "conId", None)
            # FUT keys on localSymbol so the chart's `quote:MESM6`
            # subscription matches what we publish. STK keeps `symbol`
            # (= ticker, e.g. "AAPL") which is what the watchlist uses.
            if sec_type == "FUT":
                symbol = getattr(contract, "localSymbol", None)
            else:
                symbol = getattr(contract, "symbol", None)
            if not symbol or con_id is None:
                return

            # Reuse get_ticker()'s NaN/zero cleaning + cached close fallback.
            data = ctx.ib.get_ticker(con_id)
            if data is None:
                return

            bid = data.get("bid")
            ask = data.get("ask")
            last = data.get("last")
            if (bid is None and ask is None and last is None
                    and data.get("close") is None):
                # Nothing displayable at all. Close-only ticks DO
                # publish — IB pushes close/prevClose on subscribe even
                # when a session is closed, and dropping them left the
                # watchlist fully blank on weekends.
                return

            # No price-tuple dedup. Identical prices across ticks are
            # perfectly valid market data — a repeated trade at the same
            # last, or a book that held firm while size changed on the
            # opposite side. Deduping on (bid, ask, last) silently dropped
            # ticks on narrow-band symbols (PSQ et al.), leaving the
            # quote stream and the per-symbol :latest key stale for
            # minutes even though IB was pushing ticks continuously.
            # ib_async only surfaces a ticker via pendingTickersEvent
            # when it has new data, so there's no real duplicate to
            # dedup against here.

            if symbol not in writers:
                # 50k entries ≈ 50-80 min of tick retention on a busy
                # futures contract (~10-15 ticks/sec during US session),
                # 2-4 hours on stocks. Up from 5k (≈ 8 min) — that
                # window was too short for any retrospective analysis
                # (linger-vs-immediate-fire replay against earlier trades
                # all timed out because their ticks had already been
                # trimmed). Approximate trimming keeps the XADD cost
                # essentially flat regardless of the cap. Memory cost
                # ≈ 7-10 MB per symbol × 14 tickers ≈ 100-140 MB total
                # — comfortable on the prod box.
                writers[symbol] = StreamWriter(
                    redis, StreamNames.quote(symbol), maxlen=50000,
                )

            close = data.get("close")
            change = None
            change_pct = None
            if last is not None and close is not None and close > 0:
                change = round(last - close, 4)
                change_pct = round((change / close) * 100, 2)

            quote_data = {
                "bid": str(bid) if bid else None,
                "ask": str(ask) if ask else None,
                "last": str(last) if last else None,
                "volume": data.get("volume"),
                "avg_volume": data.get("avg_volume"),
                "high": data.get("high"),
                "low": data.get("low"),
                "close": close,
                "change": change,
                "change_pct": change_pct,
                "high_52w": data.get("high_52w"),
                "low_52w": data.get("low_52w"),
                "ts": datetime.now(timezone.utc).isoformat(),
            }

            await writers[symbol].add(quote_data)
            await state.set(
                StateKeys.quote_latest(symbol),
                quote_data,
                ttl=StateKeys.QUOTE_TTL,
            )
            # Quote-stream liveness heartbeat. Any IB tick for any
            # tracked symbol keeps this key fresh — purely about "are
            # quotes flowing at all", so bots can halt when the whole
            # stream stalls instead of false-alarming on one quiet
            # symbol. This is NOT the engine process heartbeat (that
            # lives under the SQLite `heartbeats` ENGINE row and is
            # driven independently); the two concerns are decoupled.
            await state.set(
                StateKeys.quotes_heartbeat(),
                {"ts": quote_data["ts"], "symbol": symbol},
                ttl=StateKeys.QUOTES_HEARTBEAT_TTL,
            )
        except Exception:
            logger.exception('{"event": "TICK_PUBLISHER_ERROR"}')

    # Per-symbol timestamp of the last pendingTickersEvent we saw. Used by
    # the heartbeat loop below to report which tickers have gone silent
    # even though ib_async still has them in its tickers() set.
    last_pending_event_ts: dict[str, float] = {}

    def on_pending_tickers(tickers) -> None:
        # ib_async fires this synchronously; schedule per-ticker async work.
        import time as _t
        now_mono = _t.monotonic()
        for t in tickers:
            contract = getattr(t, "contract", None)
            sym = getattr(contract, "symbol", None) if contract is not None else None
            if sym:
                last_pending_event_ts[sym] = now_mono
            _spawn_background(_publish_one(t))

    ctx.ib.register_pending_tickers_callback(on_pending_tickers)
    logger.info('{"event": "TICK_PUBLISHER_WIRED"}')

    async def _heartbeat() -> None:
        """Periodic snapshot of every ticker ib_async is holding.

        Written so the next STALE_QUOTES stall can be diagnosed from the
        log alone: on each tick we record the ticker's con_id, last
        bid/ask/last, and seconds since our last `pendingTickersEvent`
        for that symbol. If a symbol appears in this list with a large
        ``silent_s`` value, ib_async still has the ticker but is no
        longer firing events for it — distinct from losing the ticker
        entirely (which would cause the row to disappear).
        """
        import time as _t
        interval = float(ctx.settings.get("tick_heartbeat_interval_seconds", 30))
        while True:
            try:
                await asyncio.sleep(interval)
                if not hasattr(ctx.ib, "get_tickers"):
                    continue
                try:
                    tickers = ctx.ib.get_tickers()
                except Exception as e:
                    logger.debug("get_tickers() failed", exc_info=e)
                    continue
                now_mono = _t.monotonic()
                rows: list[dict] = []
                for t in tickers:
                    contract = getattr(t, "contract", None)
                    if contract is None:
                        continue
                    sym = getattr(contract, "symbol", None)
                    if not sym:
                        continue
                    last_seen = last_pending_event_ts.get(sym)
                    silent_s = round(now_mono - last_seen, 1) if last_seen else None

                    def _f(attr, _t=t):
                        v = getattr(_t, attr, None)
                        if v is None:
                            return None
                        try:
                            fv = float(v)
                            # ib_async uses NaN for missing fields
                            if fv != fv:  # NaN check
                                return None
                            return fv
                        except (TypeError, ValueError):
                            return None
                    rows.append({
                        "symbol": sym,
                        "con_id": getattr(contract, "conId", None),
                        "sec_type": getattr(contract, "secType", None),
                        "bid": _f("bid"),
                        "ask": _f("ask"),
                        "last": _f("last"),
                        "silent_s": silent_s,
                    })
                logger.info(
                    '{"event": "TICK_PUBLISHER_HEARTBEAT", "ticker_count": %d, '
                    '"tickers": %s}',
                    len(rows), json.dumps(rows),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('{"event": "TICK_PUBLISHER_HEARTBEAT_ERROR"}')

    hb_task = asyncio.create_task(_heartbeat())

    try:
        await asyncio.Event().wait()
    finally:
        hb_task.cancel()
        try:
            await hb_task
        except (asyncio.CancelledError, Exception) as e:
            logger.debug("tick heartbeat cancel", exc_info=e)
        ctx.ib.unregister_pending_tickers_callback(on_pending_tickers)


async def _heartbeat_loop(ctx: AppContext, pid: int) -> None:
    """Write ENGINE heartbeat to Redis (primary) and SQLite (audit).

    Each heartbeat carries ``started_at`` — the engine process's launch
    timestamp captured once at loop entry. The /api/status endpoint
    surfaces this so the UI can show the "up since …" chip without
    needing a separate startup-marker key.
    """
    from ib_trader.redis.state import StateKeys
    import json as _json

    interval = ctx.settings.get("heartbeat_interval_seconds", 30)
    started_at = _now_iso()
    while True:
        try:
            # Redis — primary, with TTL auto-expiry
            if ctx.redis is not None:
                key = StateKeys.process_heartbeat("ENGINE")
                val = _json.dumps({
                    "pid": pid, "ts": _now_iso(),
                    "started_at": started_at,
                })
                await ctx.redis.setex(key, StateKeys.PROCESS_HEARTBEAT_TTL, val)
            # SQLite — archival
            ctx.heartbeats.upsert("ENGINE", pid)
        except Exception:
            logger.exception('{"event": "HEARTBEAT_WRITE_FAILED"}')
            # Backstop: if the shared scoped session is poisoned
            # (PendingRollbackError after a failed commit elsewhere),
            # roll it back so the whole engine's DB layer self-heals
            # within one heartbeat interval instead of staying dead
            # until restart (live 2026-10-01).
            try:
                ctx.heartbeats._session().rollback()
            except Exception:
                logger.debug("heartbeat session rollback failed", exc_info=True)
        await asyncio.sleep(interval)


def _now_iso() -> str:
    # Server-local (PT) per CLAUDE.md — surfaces as a PT-offset ISO in
    # every heartbeat / status response.
    from datetime import datetime
    return datetime.now().astimezone().isoformat()


if __name__ == "__main__":
    main()
