import { useState, useEffect, useRef } from 'react';
import { useStore, type ChartTarget, type ChartPnlEntry } from '../../data/store';
import { formatPrice, formatCurrency, pnlClass, formatIbPasteSymbol, formatOptionLabel } from '../../utils/format';
import { PanelShell } from '../../components/PanelShell';
import { useVisibilityWake } from '../../hooks/useVisibilityWake';
import { canAddChartTab } from '../../layout/chartTabs';
import { AddChartMenu, type AddChartMenuState } from '../../components/AddChartMenu';

function LiveIndicator({ connected }: { connected: boolean }) {
  return (
    <span style={{ fontSize: 10, color: 'var(--text-muted)', fontVariantNumeric: 'tabular-nums' }}>
      {connected ? '● live' : '○ reconnecting'}
    </span>
  );
}

interface BrokerPosition {
  id: string;
  account_id: string;
  symbol: string;
  sec_type: string;
  quantity: string;
  avg_cost: string;
  market_price: string | null;
  broker: string;
  // Epic 1 additions
  expiry?: string | null;
  trading_class?: string | null;
  multiplier?: string | null;
  display_symbol?: string | null;
  // IB's authoritative localSymbol (``CLQ6``). Correct for the contract
  // month even on energy futures, where deriving from the expiry date
  // is wrong (Aug crude trades in July).
  local_symbol?: string | null;
  con_id?: number | null;
  // FUT only: per-unit LIFO cost of the open lots (GH #101). ``avg_cost``
  // stays IB's average cost; the panel displays LIFO when this is set.
  lifo_avg_cost?: string | null;
  // IB's own per-position P&L (reqPnLSingle). ``total_pnl`` is
  // unrealized + realized. Absent until IB has reported the position.
  daily_pnl?: string | null;
  unrealized_pnl?: string | null;
  realized_pnl?: string | null;
  total_pnl?: string | null;
}

type SortKey = 'symbol' | 'quantity' | 'price' | 'avg_cost' | 'day' | 'pnl' | 'total';
type SortDir = 'asc' | 'desc';

function parseNum(v: string | null | undefined): number {
  if (v == null) return 0;
  const n = parseFloat(v);
  return isNaN(n) ? 0 : n;
}

/** Cost basis shown in the panel: LIFO for futures when the engine
 *  supplied it, otherwise IB's average cost. */
function displayCost(pos: BrokerPosition): string {
  return pos.lifo_avg_cost ?? pos.avg_cost;
}

/** IB's average-cost P&L, only for rows displayed on a LIFO basis —
 *  that's when the tooltip needs it. */
function ibPnlIfLifo(pos: BrokerPosition): number | null {
  return pos.lifo_avg_cost != null ? computePnl(pos, pos.avg_cost) : null;
}

/** Parse an optional decimal string; null when absent or not a number. */
function numOrNull(v: string | null | undefined): number | null {
  if (v == null || v === '') return null;
  const n = parseFloat(v);
  return Number.isFinite(n) ? n : null;
}

/** Unrealized P&L shown in the panel: live price × LIFO/avg cost when a
 *  price is streaming, else IB's own figure (options between pushes). */
function unrealizedPnl(pos: BrokerPosition): number | null {
  return computePnl(pos) ?? numOrNull(pos.unrealized_pnl);
}

/** Symbol cell text: readable contract for options, IB-paste otherwise. */
function positionLabel(pos: BrokerPosition): string {
  if ((pos.sec_type ?? '').toUpperCase() === 'OPT') {
    return formatOptionLabel(pos.local_symbol) ?? pos.symbol;
  }
  return formatIbPasteSymbol(pos);
}

