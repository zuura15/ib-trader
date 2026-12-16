import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import { ChartBotPane } from '../chart-bot/ChartBotPane';
import { useStore } from '../../data/store';
import type { MobileChart } from './chartSlots';

/**
 * Graphs tab (mobile): every chart pane from the desktop layout as a
 * collapsible panel, stacked vertically. Expanded panels mount the same
 * ``ChartBotPane`` the desktop uses (B/S/C, qty, price strip, order
 * lines, fills, recommendation badge…), so nothing is mobile-only. An
 * open panel has no separate title bar — the collapse chevron sits in
 * the chart's own header row. Collapsed panels unmount their chart and
 * show the position + live P&L from the store instead.
 *
 * Besides the chart-bot slots, every held position without a chart-bot
 * gets a chart (charted directly by symbol). Each panel has a ⠿ grip:
 * press and drag it to move the chart anywhere in the list (the list
 * auto-scrolls near the edges); the order is remembered. The × removes
 * a chart until it's added back (long-press a watchlist / positions
 * row → Add chart), which also pins any symbol for good.
 */

const chevron = (isOpen: boolean) => (
  <span style={{
    display: 'inline-block', fontSize: 11, color: 'var(--text-muted)', width: 12,
    transform: isOpen ? 'rotate(90deg)' : 'none', transition: 'transform 120ms',
  }}>▶</span>
);

