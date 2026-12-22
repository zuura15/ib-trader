/** Right-click menu offering "Add <label> chart" (when a layout can take
 *  a new chart tab) plus any extra actions, e.g. the watchlist's
 *  "Remove from watchlist". Shared by the watchlist and positions panels.
 *  Closes on outside click, Esc, scroll or resize. */
import { useEffect } from 'react';
import type { ChartTarget } from '../data/store';
import { addChartTabToActiveLayout, canAddChartTab } from '../layout/chartTabs';

export interface AddChartMenuState { x: number; y: number; target: ChartTarget; label: string }
export interface MenuAction { label: string; onSelect: () => void; danger?: boolean }

export function AddChartMenu({ x, y, target, label, onClose, actions = [] }: AddChartMenuState & {
  onClose: () => void;
  actions?: MenuAction[];
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    window.addEventListener('mousedown', onClose);
    window.addEventListener('resize', onClose);
    window.addEventListener('scroll', onClose, true);
    return () => {
      window.removeEventListener('keydown', onKey);
      window.removeEventListener('mousedown', onClose);
      window.removeEventListener('resize', onClose);
      window.removeEventListener('scroll', onClose, true);
    };
  }, [onClose]);
  const items: MenuAction[] = [
    ...(canAddChartTab()
      ? [{ label: `Add ${label} chart`, onSelect: () => { addChartTabToActiveLayout(target, label); } }]
      : []),
    ...actions,
  ];
  // Keep the menu on screen near the right/bottom edges.
  const left = Math.min(x, window.innerWidth - 200);
  const top = Math.min(y, window.innerHeight - 12 - 28 * items.length);
  return (
    <div
      role="menu"
      onMouseDown={(e) => e.stopPropagation()}
      style={{
        position: 'fixed', left, top, zIndex: 10000, minWidth: 160,
        background: 'var(--panel-bg, #fff)', color: 'var(--text-primary)',
        border: '1px solid var(--border-default)', borderRadius: 4,
        boxShadow: '0 4px 12px rgba(0,0,0,0.15)', padding: 3, fontSize: 12,
      }}
    >
      {items.map((it, i) => (
        <button
          key={it.label}
          role="menuitem"
          autoFocus={i === 0}
          onClick={() => { it.onSelect(); onClose(); }}
          style={{
            display: 'block', width: '100%', textAlign: 'left',
            background: 'transparent', border: 'none',
            color: it.danger ? 'var(--accent-red)' : 'inherit',
            padding: '5px 10px', borderRadius: 3, cursor: 'pointer', font: 'inherit',
          }}
          onMouseEnter={(e) => { e.currentTarget.style.background = 'var(--row-selected-bg, var(--badge-blue-bg))'; }}
          onMouseLeave={(e) => { e.currentTarget.style.background = 'transparent'; }}
        >
          {it.label}
        </button>
      ))}
    </div>
  );
}
