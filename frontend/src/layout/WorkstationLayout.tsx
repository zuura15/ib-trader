import { useRef, useCallback, useEffect } from 'react';
import { Layout, Model, Actions, type Action, type TabNode, type ITabRenderValues } from 'flexlayout-react';
import { useStore } from '../data/store';
import { useChartBotSymbols } from '../data/useChartBotSymbols';
import { componentFactory } from './ComponentFactory';
import {
  builtinChartKey, closedChartTabs, isChartComponent, registerLayoutModel, rememberClosedChartTab,
} from './chartTabs';
import { variantA, variantB, variantC, variantD, variantT } from './variants';
import type { LayoutVariant } from '../types';

const STORAGE_PREFIX = 'ib-layout-model-';
const TABS_PREFIX = 'ib-layout-tabs-';

// Per-variant layout structure version. Bump when the variant's
// JSON in ``variants.ts`` changes shape in a way that the runtime
// migration cannot patch in-place (e.g. variant T's 2-col → 3-col
// rewrite on 2026-05-10). loadModel discards a cached layout whose
// stored version differs from this and falls back to the default.
const LAYOUT_VERSION: Partial<Record<LayoutVariant, number>> = {
  // T v3: Slot 2 (Micro Oil chart) replaced by the Audit Feed pane.
  // T v4: Help bottom-border removed from every variant; chart-bot
  //       PanelShell header removed (gives chart panes their full
  //       vertical space back). Stale v3 layouts get discarded.
  T: 4,
};
const VERSION_PREFIX = 'ib-layout-ver-';

// Set to true to log save/load activity to the browser console while
// debugging tab persistence. Safe to leave on — emits ~1 log per click.
const DEBUG_TAB_PERSIST = true;

const variantDefaults: Record<LayoutVariant, object> = {
  A: variantA, B: variantB, C: variantC, D: variantD, T: variantT,
};

// Identify a tabset by its sorted child tab names. Stable across reloads
// because tab `name` is set in variants.ts (vs auto-generated `id` which drifts).
// In variants.ts no two tabsets share the same set of child names, so this is unique.
//
// We use `getType() === 'tabset'` rather than `instanceof TabSetNode` because
// Vite/HMR can end up with multiple copies of the class across module
// boundaries, making instanceof return false for genuine tabset nodes —
// which silently filters everything out and produces an empty save map.
function tabsetKey(node: any): string {
  const names: string[] = [];
  for (const child of node.getChildren()) {
    if (child.getType() === 'tab') names.push(child.getName());
  }
  return names.slice().sort().join('|');
}

// Walk the model and collect {tabsetKey -> selectedTabName}.
function serializeTabSelection(model: Model): Record<string, string> {
  const out: Record<string, string> = {};
  model.visitNodes((node: any) => {
    if (node.getType() !== 'tabset') return;
    const children = node.getChildren();
    const idx = node.getSelected();
    if (idx >= 0 && idx < children.length) {
      const selected = children[idx];
      if (selected.getType() === 'tab') {
        out[tabsetKey(node)] = selected.getName();
      }
    }
  });
  return out;
}

// Walk the model and dispatch SELECT_TAB for each tabset that has a saved selection.
// Runs after Model.fromJson so it overrides whatever flexlayout's own restoration did.
function applyTabSelection(model: Model, map: Record<string, string>): void {
  model.visitNodes((node: any) => {
    if (node.getType() !== 'tabset') return;
    const wantedName = map[tabsetKey(node)];
    if (!wantedName) return;
    for (const child of node.getChildren()) {
      if (child.getType() === 'tab' && child.getName() === wantedName) {
        model.doAction(Actions.selectTab(child.getId()));
        return;
      }
    }
  });
}