function computePnl(pos: BrokerPosition, cost: string = displayCost(pos)): number | null {
  if (!pos.market_price) return null;
  // Per-unit price diff × qty × multiplier = dollar P&L. Backend now
  // sends per-unit avg_cost for futures (after dividing IB's total-cost
  // figure by the multiplier), so the multiplier has to come back in
  // here to land in dollars. STK has multiplier=1/null which makes
  // this a no-op for equities.
  const multStr = pos.multiplier;
  const mult = multStr ? parseFloat(multStr) : 1;
  const validMult = Number.isFinite(mult) && mult > 0 ? mult : 1;
  return (parseNum(pos.market_price) - parseNum(cost))
       * parseNum(pos.quantity) * validMult;
}

// CME month codes indexed by month number (1-12). Used to rebuild the
// IB-paste localSymbol (``NQM6``) from a broker position row, which
// carries the root (``NQ``) + expiry (``20260618``) separately.
const MONTH_CODES = [
  null, 'F', 'G', 'H', 'J', 'K', 'M',
  'N', 'Q', 'U', 'V', 'X', 'Z',
] as const;

/** Exact-contract key for the chart-P&L map: futures localSymbol
 *  (``NQM6``) for FUT rows, plain ticker for everything else. Chart
 *  panes look their own symbol up directly, so the matching logic
 *  lives HERE (publisher) and nowhere else. */
function chartPnlKey(pos: BrokerPosition): string {
  const root = (pos.symbol ?? '').toUpperCase();
  if ((pos.sec_type ?? '').toUpperCase() !== 'FUT') return root;
  // Prefer IB's localSymbol — authoritative for the contract month, so
  // it matches the chart-bot symbol (``CLQ6``) on energy futures where
  // the expiry-derived form would wrongly say ``CLN6``.
  if (pos.local_symbol) return pos.local_symbol.toUpperCase();
  const exp = pos.expiry ?? '';
  if (exp.length >= 6) {
    const m = parseInt(exp.slice(4, 6), 10);
    const code = m >= 1 && m <= 12 ? MONTH_CODES[m] : null;
    // Single-digit year matches the operator-typed form (NQM6, not
    // NQM26) — same convention the chart-bot YAML symbols use.
    if (code) return `${root}${code}${exp.slice(3, 4)}`;
  }
  return root;
}

/** Publish the per-contract qty+P&L map for chart panes. One
 *  calculation (computePnl above), one publisher (this panel), dumb
 *  lookups everywhere else. */
function publishChartPnl(rows: BrokerPosition[]): void {
  const map: Record<string, ChartPnlEntry> = {};
  for (const p of rows) {
    const qty = parseNum(p.quantity);
    if (!qty) continue;
    map[chartPnlKey(p)] = {
      qty, pnl: unrealizedPnl(p), ibPnl: ibPnlIfLifo(p), secType: positionTarget(p).secType,
    };
  }
  useStore.getState().setChartPnl(map);
}

/** Chart target for a position row — same as a left-click selects. */
function positionTarget(pos: BrokerPosition): ChartTarget {
  const st = (pos.sec_type || 'STK').toUpperCase();
  const secType = (st === 'STK' || st === 'FUT' || st === 'OPT') ? st : 'STK';
  return { symbol: pos.symbol, secType, conId: pos.con_id ?? null };
}

function sortPositions(positions: BrokerPosition[], key: SortKey, dir: SortDir): BrokerPosition[] {
  const sorted = [...positions];
  const mult = dir === 'asc' ? 1 : -1;

  sorted.sort((a, b) => {
    let cmp = 0;
    switch (key) {
      case 'symbol':
        cmp = a.symbol.localeCompare(b.symbol);
        break;
      case 'quantity':
        cmp = parseNum(a.quantity) - parseNum(b.quantity);
        break;
      case 'price':
        cmp = parseNum(a.market_price) - parseNum(b.market_price);
        break;
      case 'avg_cost':
        cmp = parseNum(displayCost(a)) - parseNum(displayCost(b));
        break;
      case 'day':
        cmp = (numOrNull(a.daily_pnl) ?? -Infinity) - (numOrNull(b.daily_pnl) ?? -Infinity);
        break;
      case 'pnl':
        cmp = (unrealizedPnl(a) ?? -Infinity) - (unrealizedPnl(b) ?? -Infinity);
        break;
      case 'total':
        cmp = (numOrNull(a.total_pnl) ?? -Infinity) - (numOrNull(b.total_pnl) ?? -Infinity);
        break;
    }
    return cmp * mult;
  });

  return sorted;
}

