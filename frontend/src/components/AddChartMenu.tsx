/** Right-click menu offering "Add <label> chart" — shared by the
 *  watchlist and positions panels. Closes on outside click, Esc, scroll
 *  or resize. */
import { useEffect } from 'react';
import type { ChartTarget } from '../data/store';
import { addChartTabToActiveLayout } from '../layout/chartTabs';

export interface AddChartMenuState { x: number; y: number; target: ChartTarget; label: string }

export function AddChartMenu({ x, y, target, label, onClose }: AddChartMenuState & { onClose: () => void }) {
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
  // Keep the menu on screen near the right/bottom edges.
  const left = Math.min(x, window.innerWidth - 180);
  const top = Math.min(y, window.innerHeight - 40);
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
      <button
        role="menuitem"
        autoFocus
        onClick={() => { addChartTabToActiveLayout(target, label); onClose(); }}
        style={{
          display: 'block', width: '100%', textAlign: 'left',
          background: 'transparent', border: 'none', color: 'inherit',
          padding: '5px 10px', borderRadius: 3, cursor: 'pointer', font: 'inherit',
        }}
        onMouseEnter={(e) => { e.currentTarget.style.background = 'var(--row-selected-bg, var(--badge-blue-bg))'; }}
        onMouseLeave={(e) => { e.currentTarget.style.background = 'transparent'; }}
      >
        Add {label} chart
      </button>
    </div>
  );
}
