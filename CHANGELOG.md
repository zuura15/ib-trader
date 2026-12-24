# Changelog

All notable changes to IB Trader are recorded here.
Format: date, type (Added / Changed / Fixed / Deprecated), description.

## 2026-12-24

- **Fixed: per-position P&L stopped updating after an IB reconnect.** ib_async still held the old `reqPnLSingle` request, so every resubscribe failed an assertion (`PNL_SINGLE_SUBSCRIBE_FAILED` x39) and Day / Unrl / Total froze. The stale request is now cancelled before resubscribing.

## 2026-12-23

- **Fixed: futures Open P&L jumped to a wrong LIFO cost overnight** (MNQH7 showed cost 27,774.56, +$106, for a lot bought at 28,176). At IB's nightly reset the executions window drops the previous session's fills and IB re-bases its average cost from its tax lots, so the archived-fill replay could no longer be verified and the basis fell back to a back-solved seed. The engine now keeps the last verified LIFO lots while the position quantity is unchanged (`seed_source: "kept"`). An engine restart after the reset still falls back.

## 2026-12-22

- **Positions: option prices and Day / Unrl / Total P&L for every position.** The engine subscribes to IB's per-position P&L (`reqPnLSingle`) for each held contract and attaches `daily_pnl`, `unrealized_pnl`, `realized_pnl` and `total_pnl` (unrealized + realized) to `/api/positions`. Options, which have no quote stream, get their price from IB's market value. Option (and FOP) average cost is now per-unit (divided by the multiplier, as futures already were), which also fixes 100x-off realized P&L on option closes from the app. Web Positions panel: Day, Unrl and Total columns with totals; options shown by default with a readable label (`NVDA 21Jan28 130C`). Burrow 0.7.9: each row shows Day / Unrl / Total, option rows show a price, and the header totals come from IB.
- **Fixed: watchlist change / change % blank for some stocks** (seen on held GOOG, NVDA, AMZN). Their live tickers stopped receiving IB's previous-close tick, so no change could be computed. `get_ticker` now falls back to the previous session's close from IB daily bars, fetched once per stock per day (`PREV_CLOSE_HIST_FALLBACK`). Root cause of the lost close tick not yet found.
- **Watchlist: right-click → Remove from watchlist** (web desktop; long-press on the mobile page). New `DELETE /api/watchlist/symbols/{symbol}` does the removal server-side so a stale client list can't clobber other edits. Burrow 0.7.8: long-press a Watchlist row → Remove.

## 2026-12-16

### Added
- **Chart tabs stay until you remove them.** Desktop: every chart tab
  (chart-bot slots too, not just right-click pins) has a ×; a closed
  built-in chart stays closed across reloads and layout upgrades, and
  right-click → Add chart brings any symbol back. Mobile Graphs: each
  chart has a × (remembered), and long-pressing a watchlist / positions
  row offers "Add chart", which pins it to the Graphs list for good (or
  restores a removed one). Burrow 0.7.6 does the same: opening a symbol
  from Portfolio / Watchlist adds its chart permanently, and the × on
  the active pill removes one until it's opened again.

## 2026-12-15

### Added
- **Mobile Graphs: a chart for every held position, and drag-to-reorder.**
  Any position without a chart-bot chart now gets its own chart (same pane
  as the others, no bot behind it); it drops off when the position closes.
  Each chart has a ⠿ grip — press and drag to move it anywhere in the list
  (auto-scrolls near the edges). The order is remembered.

### Fixed
- **Quotes stayed dark after a futures-watchdog reconnect.** After the
  11:53 reconnect every resubscribed stream (positions, charts, most of the
  watchlist) came back with no ticks; the watchdog skipped them as "never
  ticked" and reported recovered, so position prices showed "—" for ~12 min
  until a manual deep resync. The watchdog now remembers which contracts
  had ticked before and counts them as silent since their resubscribe; if
  still dark after its one reconnect it cycles every quote subscription
  once (the deep-resync fix) before falling back to alert-only.

## 2026-12-14

### Changed
- **Pinned charts use the standard chart pane.** Charts added from the
  watchlist / positions right-click now render like the chart-bot tabs
  (timeframes, header price, open-order dot, Today/24h P&L, qty +
  BUY/SELL/CLOSE, click-to-close price strip) instead of the legacy
  S/R-line chart. They have no bot behind them; qty and timeframe are
  remembered per symbol.

### Added
- **Right-click a position → "Add chart".** Same menu as the watchlist;
  the pinned tab charts that exact contract (by conId) and is labelled with
  its IB-paste symbol (e.g. ``MYMM7``). The menu is now a shared component.
- **Right-click a watchlist ticker → "Add chart".** Adds a chart tab pinned
  to that symbol in the bottom-right panel, behind the existing tabs (not
  selected). It can be dragged anywhere and closed with its ×, and the
  layout remembers it. Adding a symbol that's already pinned just brings
  its tab forward. Desktop workstation only; the phone layout keeps the
  browser's own menu.

## 2026-12-10

### Changed
- **Browser sign-in now lasts until 15 days of non-use.** The session cookie
  was a fixed 30 days from sign-in, so the web client asked for the access
  key again every month even in daily use. Every authenticated request now
  re-issues the cookie, and `api_auth_cookie_days` (now 15) counts idle
  days. Bearer-key clients (Burrow, scripts) are unaffected.

## 2026-12-02

### Added
- **Console says when IB is slow to accept an order.** If IB hasn't
  accepted a working smart-market order after `order_ack_notice_seconds`
  (default 5), the console shows "IB hasn't accepted the order yet (Ns)
  — waiting on IB, not the market", repeats every 15 s, and confirms when
  IB accepts it. On 2026-12-02 IB held a MYMZ6 sell in PendingSubmit for
  87 s with no console output, which looked like a hang.

## 2026-11-30

### Fixed
- **Quick follow-up orders show LIFO P&L, not IB's average cost.** The
  LIFO basis was only rebuilt by the P&L sweep, seconds after a fill, so an
  order placed in that gap fell back to IB's average cost (MGCG7 sell 2
  then buy 1 three seconds later showed -$96.46; LIFO is about +$5). Each
  futures fill now carries the basis forward through its own lots
  (`LIFO_BASIS_CARRIED`) until the next sweep replaces it.

## 2026-11-29

### Fixed
- **Futures P&L no longer freezes after an IB reconnect.** The P&L sweep's
  `reqExecutions` had no timeout; when the 21:20 watchdog reconnect
  dropped it, the sweep hung for good, the LIFO basis froze on a 21:17
  MNQZ6 lot, and later closes showed P&L far off IB's (e.g. +$176.78 vs
  IB -$17.44); the live chart P&L used the same stale cost. The request
  is now bounded (`ib_order_snapshot_timeout`), and a LIFO basis is used
  only while it is recent (`lifo_basis_max_age_seconds`, 180) and matches
  IB's current quantity AND average cost; otherwise IB's average cost.
- **SMART_MARKET no longer amends an order IB hasn't accepted.** Every
  futures order draws IB warning 2109, which ib_async reports as status
  `ValidationError` before IB acknowledges the order. The walker treated
  that as live and, when IB was slow to ack, fired ~50 amends in 12 s,
  walking the price several ticks with no market feedback (MNQZ6 sell
  196507: 73 s to fill, 7 points worse; MGCG7 195224: 34 s). The walker
  now holds while the order is PendingSubmit / ApiPending /
  ValidationError (`SMART_MARKET_WAIT_ACK`), and `amend_order` waits for
  a real acknowledgement instead of any non-PendingSubmit status.

### Changed
- **Qty spinner steps by 1 for micro futures.** The chart-pane qty
  arrows on MES/MNQ/MGC/MYM and other micros now move 1 contract per
  click (was 10), on desktop and mobile alike.
- **Micro Dow chart replaces Bitcoin.** New chart slot 12 for MYMZ6
  (Micro E-mini Dow, Dec 2026, $0.50/point) sits next to the YMZ6
  chart. The watch-only Bitcoin chart (slot 11) is retired and pruned
  from saved layouts; crypto charting support stays in the code.
  MYMZ6 is also on the watchlist.

## 2026-11-27

### Added
- **Futures quote watchdog with automatic reconnect.** After an IB
  market-data farm blip, IB sometimes stops streaming every futures
  contract while stocks keep ticking (2026-11-25, and 2026-11-27 for
  30 min). The existing watchdog keys off the all-symbol heartbeat, so
  it never fired. A new engine loop checks each streaming FUT contract
  every 15 s; when one that was ticking goes 60 s without a tick during
  Globex hours (confirmed twice), it raises a WARNING naming the silent
  contracts and reconnects IB, once per episode with a 30-minute
  cooldown. The alert clears itself when the streams resume. Tunables:
  `futures_watchdog_*` in `settings.yaml`.
- **STALE tag on chart headers.** A futures chart shows a grey STALE
  tag next to its price when no live quote has arrived for over a
  minute while Globex is open.

### Fixed
- **SMART_MARKET walker now steps in the contract's tick.** It stepped
  a hardcoded $0.01, so on gold ($0.10 tick) most amends were off-tick
  and IB rejected them ("Invalid Price"); a GCG7 sell took ~50 s to
  fill. Each step is now one contract tick, amended prices are snapped
  to the tick grid, and the ETH slippage floor is snapped conservatively.

## 2026-11-25

### Changed
- **"Wall" now means any line that would run into price if extended
  left.** The first version only looked 10 bars back from a line's
  start and spared confirmed (3+ touch) lines, so solid fans off a
  rally stayed. A line is now a wall line when, extended left from its
  origin to the first visible bar, it crosses the price line, whatever
  its touch count. In a fan off a steep run only the outermost line,
  the one from where the run began, survives. Measured on prod's
  12-hour 1m data: NQZ6 keeps 6 of 25 lines, GCG7 2 of 9.
- **Lines off a wall are hidden by default.** The "Hide lines off a
  wall" setting now defaults to on, so the SR filters checkbox for
  them starts unticked. An explicit choice already saved in a browser
  is kept.

### Added
- **Chart setting to hide S/R lines off a wall.** When price runs
  steeply, each small pause on the way up (or down) anchors its own
  dotted support/resistance line to the same later pivot, drawing a
  fan of near-parallel lines. The new "Hide lines off a wall" setting
  (Settings modal, and the SR filters popover on every chart) hides
  these: unconfirmed (2-touch) lines whose origin has price on the
  wrong side of the line within the 10 bars before it. Confirmed lines
  (3+ touches) always stay. The setting is saved per browser. It changes the display only; bot signals are unaffected.

## 2026-11-24

### Changed
- **Gold charts rolled GCZ6 -> GCG7 and MGCZ6 -> MGCG7 (Feb 2027).**
  IB is warning about the December delivery close-out. January gold
  barely trades, and IB lists no January micro, so both roll to
  February, the next active month. chart-bot-1/-7 symbols,
  direction_symbols, and the slot-1/slot-7 tab names were updated; bot
  ids and ref_ids are unchanged.

## 2026-11-22

### Fixed
- **Open pages pick up contract rolls and watchlist edits.** The
  watchlist and each chart pane read their symbol once at page load, so
  a page opened before a roll kept showing (and polling) the old
  contract until reloaded. Both now re-read every 60 s and when the tab
  becomes visible; the chart only remounts when its symbol changes.
- **Expired-contract history polls no longer tie up IB.** A chart still
  open on a rolled contract (CLZ6) re-asked IB for contract details on
  every history poll — ~9 calls/s through the global IB throttle that
  order placement shares. Expired futures are now negative-cached after
  the first lookup, and `/engine/history` answers 410 with a one-line
  `HISTORY_CONTRACT_EXPIRED` warning instead of a 502 + traceback, so
  charts stop retrying.

### Changed
- **Crude chart rolled CLZ6 -> CLF7 (Jan 2027).** CLZ6 expired
  2026-11-20. chart-bot-5 symbol, direction_symbols and the slot-5 tab
  name updated; bot id/ref_id unchanged.

## 2026-11-21

### Added
- **Multi-timeframe RSI scale under every chart.** A 0–100 strip with
  oversold/overbought zones shows a marker each for 3m, 1h, 4h and 1D
  RSI(14). The chart's own timeframe is ringed and reads the same value
  as the RSI pane; the others re-fetch bars on their own cadence (3m
  every minute, 1h every 30 min, 4h every 2 h, 1D every 12 h) and fold
  the live price into their last bar. Display-only; hidden when the RSI
  pane is turned off.