// Tabs that were added to the default layout after a user may already
// have a persisted model. For each entry we inject the tab into the
// tabset that contains `anchor` if the tab isn't already anywhere in the
// model. Keeps a user's customized layout intact on upgrade rather than
// forcing a reset.
// ``slot``/``anchorSlot``/``config`` let a chart-bot tab be migrated by
// (component, slot) identity rather than component alone — needed because
// multiple chart-bot tabs coexist and differ only by ``config.slot``.
const MIGRATED_TABS: Array<{
  component: string; name: string; anchor: string;
  config?: Record<string, unknown>; slot?: number; anchorSlot?: number;
}> = [
  { component: 'errors', name: 'Errors', anchor: 'logs' },
  // Anchor on 'orders' — present in every variant, unlike 'trades'
  // which only appears in variant A. This way users on any variant get
  // the new tab injected next to their Orders tabset.
  { component: 'bot-trades', name: 'Bot Trades', anchor: 'orders' },
  // Chart pane added to default layout — anchor next to Watchlist so a
  // persisted layout still surfaces it near the symbol-context panes.
  { component: 'chart', name: 'Chart', anchor: 'watchlist' },
  // Stacked-charts panel — anchor next to Bot Log so persisted layouts
  // still pick it up in the right column.
  { component: 'stacked-charts', name: 'Stacked Charts', anchor: 'bot-log' },
  // Direction Lab (#100) — isolated playground tab; anchor on Bots
  // (present in the variant-T stash tabset and most others).
  { component: 'direction-lab', name: 'Direction Lab', anchor: 'bots' },
  // Gold (slot 1) — present in every persisted layout since the
  // beginning, so this entry exists for the RENAME pass (which keys
  // off MIGRATED_TABS by slot), not for injection. GCG7 since the
  // 2026-11-24 roll (Dec delivery window; GCZ6 before that). Listed before the entries
  // that anchor on slot 1.
  {
    component: 'chart-bot', name: 'GCG7', anchor: 'chart-bot',
    config: { slot: 1 }, slot: 1, anchorSlot: 7,
  },
  // Slot 5 chart (CLF7 since the 2026-11-22 roll; CLZ6/CLX6/CLV6 before that,
  // ESU6 originally) — anchored on Gold (slot 1) since 2026-09-20: its
  // old anchor (Sep MNQ, slot 3) is pruned as expired, and prune runs
  // before injection. Matched by slot so existing chart-bot tabs don't
  // mask it. On contract rolls just update ``name`` here — the rename
  // pass in migrateLayoutJson pushes it into persisted layouts.
  {
    component: 'chart-bot', name: 'CLF7', anchor: 'chart-bot',
    config: { slot: 5 }, slot: 5, anchorSlot: 1,
  },
  // Micro Gold (slot 7) — inject next to the full Gold chart (slot 1).
  // MGCG7 since the 2026-11-24 roll (Dec delivery close-out).
  {
    component: 'chart-bot', name: 'MGCG7', anchor: 'chart-bot',
    config: { slot: 7 }, slot: 7, anchorSlot: 1,
  },
  // Dec Nasdaq (slot 8) — re-anchored on CLV6 (slot 5, present or
  // injected just above) after the Sep NQ anchor expired 2026-09-18.
  {
    component: 'chart-bot', name: 'NQZ6', anchor: 'chart-bot',
    config: { slot: 8 }, slot: 8, anchorSlot: 5,
  },
  // Dec Micro Nasdaq (slot 9) — anchored on its Dec sibling (slot 8).
  {
    component: 'chart-bot', name: 'MNQZ6', anchor: 'chart-bot',
    config: { slot: 9 }, slot: 9, anchorSlot: 8,
  },
  // Dec Dow (slot 10, added 2026-09-21) — next to the Dec NQ chart.
  {
    component: 'chart-bot', name: 'YMZ6', anchor: 'chart-bot',
    config: { slot: 10 }, slot: 10, anchorSlot: 8,
  },
  // Dec Micro Dow (slot 12, added 2026-11-29) — next to the Dow chart.
  // Took the place of Bitcoin (slot 11, retired below).
  {
    component: 'chart-bot', name: 'MYMZ6', anchor: 'chart-bot',
    config: { slot: 12 }, slot: 12, anchorSlot: 10,
  },
];

