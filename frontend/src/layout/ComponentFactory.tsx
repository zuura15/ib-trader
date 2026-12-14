import type { TabNode } from 'flexlayout-react';
import type { ReactElement } from 'react';
import { CommandConsole } from '../features/console/CommandConsole';
import { LogStream, ErrorStream } from '../features/logs/LogStream';
import { OrdersPanel } from '../features/orders/OrdersPanel';
import { PositionsPanel } from '../features/positions/PositionsPanel';
import { AlertsPanel } from '../features/alerts/AlertsPanel';
import { BotsPanel } from '../features/bots/BotsPanel';
import { BotLogStream } from '../features/bots/BotLogStream';
import { BotActivity } from '../features/bots/BotActivity';
import { TradesPanel } from '../features/trades/TradesPanel';
import { BotTradesPanel } from '../features/bots/BotTradesPanel';
import { OrderTemplatesPanel } from '../features/templates/OrderTemplatesPanel';
import { ScenarioPanel } from '../features/scenarios/ScenarioPanel';
import { HelpPanel } from '../features/help/HelpPanel';
import { WatchlistPanel } from '../features/watchlist/WatchlistPanel';
import { ChartPane } from '../features/chart/ChartPane';
import { StackedChartsPane } from '../features/chart/StackedChartsPane';
import { ChartBotPane } from '../features/chart-bot/ChartBotPane';
import { AuditFeedPane } from '../features/audit-feed/AuditFeedPane';
import { DirectionLabPanel } from '../features/direction/DirectionLabPanel';
import { ErrorBoundary } from '../app/ErrorBoundary';

function buildComponent(node: TabNode): ReactElement {
  const component = node.getComponent();
  const config = node.getConfig() || {};

  switch (component) {
    case 'console':
      return <CommandConsole compact={config.compact} />;
    case 'logs':
      return <LogStream maxLines={config.maxLines} />;
    case 'errors':
      return <ErrorStream maxLines={config.maxLines} />;
    case 'orders':
      return <OrdersPanel compact={config.compact} />;
    case 'positions':
      return <PositionsPanel compact={config.compact} />;
    case 'alerts':
      return <AlertsPanel />;
    case 'trades':
      return <TradesPanel compact={config.compact} />;
    case 'bot-trades':
      return <BotTradesPanel compact={config.compact} />;
    case 'templates':
      return <OrderTemplatesPanel />;
    case 'bots':
      return <BotsPanel large={config.large} />;
    case 'bot-log':
      return <BotLogStream maxLines={config.maxLines} />;
    case 'bot-activity':
      return <BotActivity maxLines={config.maxLines} />;
    case 'scenarios':
      return <ScenarioPanel />;
    case 'help':
      return <HelpPanel />;
    case 'watchlist':
      return <WatchlistPanel compact={config.compact} />;
    case 'chart':
      // ``config.target`` set → pinned chart (watchlist / positions →
      // Add chart), rendered as the standard chart pane (same chrome as
      // the chart-bot tabs). ``label`` is the IB-paste symbol
      // (``MESZ6``); older watchlist pins only carry ``target.symbol``.
      // No target → the legacy chart that follows the cross-pane
      // selection.
      if (config.target) {
        return (
          <ChartBotPane fixed={{
            symbol: config.label ?? config.target.symbol,
            secType: config.target.secType,
          }} />
        );
      }
      return <ChartPane />;
    case 'stacked-charts':
      return <StackedChartsPane />;
    case 'chart-bot':
      return <ChartBotPane slot={Number(config.slot) || 1} />;
    case 'direction-lab':
      return <DirectionLabPanel />;
    case 'audit-feed':
      return <AuditFeedPane />;
    default:
      return <div className="p-4 text-xs" style={{ color: 'var(--text-muted)' }}>Unknown component: {component}</div>;
  }
}

export function componentFactory(node: TabNode) {
  // Wrap every pane in its own ErrorBoundary so one pane crashing leaves
  // the rest of the workstation usable. The label combines component +
  // tab name so diagnostics point straight at the offender.
  const label = `${node.getComponent() || 'unknown'}/${node.getName() || ''}`.trim();
  return (
    <ErrorBoundary label={label} variant="pane">
      {buildComponent(node)}
    </ErrorBoundary>
  );
}