- **Desktop chart timeframe toggle.** Chart panes get a 1m / 3m / 1h /
  4h / 1D toggle in the header, remembered per slot. Saved zoom is now
  per timeframe so a 1-min window isn't restored onto daily bars.
- **Bitcoin chart (slot 11, watch-only).** New `chart-bot-11` charts BTC
  spot through IB's crypto venue (ZEROHASH) on desktop, mobile web and
  Burrow. Crypto contracts qualify on ZEROHASH instead of SMART, bars use
  IB's AGGTRADES feed (IB has no TRADES data for crypto), and quotes skip
  the stock-only generic ticks. Chart-bot `sec_type` now flows into the
  engine's quote subscriptions so "BTC" isn't mistaken for the Grayscale
  Bitcoin Mini ETF.
- **Crypto orders refused for now.** Any CRYPTO order is rejected up front
  (`CRYPTO_ORDER_REFUSED`) with a "watch-only" console message until IB's
  crypto order rules (IOC/Minutes TIF, cash-quantity market buys,
  fractional sizes) are supported.

## 2026-11-18

### Added
- **Cash indices on the watchlist (watch-only).** TNX (10-year Treasury
  yield), TYX, FVX, IRX, VIX, SPX, NDX, SOX (PHLX Semiconductor)
  and K200 (KOSPI 200, KRW) now qualify as IB indices on
  their home exchange instead of failing as stocks, so they quote and
  chart like any other watchlist symbol. Yield indices read as yield × 10
  (TNX 42.5 = 4.25%). Live quotes need the matching IB index market-data
  subscription.

### Fixed
- **Chart RSI pane lagged the price line.** The RSI was only recomputed
  on the 30 s history refresh (and the catch-up after returning to the
  tab or app), so it sat frozen while price ticked and then jumped. It now
  updates on every live tick, in the web app and Burrow's embedded chart.

### Changed
- **Wedge (converging S/R triangle) shading off by default.** New
  Settings → Chart indicators → Wedges toggle (`chartShowWedges`) brings
  it back. Detection is unchanged; only the striped overlay is hidden.
- **Burrow chart: price axis shows one decimal again, and the live point
  opens next to the axis.** The phone chart restored an old saved right
  gap on every open, leaving the price 20-25% in from the edge; it now
  keeps the saved zoom width but always opens with a small fixed gap
  (~4% of the view, at least 2 bars).

## 2026-11-16