// Chart-bot slots RETIRED from the default layout. Persisted layouts
// still carry their tabs, which would render a dead "bot not
// configured" pane after the matching config/bots/*.yaml is deleted —
// so migration prunes them. Inverse of MIGRATED_TABS, matched by
// (component='chart-bot', config.slot).
const REMOVED_CHART_SLOTS = new Set<number>([
  2,  // WTI Crude — dropped 2026-07-21 with the CL chart removal.
  6,  // Micro S&P — dropped 2026-09-02 with the ES charts (slot 5
      // repurposed ESU6 → CLV6).
  3,  // Sep Micro NQ (MNQU6) — expired 2026-09-18; Dec pair remains.
  4,  // Sep NQ (NQU6) — expired 2026-09-18.
  11, // Bitcoin (BTC, watch-only crypto) — dropped 2026-11-29 for MYMZ6.
]);

/** Give every chart tab a × (the global default is unclosable). */
function markChartTabsClosable(raw: any): any {
  const walk = (node: any) => {
    if (!node) return;
    if (node.type === 'tab' && isChartComponent(node.component)) node.enableClose = true;
    if (Array.isArray(node.children)) node.children.forEach(walk);
  };
  walk(raw?.layout);
  if (Array.isArray(raw?.borders)) raw.borders.forEach(walk);
  return raw;
}

/** A variant's default layout with chart tabs closable and the built-in
 *  chart tabs the user closed left out. */
function defaultModelJson(variant: LayoutVariant): any {
  const raw = markChartTabsClosable(structuredClone(variantDefaults[variant]));
  const closed = closedChartTabs();
  if (closed.size === 0) return raw;
  const walk = (node: any) => {
    if (!node || !Array.isArray(node.children)) return;
    node.children = node.children.filter((c: any) => {
      const key = c?.type === 'tab' ? builtinChartKey(c.component, c.config) : null;
      return !(key && closed.has(key));
    });
    if (typeof node.selected === 'number' && node.selected >= node.children.length) {
      node.selected = Math.max(0, node.children.length - 1);
    }
    node.children.forEach(walk);
  };
  walk(raw.layout);
  if (Array.isArray(raw.borders)) raw.borders.forEach(walk);
  return raw;
}

