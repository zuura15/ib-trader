/**
 * Add a chart tab for a symbol to the workstation layout (watchlist
 * right-click → "Add chart").
 *
 * A pinned chart is an ordinary ``chart`` tab whose config carries its
 * own target, so it ignores the cross-pane chart selection. New tabs go
 * to the bottom-right tabset, appended behind the existing tabs (not
 * selected); the user can drag them anywhere afterwards and the layout
 * persists like any other tab.
 */
import { Actions, DockLocation, type Model } from 'flexlayout-react';
import type { ChartTarget } from '../data/store';

export const PINNED_CHART_COMPONENT = 'chart';

interface TabsetBox { id: string; x: number; y: number; width: number; height: number }

/** The tabset whose box sits furthest right, then lowest. Null when none
 *  has been laid out (zero-size boxes, e.g. the layout isn't on screen). */
export function pickBottomRightTabset(boxes: TabsetBox[]): string | null {
  const laidOut = boxes.filter((b) => b.width > 0 && b.height > 0);
  if (laidOut.length === 0) return null;
  // Tabsets in the same column share a right edge only approximately
  // (splitter pixels), so compare right edges with a small tolerance.
  const EPS = 4;
  let best = laidOut[0];
  for (const b of laidOut.slice(1)) {
    const right = b.x + b.width, bestRight = best.x + best.width;
    if (right > bestRight + EPS) { best = b; continue; }
    if (Math.abs(right - bestRight) <= EPS && b.y + b.height > best.y + best.height) best = b;
  }
  return best.id;
}

function sameTarget(a: Partial<ChartTarget> | undefined, b: ChartTarget): boolean {
  return !!a && a.symbol === b.symbol && (a.conId ?? null) === (b.conId ?? null);
}

export type AddChartResult = 'added' | 'exists' | 'no-tabset';

/** Add (or, if already pinned, select) a chart tab for ``target``.
 *  ``label`` names the tab (e.g. ``MYMM7`` for a futures position whose
 *  target symbol is only the root); defaults to ``target.symbol``. */
export function addChartTab(model: Model, target: ChartTarget, label: string = target.symbol): AddChartResult {
  let existingId: string | null = null;
  const boxes: TabsetBox[] = [];
  let lastTabsetId: string | null = null;
  model.visitNodes((node) => {
    const type = node.getType();
    if (type === 'tab') {
      const tab = node as unknown as { getComponent(): string | undefined; getConfig(): { target?: Partial<ChartTarget> } | undefined; getId(): string };
      if (tab.getComponent() === PINNED_CHART_COMPONENT && sameTarget(tab.getConfig()?.target, target)) {
        existingId = tab.getId();
      }
    } else if (type === 'tabset') {
      const r = node.getRect();
      boxes.push({ id: node.getId(), x: r.x, y: r.y, width: r.width, height: r.height });
      lastTabsetId = node.getId();
    }
  });
  if (existingId) {
    model.doAction(Actions.selectTab(existingId));
    return 'exists';
  }
  const tabsetId = pickBottomRightTabset(boxes) ?? lastTabsetId;
  if (!tabsetId) return 'no-tabset';
  model.doAction(Actions.addNode(
    {
      type: 'tab',
      name: label,
      component: PINNED_CHART_COMPONENT,
      enableClose: true,
      config: { target, label },
    },
    tabsetId, DockLocation.CENTER, -1, false,
  ));
  return 'added';
}

// The workstation layout registers its live model here while mounted, so
// panes (the watchlist) can add tabs without prop-drilling. Null on the
// mobile layout, where there are no movable tabs.
let activeModel: Model | null = null;

export function registerLayoutModel(model: Model | null): void {
  activeModel = model;
}

export function canAddChartTab(): boolean {
  return activeModel != null;
}

export function addChartTabToActiveLayout(target: ChartTarget, label?: string): AddChartResult {
  return activeModel ? addChartTab(activeModel, target, label) : 'no-tabset';
}