### Fixed
- **Console close P&L missing when IB's average cost is wrong.** On
  `close MGCZ6` (#7508) IB reported the position's avgCost at half the
  fill price, so the sanity guard suppressed the P&L line even though the
  LIFO lots built from our own fills were correct. The LIFO basis is now
  used first and the guard only checks the average-cost fallback. When
  neither basis is usable the console prints `P&L: — (cost basis
  unavailable)` instead of nothing.
- **Futures LIFO cost wrong after the oldest lot ages out of IB's 24 h
  window.** GCZ6 short 3 showed a LIFO average of ~3811 (real 3856.2:
  3837.6 / 3852.0 / 3879.0). The pre-window lot's cost was back-solved
  from IB's average, but a day of adds had diluted its weight so far that
  IB's rounding blew up into a 3551 "short". The archived fills are now
  matched against IB's current average directly, and an ill-conditioned
  back-solve falls back to IB's average instead of inventing a cost.

## 2026-11-15

### Changed
- **Recommendation gauge: head & shoulders rule removed.** The operator
  found structural problems with it; over 4 weeks of 1/3/5-min futures
  bars it fired rarely and showed no edge (#102). Stored configs drop the
  rule automatically (the merge only keeps rules in the registry).

## 2026-11-13

### Fixed
- **Engine no longer wedges after an IB connection blip.** Each IB
  order-snapshot request (open, all-open, completed orders) now times out
  after `ib_order_snapshot_timeout` (15 s). At 03:46 an IB connectivity
  loss (1100 → 1102) dropped a reply mid-snapshot; the unbounded await
  held the snapshot lock, so every later order listing and `close SYMBOL`
  hung — a 10:22 `close MGCZ6` never ran. A timed-out snapshot now fails
  that one call (`REQ_ALL_OPEN_ORDERS_TIMEOUT`) and frees the lock.
- **`close SYMBOL` no longer waits out a dead completed-orders request.**
  After that blip the Gateway stopped answering completed-orders, so each
  snapshot (and each close) paid the 15 s timeout. After one timeout the
  request is now skipped for `ib_completed_orders_cooldown` (300 s), then
  retried.

## 2026-11-12

### Added
- **Wider plot in Burrow's chart.** The embed's price axis shows whole
  numbers (narrowest labels), keeps a one-bar right gap instead of four,
  and its pick strip is invisible until held, so the line runs to the
  axis. Desktop charts are unchanged.
- **Limit orders from the chart in Burrow.** In the chart embed a tap on
  the price strip beside the axis — press and hold for 1 s on touch (slide
  to adjust; a tap or shorter hold does nothing) — hands the tick-rounded price to
  Burrow's native bridge (`window.BurrowNative.limitPick`), which opens a
  confirm sheet; nothing is sent from the page. Order handles and the
  pick strip are finger-sized on touch screens, and drag-to-amend uses
  pointer events so it works with touch (it was mouse-only); a tap on a
  handle reveals its cancel ✕. `tickSizeFor` moves to `chartUtils`.

### Fixed
- **Chart missing recent bars after switching away and back.** While
  Burrow (or a browser tab) was in the background the chart missed live
  ticks, and the engine's history cache can trail by ~5 min, so the gap
  drew as a straight segment with a stalled RSI until the cache expired.
  `/api/history` takes `max_age` (floored at 30 s; stale entries are
  still served while a refetch runs), and the chart asks for it on wake
  and whenever its live bars start more than two bars past history,
  then re-polls 10 s later (at most 3 tries per hole).
- **Chart price axis stopped following the line on touch screens.** Any
  tap, X pan or swipe on the chart ended in a `pointerup` that locked the
  Y axis (auto-scale off), and every 30 s refresh then re-pinned that
  range, so in Burrow's chart embed the line could drift off-screen. Y
  now locks only when the price axis itself was zoomed (lightweight-charts
  turns auto-scale off for that alone), refreshes keep an auto-fitted Y
  auto-fitted, and a chart capture no longer leaves Y pinned.

## 2026-11-11

### Changed
- **Burrow chart embed uses a navy dark theme.** `burrow-dark` moves from
  pure black to the navy palette Burrow 0.6.0's native screens use, so
  the chart blends into the app.

### Fixed
- **`GET /api/trades` slow enough to time out.** Serializing the whole
  trade history took ~50 s (3 MB, a few queries per trade), so Burrow's
  Trades poll hit its 30 s timeout. New `limit` (1–500) with
  `status=closed` returns only the most recently closed trades; Burrow
  asks for 50. Without `limit` the endpoint is unchanged.
- **Diagnostics overlay over Burrow's chart.** The white-screen watchdog
  treated the chart embed (`?embed=chart`) as blank on WebViews where
  `#root` collapses under the embed's `position: fixed` shell, and opened
  the full-screen Diagnostics list in place of the chart. The embed shell
  is now exempt the same way the login shell already was.

### Added
- **Chart timeframes (#105, ADR-020).** `SymbolChart`/`BotChart` take a
  `timeframe` of 1m (default, unchanged), 3m, 1h, 4h or 1D, with IB doing
  the bar aggregation. The history window grows with the timeframe
  (3 days for 3m up to a year for 1D). S/R, auto-signals and the
  recommendation gauge stay 1m-only. Daily bars are labelled by trading date.
- **Chart-only embed page:** `/?embed=chart&symbol=…&secType=…&slot=…&tf=…&theme=dark|light`
  renders one chart with no app shell, for Burrow's native screens.
  Symbol, timeframe and theme switch in place through `window.burrowChart.set()`.
  Adds the `burrow-dark` / `burrow-light` themes; neither is persisted.
- Engine: `BAR_SECONDS_BY_SIZE` now covers every IB bar size up to 1 day,
  and `history_duration_str` asks for years past 365 days, which IB requires.

## 2026-11-10

### Added
- **ib-api access key is now required (ADR-019, #104).** `API_SECRET_KEY`
  (≥ 32 chars) must be in `.env`; ib-api exits with code 2 without it. Every `/api`, `/ws`
  and docs request needs `Authorization: Bearer <key>` or the browser session
  cookie. Previously the key was never wired in, and `/ws` was never checked
  even when it was. Browsers get a **login screen** and enter the key once:
  `POST /api/auth/login` sets an HttpOnly, `SameSite=Strict` cookie
  (30 days, `api_auth_cookie_days`) that fetch, WebSocket and SSE all carry.
  **Settings → Access → Sign out** clears it. `?token=` is no longer accepted.
- **`scripts/api_curl.sh`** — curl with the access key from `.env` (passed on
  stdin, never in `ps`). Used by `ops/health_check.sh`, `check_dev_can_shutdown.sh`,
  `e2e-live.sh` and `deploy_prod.sh`.

### Changed
- `check_dev_can_shutdown.sh` refuses Ctrl+C when ib-api is up but rejects
  the key (bot state unknown). An unreachable API still lets the shutdown through.
- `deploy_prod.sh` stops before touching prod if prod's `.env` has no
  `API_SECRET_KEY`.
- `make dev` waits on the public `/api/auth/session` instead of `/api/status`.
- **Recommendation badge moved into the chart header**, right after the
  symbol and price (hover still shows the reasons), instead of floating
  over the top-centre of the plot. Charts without a header keep the
  overlay.
- **Mobile real-estate pass.** The "Expand all" row is gone (now a ⊞/⊟
  icon in the header on the Graphs tab); an open chart has no separate
  title bar (its collapse chevron sits in the chart's own header row);
  chart panels and Pos sections run edge to edge; slimmer header and
  section bars. The B/S/C band now shows Day and 24h realized P&L (whole
  dollars on mobile) and the position as +n/−n.
- **Price labels drop trailing zeros** on every chart ("4135.00" →
  "4135", "4126.20" → "4126.2"); the RSI pane's 20/80 labels no longer
  clip.

### Fixed
- **Diagnostics overlay popped up over the login screen.** The white-screen
  watchdog only recognised the trading layouts, so the access-key login
  screen (which replaces them) looked like a blank page and the overlay
  opened on top of it, most visibly in Burrow on the phone. The login screen
  now counts as a rendered shell, and so does the "Connecting…" state shown
  while the session check is in flight (seconds over a Tailscale relay).
  Because those screens are `position: fixed`, `#root` can collapse to 0
  height (Galaxy Fold cover screen, 296 px wide), which the watchdog also
  read as a white screen. For them it now goes by the screen's own size.
- **Clients could keep running an old build.** ib-api served `index.html`
  with no `Cache-Control`, so a WebView's disk cache (it survives app
  restarts) could keep loading the previous bundle. It's now `no-cache`;
  hashed assets are unchanged.
- **Prices lag 4–5 s when returning to an idle tab.** On wake the charts
  and watchlist reconnect their quote stream, but the server only
  forwarded ticks that arrived *after* the subscribe, so the price stayed
  stale until the next tick (seconds in a quiet market). `subscribe_quote`
  now sends the newest quote immediately, then tails from it.

## 2026-11-09

### Changed
- **Mobile layout redesigned for portrait.** Three tabs on a bottom bar:
  **Pos** (positions, working orders, console — collapsible sections),
  **Graphs** (every desktop chart as a collapsible panel stacked
  vertically; any number open at once, open set remembered; collapsed
  panels show the position + live P&L), **Watch** (watchlist). Header:
  status, 24 h futures P&L, alerts bell with count, and a ⋯ menu for
  Signal rules, Settings, Trades, Bot trades, Logs and Resync. Charts are
  the same desktop pane (B/S/C, qty, price strip, order lines, cancel,
  fills, recommendation badge). Portrait foldables up to 1000 px wide
  (Galaxy Fold inner screen) also get this layout. The old 5-tab swipe
  layout and `MobileTradeView` are removed.
- **Narrow desktop windows use the mobile layout.** Any viewport under
  1100 px (e.g. a browser snapped to half a 1920 screen) switches to the
  Pos / Graphs / Watch layout and back live on resize; Settings →
  Layout mode still forces either. Breakpoint lives in
  `frontend/src/app/layoutBreakpoint.ts`.
- **Recommendation markers (#102):** the text arrows are replaced by small
  triangles the same size as the fill dots — up/green for buy, down/red
  for sell, solid for Strong, outline for plain Buy/Sell; hover one for
  its grade and reasons. Only the last 30 minutes are drawn
  (`display.historyMinutes`, editable in ⇅ Signals).

## 2026-11-08

### Added
- **Trade recommendation gauge (#102) — label only, never trades.** Chart
  panes show a Strong Sell / Sell / Neutral / Buy / Strong Buy badge (or
  "No trade" during a blocked time; hover lists the reasons) and labels
  on bars where the call changed. Three rule groups: primary signals
  (S/R bounce, double/triple bottom & top, head & shoulders — tolerances
  in ATR), RSI reinforce/veto, and Pacific-time rules (No trade 5 min
  before 4:00, 5:30, 11:00, 12:45, 13:00, 14:00, 16:00, 17:00, 21:00;
  weak before any other hour and 6:00–7:30). Everything is configurable
  in a new **⇅ Signals** editor in the header, stored globally
  (`GET/PUT /api/signal-rules`, Redis) and shared by all devices. Rules
  come from a registry with param schemas, so new rules appear in the
  editor without UI changes. Defaults tuned on 8 h of real GC/NQ/MNQ
  1-min bars (~40–55 labels per 8 h).
- **`scripts/deploy_prod.sh`** — one-command prod deploy from the dev
  box: refuses on a dirty prod checkout or a bot holding a live
  position, shows incoming commits, `git pull --ff-only`, `npm ci` /
  `alembic upgrade` when needed, Ctrl+C + `make prod` inside the
  `trading` screen session, then waits for a new engine heartbeat.
  `--dry-run` previews, `--yes` skips the prompt.
- **IB execution archive (`ib_executions`, migration e7b3c9a41d20).**
  Every execution the engine sees — account-wide, including TWS and
  mobile fills — is now stored permanently (IB's API forgets them after
  ~24 h).

### Fixed
- **Futures LIFO for positions older than 24 h (#101).** A partial close
  of a position opened before IB's 24 h execution window was priced at
  IB's average cost (2026-11-08: 1 GCZ6 sold showed −$315.84). The
  pre-window lots are now rebuilt from the execution archive — replayed
  from the last point the position was flat and accepted only when that
  reproduces IB's quantity and average cost; otherwise IB's average is
  used as before (logged as `LIFO_SEED` with `seed_source`). Positions
  opened before the archive existed stay on IB's average until closed.

## 2026-11-06

### Added
- **Cancel a working order from the chart.** Hover an order line's
  right-edge handle, or hover the amber open-orders dot in the chart
  title, and click ✕ → "cancel?" → click again to send. New
  `POST /api/orders/cancel` → engine `/engine/cancel-order` (404 for an
  unknown order, 409 for TWS-bound orders this session can't cancel;
  writes a CANCEL_ATTEMPT audit row — IB's Cancelled status stays the
  terminal signal). TRAIL orders now get a cancel-only handle. The dot
  popover stays open briefly after the pointer leaves so its buttons
  are reachable.

### Changed
- **Charts: RSI back on, with on/off settings for RSI and volume.** New
  Settings → Chart indicators section toggles the volume histogram and
  the RSI(14) pane (with divergence lines) independently; both default
  on. The bot chart panes had RSI hard-disabled since 870d931 — they now
  follow the setting. Hiding volume hands its bottom strip back to the
  price line. Direction Lab keeps RSI off.
- **RSI pane:** fixed 20–80 scale (readings beyond clip at the edge),
  shaded overbought 70–80 (red) and oversold 20–30 (green) zones, and a
  dashed 50 midline.

## 2026-11-05

### Changed
- **Chart fill markers:** buy/sell dots no longer print the lot size
  inline — hovering a dot shows its signed size (+n / −n). Dots are now
  drawn by a series primitive sized as a multiple of the price line's
  thickness (default 2×), adjustable 1–10× under Settings → Chart
  signals → "Fill dot size" (the native markers couldn't go below ~8px).

## 2026-10-22

### Changed
- **CL chart rolled CLX6 → CLZ6 (Dec 2026).** chart-bot-5 symbol/symbols,
  `direction_symbols`, and the slot-5 layout tab name (the rename pass
  syncs persisted layouts). Bot id/ref_id unchanged.

## 2026-10-16

### Changed
- **Futures P&L is now LIFO (#101).** A partial sale is matched against
  the most recent add instead of IB's average cost, and the remaining
  contracts keep the cost of the older lots. Applies to the chart pane
  Today / 24h figures, the header 24h FUT card, the positions panel
  (Avg Cost + P&L for FUT) and the chart's live open-P&L number, and
  the console close readout. Realized + open P&L still sums to the same
  total as IB; only the split differs. Hovering any of these shows IB's
  average-cost figure. Positions held from before the ~24 h execution
  window are treated as one lot at IB's average cost (back-solved from
  IB's numbers); a contract that can't be solved cleanly falls back to
  IB's figures and logs `LIFO_PNL_FALLBACK`. Stocks and options are
  unchanged. `/engine/positions` keeps `avg_cost` as IB's value and adds
  `lifo_avg_cost` for FUT.

## 2026-10-06

### Fixed
- **Engine never reconnected after the 14:45 PT Gateway drop.** The
  02:30 PT scheduled reconnect set `_expected_disconnect` and nothing
  reset it, so the afternoon Gateway disconnect was logged as
  "expected" and the reconnect-with-backoff loop never started — the
  engine sat on "Not connected" until a manual restart (Oct 5 and 6).
  The flag is now consumed by the one drop it covers and reset on every
  `connect()`. `reconnect_ib` also hands off to the backoff loop when
  its own reconnect attempt fails, instead of leaving the engine
  disconnected.

### Removed
- **Daily 02:30 PT scheduled IB reconnect.** Added 2026-05-27 as a
  pre-emptive cure for silent tick stalls; the tick-silence watchdog,
  hourly prophylactic resubscribe and reconnect-with-backoff loop now
  cover that, and the nightly forced disconnect is what masked the
  14:45 PT Gateway drop above. `ib_daily_reconnect_pt` /
  `ib_daily_reconnect_max_gap_hours` settings are no longer read. The
  manual `POST /engine/ib/reconnect` endpoint is unchanged.

## 2026-10-01

### Fixed
- **Stale "Gateway disconnected — trading paused" banner surviving
  engine restarts.** The `IB_GATEWAY_RECONNECTING` /
  `IB_GATEWAY_DISCONNECTED` alerts were only auto-resolved on a
  reconnect within one engine process's lifetime; an alert raised by
  an engine that was killed mid-reconnect (Gateway restarted, then
  `make prod`) persisted in `alerts:active` indefinitely and kept the
  amber banner up while the stack was healthy. Engine startup now
  clears these alerts once Redis is connected — at that point the
  engine is already IB-connected, so any lingering reconnect alert is
  stale by definition.
- **Engine-wide DB poisoning after one "database is locked" error.**
  The command-audit write in `execute_single_command` used a raw
  `session.commit()`; when it hit transient SQLite lock contention,
  the shared scoped session entered pending-rollback state and every
  later DB write in the engine failed with `PendingRollbackError` —
  heartbeats, fill handling, and commission persistence stayed dead
  until restart (live 11:10, order 15444 / `buy GCZ6 1`). The audit
  write (and the bot-bootstrap update) now go through `safe_commit`
  (rollback + lock retry), a lint-style test forbids raw
  `.commit()` outside the data layer, and the engine heartbeat loop
  rolls the session back on write failure as a backstop so any
  future poisoning self-heals within one 30 s heartbeat instead of
  lasting until restart.
- **Chart history/SR 504 bursts during HMDS slow spells.** IB's
  historical-data farm intermittently takes 45+ s to answer the
  1-min futures pulls; because every chart pane's 5-min cache TTL
  expires in sync, each slow spell surfaced as a burst of
  `ENGINE_HISTORY_TIMEOUT` / `ENGINE_SR_TIMEOUT` 504s across all
  charts at once, then "resumed" when the late fetch landed in the
  cache. `/engine/history` now serves stale-while-revalidate: a
  stale-but-servable cache entry (≤ 30 min) answers immediately and
  the IB refetch runs in the background (single-flight — concurrent
  identical requests share one fetch). Safe by design: the frontend
  merges live quote-tick bars on top of this base layer, so
  staleness only delays volume/close backfill, never chart recency.
  SR shares the same cache and inherits the fix.
- **Engine startup wedge: concurrent order snapshots orphaned each
  other's ib-async futures.** ib-async keys snapshot requests
  (openOrders / completedOrders) globally, so when the startup
  reconciler and the 20s orders sweep (#98) called
  `get_open_orders()` at the same moment, the reconciler's await hung
  forever — the internal API on :8081 never bound and the UI/bots
  showed connect_refused until the engine was killed (seen on three
  consecutive prod restarts 2026-10-01). Three-part fix: snapshot
  requests are serialized behind a client-level lock, the startup
  reconcile's snapshot is time-bounded (`reconciler_snapshot_timeout`,
  default 30s — on timeout it reconciles degraded with a WARNING and
  the sanity loop catches up), and the internal API now binds BEFORE
  the startup reconcile so no reconcile failure mode can keep the
  engine unreachable.

## 2026-09-27

### Changed
- **Micro Gold rolled MGCV6 → MGCZ6 (Dec 2026).** IB blocks new
  orders on October gold inside the delivery close-out window (first
  notice 9/30), so the micro rolled immediately: chart-bot-7,
  `direction_symbols`, and the slot-7 tab name (rename pass carries
  it into persisted layouts).
- **Full Gold rolled GCV6 → GCZ6 (Dec 2026).** chart-bot-1 + slot-1
  tab name; slot 1 predates MIGRATED_TABS, so it gains an entry
  (rename-pass coverage). Operator rolls the live GCV6 position
  separately — the buy side of October gold is blocked pending a
  delivery-intent declaration (IB order-handling rule seen live on
  order 6761), while risk-reducing buys on the held contract remain
  allowed.

## 2026-09-22

### Added
- **Direction Lab: TypeSafe Jev wired via its native typed API.** Jev
  is not an OpenAI-compatible chat model — it answers typed "Choice"
  questions (`POST /v1/systemone`) with a probability distribution.
  The jev provider now sends structured state (symbol, bar size,
  closes, last) and one UP/DOWN/FLAT Choice question, and the lab
  card shows the full distribution + confidence instead of a one-word
  reply. Grok's chat path is unchanged. Activation needs JEV_API_KEY
  in prod `.env`; base URL and model (`jev-latest`) ship in
  settings.yaml.

- **Direction Lab symbol dropdown + expanded sampling set.** The
  lab's symbol box is now a dropdown fed by
  `GET /api/direction/symbols` (proxied from the engine's live
  sample buffers), so it can never offer a symbol the compute
  endpoint would refuse. `direction_symbols` grows to
  [NQZ6, YMZ6, MGCV6, CLV6] — all chart-anchored futures, sampling
  is cache-reads only, LLM spend stays button-only. Picking a symbol
  switches the lab chart immediately.
- **Direction Lab chart + on-demand verdict overlay.** The lab tab
  now embeds a live SymbolChart (SR/RSI off) for the entered symbol
  with a top-left overlay: LOC (slope ticks/min + accel) and JEV
  (probability % + confidence) up/down glyphs, symbol input, and the
  ⟳ compute button. Run history with raw replies/latency/prompt
  moves below the chart.

### Changed
- **CL rolled CLV6 → CLX6 (Nov 2026) — V6 expired 2026-09-22.**
  chart-bot-5 symbol/symbols, `direction_symbols`, and the layout tab
  name all updated. New: a rename pass in the layout migration syncs
  persisted chart-bot tab labels to the current contract per slot, so
  future rolls only touch the MIGRATED_TABS entry (previously a
  rolled slot kept its stale tab name forever). Bot id/ref_id
  unchanged, so no SQLite bootstrap cleanup is needed.

### Fixed
- **`.env` secrets never reached `os.environ` in the engine.**
  `dotenv_values` returns a dict without touching the process env,
  but the direction endpoint reads provider keys via
  `os.environ.get` — so XAI/JEV keys in `.env` were invisible and
  both providers stayed "off". Engine startup now exports .env
  values into the process env (existing process env wins).
- **LLM direction prompts truncated NQ/YM-scale prices.** The closes
  CSV used 6-significant-digit `%g` formatting, so 23456.25 went to
  Grok as 23456.2. Now `.10g`; Jev gets raw floats via JSON.
- **Stale stop-loss prices on TWS-edited orders — root cause found
  and fixed.** Not the Gateway (operator correctly challenged that
  hypothesis): ib_async's openOrder cache merge refreshes auxPrice on
  every re-report but never trailStopPrice, and both stop_price
  extraction sites preferred trailStopPrice — freezing the displayed
  trigger at the engine's first sight of the order while qty and
  fills kept flowing. Extraction is now order-type aware: TRAIL reads
  trailStopPrice (its live walking trigger), everything else reads
  auxPrice first. Verified by the restart-snapshot signature: every
  engine restart captured the then-correct price, then froze.

## 2026-09-21

### Added
- **YMZ6 chart (slot 10) + watchlist entry.** E-mini Dow Dec ($5/pt,
  CBOT) tabbed next to NQZ6 on desktop and mobile; chart-bot-10 YAML
  (manual-entry-only). Watchlist updated live via API. Subscription
  safety: the engine subscribes from a deduped union of watchlist +
  chart anchors, so the symbol appearing in both never double-
  subscribes one conId (the 2026-09-09 cancel-roulette class).

### Changed
- **Direction callout moved to a dedicated Direction Lab tab (#100
  iteration 2).** The always-on chart-header chips are gone; a new
  "Direction Lab" tab (variant T stash tabset + layout migration)
  carries a Compute button that POSTs /api/direction/compute →
  /engine/direction/compute. The engine keeps only the free local
  sampling loop; LLM tokens are spent ONLY on button press. Each run
  shows LOC (slope + accel), GROK and JEV verdicts with raw reply,
  per-provider latency and the exact prompt sent — built for
  iterating without touching the trading panes.

## 2026-09-20

### Added
- **Directional callout chips on the NQ chart (#100, pilot).** Chart
  header shows three advisory readouts: LOC (engine-computed
  regression slope + curvature over the last 30min, ~2s refresh),
  GROK (xAI grok-4-fast) and JEV (TypeSafe Jev) — the LLMs get a bare
  CSV of 3-min closes once per completed bar and must answer one word
  (UP/DOWN/FLAT). Keys via .env (XAI_API_KEY, JEV_API_KEY); a missing
  key renders the chip as off. Backend-only calls; tunables in
  settings.yaml (direction_*). Never order-gating.

### Removed
- **Expired futures cleanup.** Sep Nasdaq charts (MNQU6 slot 3, NQU6
  slot 4 — last traded 2026-09-18) deleted: bot YAMLs, desktop/mobile
  tabs, and persisted-layout pruning via REMOVED_CHART_SLOTS; the
  CLV6 / NQZ6 / MNQZ6 layout migrations re-anchored off the retired
  slots. Expired MGCQ6 removed from the live watchlist (API PUT).
  CLV6 (last trade ~2026-09-22) kept — roll to CLX6 imminent.

## 2026-09-17

### Fixed (later)
- **Phantom stop line after cancelling an order in TWS.** The IB
  Gateway session never receives cancels for orders owned by another
  client, so a TWS-cancelled order is re-reported as open
  ("PreSubmitted", orderId 0) in every reqAllOpenOrders snapshot —
  the sweep faithfully kept it in orders:open and the chart kept
  drawing its sl marker. get_open_orders now cross-checks
  reqCompletedOrders (authoritative account-wide): any permId that
  appears among completed orders is filtered as a Gateway ghost.

### Added
- **Drag-to-move working orders on the chart (#99).** Each draggable
  order line gets a grab handle at the price-axis edge (the line
  itself stays passive so pan/crosshair are unaffected). Drag moves
  the line tick-rounded; drop shows a ✓/✕ confirm chip (6s timeout
  reverts); ✓ amends the order at IB via
  ``/api/orders/amend`` → ``/engine/amend-order``. LMT amends
  lmtPrice, STP amends the auxPrice trigger; TRAIL (server-managed)
  and TWS-bound orders (IB refuses non-owning-client modifies) are
  drag-locked. AMENDED transaction row for audit.

### Fixed
- **Working orders modified in TWS vanished from orders:open.** A TWS
  replace re-binds the order to TWS's client, so it returns from
  reqAllOpenOrders with orderId=0; the sweep skipped it and purged
  its row. get_open_orders now binds this client's prior-session
  orders (reqOpenOrders) and keys unbound orders by IB's stable
  permId; the sweep migrates rows across re-keys; cancel_order falls
  back to the live open-trades store and reports an honest failure
  on truly foreign orders instead of a phantom CANCELLED.

## 2026-09-15

### Added
- **Chart header order awareness (#98).** Each chart pane's top-left
  now shows the live last price next to the ticker, plus an amber dot
  when IB holds working orders on that contract (hover lists them);
  dashed price-axis markers (lim / sl / trl) render at each order's
  price while it is in the visible range.

### Fixed
- **orders:open Redis hash stale/incomplete (#98).** Two structural
  fixes: (1) the ledger's register event was dropped on placement, so
  a resting order with no later status transition (a parked GTC stop)
  never appeared in orders:open; (2) a new periodic IB-truth sweep
  (``orders_open_sync_seconds``, default 20s) reconciles the hash
  against reqAllOpenOrders — upserting live IB working orders
  (including ones placed directly in TWS) and purging zombie rows
  (prod carried June/July rows on expired contracts as "open").

## 2026-09-14

### Added
- **Native stop orders (STP) at limit parity (#97).** New ``stop``
  strategy: ``buy|sell SYMBOL QTY stop PRICE`` places a fire-and-forget
  GTC IB STP (auxPrice trigger). ``--stop-loss PRICE`` is now real —
  after the entry fills, a protective STP is placed at the given
  absolute price (parity with ``--take-profit-price``); wrong-side
  values (SELL stop at/above fill, BUY stop at/below) are refused with
  a WARNING alert instead of placed, since they would trigger
  instantly. Exit legs (profit taker / trailing stop / stop loss)
  share an OCA group whenever two or more are present. After-market
  handling: ``outsideRth=True`` always (STK simulated stops trigger
  4am–8pm ET; FUT native Globex ~24h); ``includeOvernight`` is never
  tagged — the IBEOS overnight venue is LMT-only and rejects STP.
  Stop prices are tick-validated like limit prices. Parser also gains
  ``--price`` / ``--stop-price`` flags, fixing a latent bug where the
  synthesised bot cmd_text emitted ``--price`` that the parser
  rejected as unknown.

## 2026-09-09

### Fixed
- **Watchlist quotes dying mid-RTH (bid/ask −1, frozen last) — overnight
  twin reverted.** ib_async keys Tickers by ``hash(contract)`` (= conId)
  and ``ticker2ReqId`` holds ONE reqId per Ticker, so the IBEOS twin
  subscription (same conId as SMART) overwrote the SMART reqId mapping;
  every hourly prophylactic cancel then popped whichever reqId was
  registered last — a cancel-roulette that left ~half the stock symbols
  with only the (closed) overnight venue subscribed during RTH. The twin
  (2026-09-06) is fully reverted. KEPT from that change: close-only
  snapshot ticks publish, and the post-reconnect resubscribe reads the
  Redis watchlist + chart anchors instead of the stale YAML seed. Live
  overnight stock quotes need a second IB client connection (own ticker
  registry) — future work.

## 2026-09-06

### Fixed
- **Watchlist blank on Sunday evenings.** SMART streaming market data
  carries nothing during IB's overnight session (IBEOS, Sun 8 PM – Fri
  3:30 AM ET), so stock quotes vanished after the weekend TTL expiry
  even though subscriptions were healthy. Each STK watchlist symbol now
  gets a second subscription on exchange=OVERNIGHT whose bid/ask/last
  backfill the quote when SMART is silent; close-only snapshot ticks
  also publish now (previously dropped). Post-reconnect resubscribe
  fixed to use the Redis watchlist + chart anchors instead of the
  stale YAML seed.

## 2026-09-01

### Added
- **`close SYMBOL` — ticker-wide cancel sweep + net flat (#96).** New
  console form (`close GCV6`, `close GCV6 limit 4470.0`): cancels ALL
  working IB orders on that contract — including orders placed directly
  in TWS — echoing each cancellation to the console and recording
  CANCEL_ATTEMPT/CANCELLED transaction rows, then nets the IB position
  flat via the requested strategy (default smart_market) through the
  standard order path. Flat + pending orders → sweep still runs. A
  single failed cancel raises a WARNING alert and continues (halting
  mid-close is worse). `close SERIAL` is unchanged. The chart CLOSE
  button now sends `close <symbol>` so button closes sweep too.
  `get_open_orders()` gained `local_symbol` / `order_type` /
  `limit_price` fields (localSymbol is authoritative for the futures
  month).

### Changed
- **`close SYMBOL` order of operations.** The close now runs FIRST and
  the ticker-wide cancel sweep runs after it — and only when the close
  actually filled (FILLED/PARTIAL_FILL on the close leg's ledger). A
  failed, timed-out, or resting close leaves every working order
  untouched and prints a WARNING. Cancellation lines print after the
  order output. The sweep still targets the pre-close snapshot, so it
  can never cancel the close order itself.

### Fixed
- **`close GCV6` 500 through the UI (`invalid literal for int()`).**
  The API route re-parsed close commands field-wise and the engine
  rebuilt the text from `serial`/`strategy` — the SYMBOL form crashed
  and limit prices were silently dropped on serial closes. The relay
  now passes the operator's text verbatim (`CloseRequest.raw`); the
  field-wise form remains for bot callers. Contract tests pin both.
- **Mock IB drift: `place_limit_order(oca_group=…)`.** The engine's
  profit-taker path passes `oca_group`, but `ib/base.py`'s abstract
  signature, the test mock, and two local test stubs never gained the
  parameter — 6 integration tests failed on any PT-placing flow. Base
  contract + mocks now match `insync_client`.

## 2026-06-05

### Added
- **`make prod` target — production-built frontend served directly by
  ib-api on :8000.** No Vite running, no dev React build. Eliminates
  the 2.28 M `PerformanceMeasure` leak from React 18's dev-build
  Profiler instrumentation (snapshot showed 286 MB of JS heap held by
  PerformanceMeasure objects alone after a long session), and drops
  the prod box's process count by one (no node/Vite). Wiring:
  - `frontend/package.json` adds `build:bundle` = `vite build` (skips
    the strict `tsc -b` pre-check that fails on pre-existing
    unused-var warnings; full `npm run build` stays available for CI
    once those are cleaned up).
  - `vite.config.ts` enables `build.sourcemap` so the prod bundle's
    stack traces still resolve to real `file:line:col` in the
    `diagnostics.ts` ring buffer.
  - `ib_trader/api/app.py` mounts `frontend/dist/assets` as
    StaticFiles and adds an SPA catch-all that returns `index.html`
    for any non-API path. `/api/*` and `/ws*` prefixes raise 404 to
    JSON callers instead of returning HTML — prevents the
    "fetch returns 200 with HTML body" confusion mode.
  - Catch-all is a no-op when `frontend/dist` doesn't exist (dev
    mode — Vite serves at :5173 and proxies /api → us).
  - Same orphan-reap / port-clear / Redis-start / Ctrl-C safety
    boilerplate as `make dev`, just with the Vite block removed and
    a `vite build` step prepended.

  Switch-over on the prod box: `git pull && make prod`. Browser hits
  `http://<host>:8000` directly (no `:5173`). HMR is gone (rebuild
  on every pull), but the prod box doesn't need HMR — pull cadence
  is manual.

### Changed
- **SR lines always render thin.** The post-3rd-touch 4× thickening
  cue (added to flag "near-touch rule in play") was overpowering the
  chart and made multi-line clusters hard to read. The solid /
  dotted / dashed hierarchy already encodes
  confirmed / emerging / broken — that's the only visual distinction
  the operator wants. `SymbolChart.tsx` `_renderSrLines`: drop the
  `hasLooseFourth` branching, always draw one thin segment.

### Fixed
- **Zombie WebSocket after laptop standby no longer freezes quotes.**
  `WSManager.wakeUp` previously short-circuited when
  `ws.readyState === OPEN` — but Chrome continues to report `OPEN` for
  minutes after the OS-level TCP has died (laptop sleep, NAT timeout,
  network blip). The UI sat on stale quotes until Chrome's own TCP
  keepalive expired, and even closing+reopening the tab inherited the
  network-service-level state. Two changes in `frontend/src/api/ws.ts`:
  - `wakeUp` now always delegates to `forceReconnect` (drops the
    `readyState` short-circuit). Cost is one snapshot refetch per
    visibility-resume — bounded and small.
  - New message-arrival watchdog: every 10 s while the tab is
    `visible`, if no inbound WS message arrived in the last 30 s,
    force-reconnect. Catches dead pipes even when visibility didn't
    change (foreground tab with silent-dead socket).
  Workaround until the fix is deployed: `chrome://restart` or fully
  quit Chrome (every window) when quotes feel stuck — that drops the
  network service process holding the stale state.

- **`GCQ6` (full-size Gold) + every other full-size CME/COMEX/NYMEX
  future no longer raise `AmbiguousInstrument` at qualify time.** IB
  returns parallel candidates for every full-size product — the real
  listing (COMEX/NYMEX/CME) and an algo-execution pseudo-exchange
  (`QBALGO` / `IBALGO`) sharing the same trading class. Pre-fix the
  qualifier raised on every full-size order; only micros (which only
  have the real listing) worked. Two changes in
  `ib/insync_client.py:_qualify_future_by_local_symbol`:
  - Drop `QBALGO` / `IBALGO` candidates by default. Callers that
    genuinely want one of those routings can pass it via `exchange=`.
  - When caller supplies a non-empty `exchange`, filter candidates
    to that exchange before raising. An empty filter falls back to
    the unfiltered (post-algo-drop) set so the parser's `CME`
    default doesn't strand contracts on other exchanges (MGCQ6 on
    COMEX, etc).
  Also: `AmbiguousInstrument.__str__` now lists candidates as
  `tradingClass@exchange` and recommends `--exchange` vs
  `--trading-class` based on what actually disambiguates them, so the
  console error tells the operator exactly what to type.

## 2026-06-04

### Changed
- **Chart bar size: 3 min → 1 min.** The chart pane is now a manual-
  scan tool (operator eyeballs triggers, executes via the console),
  not a bot-context view. 1-min cadence shows finer intraday
  structure for faster manual decisions. ``BAR_SIZE`` and
  ``BAR_SECONDS`` in ``chartUtils.ts`` flow to both the
  ``/engine/history`` and ``/engine/sr`` fetches; ``_HISTORY_CACHE``
  is keyed by bar_size so the change cold-starts the cache cleanly.
  Bots remain on their own 3-min aggregator (configured via YAML in
  ``config/bots/``) — chart and bot bar sizes are independent.

### Added
- **Resync button in the top header — operator override for stuck
  subscriptions.** Click: bumps a Zustand ``resyncToken`` (every chart
  pane / positions panel / log stream tears down and re-establishes
  its WS), force-reconnects the central ``wsManager``, and hits
  ``POST /api/system/resync`` which proxies to the engine's
  ``reload-watchlist`` + ``positions/refresh`` endpoints. Shift+click:
  same plus ``POST /engine/prophylactic-resub`` — cycles every active
  ``reqMktData`` to unstick IB-side parked subscriptions (heavier,
  briefly interrupts every quote stream). Button shows
  idle / running / done / failed status and auto-clears after a few
  seconds. Replaces the recurring "operator has to refresh / restart"
  loop with a single header click.
- **Theme + layout selectors moved from header to Settings.** The
  five theme buttons, the A/B/C/D/T variant switcher, and the
  auto/mobile/desktop layout toggle now live in the Settings modal
  (gear icon top-right). This frees header space for the Resync
  button and gets clutter out of the always-visible top bar — these
  settings change rarely while running.
- ``POST /api/system/resync`` and ``POST /engine/prophylactic-resub``
  endpoints wiring the above.

### Fixed
- **Chart pane WS frame-arrival watchdog.** ``SymbolChart`` opens a
  RAW ``WebSocket`` (not the central ``wsManager`` that powers the
  watchlist/positions panes), so it had no ping/pong heartbeat and
  no stall detection. After a laptop sleep or proxy/NAT timeout the
  socket could stay in ``readyState=OPEN`` while no frames arrived
  — ``onclose`` never fired, so the existing setTimeout reconnect
  path never triggered. ``useVisibilityWake`` only covers the
  hidden→visible transition; a tab that stays visible across a
  laptop sleep was unprotected. New watchdog ticks every 30s and
  if no frame for 60s force-closes the WS so ``onclose →
  setTimeout(open, 2000)`` reconnects. Pure additive; no behaviour
  change when the WS is healthy. Same incident class the operator
  reported repeatedly across sessions ("the app is stuck after I
  was away for hours").

## 2026-06-03

### Fixed
- **smart_market walker exits on partial fill (pre-amend guard).** Order
  #916 (SELL 50 MGCQ6 smart_market): 15 filled on first partial,
  walker exited and ``_handle_partial`` cancelled the residual 35 —
  operator saw ``PARTIAL: 15/50 filled | 35 not filled`` when the
  algo should have walked aggressively to fill the full 50. Root
  cause: ``de54ea2`` removed ``track.is_filled`` from the top-of-loop
  exit check, but the pre-amend guard at ``_walk_limit_aggressive``
  line ~1610 still had it. ``notify_filled`` fires on EVERY fill
  callback including partials, so a 15-contract partial flipped
  ``is_filled`` True and short-circuited the walker into
  ``filled_or_canceled``. The guard's actual job (skip amend on
  truly-terminal orders to avoid IB error 104/201) is already done
  by the ``get_order_status`` block immediately below it; the
  ``is_filled`` clause was redundant AND harmful. New test
  ``test_walker_does_not_exit_at_preamend_guard_when_is_filled_set``
  fails without the fix and passes with it.

### Changed
- **Positions WS push: token-bucket rate cap + reused httpx client.**
  ``_stream_positions_to_ws`` (``api/ws.py``) used to push on every
  XREAD wake. With 14 quote streams ticking multi-Hz and two browser
  subscribers (PositionsPanel + StackedChartsPane), the api process
  was at 30-50% CPU just doing redundant httpx + Redis-mget +
  JSON-encode + WS-send work — positions are a display, not an
  order surface, so 2 Hz is plenty. New ``MIN_PUSH_INTERVAL_S=0.5``
  token-bucket cap: extra wakes inside the window still advance the
  XREAD last_id so no event is lost, but the push itself is rate-
  limited. Also reuses a single ``httpx.AsyncClient`` across the
  loop's lifetime instead of constructing one per push (was wasting
  TCP+TLS setup on every iteration).

### Fixed
- **Engine sluggishness from redundant qualify_contract storm.** Chart
  panes' 30s history + 15s SR polling loops were hitting symbol-only
  HTTP endpoints (``/engine/history?symbol=...``, ``/engine/sr?symbol=...``);
  the backend handler called ``qualify_contract`` for every such
  request, BEFORE consulting its bars cache, so two visible chart-bots
  produced ~12 redundant IB lookups/minute (one per visible chart × 6
  per minute). Each goes through ``_throttle()`` (100ms min interval)
  and serialises on the global IB throttle lock, blocking unrelated
  smart_market / cancel calls behind the queue. ``qualify_contract``
  now memoises by ``(symbol, sec_type, exchange, currency, expiry,
  trading_class)`` and returns the cached dict before throttling.
  Same con_id never goes to IB twice in steady state. New
  ``CONTRACT_FETCH_BURST`` WARNING fires when the same con_id is
  re-qualified within 5 min after process uptime > 2 min — surfaces
  the regression class so the next sloppy caller is loud, not silent.

### Fixed
- **Close SMART_MARKET ledger lies on fast multi-execution fills.** Order
  #108025 (SELL 10 MNQM6): IB filled 4 then 6 within 10ms, the second
  ExecDetails callback queued behind the terminal status dispatch and
  never ran (callbacks are auto-unregistered the moment status flips
  Filled), the local `_fill_qty` accumulator landed at 4 even though IB
  reported `Filled qty_filled=10`. The close dispatcher routed to
  `_handle_close_partial` which fired `cancel_order` blindly (IB
  correctly returned "already terminal Filled") and then wrote
  `PARTIAL_FILL filled=4` for a fully-filled order — same class of bug
  as the buy/sell `_handle_partial` we fixed earlier. Two fixes:
  (a) `execute_close` dispatch now trusts IB's `status[qty_filled]`
  when `status[status] == "Filled"` per the ledger-never-self-derives
  tenet; (b) `_handle_close_partial` uses `_cancel_and_await_resolution`
  and, when `resolution=="filled"`, promotes to `_handle_close_fill`
  with the IB-authoritative qty — mirrors the proven buy/sell pattern.

## 2026-05-12

### Fixed
- **Gateway-restart no longer crashes every bot.** The bot's stale-
  quote watchdog used to fire `on_crash → ERRORED` on any 120s
  heartbeat gap, including the universal gap that happens when IB
  Gateway disconnects. With two-plus bots running, a Gateway restart
  put them all into ERRORED simultaneously. The watchdog now checks
  Redis `alerts_active` for `IB_GATEWAY_RECONNECTING` /
  `IB_GATEWAY_DISCONNECTED` (the engine raises these immediately on
  disconnect, clears on reconnect): when one is active the bot logs
  `STALE_QUOTES_PAUSED_PENDING_IB_RECONNECT` once, holds its watchdog
  clock at "now", and stays in its current state until ticks resume.
  Engine's reconnect-with-backoff loop remains authoritative for
  recovery, and a genuine per-bot stream outage (Gateway up, one
  symbol silent past threshold) still escalates to halt as before.

## 2026-04-24

### Added
- **IB-authoritative realized P&L on closed trades.** `CommissionReport`
  carries `realizedPNL` on every execution — the engine now captures
  that value on the global commission callback and accumulates it into
  a new `trade_groups.ib_realized_pnl` column (additive across
  multi-execution closes; opening-fill sentinel values filtered).
  Serializer prefers `ib_realized_pnl` when set, falls back to
  `realized_pnl` (which bot/close-leg paths still write from the
  engine's own computation) — keeps the two sources independent so
  they never collide. New repo method `add_ib_realized_pnl` + migration
  `3b9c1a04e7d2`. Unblocks round-trip P&L display for one-shot user
  orders typed in the REPL without requiring the upcoming
  SELL-against-long classification feature. Companion script
  `scripts/backfill_ib_realized_pnl.py` pulls historical P&L via
  `reqExecutionsAsync` within IB's retention window (typically the
  current trading day).

## 2026-04-23

### Added
- **One-shot backfill for GH #48 phantom-cancel victims**
  (`scripts/backfill_gh48_phantom_cancel_fills.py`). Pre-fix, the
  synthetic Cancelled short-circuited the strategy before fills landed,
  so the `transactions` table got CANCELLED rows but never the
  corresponding FILLED rows — leaving CLOSED trade groups with no
  entry-fill data and `—` across the trades panel. The script scans
  engine logs for `FILL_RELAYED` lines, sums per-fill quantity, computes
  weighted-avg price, and appends a single FILLED row per affected trade
  tagged `correlation_id="backfill-gh48"` (identifiable, reversible,
  and append-only — the original CANCELLED row stays as historical
  truth of what the engine thought happened). 19 trades recovered on
  the live DB; 9 too old to find logs for.

### Fixed
- **Phantom cancels after IB error 462 missed real fills** (#48).
  ib_async's wrapper synthesizes a `Cancelled` order status from any
  non-warning order error on a live trade — including modify-rejection
  errors where IB itself leaves the underlying order alive
  (`ib_async/wrapper.py:1657-1668`; `ib_insync` issue #502). On
  2026-04-23 a `BUY 1000 PSQ @ mid` amend during the overnight session
  hit error 462 ("Cannot change to the new Time in Force.DAY"); the
  engine treated the synthetic cancel as terminal and missed the real
  fill that landed at IBEOS 100s later. `_on_order_status` now defers
  dispatch on Cancelled events whose just-appended `trade.log[-1]`
  carries `errorCode == 462` and verifies via `reqOpenOrdersAsync()`:
  if IB still has the order open, the synthetic cancel is suppressed
  and callbacks remain registered for the eventual real terminal. On
  query failure we default to suppress — the asymmetry favors not
  missing fills (engine's existing 120s timeout cleanly handles a
  false-suppress; a false-propagate orphans positions). Six regression
  tests in `tests/unit/test_insync_cancel_verify.py`. Design rationale,
  upstream-hotspot marker, and broaden-the-guard trigger captured in
  ADR-018.
- **REPL parser rejected `$`-prefixed limit prices.** `_parse_decimal`
  fed raw tokens to `Decimal()` so `sell PSQ 1000 limit $28.45` raised
  `InvalidOperation` and surfaced as "limit strategy requires a price".
  Fixed at the chokepoint — covers every monetary field across buy /
  sell / close / take-profit / stop-loss / dollars. Five new tests in
  `tests/unit/test_commands.py`.
- **Phantom `ORDER_TERMINAL_TIMEOUT` alerts from IB-redelivered
  foreign orders.** On engine restart, IB re-delivers
  currently-live open orders the account has on the books —
  including ones placed by a previous engine session, a different
  IB client, or TWS directly. For those orders, ib_async reports
  the status event with `ib_order_id="0"` because there's no
  matching live `Trade` in this session. `OrderLedger.record_status`
  was auto-creating a ledger entry keyed on `"0"` with empty
  symbol / qty / side, and `check_stuck` fired a useless WARNING
  five minutes later. The new guard drops phantom events at the
  auto-create boundary (both `record_status` and `record_fill`),
  logging DEBUG `ORDER_LEDGER_PHANTOM_STATUS_IGNORED` so the
  pattern is traceable without alerting. 4 new regression tests
  in `tests/unit/test_order_ledger.py`.

### Added
- **External pager: Healthchecks.io dead-man's-switch + ntfy.sh live
  push** (#47). A small bash monitor under a systemd user timer
  gives us a pager path independent of the app itself. Covers the
  class of "entire stack silent" failures (engine process dies,
  host powers off, network out, kernel panic) that the in-app
  alerts can't surface, and also forwards in-app CATASTROPHIC
  alerts to the operator's phone within ~60s.
  - `ops/health_check.sh` runs every 60s. Checks per-daemon
    liveness (process + HTTP health endpoint + log freshness),
    scans `logs/ib_trader.log` for fresh ERROR / Traceback /
    `BOT_CRASH` / non-benign `IB_ORDER_ERROR` / high WARNING rate,
    pulls `/api/alerts` for CATASTROPHIC entries (forwards them
    verbatim), checks bot heartbeat staleness, watches disk
    free / load avg. Pings Healthchecks.io when clean, pushes a
    detailed message to ntfy.sh when not.
  - `ops/maint start [duration] | end | status` provides explicit
    maintenance windows. Auto-expires (default 30m, cap 8h) so
    "I forgot" degrades to "alerts resume" not "silent forever".
    Also notifies HC's `/start` so its dead-man's-switch pauses for
    the same window.
  - **Operator-presence gate**: the monitor's first check is whether
    the `make dev` wrapper process exists. If the stack isn't
    running, we heartbeat HC and exit quietly — stack-absent is
    never an alert. This matches the operator model for the dev box
    (GUI login required for IB Gateway → pager should only alarm
    when operator is present and trading) and eliminates the need
    for `loginctl enable-linger`. Closing the install terminal
    leaves the pager running; full logout stops it; next login
    restarts it. Trade-off accepted: OOM-killing the wrapper goes
    unpaged in exchange for zero bogus boot-time alerts.
  - Health probe endpoints added: `GET /api/system/health` on
    `ib-api`, `GET /health` on `ib-bots`. Dependency-free (no
    Redis, no DB) — intentional minimal surface.
  - `ops/install-pager.sh` one-shot installer prompts for HC ping
    URL + ntfy topic URL, writes `~/.config/ibtrader-pager.env`
    (mode 600), installs the systemd user unit files, enables the
    timer. Total setup ~15 min.
  - ADR `017-external-pager.md` records the rationale and the
    rejected alternatives.
  - Tests: `tests/unit/test_ops_pager_scripts.py` (26 cases covering
    maintenance flows, duration parsing, gating, auto-grace,
    systemd-unit structure) +
    `tests/unit/test_bots_internal_api_health.py` (3 cases on the
    new `/health` endpoint) + new
    `test_system_health_endpoint` case in
    `tests/unit/test_api_routes.py`.

### Fixed
- **IB Gateway disconnect silently missed in the UI.** The engine's
  `_raise_ib_disconnect_alert` wrote directly to SQLite via
  `ctx.alerts.create()`, but `/api/alerts` (and the UI's
  CatastrophicOverlay) reads from Redis `alerts:active`, not SQLite —
  so the CATASTROPHIC alert never reached the frontend. A parallel
  bug made this worse: the SQLite-side dedupe early-returned when it
  found a stale `IB_GATEWAY_DISCONNECTED` row with `resolved_at IS
  NULL`, so even if we had been reading SQLite the new event wouldn't
  have landed.
  - Rewrote the handler to use the standard `fire_and_forget_alert`
    helper so the CATASTROPHIC alert lands in Redis
    `alerts:active` and hits `/api/alerts` / the UI overlay.
  - Dedupe now consults Redis (not SQLite): a flapping connection
    results in one active alert, not a pile, and a stale archival
    SQLite row never blocks a fresh event.
  - Added `set_connect_callback` to `InsyncClient` and wired a
    `_resolve_ib_disconnect_alert` handler that auto-clears the
    alert from Redis the moment the Gateway reconnects, so the
    UI's CATASTROPHIC banner disappears without operator action.
  - One-shot: resolved the stale April 19 SQLite row that exposed
    the dedupe bug.

## 2026-04-22

### Reverted
- **Undid the `amend_order` "TIF-on-modify" change from `c6ef7bc`.** The
  claim that removing `trade.order.tif = "DAY"` / `includeOvernight
  = True` from the amend prevented IB error 462 turned out to be
  wrong: `ib_async`'s `client.placeOrder` always serialises every
  `Order` field at fixed wire positions (see `client.py:497`), so
  the fields were still being sent regardless. Empirical follow-up
  (bare-`ib_async` test harness vs the engine's InsyncClient) and
  cross-checking the log archive (9/9 overnight amends that did NOT
  pre-route got 462; 2/2 that did pre-route avoided it) showed the
  actual variable is IB's smart-routing venue at placement time, not
  the presence of TIF in the modify. The correct fix requires either
  (a) detecting rejection and cancelling-and-replacing, or (b)
  forcing a venue that accepts price-only modifies — both pending
  further investigation with Gateway API Detail logging enabled.
  Restoring the original code keeps the overnight placement /
  modify behaviour consistent with what was working before.

### Fixed
- **PositionLine details pane required browser refresh after a fill.**
  After force-buy fills (FSM transitions to `AWAITING_EXIT_TRIGGER`),
  the details pane stayed hidden until the user manually refreshed.
  Cause: `_stream_bot_state_to_ws` (`api/ws.py`) subscribed to the
  ACTIVITY redis stream at cursor `$` and entered its `xread`
  wake-loop without pushing an initial snapshot. If the FSM
  transition's activity nudge fired between the frontend's HTTP
  state-fetch and the WS subscribe being observed by `xread`, the
  client missed it and sat on stale state until an unrelated activity
  event woke the handler (often >>10s for a quiet single-bot system).
  Fix: push the current state snapshot once immediately after
  subscribing, before entering the wake-loop. Subsequent
  ACTIVITY-driven pushes layer on top unchanged.
- **GLD partial-fill limbo: lost fills + stuck FSM after IB code-462 modify
  reject.** Three-layered fix for a recurring force-buy failure where IB
  rejected the reprice walker's first amend with code 462 ("Cannot change
  to the new Time in Force"), spuriously cancelled the order, then
  continued executing on the re-routed venue — leaving the bot's FSM
  stuck in `ENTRY_ORDER_PLACED` with only some of the fills attributed.
  - ~~`ib_trader/ib/insync_client.py` `amend_order`: stopped re-asserting
    `tif="DAY"` and `includeOvernight=True` on every modify.~~ **Reverted
    — see 2026-04-22 Reverted entry above.** That change was a no-op
    on the wire; the real 462 trigger is venue-routing, not TIF
    re-assertion. Root-cause investigation continuing.
  - `ib_trader/engine/order_ledger.py` cancel-held guard extended to the
    partial-fill shape: a Cancelled with non-zero `filled_qty` and
    `prev_status` in (PreSubmitted/Submitted/PendingSubmit) is now held
    instead of terminalised, just like the zero-fill re-route case. The
    eight late re-route fills that the old code dropped as
    `LATE_FILL_AFTER_TERMINAL` now accumulate cleanly.
  - **Pre-place position-diff reconcile** (the safety net for any future
    IB quirk that loses fill events). `OrderLedger` accepts an injected
    `position_getter`; `insync_client` fires a synchronous
    `register_order_placed_callback` immediately after `placeOrder()`
    returns; engine snapshots the broker-side net position for the
    symbol *before* any fill events can run (asyncio is single-threaded)
    and calls `ledger.register(..., pre_position=pre_qty)`. At
    terminal-emit time, if `filled_qty < target_qty`, `_make_terminal`
    asks the position getter for `current_qty`, computes signed delta
    (`current - pre` for BUY, `pre - current` for SELL), floors at
    tracked fills, caps at `target_qty`, and synthesizes a "ghost" fill
    for the gap so the emitted terminal carries broker-truth qty.
    Honors the *no self-derive* rule: terminal still only fires when IB
    sends one — only the *qty* attribution is reconciled. New
    `ORDER_LEDGER_POSITION_DIFF_RECONCILE` log line on each upgrade.

### Changed
- **Logger: human-readable stdout format with ANSI colors on the level
  token.** WARNING+ stream-handler output is now
  `HH:MM:SS [PREFIX] LEVEL event-or-message k=v k=v` (red ERROR, yellow
  WARN, green INFO, dim DEBUG) when stderr is a TTY and `NO_COLOR` is
  unset. JSON file output unchanged. PREFIX is inferred from logger
  name (`ib_trader.engine.*` → `[E]`, `.bots.*` → `[B]`, `.api.*` →
  `[API]`, etc.). Frontend Logs panel: `INF` label flipped from muted
  gray to green to match.

- **Vite dev server: silenced benign WS proxy disconnect noise** (#43).
  Each browser tab close produced 2–3 ERROR-level stack traces
  (`[vite] ws proxy error:`, `[vite] ws proxy socket error:`) from
  Vite's built-in proxy listeners, which fire *after* the user
  `configure(proxy)` callback and so can't be suppressed there. Fix:
  wrap the default logger via `customLogger` and drop `.error()` calls
  whose `opts.error` is a benign socket-close (`EPIPE` /
  `ECONNRESET` / `ERR_STREAM_WRITE_AFTER_END` / "socket has been
  ended") and whose message contains "proxy". Genuine proxy errors
  (ECONNREFUSED, misconfig) still surface. Net effect: 3 stack-trace
  blocks → 1 line per disconnect.

## 2026-04-20

### Changed
- **Unified order-wait policy (MID / BID / ASK / MARKET)** — replaced
  `reprice_duration_seconds: 10`, `reprice_interval_seconds: 1`, and
  `bid_ask_wait_seconds: 30` with a single triad:
  `reprice_steps: 10`, `reprice_active_duration_seconds: 30`,
  `reprice_passive_wait_seconds: 90`. MID now runs its walker for the
  active phase then holds at the last amended price for the passive
  phase; BID/ASK/MARKET wait `active+passive=120 s` as a single
  window. `SMART_MARKET` keeps its own staged knobs. HTTP client
  timeouts bumped to **260 s** across all callers
  (`commands.py`, `bots/middleware.py`, `bots/runtime.py`, both
  `api/routes/bots.py` force-buy/force-sell proxies) to cover the
  engine's worst-case total_order_wait (120 s) + cancel_settle
  (120 s) + buffer.
- **Bot entries default to `smart_market`** — `order_strategy` flipped
  from `mid` to `smart_market` in all four strategy configs
  (`sawtooth_rsi.yaml`, `sawtooth_qqq.yaml`, `close_trend_rsi.yaml`,
  `close_trend_uso.yaml`) and in the code defaults of `sawtooth_rsi.py`
  / `close_trend_rsi.py`. Exits were already `smart_market`; entries
  now follow suit because signal timing matters more than 1-2 ¢ of
  slippage on entry.
- **Data-rich Trades panel.** `TradeResponse` gained `entry_qty`,
  `entry_price`, `exit_qty`, `exit_price`, `order_type` (sourced from
  the entry fill and weighted-avg exit fills via the transaction
  legs). Frontend columns: `# | Symbol | Dir | Status | Type | Qty |
  Entry | Exit | P&L ($ + %) | Opened | Closed`. Compact mode hides
  `Type / Exit / Closed`.
- **Bot UI font sizes**. `BotsPanel` bumped +25 %
  (`text-[10px] → text-[13px]`, `text-[11px] → text-[14px]`).
  `BotActivity` / `BotLogStream` fonts normalized to +25 % of their
  original sizes (previous bump was 40-60 % — too large).

### Fixed
- **Bot UI "0 shares" flash during entry-order wait.** `PositionLine`'s
  early-return guard now includes `ENTRY_ORDER_PLACED` and requires
  `qty !== 0`. Previously rendered `+0 @ $0.00` for the 3-4 s window
  between placing an entry order and the first fill — purely a
  rendering artifact (state was correct), fixed with a guard tighten.
- **Cancel-settle wedge on IBEOS flip-cycles.** When IBEOS flipped an
  order through Cancelled → Submitted → Filled in rapid succession,
  `_cancel_and_await_resolution` could block forever on
  `ctx.ib.get_open_orders()` — the 10 s resync call had no timeout
  and `reqAllOpenOrdersAsync` would hang under IBEOS contention. Fix:
  wrap the resync in `asyncio.wait_for(..., timeout=5.0)`, and add a
  `track.is_canceled` check so the brief Cancelled window caught by
  our status callback resolves the wait even if a subsequent
  `get_order_status` poll lands on a post-flip `Submitted`.
- **Cancel dispatch shielded against task cancellation.** The first
  `ctx.ib.cancel_order` call inside `_cancel_and_await_resolution` is
  now run under `asyncio.shield` — an outer cancellation (HTTP client
  timeout, handler abort) can't interrupt the cancel packet mid-
  throttle and leave the order live at IB.

### Added
- **Per-fill progress emits in all entry/close helpers.** `on_fill`
  callbacks in `_execute_mid_order`, `_execute_bid_ask_order`,
  `_execute_market_order`, and `execute_close` now accumulate
  running-qty and emit `[HH:MM:SS] Filled {q} @ ${avg}
  ({cumulative}/{target})` to the COMMAND pane. Console / frontend
  see partials stream in live instead of only the final aggregated
  FILLED line.
- **Walker visibility emits.** `reprice_loop` now emits a
  `Reprice tick N/10 — holding at $X` line on dedup'd steps (where
  the proportional price rounded to the same value), a
  `Walker paused at step N/10` line when the walker breaks early on
  a partial fill, and the existing `Amended → $X | amend N` line.
  Closes the "30 seconds of silence" window during which the walker
  was alive but the user saw no output.
- **Cancel-settle heartbeat.** `_cancel_and_await_resolution` emits
  `[HH:MM:SS] Cancel pending #N — waiting for IB…
  (Y/Z filled)` every 5 s during the settle window. Gives live
  visibility and keeps the frontend's WebSocket `cmd:{cmd_id}:output`
  consumer from idle-timing-out during long cancel-settle waits.
- **`_fmt_qty` helper** strips trailing `.0` from whole-number fill
  displays (IB always reports qty as `Decimal("621.0")`; now shows
  `621`). Applied uniformly to all amend, fill, walker, and
  `✓ FILLED` lines.
- **Playwright coverage of bot lifecycle.** New
  `frontend/e2e/bots-lifecycle.spec.ts` drives start → force-buy →
  force-sell against the extended mock and asserts that the
  `PositionLine` appears with `data-qty=15`, `data-entry=180.25`,
  `data-position-state=AWAITING_EXIT_TRIGGER` after force-buy and
  disappears after force-sell. Mock API gained a `subscribe_bot` WS
  handler and a `broadcastBotState` helper that mirrors the real
  backend's `bot_state` broadcast. 6 bot-related Playwright tests
  pass.

### Changed
- **Collapsed the bot FSM module into methods on the bot runtime** —
  `ib_trader/bots/fsm.py` (775 lines) deleted. The 6-state `BotState`
  enum moved to `ib_trader/bots/lifecycle.py` alongside a
  `force_off_state` helper and an `is_clean_for_start` predicate.
  Each FSM handler (`_h_start`, `_h_stop`, `_h_entry_filled`, …)
  became an `on_*` method on `StrategyBotRunner`; the 29 call sites
  previously invoking `FSM.dispatch` now call the bot method
  directly. `TransitionResult.side_effects` and the
  `_execute_side_effects` case-switch are gone — side effects
  (cancel_order, pager_alert, record_trade_closed, retry_exit_order)
  are inline method calls. Stoic mode (`_order_submit_in_flight`,
  `_awaiting_terminal_ib_order_id`, `_recent_terminal_order_ids`,
  `_check_stoic_mode_timeout`) is gone too — the bot's lifecycle
  state itself is the gate, achieved by transitioning to
  `ENTRY_ORDER_PLACED` / `EXIT_ORDER_PLACED` *before* the engine HTTP
  call instead of after. Net: ~1,000 lines deleted. See ADR 016.
- **Crashed / errored bots now require an explicit `/reset` before
  re-START.** `/bots/<id>/start` self-checks the doc and refuses
  unless `state=OFF` with all position fields zeroed. The new
  `POST /api/bots/<id>/reset` endpoint calls `force_off_state`
  (same helper the startup panic path uses). Prior behaviour
  auto-cleared ERRORED on START, which could silently resume a bot
  with a stale `entry_price` from an interrupted trade.
- **`/bots/<id>/start` now uses a reservation pattern.** A
  synchronous `_RESERVED` sentinel is inserted before the warmup
  `await` to close the check-then-await-then-insert race where two
  concurrent START requests could both pass the `in` check and kick
  off parallel bot instantiations.

### Fixed
- **SMART_MARKET walker pre-amend status race** — `_walk_limit_aggressive`
  now re-checks order state (in-memory tracker + `get_order_status`) right
  before every `amend_order` call, not just at the top of the loop. Closes
  the race where an order filled during the walker's sleep/quote-fetch
  window but the amend was still sent, producing IB error 104 and
  ib_async assertion noise. Residual post-amend race (now microseconds
  wide) is logged as `SMART_MARKET_AMEND_RACE` at WARNING; only truly
  unexpected amend failures keep `SMART_MARKET_AMEND_FAILED` at ERROR.

### Added
- **Force-sell for bots** — new `POST /api/bots/{bot_id}/force-sell` endpoint
  and "FORCE SELL" / "SELL" UI buttons (large + compact views) that close a
  bot's open position immediately via the same strategy exit path an organic
  exit uses. Promoted each strategy's `_trigger_exit` to a public
  `build_exit_actions` method on the `Strategy` Protocol so both organic and
  force exits produce bit-identical orders — only the `ExitType` in the
  LogSignal payload differs (`FORCE_EXIT` vs `TRAILING_STOP` / `HARD_STOP_LOSS`
  / etc.). Button is gated on bot status == running AND an open position,
  and the runner state-guards that the FSM is in `AWAITING_EXIT_TRIGGER`.

### Changed
- **Auto-detect paper/live from the Gateway** — the engine and REPL no longer
  require a `--paper` / `--live` flag at startup. On launch they probe a
  configurable list of candidate ports (default `[4001, 4002]` — live first,
  paper fallback), connect to whichever Gateway is up, and classify the
  session as paper/live from the `managedAccounts` prefix (`DU*` = paper,
  else live). `account_id` and `ib_market_data_type` are then selected from
  `.env` to match.
- New `--force-mode {paper,live}` option on `ib-engine` and `ib-trader`
  asserts the detected mode must match, for scripted environments that want
  the old failfast behavior.
- `config/settings.yaml` gains `ib_port_candidates` and `ib_probe_timeout`.
- Dropped `_validate_account_mode` (engine/main.py) — with auto-detect there
  is no flag/account drift to catch.

## 2026-03-13

### Added
- **Fire-and-forget limit orders** — new `limit` strategy for buy/sell commands.
  Usage: `buy MSFT 1 limit 400.00`. Places a GTC limit order at the user-specified
  price, confirms IB acceptance, and returns immediately. The order persists in IB
  indefinitely — fills are handled by existing callbacks and daemon reconciliation,
  even across app restarts. Supports profit taker on immediate fills.

## 2026-03-12

### Added
- **IB as Source of Truth (Addendum #2)** — IB is now the authoritative source for all
  live order state. The local `orders` table is legacy; new code uses the `transactions`
  table as an append-only audit log.
- **`TransactionEvent` model** (`data/models.py`) — append-only audit log with
  `TransactionAction` enum (PLACE_ATTEMPT, PLACE_ACCEPTED, PLACE_REJECTED, PARTIAL_FILL,
  FILLED, CANCEL_ATTEMPT, CANCELLED, ERROR_TERMINAL, RECONCILED).
- **`TransactionRepository`** (`data/repositories/transaction_repository.py`) — repository
  with `insert()`, `get_open_orders()`, `get_by_ib_order_id()` methods.
- **Alembic migration** `a7c3e2f91b04_add_transactions_table` — creates the `transactions`
  table without touching the existing `orders` table.
- **Transaction event writes** (`engine/order.py`) — writes `TransactionEvent` rows at
  every IB interaction point: PLACE_ATTEMPT before IB call, PLACE_ACCEPTED/REJECTED after,
  FILLED/PARTIAL_FILL on fills, CANCEL_ATTEMPT/CANCELLED on cancellations.
- **IB-sourced orders pane** (`repl/tui.py`) — orders DataTable now fetches open orders
  directly from IB. System-originated orders (matching `transactions` table) are marked
  with `● OUR SYSTEM`; others shown as `EXTERNAL`.
- **Poll elapsed time display** — header pane shows `Last refresh: Xs ago` (or `Xm Xs ago`).
  Stale indicator (`⚠ stale`) shown when last poll failed.
- **Poll interval tunable** — `poll_interval_seconds: 60` in settings.yaml drives the IB
  poll cycle. Header refreshes at `tui_refresh_interval_seconds` independently.
- **Transaction-based reconciliation** (`daemon/reconciler.py`) —
  `run_transaction_reconciliation()` compares non-terminal transactions against IB open
  orders. Discrepancies produce RECONCILED rows and WARNING alerts. Never auto-heals.
- **Live account detection** — on REPL startup, warns if account ID does not start with
  `DU` (paper trading prefix). Logs `LIVE_ACCOUNT_CONNECTED` event.
- **`AppContext.transactions`** — optional `TransactionRepository` field (backward-compatible
  with existing tests).
- Unit tests: `test_transaction_repository.py` (11 tests), `test_reconciler.py` (6 tests),
  `test_live_account_warning.py` (5 tests).

### Changed
- `config/settings.yaml` — `reconciliation_interval_seconds` changed from 1800 to 3600;
  `poll_interval_seconds: 60` added.
- `CLAUDE.md` — appended IB as Source of Truth rules (Addendum #2).

## 2026-03-11 (patch 5)

### Changed
- **Migrated from `ib_insync` to `ib_async`** — `ib_insync` is abandoned; `ib_async` is the
  actively maintained fork (drop-in replacement, same API). When `includeOvernight` support
  lands in a future `ib_async` release, we can switch from the `tif=OND` + `exchange=OVERNIGHT`
  workaround to the proper `includeOvernight=True` + `exchange=SMART` + `tif=DAY` pattern.

### Fixed
- **Daemon cannot reconcile REPL orders** (#1) — `get_open_orders()` used
  `reqOpenOrdersAsync()` (same-client-ID only). Changed to `reqAllOpenOrdersAsync()` so the
  daemon (which connects with `CLIENT_ID + 1`) can see REPL-placed orders.
- **Partial market fill treated as full fill** (#5) — `_execute_market_order` used
  `qty_filled > 0` instead of `qty_filled >= qty`. Partial fills now route to
  `_handle_partial()` instead of `_handle_fill()`.
- **Partial handler never cancels remainder at IB** (#6) — `_handle_partial()` emitted
  "canceled (timeout)" but never called `cancel_order()`. Now actually cancels the IB order.
- **Reconciler never closes trade groups** (#7) — Added `_maybe_close_trade_group()` to
  `daemon/reconciler.py`. When all legs reach terminal state, computes realized P&L and
  transitions `TradeGroup.status` to CLOSED.
- **Over-close possible** (#8) — `execute_close()` now subtracts filled close/profit-taker
  legs from `qty_to_close`. Returns with WARNING if position is already fully closed.
- **PARTIAL not treated as terminal** (#9) — Added `OrderStatus.PARTIAL` to the terminal
  state set in repository queries, consistent with `_handle_partial()` now canceling the
  remainder at IB.
- **Callback leak** (#10) — Fill/status callbacks now keyed by `ib_order_id` and
  auto-removed when order reaches terminal state. Prevents unbounded growth over long sessions.
- **`close bid`/`close ask` silently became market orders** (#13) — Added explicit bid/ask
  limit-order branches in `execute_close()`.
- **Close orders were fire-and-forget** (#3) — `execute_close()` now registers tracker +
  callbacks, polls for IB acknowledgment, runs reprice loop (mid strategy), waits for fill,
  and handles outcome (full fill → CLOSED + P&L, partial → cancel remainder, timeout →
  CANCELED). Added `_handle_close_fill()` and `_handle_close_partial()` helpers.

## 2026-03-10 (patch 4)

### Fixed
- **Overnight orders rejected by IB** — IB does not accept `tif=GTC` for the overnight
  session (8:00 PM – 3:50 AM ET). Orders must use `tif=OND` (Overnight + Day) and route
  through `exchange=OVERNIGHT`. Added `is_overnight_session()` to `engine/market_hours.py`
  and `_session_tif()` helper to `engine/order.py`. All four `place_limit_order` call sites
  (mid entry, bid/ask entry, profit taker, close) now automatically select OND during
  overnight and GTC otherwise. `insync_client.py` creates an OVERNIGHT-exchange contract
  copy whenever `tif=OND` is passed. 13 new unit tests for `is_overnight_session`.

## 2026-03-10 (patch 3)

### Fixed
- **Double error display** (`engine/order.py`) — `_execute_mid_order` PreSubmitted-during-active-session
  branch previously `raise IBOrderRejectedError` after already emitting `✗ NOT ACTIVE`. The exception
  propagated to `_process_commands` which emitted a second `✗ Error:` line. Changed to `return` since
  the error is already routed and the order is already marked ABANDONED.
- **Overnight reprice amendments stripped outsideRth** (`ib/insync_client.py`) — ib_insync resets
  `trade.order.outsideRth = False` when TWS echoes the order back after `placeOrder` (GitHub issue #141).
  `amend_order` now explicitly sets `trade.order.outsideRth = True` before each amendment `placeOrder`
  call, ensuring reprice steps during overnight/extended-hours sessions are not rejected by IB.

## 2026-03-10 (patch 2)

### Added
- **`engine/market_hours.py`** — US equity session detection based on IB official trading
  hours (source: interactivebrokers.com/en/trading/us-overnight-trading.php).
  Functions: `is_weekend_closure`, `is_session_break`, `is_ib_session_active`,
  `presubmitted_reason`, `session_label`. DST-aware via `zoneinfo.ZoneInfo("America/New_York")`.
- **`whyHeld` field** in `get_order_status()` return dict — exposes the IB `whyHeld`
  field that IB always populates when an order is `Inactive` (per IB API docs:
  interactivebrokers.github.io/tws-api/order_submission.html).

### Changed
- **PreSubmitted handling** (both mid and bid/ask strategies) now distinguishes two cases:
  1. **Weekend/break** (Fri 8 PM ET – Sun 8 PM ET, or 3:50–4:00 AM session break):
     expected IB behaviour — emits ⚠ QUEUED with reopen time, leaves GTC order OPEN.
  2. **Active session** (overnight/pre-market/RTH/after-hours): order should be `Submitted`
     at the exchange. If it remains `PreSubmitted`, emits ✗ NOT ACTIVE with `whyHeld`
     detail, cancels the order, marks ABANDONED.
- **`Inactive` status** (mid orders, after reprice loop) now emits ✗ INACTIVE with IB
  error code + `whyHeld` reason instead of the generic "EXPIRED" message.
- **`Inactive` vs `Cancelled`** distinction in bid/ask rejection branch: shows
  ✗ INACTIVE or ✗ REJECTED with the specific IB reason.
- 41 new unit tests for `market_hours.py`; 4 new integration tests.

## 2026-03-10 (patch)

### Fixed
- **Command input text invisible** (`repl/tui.py`) — removed `dock: bottom` from `#command-input`
  CSS (was docking to Screen, not the Vertical container, hiding the widget). Set `#command-output`
  to `height: 1fr` and `#command-input` to `height: 3` (Textual's natural Input height).
- **IB order rejections not surfaced** (`ib/insync_client.py`) — `_on_error` previously only
  stored errors in `_order_errors` for codes 110 and 200–299. After-hours and other non-standard
  rejection codes were logged as warnings but not captured. Now any error from IB referencing an
  active order is stored so the real rejection reason reaches the user.
- **Rejected bid/ask orders left as OPEN** (`engine/order.py`) — when IB rejects/cancels a
  bid/ask order, `notify_canceled()` sets `fill_event`, unblocking the 30 s wait. The previous
  code unconditionally emitted "LIVE GTC" and left the order OPEN. Now checks `track.is_canceled`;
  if true, marks order CANCELED and trade CLOSED and shows the real rejection reason.
- **PreSubmitted orders (market closed) not handled** (`engine/order.py`) — when IB accepts an
  order but holds it as `PreSubmitted` (market session closed, queued for next session), mid orders
  would start a pointless reprice loop and eventually expire CANCELED. Bid/ask orders would show
  "LIVE GTC" with no indication the market was closed. Both paths now detect `PreSubmitted`,
  emit a ⚠ QUEUED warning, skip the reprice loop (mid only), and leave the GTC order OPEN for the
  daemon reconciler to catch on fill.

### Added
- `bid_ask_wait_seconds: 30` in `config/settings.yaml` — makes the immediate-fill window for
  bid/ask GTC orders configurable (was hardcoded 30 s).

## 2026-03-10

### Added
- **Command Center TUI** (`repl/tui.py`) — full-screen Textual application replaces the plain REPL
  loop. Five panes: header, log, positions, command output, orders. Dynamic layout from settings.
- `repl/output_router.py` — `OutputRouter`, `OutputPane`, `OutputSeverity`, `RendererProtocol`.
  Single wiring point for all engine and command output. Pre-TUI messages are buffered and flushed
  when the Textual renderer attaches.
- `repl/pane_config.py` — `PaneName`, `PaneConfig`, `load_pane_configs()`. Reads `tui.panes` block
  from settings.yaml with built-in defaults and validation (≥2 enabled panes, unique ranks, header
  forced to 1 row).
- `AppContext.router` — `OutputRouter` field with `default_factory`, backward-compatible with all
  existing tests.
- `config/settings.yaml` — `tui` block with default pane layout and `tui_refresh_interval_seconds`.
- ADR-013 — documents event loop decision: Textual App owns the event loop; `util.startLoop()` and
  `asyncio.run()` removed; ib_insync coroutines run as tasks within Textual's loop.
- Integration tests for bid/ask order strategy (`tests/integration/test_bid_ask_order.py`).
- Unit tests: `test_output_router.py` (19 tests), `test_pane_config.py` (13 tests),
  `test_command_queue.py` (7 tests).

### Changed
- `repl/main.py` — `util.startLoop()` and `asyncio.run(run_repl(...))` replaced with
  `IBTraderApp(...).run()`. Removed `ib_insync.util` import.
- `engine/order.py` — all `print()` calls replaced with `ctx.router.emit()` with correct
  `OutputPane` and `OutputSeverity` routing. Reprice steps go to LOG pane; fills/errors go to
  COMMAND pane.
- `repl/commands.py` — `parse_command`, `parse_buy_sell`, `parse_close`, `parse_modify` accept
  optional `router: OutputRouter | None = None`; error output goes through router when provided,
  falls back to `print()` when None (tests unaffected).
- `pyproject.toml` — `ib_trader/repl/tui.py` added to coverage omit list (requires Textual runtime).

## 2026-03-08

### Added
- Initial project structure: REPL, daemon, engine, IB abstraction, data layer
- `CLAUDE.md` — non-negotiable engineering standards for all contributors
- Architecture Decision Records (ADRs) 001–012 in `docs/decisions/`
- SQLAlchemy ORM models: `TradeGroup`, `Order`, `RepriceEvent`, `Contract`, `Metric`, `SystemHeartbeat`, `SystemAlert`
- Repository pattern: `TradeRepository`, `OrderRepository`, `RepriceEventRepository`, `ContractRepository`, `HeartbeatRepository`, `AlertRepository`
- Alembic migrations from day one — initial schema migration `48f9a117` applied
- SQLite WAL mode and foreign key enforcement on every connection
- Abstract IB interface (`IBClientBase`) with built-in throttle layer (default 100ms)
- `InsyncClient` — `ib_insync` concrete implementation (isolated to `ib/insync_client.py`)
- `MockIBClient` — fully mockable IB layer for unit and integration tests
- Pure pricing functions: `calc_mid`, `calc_step_price`, `calc_profit_taker_price`, `calc_shares_from_dollars`
- `OrderTracker` — in-flight order state for reprice/fill coordination (ephemeral, rebuilt from SQLite on restart)
- Crash recovery: `recover_in_flight_orders` scans for REPRICING/AMENDING orders on startup, marks ABANDONED
- `execute_order` — full order execution: place, reprice loop, fill handling, profit taker placement
- `execute_close` — close position by serial number; cancels linked profit taker first
- `place_profit_taker` — GTC profit taker after fill, inverse side of entry
- `reprice_loop` — amend-in-place reprice loop (not cancel-replace) with configurable steps/interval
- REPL interactive session loop with `buy`, `sell`, `close`, `modify` (stub) commands
- `shlex.split()` command parsing — no argparse in REPL
- Safety limit enforcement: `max_order_size_shares` checked before any IB call
- Symbol whitelist validation from `config/symbols.yaml` before any IB call
- Stop loss flag: accepted, stored, logged — no IB action (stub)
- Modify command: accepted, logged — no action (stub)
- REPL heartbeat every 30 seconds to `system_heartbeats` table
- Daemon: background reconciliation, REPL heartbeat monitoring, SQLite integrity checks
- Daemon: CATASTROPHIC/WARNING alert system with `system_alerts` table
- Daemon TUI: Textual live dashboard with auto-refresh and command input
- CATASTROPHIC state: TUI goes red, all loops pause, waits for Enter to resume
- Mutual watchdog: REPL and daemon watch each other via SQLite heartbeats only
- Structured JSON logging with rotation and gzip compression
- `config/settings.yaml` — all tunables (no secrets)
- `config/symbols.yaml` — symbol whitelist
- `.env.example` — environment variable template
- `AppContext` — dependency injection container, no global singletons
- Unit tests: pricing, serial numbers, repositories, commands, config, exceptions, tracker, recovery, heartbeat, integrity
- Integration tests: order placement, profit taker, reprice loop, close command, reconciliation, mid-price flow
- Smoke tests: marked `@pytest.mark.smoke`, skipped if IB Gateway unreachable, clean up after themselves
- 91.75% test coverage on core engine modules (>90% target met)
- `Makefile` with `install`, `test`, `smoke`, `docs`, `lint`, `typecheck`, `clean` targets
- `mkdocs.yml` with Material theme