export function ChartAccordion({
  charts, open, setOpen, onMove, onRemove,
}: {
  charts: MobileChart[];
  open: string[];
  setOpen: (v: string[]) => void;
  /** Move chart ``id`` to ``toIndex`` in the displayed order. */
  onMove: (id: string, toIndex: number) => void;
  /** × — remove chart ``id`` until it's added again. */
  onRemove: (id: string) => void;
}) {
  const chartPnl = useStore((s) => s.chartPnl);
  const toggle = (id: string) =>
    setOpen(open.includes(id) ? open.filter((s) => s !== id) : [...open, id]);

  // ── Drag-to-reorder ──────────────────────────────────────────────
  const scrollRef = useRef<HTMLDivElement>(null);
  const sectionRefs = useRef(new Map<string, HTMLElement>());
  const [dragId, setDragId] = useState<string | null>(null);
  const pointerYRef = useRef(0);
  // Latest props for the drag handlers (they outlive a render).
  const chartsRef = useRef(charts);
  const onMoveRef = useRef(onMove);
  useLayoutEffect(() => {
    chartsRef.current = charts;
    onMoveRef.current = onMove;
  });

  const reorderTo = (id: string, y: number) => {
    // Target index = how many OTHER panels sit above the finger.
    let idx = 0;
    for (const c of chartsRef.current) {
      if (c.id === id) continue;
      const el = sectionRefs.current.get(c.id);
      if (!el) continue;
      const r = el.getBoundingClientRect();
      if (r.top + r.height / 2 < y) idx += 1;
    }
    const cur = chartsRef.current.findIndex((c) => c.id === id);
    if (cur !== idx) onMoveRef.current(id, idx);
  };

  // Auto-scroll while the finger rests near the top/bottom edge.
  useEffect(() => {
    if (!dragId) return;
    const t = window.setInterval(() => {
      const box = scrollRef.current;
      if (!box) return;
      const r = box.getBoundingClientRect();
      const y = pointerYRef.current;
      const EDGE = 56;
      let dy = 0;
      if (y < r.top + EDGE) dy = -Math.ceil((r.top + EDGE - y) / 4);
      else if (y > r.bottom - EDGE) dy = Math.ceil((y - (r.bottom - EDGE)) / 4);
      if (dy !== 0) {
        box.scrollTop += dy;
        reorderTo(dragId, y);
      }
    }, 16);
    return () => window.clearInterval(t);
  }, [dragId]);

  const gripProps = (c: MobileChart) => ({
    onPointerDown: (e: ReactPointerEvent<HTMLElement>) => {
      e.preventDefault();
      e.stopPropagation();
      e.currentTarget.setPointerCapture(e.pointerId);
      pointerYRef.current = e.clientY;
      setDragId(c.id);
    },
    onPointerMove: (e: ReactPointerEvent<HTMLElement>) => {
      if (dragId !== c.id) return;
      pointerYRef.current = e.clientY;
      reorderTo(c.id, e.clientY);
    },
    onPointerUp: () => setDragId(null),
    onPointerCancel: () => setDragId(null),
  });

  const removeBtn = (c: MobileChart, label: string) => (
    <button
      onClick={() => onRemove(c.id)}
      aria-label={`Remove ${label} chart`}
      title="Remove chart"
      data-testid={`mobile-chart-remove-${c.id}`}
      style={{
        border: 'none', background: 'transparent', cursor: 'pointer',
        color: 'var(--text-muted)', fontSize: 18, lineHeight: 1,
        padding: '6px 8px', margin: '-6px 0', display: 'flex', alignItems: 'center',
      }}
    >×</button>
  );

  const grip = (c: MobileChart, label: string) => (
    <span
      role="button"
      aria-label={`Move ${label}`}
      title="Drag to move"
      {...gripProps(c)}
      style={{
        touchAction: 'none', cursor: dragId === c.id ? 'grabbing' : 'grab',
        padding: '8px 6px', margin: '-8px 0', fontSize: 16, lineHeight: 1,
        color: dragId === c.id ? 'var(--accent-blue)' : 'var(--text-muted)',
        userSelect: 'none', display: 'flex', alignItems: 'center',
      }}
      data-testid={`mobile-chart-grip-${c.id}`}
    >⠿</span>
  );

  return (
    <div
      ref={scrollRef}
      style={{ height: '100%', overflowY: dragId ? 'hidden' : 'auto', WebkitOverflowScrolling: 'touch' }}
    >
      {charts.map((c) => {
        const symbol = c.symbol;
        const label = symbol ?? (c.kind === 'slot' ? `Chart ${c.slot}` : '');
        const isOpen = open.includes(c.id);
        const pnl = symbol ? chartPnl[symbol] : undefined;
        const dragging = dragId === c.id;
        return (
          <section
            key={c.id}
            ref={(el) => {
              if (el) sectionRefs.current.set(c.id, el);
              else sectionRefs.current.delete(c.id);
            }}
            data-testid={`mobile-chart-${c.kind === 'slot' ? c.slot : c.id}`}
            style={{
              borderBottom: '1px solid var(--border-default)',
              background: 'var(--panel-bg)',
              position: 'relative',
              outline: dragging ? '2px solid var(--accent-blue)' : 'none',
              outlineOffset: -2,
              opacity: dragging ? 0.85 : 1,
              zIndex: dragging ? 2 : 'auto',
            }}
          >
            {isOpen ? (
              // Fixed height: lightweight-charts needs a sized box, and a
              // ~62% viewport chart leaves the next panel's header visible.
              <div style={{ height: 'min(62dvh, 560px)', display: 'flex', flexDirection: 'column' }}>
                <ChartBotPane
                  {...(c.kind === 'slot'
                    ? { slot: c.slot }
                    : { fixed: { symbol: c.symbol, secType: c.secType } })}
                  compact
                  headerLeading={(
                    <span style={{ display: 'flex', alignItems: 'center' }}>
                      {grip(c, label)}
                      <button
                        onClick={() => toggle(c.id)}
                        aria-label={`Collapse ${label}`}
                        aria-expanded
                        style={{
                          border: 'none', background: 'transparent', cursor: 'pointer',
                          padding: '6px 4px 6px 0', margin: '-6px 0', display: 'flex',
                        }}
                      >
                        {chevron(true)}
                      </button>
                      {removeBtn(c, label)}
                    </span>
                  )}
                />
              </div>
            ) : (
              <div style={{
                display: 'flex', alignItems: 'center', minHeight: 40, paddingLeft: 4,
                background: 'var(--bg-primary)',
              }}>
                {grip(c, label)}
                <button
                  onClick={() => toggle(c.id)}
                  aria-expanded={false}
                  style={{
                    flex: 1, display: 'flex', alignItems: 'center', gap: 10,
                    padding: '0 10px 0 2px', minHeight: 40, border: 'none', cursor: 'pointer',
                    background: 'transparent', color: 'var(--text-primary)',
                  }}
                >
                  {chevron(false)}
                  <span style={{ fontSize: 14, fontWeight: 700, fontFamily: 'ui-monospace, monospace' }}>
                    {label}
                  </span>
                  <span style={{ flex: 1 }} />
                  {pnl && pnl.qty !== 0 && (
                    <span style={{
                      fontSize: 13, fontFamily: 'ui-monospace, monospace',
                      color: 'var(--text-secondary)',
                    }}>
                      {pnl.qty > 0 ? '+' : ''}{pnl.qty}
                    </span>
                  )}
                  {pnl && pnl.qty !== 0 && pnl.pnl != null && (
                    <span style={{
                      fontSize: 13, fontWeight: 700, fontFamily: 'ui-monospace, monospace',
                      color: pnl.pnl >= 0 ? 'var(--accent-green)' : 'var(--accent-red)',
                    }}>
                      {pnl.pnl >= 0 ? '+' : '−'}${Math.abs(pnl.pnl).toLocaleString(undefined, { maximumFractionDigits: 0 })}
                    </span>
                  )}
                </button>
                {removeBtn(c, label)}
              </div>
            )}
          </section>
        );
      })}
      <div style={{ height: 12 }} />
    </div>
  );
}