export function PositionsPanel({ compact = false }: { compact?: boolean }) {
  const dataMode = useStore((s) => s.dataMode);
  const mockPositions = useStore((s) => s.positions);
  const resyncToken = useStore((s) => s.resyncToken);

  // Mock mode — use store positions
  if (dataMode === 'mock') {
    const totalUnrealized = mockPositions.reduce((s, p) => s + p.unrealizedPnl, 0);
    const totalRealized = mockPositions.reduce((s, p) => s + p.realizedPnl, 0);

    return (
      <PanelShell title="Positions" accent="blue" right={
        <span style={{ fontSize: 10, color: 'var(--text-muted)' }}>{mockPositions.length} open</span>
      }>
        <div className="h-full overflow-auto">
          <table className="data-table">
            <thead>
              <tr>
                <th>Symbol</th>
                <th className="text-right">Qty</th>
                <th className="text-right">Avg Cost</th>
                <th className="text-right">Mark</th>
                <th className="text-right">Unrl P&L</th>
                {!compact && <th className="text-right">Rlzd P&L</th>}
              </tr>
            </thead>
            <tbody>
              {mockPositions.map((pos) => (
                <tr key={pos.symbol}>
                  <td className="font-semibold" style={{ color: 'var(--text-primary)' }}>{pos.symbol}</td>
                  <td className="text-right font-mono" style={{ color: pos.quantity >= 0 ? 'var(--accent-green)' : 'var(--accent-red)' }}>
                    {pos.quantity > 0 ? '+' : ''}{pos.quantity}
                  </td>
                  <td className="text-right font-mono" style={{ color: 'var(--text-secondary)' }}>{formatPrice(pos.avgCost)}</td>
                  <td className="text-right font-mono" style={{ color: 'var(--text-primary)' }}>{formatPrice(pos.markPrice)}</td>
                  <td className={`text-right font-mono ${pnlClass(pos.unrealizedPnl)}`}>{formatCurrency(pos.unrealizedPnl)}</td>
                  {!compact && (
                    <td className={`text-right font-mono ${pnlClass(pos.realizedPnl)}`}>
                      {pos.realizedPnl !== 0 ? formatCurrency(pos.realizedPnl) : <span className="value-na">—</span>}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr>
                <td colSpan={3} className="text-right font-semibold text-[10px]"
                  style={{ color: 'var(--text-secondary)', borderTop: '1px solid var(--border-default)' }}>
                  TOTAL
                </td>
                <td style={{ borderTop: '1px solid var(--border-default)' }} />
                <td className={`text-right font-semibold font-mono ${pnlClass(totalUnrealized)}`}
                  style={{ borderTop: '1px solid var(--border-default)' }}>
                  {formatCurrency(totalUnrealized)}
                </td>
                {!compact && (
                  <td className={`text-right font-semibold font-mono ${pnlClass(totalRealized)}`}
                    style={{ borderTop: '1px solid var(--border-default)' }}>
                    {formatCurrency(totalRealized)}
                  </td>
                )}
              </tr>
            </tfoot>
          </table>
        </div>
      </PanelShell>
    );
  }

  // --------------- Live mode ---------------
  const [positions, setPositions] = useState<BrokerPosition[]>([]);
  const [wsLive, setWsLive] = useState(false);
  const selectedChartTarget = useStore((s) => s.selectedChartTarget);
  const setSelectedChartTarget = useStore((s) => s.setSelectedChartTarget);
  const [showStocks, setShowStocks] = useState(true);
  const [showOptions, setShowOptions] = useState(true);
  const [showFutures, setShowFutures] = useState(true);
  const [showOther, setShowOther] = useState(false);
  const [sortKey, setSortKey] = useState<SortKey>('symbol');
  const [sortDir, setSortDir] = useState<SortDir>('asc');
  const [menu, setMenu] = useState<AddChartMenuState | null>(null);

  // Lifted reopen handle — visibility-wake calls it on tab return.
  const wakeRef = useRef<() => void>(() => {});
  useVisibilityWake(() => wakeRef.current());

  // Subscribe to positions via WebSocket — push-driven, no polling. The
  // server pushes a fresh snapshot on every position:changes event plus a
  // 30s safety-net re-push.
  useEffect(() => {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const base = import.meta.env.VITE_WS_URL || `${proto}//${window.location.host}/ws`;
    const token = import.meta.env.VITE_API_TOKEN || '';
    const url = token ? `${base}?token=${token}` : base;

    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;
    let closed = false;

    const open = () => {
      if (closed) return;
      ws = new WebSocket(url);
      ws.onopen = () => {
        setWsLive(true);
        ws?.send(JSON.stringify({ type: 'subscribe_positions' }));
      };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === 'positions' && Array.isArray(msg.data)) {
            const rows = msg.data as BrokerPosition[];
            setPositions(rows);
            // Side-publish the derived per-contract P&L for chart
            // panes (same frames, same computePnl — no second
            // calculation anywhere).
            publishChartPnl(rows);
          }
        } catch { /* ignore malformed frames */ }
      };
      ws.onclose = () => {
        setWsLive(false);
        if (!closed) retry = setTimeout(open, 2000);
      };
      ws.onerror = () => { /* onclose handles reconnect */ };
    };

    open();
    wakeRef.current = () => {
      if (closed) return;
      if (retry) { clearTimeout(retry); retry = null; }
      if (ws) {
        ws.onclose = null;
        try { ws.close(); } catch { /* already closed */ }
        ws = null;
      }
      open();
    };
    return () => {
      closed = true;
      wakeRef.current = () => {};
      if (retry) clearTimeout(retry);
      if (ws) { ws.onclose = null; ws.close(); }
      // Panel unmounting (or resync teardown) — clear the published
      // chart-P&L map so chart panes hide their number / disable Close
      // instead of showing stale values. On a resync re-run the server
      // pushes a fresh snapshot immediately after subscribe, so the
      // map repopulates in <1 s.
      useStore.getState().setChartPnl({});
    };
    // Re-run on resyncToken bump (top-header Resync button) so the
    // positions WS subscription is rebuilt from scratch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resyncToken]);

  const handleSort = (key: SortKey) => {
    if (key === sortKey) {
      setSortDir(d => d === 'asc' ? 'desc' : 'asc');
    } else {
      setSortKey(key);
      setSortDir('asc');
    }
  };

  const sortIndicator = (key: SortKey) => {
    if (key !== sortKey) return '';
    return sortDir === 'asc' ? ' ▲' : ' ▼';
  };

  const thStyle = (key: SortKey): React.CSSProperties => ({
    cursor: 'pointer',
    userSelect: 'none',
    color: key === sortKey ? 'var(--text-primary)' : undefined,
  });

  const filtered = positions.filter(p => {
    const st = (p.sec_type || 'STK').toUpperCase();
    if (st === 'STK' || st === 'ETF' || st === '') return showStocks;
    if (st === 'OPT') return showOptions;
    if (st === 'FUT') return showFutures;
    return showOther;
  });

  const sorted = sortPositions(filtered, sortKey, sortDir);

  // Column totals across filtered positions. A column whose rows are all
  // unreported shows "—" rather than a misleading $0.
  const sumOf = (f: (p: BrokerPosition) => number | null): number | null => {
    let sum: number | null = null;
    for (const p of filtered) {
      const v = f(p);
      if (v !== null) sum = (sum ?? 0) + v;
    }
    return sum;
  };
  const totalDay = sumOf(p => numOrNull(p.daily_pnl));
  const totalPnl = sumOf(unrealizedPnl);
  const totalOverall = sumOf(p => numOrNull(p.total_pnl));
  const pnlCell = (v: number | null, extra?: React.TdHTMLAttributes<HTMLTableCellElement>) => (
    <td className={`text-right font-mono ${v !== null ? pnlClass(v) : ''}`} {...extra}>
      {v !== null ? formatCurrency(v) : <span className="value-na">—</span>}
    </td>
  );

  return (
    <PanelShell title="Positions" accent="blue" right={
      <div className="flex items-center gap-2">
        <LiveIndicator connected={wsLive} />
        <span style={{ fontSize: 10, color: 'var(--text-muted)' }}>{filtered.length}/{positions.length}</span>
        <div className="flex gap-1">
          {([
            { key: 'stocks', label: 'STK', active: showStocks, toggle: () => setShowStocks(!showStocks) },
            { key: 'futures', label: 'FUT', active: showFutures, toggle: () => setShowFutures(!showFutures) },
            { key: 'options', label: 'OPT', active: showOptions, toggle: () => setShowOptions(!showOptions) },
            { key: 'other', label: 'Other', active: showOther, toggle: () => setShowOther(!showOther) },
          ] as const).map(f => (
            <button key={f.key} onClick={f.toggle}
              className="text-[10px] px-1.5 py-0.5 rounded cursor-pointer border-none"
              style={{
                background: f.active ? 'var(--badge-blue-bg)' : 'transparent',
                color: f.active ? 'var(--accent-blue)' : 'var(--text-muted)',
              }}>
              {f.label}
            </button>
          ))}
        </div>
      </div>
    }>
      <div className="h-full overflow-auto">
        <table className="data-table">
          <thead>
            <tr>
              <th style={thStyle('symbol')} onClick={() => handleSort('symbol')}>
                Symbol{sortIndicator('symbol')}
              </th>
              <th className="text-right" style={thStyle('quantity')} onClick={() => handleSort('quantity')}>
                Qty{sortIndicator('quantity')}
              </th>
              <th className="text-right" style={thStyle('day')} onClick={() => handleSort('day')}
                title="Today's P&L, from IB">
                Day{sortIndicator('day')}
              </th>
              <th className="text-right" style={thStyle('pnl')} onClick={() => handleSort('pnl')}
                title="Unrealized P&L on the open position">
                Unrl{sortIndicator('pnl')}
              </th>
              <th className="text-right" style={thStyle('total')} onClick={() => handleSort('total')}
                title="Unrealized + realized P&L on this contract, from IB">
                Total{sortIndicator('total')}
              </th>
              <th className="text-right" style={thStyle('price')} onClick={() => handleSort('price')}>
                Price{sortIndicator('price')}
              </th>
              <th className="text-right" style={thStyle('avg_cost')} onClick={() => handleSort('avg_cost')}>
                Avg Cost{sortIndicator('avg_cost')}
              </th>
            </tr>
          </thead>
          <tbody>
            {sorted.length === 0 ? (
              <tr>
                <td colSpan={7} style={{ color: 'var(--text-muted)', textAlign: 'center', padding: 20 }}>
                  No positions
                </td>
              </tr>
            ) : sorted.map((pos) => {
              const qty = parseNum(pos.quantity);
              const avg = parseNum(displayCost(pos));
              const ibPnl = ibPnlIfLifo(pos);
              const mkt = pos.market_price ? parseNum(pos.market_price) : null;
              const pnl = unrealizedPnl(pos);
              const isSelected =
                selectedChartTarget != null &&
                ((pos.con_id != null && selectedChartTarget.conId === pos.con_id) ||
                 (selectedChartTarget.conId == null && selectedChartTarget.symbol === pos.symbol));
              return (
                <tr
                  key={pos.id}
                  data-testid={`position-row-${pos.symbol}`}
                  data-symbol={pos.symbol}
                  data-qty={qty}
                  onClick={() => setSelectedChartTarget(positionTarget(pos))}
                  onContextMenu={(e) => {
                    // Desktop workstation only (movable tabs); elsewhere
                    // keep the browser's own menu.
                    if (!canAddChartTab()) return;
                    e.preventDefault();
                    setMenu({
                      x: e.clientX, y: e.clientY,
                      target: positionTarget(pos), label: formatIbPasteSymbol(pos),
                    });
                  }}
                  style={{
                    cursor: 'pointer',
                    background: isSelected ? 'var(--row-selected-bg, var(--badge-blue-bg))' : undefined,
                  }}
                >
                  <td className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                    <span
                      title={pos.sec_type === 'FUT'
                        ? 'Click to copy IB-paste symbol' : undefined}
                      style={{ cursor: pos.sec_type === 'FUT' ? 'copy' : 'default' }}
                      onClick={(e) => {
                        if (pos.sec_type === 'FUT') {
                          // The cell already shows the IB-paste form; the
                          // click-to-copy is now a literal copy of the visible
                          // text. Stop the row's onClick from also firing
                          // (which would update the chart target).
                          e.stopPropagation();
                          const paste = formatIbPasteSymbol(pos);
                          navigator.clipboard?.writeText(paste).catch(() => {});
                        }
                      }}
                    >
                      {/* IB-paste form (e.g. MESM6) for FUT — matches what
                          the user types in the CLI and what IB shows in
                          TWS / order tickets. STK falls through to symbol. */}
                      {positionLabel(pos)}
                    </span>
                  </td>
                  <td
                    className="text-right font-mono"
                    style={{ color: qty >= 0 ? 'var(--accent-green)' : 'var(--accent-red)' }}
                    data-testid={`position-qty-${pos.symbol}`}
                  >
                    {qty > 0 ? '+' : ''}{qty}
                  </td>
                  {pnlCell(numOrNull(pos.daily_pnl))}
                  {pnlCell(pnl, {
                    title: ibPnl !== null
                      ? `LIFO basis. IB average cost: ${formatCurrency(ibPnl)}` : undefined,
                  })}
                  {pnlCell(numOrNull(pos.total_pnl), {
                    title: pos.realized_pnl != null
                      ? `Realized: ${formatCurrency(parseNum(pos.realized_pnl))} (IB average cost)` : undefined,
                  })}
                  <td className="text-right font-mono" style={{ color: 'var(--text-primary)' }}>
                    {mkt !== null ? `$${mkt.toFixed(2)}` : <span className="value-na">—</span>}
                  </td>
                  <td
                    className="text-right font-mono"
                    style={{ color: 'var(--text-secondary)' }}
                    title={pos.lifo_avg_cost != null
                      ? `LIFO cost of the remaining contracts. IB average cost: $${parseNum(pos.avg_cost).toFixed(2)}`
                      : undefined}
                  >
                    ${avg.toFixed(2)}
                  </td>
                </tr>
              );
            })}
          </tbody>
          {sorted.length > 0 && (
            <tfoot>
              <tr>
                <td colSpan={2} className="text-right font-semibold text-[10px]"
                  style={{ color: 'var(--text-secondary)', borderTop: '1px solid var(--border-default)' }}>
                  TOTAL
                </td>
                {[totalDay, totalPnl, totalOverall].map((v, i) => (
                  <td key={i} className={`text-right font-semibold font-mono ${v !== null ? pnlClass(v) : ''}`}
                    style={{ borderTop: '1px solid var(--border-default)' }}>
                    {v !== null ? formatCurrency(v) : <span className="value-na">—</span>}
                  </td>
                ))}
                <td style={{ borderTop: '1px solid var(--border-default)' }} />
                <td style={{ borderTop: '1px solid var(--border-default)' }} />
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      {menu && <AddChartMenu {...menu} onClose={() => setMenu(null)} />}
    </PanelShell>
  );
}