function migrateLayoutJson(raw: any): any {
  if (!raw || typeof raw !== 'object') return raw;
  markChartTabsClosable(raw);

  // Prune retired chart-bot slots BEFORE the presence scan, so a
  // removed slot never masks (or anchors) an injection. Empty tabsets
  // left behind are dropped from their parent row; borders may be
  // empty, so only tabsets are removed.
  const prune = (node: any) => {
    if (!node || !Array.isArray(node.children)) return;
    const isTabContainer = node.type === 'tabset' || node.type === 'border';
    if (isTabContainer) {
      const before = node.children.length;
      node.children = node.children.filter(
        (c: any) => !(c && c.type === 'tab' && c.component === 'chart-bot'
          && REMOVED_CHART_SLOTS.has(Number(c.config?.slot))),
      );
      if (node.children.length !== before
          && typeof node.selected === 'number'
          && node.selected >= node.children.length) {
        node.selected = Math.max(0, node.children.length - 1);
      }
    } else {
      node.children.forEach(prune);
      node.children = node.children.filter(
        (c: any) => !(c && c.type === 'tabset'
          && Array.isArray(c.children) && c.children.length === 0),
      );
    }
  };
  prune(raw.layout);
  if (Array.isArray(raw.borders)) raw.borders.forEach(prune);

  // Collect every tab component present anywhere in the model.
  const present = new Set<string>();
  const visit = (node: any) => {
    if (!node) return;
    if (node.type === 'tab' && node.component) {
      present.add(node.component);
      // Track chart-bot tabs by slot too, so a slot-specific migration
      // (e.g. slot 5) isn't masked by the presence of slots 1/3/4.
      if (node.component === 'chart-bot' && node.config?.slot != null) {
        present.add(`chart-bot#${node.config.slot}`);
        // Rename pass: contract rolls keep the slot but change the
        // symbol (e.g. CLV6 → CLX6). Persisted layouts carry the old
        // tab name forever without this — sync it to the MIGRATED_TABS
        // entry, the single source for slot → current-contract names.
        const mig = MIGRATED_TABS.find(
          (m) => m.component === 'chart-bot' && m.slot === node.config.slot,
        );
        if (mig && node.name !== mig.name) node.name = mig.name;
      }
    }
    if (Array.isArray(node.children)) node.children.forEach(visit);
  };
  visit(raw.layout);
  if (Array.isArray(raw.borders)) raw.borders.forEach(visit);

  // Chart tabs the user closed stay closed (see chartTabs.ts).
  const closed = closedChartTabs();
  for (const mig of MIGRATED_TABS) {
    const presenceKey = mig.slot != null
      ? `${mig.component}#${mig.slot}` : mig.component;
    if (present.has(presenceKey) || closed.has(presenceKey)) continue;

    // Find the parent tabset (or border) whose direct children contain the
    // anchor tab, and append the new tab there.
    const injectInto = (node: any): boolean => {
      if (!node) return false;
      const isTabContainer =
        node.type === 'tabset' || node.type === 'border';
      if (isTabContainer && Array.isArray(node.children)) {
        const idx = node.children.findIndex(
          (c: any) => c && c.type === 'tab' && c.component === mig.anchor
            && (mig.anchorSlot == null || c.config?.slot === mig.anchorSlot),
        );
        if (idx >= 0) {
          node.children.splice(idx + 1, 0, {
            type: 'tab',
            name: mig.name,
            component: mig.component,
            ...(mig.config ? { config: mig.config } : {}),
          });
          return true;
        }
      }
      if (Array.isArray(node.children)) {
        for (const child of node.children) {
          if (injectInto(child)) return true;
        }
      }
      return false;
    };
    let injected = injectInto(raw.layout);
    if (!injected && Array.isArray(raw.borders)) {
      for (const b of raw.borders) {
        if (injectInto(b)) { injected = true; break; }
      }
    }
    if (DEBUG_TAB_PERSIST) {
      console.log('[tabs] migration', mig.component, injected ? 'injected' : 'anchor-not-found');
    }
  }
  return raw;
}

function loadModel(variant: LayoutVariant): Model {
  let model: Model;
  // Version gate: if the variant's structure has been bumped since the
  // cached layout was saved, drop the cache and re-seed from default.
  // Tab selection is also wiped to avoid pointing at a tab the new
  // structure doesn't contain.
  const expectedVer = LAYOUT_VERSION[variant];
  if (expectedVer !== undefined) {
    const savedVer = Number(localStorage.getItem(VERSION_PREFIX + variant) ?? '0');
    if (savedVer !== expectedVer) {
      try {
        localStorage.removeItem(STORAGE_PREFIX + variant);
        localStorage.removeItem(TABS_PREFIX + variant);
        localStorage.setItem(VERSION_PREFIX + variant, String(expectedVer));
      } catch { /* quota — ignore */ }
      if (DEBUG_TAB_PERSIST) {
        console.info('[tabs] variant', variant, 'layout version bump',
          savedVer, '→', expectedVer, '— cache cleared');
      }
    }
  }
  try {
    const saved = localStorage.getItem(STORAGE_PREFIX + variant);
    if (saved) {
      const migrated = migrateLayoutJson(JSON.parse(saved));
      model = Model.fromJson(migrated);
      // Persist the migrated JSON so the injection runs exactly once per
      // added tab, even if the user never interacts with the new tab.
      try {
        localStorage.setItem(STORAGE_PREFIX + variant, JSON.stringify(migrated));
      } catch { /* quota — ignore */ }
    } else {
      model = Model.fromJson(defaultModelJson(variant));
    }
  } catch (e) {
    if (DEBUG_TAB_PERSIST) console.warn('[tabs] model load failed, using default', e);
    model = Model.fromJson(defaultModelJson(variant));
  }
  // Layer our own tab-selection restoration on top — flexlayout's own
  // `selected` round-tripping is unreliable (toJson strips defaults).
  try {
    const tabsRaw = localStorage.getItem(TABS_PREFIX + variant);
    if (tabsRaw) {
      const map = JSON.parse(tabsRaw);
      if (DEBUG_TAB_PERSIST) console.log('[tabs] loading saved selection', variant, map);
      applyTabSelection(model, map);
    } else if (DEBUG_TAB_PERSIST) {
      console.log('[tabs] no saved selection for variant', variant);
    }
  } catch (e) {
    if (DEBUG_TAB_PERSIST) console.warn('[tabs] selection restore failed', e);
  }
  return model;
}

