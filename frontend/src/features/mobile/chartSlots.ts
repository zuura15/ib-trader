/** Mobile Graphs tab: which charts exist, their order, and the open set. */
import { useState } from 'react';
import type { ChartPnlEntry, ChartTarget } from '../../data/store';

/** Desktop order: gold pair, Nasdaq pair, Dow, crude. */
const SLOT_ORDER = [1, 7, 8, 9, 10, 5];
const OPEN_KEY = 'ib-mobile-open-charts';
const ORDER_KEY = 'ib-mobile-chart-order';

/** One Graphs-tab chart: a chart-bot slot, or a held position that no
 *  chart-bot covers (charted directly by symbol, no bot behind it). */
export type MobileChart =
  | { id: string; kind: 'slot'; slot: number; symbol: string | undefined }
  | { id: string; kind: 'position'; symbol: string; secType: ChartTarget['secType'] };

/** Known desktop slots first, then any other chart-bot the API reports. */
export function chartSlots(sym: Record<number, string>): number[] {
  const known = Object.keys(sym).length === 0
    ? SLOT_ORDER : SLOT_ORDER.filter((s) => sym[s]);
  const extra = Object.keys(sym).map(Number)
    .filter((s) => !SLOT_ORDER.includes(s)).sort((a, b) => a - b);
  return [...known, ...extra];
}

/** Default-ordered charts: chart-bot slots, then every held position
 *  (key = IB-paste symbol) not already charted by a slot, A→Z. */
export function mobileCharts(
  sym: Record<number, string>, positions: Record<string, ChartPnlEntry>,
): MobileChart[] {
  const out: MobileChart[] = chartSlots(sym).map((slot) => (
    { id: `slot:${slot}`, kind: 'slot', slot, symbol: sym[slot] }
  ));
  const charted = new Set(Object.values(sym).map((s) => s.toUpperCase()));
  const held = Object.keys(positions)
    .filter((k) => positions[k].qty !== 0 && !charted.has(k.toUpperCase()))
    .sort();
  for (const symbol of held) {
    out.push({
      id: `pos:${symbol}`, kind: 'position', symbol,
      secType: positions[symbol].secType ?? 'STK',
    });
  }
  return out;
}

/** Apply a saved id order: saved ids first (those still present), then
 *  any new charts in their default order. */
export function applyOrder(charts: MobileChart[], order: string[]): MobileChart[] {
  const byId = new Map(charts.map((c) => [c.id, c]));
  const seen = new Set<string>();
  const out: MobileChart[] = [];
  for (const id of order) {
    const c = byId.get(id);
    if (c && !seen.has(id)) { out.push(c); seen.add(id); }
  }
  for (const c of charts) if (!seen.has(c.id)) out.push(c);
  return out;
}

/** Move ``id`` to ``toIndex`` within ``ids``. */
export function moveId(ids: string[], id: string, toIndex: number): string[] {
  const from = ids.indexOf(id);
  if (from < 0) return ids;
  const next = ids.filter((x) => x !== id);
  next.splice(Math.max(0, Math.min(toIndex, next.length)), 0, id);
  return next;
}

function usePersisted(key: string, initial: () => string[]): [string[], (v: string[]) => void] {
  const [value, setRaw] = useState<string[]>(initial);
  const set = (v: string[]) => {
    setRaw(v);
    try { localStorage.setItem(key, JSON.stringify(v)); } catch { /* private mode */ }
  };
  return [value, set];
}

function readIds(key: string): string[] | null {
  try {
    const v = JSON.parse(localStorage.getItem(key) ?? 'null');
    if (!Array.isArray(v)) return null;
    // Older builds stored bare slot numbers.
    return v.map((x) => (typeof x === 'number' ? `slot:${x}` : x))
      .filter((x): x is string => typeof x === 'string');
  } catch { return null; }
}

/** Open-panel set (chart ids), remembered across reloads. */
export function useOpenCharts(): [string[], (v: string[]) => void] {
  return usePersisted(OPEN_KEY, () => readIds(OPEN_KEY) ?? [`slot:${SLOT_ORDER[0]}`]);
}

/** User's chart order (chart ids), remembered across reloads. */
export function useChartOrder(): [string[], (v: string[]) => void] {
  return usePersisted(ORDER_KEY, () => readIds(ORDER_KEY) ?? []);
}