const variantModels: Record<string, Model> = {};

function getModel(variant: LayoutVariant): Model {
  if (!variantModels[variant]) {
    variantModels[variant] = loadModel(variant);
  }
  return variantModels[variant];
}

export function WorkstationLayout() {
  const activeVariant = useStore((s) => s.activeVariant);
  const prevVariant = useRef(activeVariant);
  // Live slot → symbol map so each chart tab shows its actual contract
  // (``CLU6``) and follows rolls, regardless of the persisted layout name.
  const botSymbols = useChartBotSymbols();

  // Reset model when variant changes
  if (prevVariant.current !== activeVariant) {
    // Force reload from localStorage or default for the new variant
    variantModels[activeVariant] = loadModel(activeVariant);
    prevVariant.current = activeVariant;
  }

  const model = getModel(activeVariant);

  // Let panes (watchlist right-click → Add chart) add tabs to this model.
  useEffect(() => {
    registerLayoutModel(model);
    return () => registerLayoutModel(null);
  }, [model]);

  const onModelChange = useCallback((m: Model) => {
    try {
      localStorage.setItem(STORAGE_PREFIX + activeVariant, JSON.stringify(m.toJson()));
    } catch { /* quota exceeded — ignore */ }
    try {
      const map = serializeTabSelection(m);
      localStorage.setItem(TABS_PREFIX + activeVariant, JSON.stringify(map));
      if (DEBUG_TAB_PERSIST) console.log('[tabs] saved selection', activeVariant, map);
    } catch (e) {
      if (DEBUG_TAB_PERSIST) console.warn('[tabs] save failed', e);
    }
  }, [activeVariant]);

  return (
    <div className="flex-1 relative">
      <Layout
        model={model}
        factory={componentFactory}
        realtimeResize={true}
        onModelChange={onModelChange}
        onAction={(action: Action) => {
          // Closing a built-in chart tab (chart-bot slot, legacy chart):
          // remember it so layout migration doesn't bring it back.
          if (action.type === Actions.DELETE_TAB) {
            const node = model.getNodeById(action.data.node as string) as TabNode | undefined;
            const key = node ? builtinChartKey(node.getComponent(), node.getConfig()) : null;
            if (key) rememberClosedChartTab(key);
          }
          return action;
        }}
        onRenderTab={(node: TabNode, rv: ITabRenderValues) => {
          // Label chart tabs with the actual contract symbol (overrides
          // the persisted tab name; falls back to it until the map loads).
          if (node.getComponent() === 'chart') {
            // Pinned chart (right-click → Add chart): label with its
            // contract (``label``, e.g. MYMM7), else the target symbol.
            const c = node.getConfig() as { label?: string; target?: { symbol?: string } } | undefined;
            const name = c?.label ?? c?.target?.symbol;
            if (name) rv.content = name;
            return;
          }
          if (node.getComponent() !== 'chart-bot') return;
          const slot = (node.getConfig() as { slot?: number } | undefined)?.slot;
          const sym = slot != null ? botSymbols[slot] : undefined;
          if (sym) rv.content = sym;
        }}
      />
    </div>
  );
}
