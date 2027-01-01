import { Fragment, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "wouter";
import { EquityChart } from "@/components/equity-chart";
import {
  Activity, ArrowDownRight, ArrowRight, ArrowUpRight, Bell, BookOpen, ChartNoAxesCombined,
  ChevronRight, CircleHelp, Clock3, FlaskConical, RefreshCw, ShieldCheck, Wallet,
} from "lucide-react";
import { getErrorMessage } from "@/lib/api";
import { getPaperOverview, type AttributionIssueCode, type OverviewDay, type OverviewPosition, type OverviewStrategy, type DecisionDiagnostic, type DecisionEvidence, type DecisionSummary, type PaperOverview } from "@/lib/paper-overview-api";

const numberFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
const moneyFormat = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });

function decimal(value: string | null): number | null {
  if (value === null || value.trim() === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function money(value: string | null): string {
  const amount = decimal(value);
  return amount === null ? "Unknown" : moneyFormat.format(amount);
}

function percentage(value: number | null): string {
  return value === null || !Number.isFinite(value) ? "Unknown" : `${value >= 0 ? "+" : ""}${value.toFixed(2)}%`;
}

function dateTime(value: string | null): string {
  if (!value) return "Unknown";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Unknown" : parsed.toLocaleString("en-US", {
    year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
    timeZone: "America/New_York", timeZoneName: "short",
  });
}

function dateOnly(value: string | null): string {
  if (!value) return "Unknown";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Unknown" : parsed.toLocaleDateString("en-US", { dateStyle: "medium", timeZone: "America/New_York" });
}

function timeOnly(value: string | null): string {
  if (!value || Number.isNaN(new Date(value).getTime())) return "Unknown";
  return new Date(value).toLocaleTimeString("en-US", {
    hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "America/New_York",
  });
}

function holdsProbeShare(position: OverviewPosition): boolean {
  return (decimal(position.attribution_evidence?.probe_quantity ?? null) ?? 0) > 0;
}

function positionOwner(position: OverviewPosition, overview: PaperOverview): string {
  if (position.attribution === "unknown") return "Unattributed";
  if (position.attribution === "cost_probe") return "Cost probe";
  if (position.attribution === "multiple") {
    const names = position.strategy_ids
      .map(id => overview.strategies.find(strategy => strategy.id === id)?.name)
      .filter((name): name is string => Boolean(name));
    if (holdsProbeShare(position)) names.push("Cost probe");
    return names.length ? `Multiple strategies: ${names.join(", ")}` : "Multiple strategies";
  }
  return position.strategy || "Unknown";
}

/** Fee-verified P/L when the account has it, else the broker's own mark labelled "before fees". */
function positionPnl(position: OverviewPosition): { value: number | null; text: string; detail: string } {
  const signed = (amount: number, raw: string | null) => `${amount >= 0 ? "+" : ""}${money(raw)}`;
  const verified = decimal(position.unrealized_pl);
  if (verified !== null) return { value: verified, text: signed(verified, position.unrealized_pl), detail: percentage(position.unrealized_pl_pct) };
  const broker = decimal(position.broker_unrealized_pl ?? null);
  if (broker !== null) {
    const pct = position.broker_unrealized_pl_pct ?? null;
    return { value: broker, text: signed(broker, position.broker_unrealized_pl ?? null), detail: `${pct === null ? "" : `${percentage(pct)} · `}before fees` };
  }
  return { value: null, text: "Unverified", detail: "No broker mark" };
}

function horizonLabel(position: OverviewPosition, compact = false): string {
  const held = position.sessions_held;
  const horizon = position.horizon_sessions;
  if (position.horizon_source === "target_weight") return `${held === null ? "" : `${held} held · `}no time stop`;
  if (position.horizon_source === "cost_probe") return "Probe round trip";
  if (held === null) return "Unknown";
  if (horizon === null) return compact ? `${held} held · Unknown horizon` : `${held} held · horizon Unknown`;
  return `${held} / ${horizon} sessions${position.horizon_source === "strategy_time_stop" ? " · time stop" : ""}`;
}

function entryStatus(signal: OverviewStrategy["last_signal"]): { text: string; tone: string } {
  if (!signal) return { text: "No signal yet", tone: "" };
  if (signal.withheld === true) return { text: "BUY withheld · entry window", tone: "ov-withheld" };
  if (signal.withheld === false) return { text: "Not withheld", tone: "ov-clear" };
  // Entry timing is recorded only for entry decisions; a HOLD or SELL wanted no entry.
  if (signal.action !== "BUY") return { text: `No entry · ${signal.action}`, tone: "" };
  return { text: "Not recorded", tone: "ov-unknown" };
}

function quantity(value: string): string {
  const parsed = decimal(value);
  return parsed === null ? "Unknown" : numberFormat.format(parsed);
}

const ISSUE_LABELS: Record<AttributionIssueCode, string> = {
  external_orders: "Imported external orders",
  missing_order_link: "Missing order link",
  unowned_fills: "Unowned fills",
  quantity_mismatch: "Quantity mismatch",
  no_fill_history: "No fill history",
};

function attributionHeadline(position: OverviewPosition, overview: PaperOverview): string {
  if (position.attribution !== "unknown") return positionOwner(position, overview);
  const codes = position.attribution_evidence?.issues.map(issue => ISSUE_LABELS[issue.code] ?? issue.code) ?? [];
  return codes.length ? `Unattributed — ${codes.join(", ").toLowerCase()}` : "Unattributed — fills do not explain the broker quantity";
}

export function AttributionEvidenceBlock({ position, overview }: { position: OverviewPosition; overview: PaperOverview }) {
  const evidence = position.attribution_evidence;
  if (!evidence) return <span>Attribution: {attributionHeadline(position, overview)}</span>;
  const unexplained = decimal(evidence.unexplained_quantity);
  return <div className="ov-attribution-evidence" data-testid={`attribution-evidence-${position.symbol}`}>
    <span>Attribution: <b>{attributionHeadline(position, overview)}</b></span>
    <span>Evidence: {evidence.fill_count} same-account {evidence.fill_count === 1 ? "fill" : "fills"} in the current holding{evidence.earlier_fill_count ? ` (${evidence.earlier_fill_count} earlier, before it was last flat)` : ""}{holdsProbeShare(position) ? ` · cost probe holds ${quantity(evidence.probe_quantity ?? "0")}` : ""} · strategy fills net {quantity(evidence.strategy_net_quantity)} of {quantity(evidence.broker_quantity)} broker shares{unexplained !== null && unexplained !== 0 ? ` · ${quantity(evidence.unexplained_quantity)} not covered by fill history` : ""}</span>
    {evidence.issues.length > 0 && <ul className="ov-attribution-issues">{evidence.issues.map(issue => <li key={issue.code}>
      <b>{ISSUE_LABELS[issue.code] ?? issue.code}</b>{issue.fills > 0 ? ` (${issue.fills} ${issue.fills === 1 ? "fill" : "fills"})` : ""}: {issue.detail}
      <em>Proposed review (not performed): {issue.proposed_review}</em>
    </li>)}</ul>}
    {evidence.issues.length === 0 && <span>{evidence.summary}</span>}
    <small>No owner is inferred from signals or assigned automatically.</small>
  </div>;
}

function PositionExtraDetails({ position, overview }: { position: OverviewPosition; overview: PaperOverview }) {
  const risk = money(position.stop_price);
  const signal = overview.strategies
    .filter(strategy => position.strategy_ids.includes(strategy.id) && strategy.last_signal)
    .map(strategy => `${strategy.name}: ${strategy.last_signal?.action} ${strategy.last_signal?.symbol}${strategy.last_signal?.withheld ? ` · Withheld${strategy.last_signal.reason ? `: ${strategy.last_signal.reason}` : ""}` : ""}`)
    .join("; ") || "No signal available";
  return <div className="ov-expanded-detail">
    <strong>{position.symbol} position details</strong>
    <span>Latest strategy signal (not entry evidence): {signal}</span>
    <span>Risk / stop: {risk}</span>
    <AttributionEvidenceBlock position={position} overview={overview} />
    <span>Last observed: {dateTime(position.observed_at)}</span>
  </div>;
}

function StatusStrip({ overview }: { overview: PaperOverview }) {
  const { session, bot, bounds, account } = overview;
  const minutesToClose = session.closes_at ? Math.ceil((new Date(session.closes_at).getTime() - new Date(overview.generated_at).getTime()) / 60_000) : null;
  const countdown = minutesToClose !== null && minutesToClose > 0 ? ` · ${Math.floor(minutesToClose / 60)}h ${minutesToClose % 60}m to close` : "";
  const state = session.state === "open" ? `Open${countdown}` : "Closed";
  const activeMandate = bot.mandate_status ? `Mandate: ${bot.mandate_status}` : "No mandate";
  const switchState = bot.kill_switch === null ? "Kill switch state unknown" : bot.kill_switch ? "Kill switch on" : "Kill switch off";
  const boundsSummary = bounds.starts_at ? `${bounds.ends_at || bounds.max_positions ? `${bounds.max_positions ?? "Unknown"} positions · ` : ""}${money(bounds.max_gross)} gross` : "No current session approval";
  return <section className={`ov-status-strip${account.stale ? " is-stale" : ""}`} aria-label="Paper operating status">
    <div className="ov-state-cell"><span className="ov-state-icon session"><Clock3 size={16} /></span><div><small>MARKET SESSION</small><strong>{state}</strong><span>NYSE · {dateOnly(overview.generated_at)}</span><span>Entry {timeOnly(session.entry_start)} – {timeOnly(session.entry_end)} ET</span></div></div>
    <div className="ov-state-cell"><span className="ov-state-icon bot"><Activity size={16} /></span><div><small>PAPER BOT</small><strong>{bot.state || "Unknown"}</strong><span>{switchState} · {activeMandate}</span><span>{bot.reason || "Runtime health unknown"}</span></div></div>
    <div className="ov-state-cell"><span className="ov-state-icon bounds"><ShieldCheck size={16} /></span><div><small>APPROVED BOUNDS</small><strong>{boundsSummary}</strong>{bounds.starts_at && <><span>Per symbol {money(bounds.per_symbol)}</span>{bounds.ends_at
      ? <span title={`${dateTime(bounds.starts_at)} – ${dateTime(bounds.ends_at)}`}>{timeOnly(bounds.starts_at)} – {timeOnly(bounds.ends_at)} ET</span>
      : <span>Several sessions, since {dateOnly(bounds.starts_at)}</span>}</>}</div></div>
    <div className="ov-state-cell reconcile"><span className="ov-state-icon time"><Clock3 size={16} /></span><div><small>LAST RECONCILIATION</small><strong>{timeOnly(account.last_reconciled_at)} ET</strong><span>{account.stale ? "Last known snapshot · values may have changed" : `Account status: ${account.status}`}</span><span>{dateOnly(account.last_reconciled_at)} · paper only</span></div></div>
  </section>;
}

function PositionsPanel({ overview }: { overview: PaperOverview }) {
  const [filter, setFilter] = useState("All strategies");
  const [expanded, setExpanded] = useState<string | null>(null);
  const filters = useMemo(() => {
    const names = overview.strategies.map(strategy => strategy.name);
    return [...new Set(names)];
  }, [overview.strategies]);
  const filtered = overview.positions.filter(position => {
    if (filter === "All strategies") return true;
    if (filter === "Unattributed") return position.attribution === "unknown";
    if (filter === "Cost probe") return position.attribution === "cost_probe" || holdsProbeShare(position);
    if (filter === "Multiple strategies") return position.attribution === "multiple";
    const strategy = overview.strategies.find(item => item.name === filter);
    return position.strategy === filter || Boolean(strategy && position.strategy_ids.includes(strategy.id));
  });

  return <section className="ov-positions">
    <div className="ov-section-head"><div><div className="ov-kicker">CURRENT PAPER BOOK</div><h2>Open positions <span>{overview.positions.length}</span></h2></div><div className="ov-filter-wrap"><label htmlFor="strategy-filter">Strategy</label><select id="strategy-filter" value={filter} onChange={event => { setFilter(event.target.value); setExpanded(null); }}><option>All strategies</option>{filters.map(name => <option key={name}>{name}</option>)}<option>Cost probe</option><option>Unattributed</option><option>Multiple strategies</option></select></div></div>
    {overview.account.stale && <div className="ov-stale-note"><Clock3 size={14} />Showing last known holdings. Reconciliation is stale; values may have changed.</div>}
    {filtered.length === 0 ? <div className="ov-empty"><div className="ov-empty-mark"><Wallet size={22} /></div><div><strong>{overview.positions.length ? "No positions match this strategy" : overview.account.last_reconciled_at ? "No open positions" : "Positions unavailable"}</strong><p>{overview.positions.length ? "Choose another strategy filter to see holdings." : overview.account.last_reconciled_at ? `Broker snapshot ${dateTime(overview.account.last_reconciled_at)}.` : "No broker snapshot has been imported yet."}</p></div></div> :
      <>
        <div className="ov-table-wrap"><table className="ov-table"><thead><tr><th>POSITION</th><th>OWNER / ENTRY</th><th className="numeric">QTY</th><th className="numeric">MARK</th><th className="numeric">UNREALIZED P/L</th><th>HORIZON</th><th>EXIT INTENT</th><th aria-label="Details" /></tr></thead><tbody>{filtered.map(position => {
          const pnl = positionPnl(position);
          const held = position.sessions_held;
          const horizon = position.horizon_sessions;
          const progress = held !== null && horizon !== null && horizon > 0 ? Math.min(100, Math.max(0, held / horizon * 100)) : null;
           const unknownAttribution = position.attribution === "unknown";
          const isExpanded = expanded === position.symbol;
          return <Fragment key={position.symbol}>
            <tr className={isExpanded ? "is-expanded" : ""}>
              <td><button className="ov-position-button" onClick={() => setExpanded(isExpanded ? null : position.symbol)} aria-expanded={isExpanded}><span className="ov-expand">{isExpanded ? "−" : "+"}</span><span><strong>{position.symbol}</strong></span></button></td>
               <td><strong className={unknownAttribution ? "ov-unattributed" : "ov-owner"} title={unknownAttribution ? position.attribution_evidence?.summary || "Ownership not confirmed: fills do not explain the broker quantity" : undefined}>{unknownAttribution && <CircleHelp size={13} />}{positionOwner(position, overview)}</strong><small className="ov-sub">{position.entry_at ? dateOnly(position.entry_at) : "Date unknown"} · {money(position.entry_price)} entry</small></td>
              <td className="numeric ov-number">{quantity(position.quantity)}</td>
              <td className="numeric ov-number">{money(position.current_price)}</td>
              <td className="numeric"><strong className={pnl.value === null ? "ov-unknown" : pnl.value >= 0 ? "ov-positive" : "ov-negative"}>{pnl.text}</strong><small className={`ov-sub ${pnl.value === null ? "ov-unknown" : pnl.value >= 0 ? "ov-positive" : "ov-negative"}`}>{pnl.detail}</small></td>
              <td><strong className="ov-horizon">{horizonLabel(position)}</strong>{progress !== null && <div className="ov-progress"><i style={{ width: `${progress}%` }} /></div>}</td>
              <td><span className={`ov-intent ${position.exit_intent ? "" : "unknown"}`}>{position.exit_intent || "Unknown"}</span>{position.stop_warning && <small className="ov-sub ov-negative">{position.stop_warning}</small>}</td>
              <td><button className="ov-row-toggle" aria-label={`${isExpanded ? "Hide" : "Show"} ${position.symbol} details`} aria-expanded={isExpanded} onClick={() => setExpanded(isExpanded ? null : position.symbol)}><ChevronRight size={16} /></button></td>
            </tr>
            {isExpanded && <tr className="ov-detail-row"><td colSpan={8}><PositionExtraDetails position={position} overview={overview} /></td></tr>}
          </Fragment>;
        })}</tbody></table></div>
        <div className="ov-mobile-positions">{filtered.map(position => {
          const pnl = positionPnl(position);
          const held = position.sessions_held;
          const horizon = position.horizon_sessions;
          const progress = held !== null && horizon !== null && horizon > 0 ? Math.min(100, Math.max(0, held / horizon * 100)) : null;
           const unknownAttribution = position.attribution === "unknown";
          const isExpanded = expanded === position.symbol;
          return <article className="ov-mobile-card" key={position.symbol}>
            <button className="ov-mobile-card-head" onClick={() => setExpanded(isExpanded ? null : position.symbol)} aria-expanded={isExpanded}><span><strong>{position.symbol}</strong></span><span className={pnl.value === null ? "ov-unknown" : pnl.value >= 0 ? "ov-positive" : "ov-negative"}>{pnl.text}<small>{pnl.detail}</small></span><ChevronRight size={16} /></button>
            <div className="ov-mobile-owner">{unknownAttribution ? <span className="ov-unattributed"><CircleHelp size={13} />{positionOwner(position, overview)}</span> : positionOwner(position, overview)}<span>{quantity(position.quantity)} shares</span></div>
            <div className="ov-mobile-grid">
              <div><small>ENTRY</small><strong>{money(position.entry_price)}</strong><em>{position.entry_at ? dateOnly(position.entry_at) : "Unknown"}</em></div>
              <div><small>MARK</small><strong>{money(position.current_price)}</strong><em>Current paper price</em></div>
              <div><small>HORIZON</small><strong>{horizonLabel(position, true)}</strong>{progress !== null && <div className="ov-progress"><i style={{ width: `${progress}%` }} /></div>}</div>
              <div><small>EXIT INTENT</small><strong className="ov-card-intent">{position.exit_intent || "Unknown"}</strong>{position.stop_warning && <em className="ov-negative">{position.stop_warning}</em>}</div>
            </div>
            {isExpanded && <div className="ov-detail"><span>Latest strategy signal <b>{overview.strategies.filter(strategy => position.strategy_ids.includes(strategy.id) && strategy.last_signal).map(strategy => `${strategy.last_signal?.action} ${strategy.last_signal?.symbol}`).join(", ") || "Unknown"}</b></span><span>Risk / stop <b>{money(position.stop_price)}</b></span><span>Observed <b>{dateTime(position.observed_at)}</b></span><AttributionEvidenceBlock position={position} overview={overview} /></div>}
          </article>;
        })}</div>
      </>}
    <div className="ov-table-foot"><span>Values as reported · USD · generated {dateTime(overview.generated_at)}</span><span>Position values are not orders</span></div>
  </section>;
}

function StrategiesPanel({ overview }: { overview: PaperOverview }) {
  return <section className="ov-strategies">
    <div className="ov-section-head compact"><div><div className="ov-kicker">PAPER STRATEGIES</div><h2>Strategies today <span>{overview.strategies.length}</span></h2></div></div>
    {overview.strategies.length === 0 ? <p className="ov-empty-inline">No strategy data available.</p> : <div className="ov-strategy-list">{overview.strategies.map(strategy => {
      const signal = strategy.last_signal;
      const entry = entryStatus(signal);
       const tone = strategy.status === "paper_trading_active" ? "active" : strategy.status === "paper_trading_candidate" ? "candidate" : "paused";
      return <article className="ov-strategy-row" key={strategy.id}>
        <div className="ov-strategy-name"><span className={`ov-strategy-dot ${tone}`} /><div><strong>{strategy.name}</strong><small>{strategy.open_positions} attributed{strategy.status === "paper_trading_active" ? ` / ${strategy.position_limit ?? "Unknown"} max` : ""}</small></div><span className={`ov-status-tag ${tone}`}>{({paper_trading_active: "Active", paper_trading_candidate: "Candidate", paused: "Paused", shadow: "Shadow", research: "Research", retired: "Retired", target_weight_active: "Target weight", target_weight_shadow: "Target weight shadow"} as Record<string, string>)[strategy.status] || strategy.status.replaceAll("_", " ")}</span></div>
        <div className="ov-strategy-meta">
          <span><small>LAST SIGNAL</small><b>{signal ? `${signal.action} · ${signal.symbol}` : "None yet"}</b><em>{signal ? dateTime(signal.at) : "No signal recorded"}</em></span>
          <span><small>ENTRY STATUS</small><b className={entry.tone || undefined} title={signal?.reason ?? undefined}>{entry.text}</b></span>
        </div>
      </article>;
    })}</div>}
    <Link className="ov-research-link" href="/research/library"><FlaskConical size={15} />Research library <span>Strategy details</span><ArrowRight size={14} /></Link>
  </section>;
}

function AccountPanel({ overview }: { overview: PaperOverview }) {
  const { account } = overview;
  const openPl = decimal(account.broker_unrealized_pl ?? null);
  return <section className="ov-account">
    <div className="ov-section-head compact"><div><div className="ov-kicker">ACCOUNT SNAPSHOT</div><h2>Paper account</h2></div></div>
    {account.stale && <p className="ov-account-warning">Stale account values shown as last known; they may have changed.</p>}
    <div className="ov-account-grid">
      <div><small>ACCOUNT EQUITY</small><strong>{money(account.equity)}</strong></div>
      <div><small>CASH AVAILABLE</small><strong>{money(account.cash)}</strong></div>
      <div><small>GROSS EXPOSURE</small><strong>{money(account.exposure)}</strong><em>{account.exposure_pct === null ? "Unknown % of equity" : `${account.exposure_pct.toFixed(1)}% of equity`}</em></div>
      <div><small>OPEN P/L</small><strong className={account.pnl_verified ? undefined : "ov-unverified"}>{openPl === null ? "Unknown" : `${openPl >= 0 ? "+" : ""}${money(account.broker_unrealized_pl ?? null)}`}</strong><em>{openPl === null ? "No broker marks" : account.pnl_verified ? "Broker marks · fees verified" : "Broker marks · before fees"}</em></div>
    </div>
    <Link href="/portfolio/ledger" className="ov-ledger-link">Account ledger <ArrowRight size={14} /></Link>
  </section>;
}

function ActivityPanel({ overview }: { overview: PaperOverview }) {
  const icon = (kind: "buy" | "sell" | "withheld") => kind === "buy" ? <ArrowUpRight size={14} /> : kind === "sell" ? <ArrowDownRight size={14} /> : <ShieldCheck size={14} />;
  return <section className="ov-activity">
    <div className="ov-section-head compact"><div><div className="ov-kicker">PAPER TAPE</div><h2>Recent activity</h2></div><span className="ov-live-dot">LATEST</span></div>
    {overview.activity.length === 0 ? <p className="ov-empty-inline">No recent activity available.</p> : <div className="ov-activity-list">{overview.activity.map((item, index) => <div key={item.id || `${item.symbol}-${index}`}>
      <span className={`ov-activity-mark ${item.kind}`}>{icon(item.kind)}</span>
      <p><strong>{item.symbol} · {item.kind === "withheld" ? "action withheld" : item.kind === "buy" ? "entry" : "exit"}</strong><small>{item.strategy ?? "Strategy unknown"} · {dateTime(item.at)}</small></p>
      <b>{item.kind === "withheld" ? item.detail || "Withheld" : item.detail || item.kind}</b>
    </div>)}</div>}
    <Link className="ov-activity-link" href="/activity/notifications"><Bell size={14} />Notifications and activity <ArrowRight size={14} /></Link>
  </section>;
}

function signedMoney(value: string | null | undefined): { text: string; tone: string } {
  const amount = decimal(value ?? null);
  if (amount === null) return { text: "Unknown", tone: "ov-unknown" };
  return { text: `${amount >= 0 ? "+" : "−"}${moneyFormat.format(Math.abs(amount))}`, tone: amount >= 0 ? "ov-positive" : "ov-negative" };
}

function HeadlinePanel({ overview }: { overview: PaperOverview }) {
  const headline = overview.headline;
  if (!headline) return null;
  const symbol = headline.benchmark_symbol || "the index";
  if (headline.status !== "ok") return <section className="ov-headline" data-testid="overview-headline">
    <div className="ov-section-head compact"><div><div className="ov-kicker">RESULT SINCE START</div><h2>Profit against holding {symbol}</h2></div></div>
    <p className="ov-empty-inline">Not available: {headline.reason || "reason not reported"}.</p>
  </section>;
  const profit = signedMoney(headline.profit);
  const benchmark = headline.benchmark?.status === "ok" ? headline.benchmark : null;
  const held = signedMoney(benchmark?.profit);
  const gap = signedMoney(headline.versus_benchmark?.profit);
  const verdict = !headline.versus_benchmark ? null : headline.versus_benchmark.ahead ? `Ahead of holding ${symbol}` : `Behind holding ${symbol}`;
  const funding = decimal(headline.net_funding ?? null);
  const unpaid = headline.unpaid_distributions;
  return <section className="ov-headline" data-testid="overview-headline">
    <div className="ov-section-head compact"><div><div className="ov-kicker">RESULT SINCE START</div><h2>Profit against holding {symbol}</h2></div><span className="ov-next-eval">Since {dateOnly(headline.start_at ?? null)} · {headline.days ?? "?"} days · paper</span></div>
    <div className="ov-headline-grid">
      <div><small>PAPER ACCOUNT</small><strong className={profit.tone}>{profit.text}</strong><em>{percentage(headline.return_pct ?? null)} on {money(headline.start_equity ?? null)}{funding ? ` · ${signedMoney(headline.net_funding).text} paid in or out` : ""}</em></div>
      <div><small>SAME MONEY IN {symbol}</small><strong className={held.tone}>{benchmark ? held.text : "Unknown"}</strong><em>{benchmark ? `${percentage(benchmark.return_pct ?? null)} · ${benchmark.includes_dividends ? "dividends included" : "price only"}` : headline.benchmark?.reason || "No index prices"}</em></div>
      <div><small>DIFFERENCE</small><strong className={gap.tone}>{gap.text}</strong><em>{verdict ?? "No comparison"}{headline.versus_benchmark ? ` · ${percentage(headline.versus_benchmark.return_pct_points).replace("%", " pts")}` : ""}{unpaid ? ` · counts ${money(unpaid.amount)} of unpaid dividends` : ""}</em></div>
    </div>
    <p className="ov-headline-basis">{headline.basis}{benchmark?.basis ? ` ${benchmark.basis}` : ""}{unpaid ? ` ${unpaid.note} (${unpaid.symbols.join(", ")}).` : ""}{headline.invested?.note ? ` ${headline.invested.note}` : ""}</p>
  </section>;
}

function EquityPanel({ overview }: { overview: PaperOverview }) {
  const points = overview.equity_curve.flatMap(point => {
    const equity = decimal(point.equity);
    return point.observed_at && equity !== null ? [{ date: point.observed_at, equity }] : [];
  });
  const latest = points.length ? dateTime(points[points.length - 1].date) : null;
  const caution = overview.account.status !== "reconciled" || overview.account.stale;
  return <section className="ov-equity">
    <div className="ov-section-head compact"><div><div className="ov-kicker">BROKER EQUITY SNAPSHOTS</div><h2>Account equity</h2></div><span className="ov-next-eval">USD · Paper account{latest ? ` · latest ${latest}` : ""}</span></div>
    {caution && points.length > 0 && <p className="ov-account-warning">Account status: {overview.account.status}. Showing last known broker snapshots; values may have changed.</p>}
    {points.length ? <div className="ov-equity-chart"><EquityChart data={points} /></div> : <div className="ov-empty"><div className="ov-empty-mark"><ChartNoAxesCombined size={22} /></div><div><strong>No equity history yet</strong><p>Broker equity snapshots will appear here once recorded.</p></div></div>}
  </section>;
}

const DECISION_VERDICT: Record<DecisionSummary["verdict"], string> = {
  better: "Better than chance alone would explain",
  worse: "Worse than chance alone would explain",
  no_difference: "No difference beyond chance",
  too_few: "Too few to judge",
  none: "Nothing to compare",
};

function decisionText(summary: DecisionSummary, unit: string, minimum: number): string {
  if (!summary.count) return `no ${unit}`;
  const range = summary.low_pct !== null && summary.high_pct !== null
    ? `, likely range ${percentage(summary.low_pct)} to ${percentage(summary.high_pct)}` : "";
  const verdict = summary.verdict === "too_few"
    ? `Too few to judge (needs ${minimum})` : DECISION_VERDICT[summary.verdict];
  return `${percentage(summary.mean_pct)} a trade over ${summary.count} ${unit}${range} · ${verdict}`;
}

/** Fairer comparisons than the single-stock baseline. Diagnostic only: no rule reads these. */
export function DecisionLines({ decisions }: { decisions?: DecisionDiagnostic | null }) {
  if (!decisions) return null;
  if (decisions.status !== "ok" || !decisions.vs_market || !decisions.differing) {
    return <p>Fairer comparison unavailable · {decisions.reason ?? "No stored predictions"}</p>;
  }
  const minimum = decisions.minimum_pairs_for_verdict ?? 30;
  const { vs_market, differing, timing } = decisions;
  return <>
    <p>Candidate pick against the average of all {decisions.universe_size} stocks that day · {decisionText(vs_market, "trades", minimum)}</p>
    <p>Days the candidate and the baseline picked different stocks · {decisionText(differing, "days", minimum)}
      {differing.same_pick > 0 && ` · Same stock on ${differing.same_pick} more days (not counted)`}</p>
    {timing && timing.trade_day_market_pct !== null && <p>All stocks averaged {percentage(timing.trade_day_market_pct)} on the days it traded and {percentage(timing.any_day_market_pct)} on any day</p>}
    <p className="text-muted-foreground">Diagnostic only. No admission or promotion rule reads these figures.</p>
  </>;
}

const SEQUENTIAL_VERDICT: Record<NonNullable<DecisionEvidence["sequential"]>["verdict"], string> = {
  adds_value: "The picks add value beyond what chance would explain",
  loses_value: "The picks lose value beyond what chance would explain",
  undecided: "Not decided yet",
  collecting: "Too few trades to judge",
  none: "No trades yet",
};
const SIGNAL_VERDICT = { too_few: "too few trades to judge", high_better: "high readings did better", low_better: "low readings did better", no_difference: "no difference beyond chance" };

/** Every trained model's untouched-period trades, each day counted once. Diagnostic only. */
export function EvidenceLines({ evidence }: { evidence?: DecisionEvidence | null }) {
  if (!evidence) return null;
  const { sequential, attribution } = evidence;
  if (evidence.status !== "ok" || !sequential || !attribution) {
    return <p>Evidence across models unavailable · {evidence.reason ?? "No stored predictions"}</p>;
  }
  const groups = (rows?: { group: string; trades: number; excess_pct: number | null }[]) =>
    (rows ?? []).map(row => `${row.group} ${percentage(row.excess_pct)} (${row.trades})`).join(" · ");
  const symbols = (rows?: { symbol: string; trades: number; total_net_pct: number }[]) =>
    (rows ?? []).map(row => `${row.symbol} ${percentage(row.total_net_pct)} (${row.trades})`).join(" · ");
  const { split, losses, signals } = attribution;
  // Trades whose results run in streaks carry less information than their number suggests.
  const independent = Math.floor(sequential.effective_count ?? sequential.count);
  return <>
    <p><b>{SEQUENTIAL_VERDICT[sequential.verdict]}</b>
      {sequential.verdict === "collecting" && ` (${independent} of ${sequential.minimum_trades})`}
      {sequential.count > 0 && ` · Pick against the average of all stocks ${percentage(sequential.mean_pct)} a trade over ${sequential.count} trades from ${evidence.models} models`}
      {sequential.low_pct !== null && sequential.high_pct !== null && `, range ${percentage(sequential.low_pct)} to ${percentage(sequential.high_pct)}`}</p>
    {sequential.count > 0 && <p>Each day is counted once, from the first model that held it out, {evidence.from} to {evidence.through}. The range stays valid however often it is read.
      {independent < sequential.count && ` · Results ran in streaks, so the ${sequential.count} trades count as about ${independent} independent ones`}
      {sequential.models_with_trades > 0 && ` · ${sequential.models_ahead} of ${sequential.models_with_trades} models ahead of the average`}
      {sequential.second_half_pct !== null && ` · Earlier half ${percentage(sequential.first_half_pct)}, later half ${percentage(sequential.second_half_pct)}`}</p>}
    {split && <p>Where the result came from · Average trade {percentage(split.net_pct)} = all stocks {percentage(split.market_pct)} + stock choice {percentage(split.selection_pct)}
      {split.any_day_market_pct !== null && ` · All stocks on any day ${percentage(split.any_day_market_pct)}`}</p>}
    {!!attribution.confidence?.length && <p>Stock choice by the model's confidence · {groups(attribution.confidence)}</p>}
    {!!attribution.market_days?.length && <p>Stock choice by market direction · {groups(attribution.market_days)}</p>}
    {losses && losses.trades > 0 && <p>{losses.trades} losing trades · All stocks also fell on {losses.universe_also_fell} · The pick trailed the average on {losses.pick_trailed_universe}</p>}
    {!!attribution.best_symbols?.length && <p>Largest gains · {symbols(attribution.best_symbols)}{!!attribution.worst_symbols?.length && ` · Largest losses · ${symbols(attribution.worst_symbols)}`}</p>}
    {!!signals?.length && <p>Signals, high against low readings · {signals.slice(0, 3).map(row => `${row.signal.replaceAll("_", " ")} ${percentage(row.gap_pct)} (${SIGNAL_VERDICT[row.verdict]})`).join(" · ")}</p>}
    <p className="text-muted-foreground">Diagnostic only. No admission or promotion rule reads these figures.</p>
  </>;
}

function LearningPanel({ learning }: { learning: PaperOverview["learning"] }) {
  if (!learning) return null;
  const { comparison, ledger, trained_days_ago, bound_days_old } = learning;
  const age = (days: number) => days === 0 ? "today" : days === 1 ? "yesterday" : `${days} days ago`;
  return <section className="ov-headline ov-learning" aria-label="Model learning">
    <h2>Model learning</h2>
    <p>{trained_days_ago === null ? "No successful training" : `Last trained ${age(trained_days_ago)} · Data cutoff ${learning.cutoff ?? "unknown"}`}
      {" · "}{bound_days_old === null ? "No model bound to paper trading" : `Bound model created ${age(bound_days_old)}`}</p>
    <p className="mt-2"><b>Scheduled run · {learning.status.replaceAll("_", " ")}</b>
      {learning.stage && ` · ${learning.stage}`}{learning.attempt && ` · ${dateTime(learning.attempt)}`}
      {learning.research_only && " · Research only"}</p>
    {learning.reason && <p>{learning.reason}</p>}
    {!ledger.verified && <p className="mt-2 text-amber-800">
      {ledger.paper_eligible ? "Models can qualify for paper trading under the paper commission policy. Profit is still judged on modeled costs and slippage."
        : ledger.research_ready ? "Accounting or costs unverified. Research uses modeled costs." : "Waiting for a recent, clean reconciliation."}
      {ledger.missing_fees !== null && (ledger.broker_reports_fill_fees === false
        ? ` Fills without a broker-reported fee: ${ledger.missing_fees}. The paper broker reports no per-fill fee, so this count covers every fill and cannot fall.`
        : ` Fills with unknown fees: ${ledger.missing_fees}.`)}</p>}
    {comparison && <details className="mt-3">
      <summary className="cursor-pointer font-medium">Last evaluation · {comparison.from} to {comparison.through}</summary>
      <p>Average modeled return per trade · Candidate {percentage(comparison.model_mean_pct)} ({comparison.model_trades}) · Baseline {percentage(comparison.baseline_mean_pct)} ({comparison.baseline_trades})</p>
      <p>Same candidate trades at twice the modeled fees and slippage · {percentage(comparison.stress_mean_pct)}</p>
      <p>Same symbols and period · {comparison.paper.closed} closed paper trades · Average gross {percentage(comparison.paper.mean_gross_pct)} · Average net {percentage(comparison.paper.mean_net_pct)}</p>
      <p>Execution rules differ. These averages alone cannot establish a winner.</p>
      <DecisionLines decisions={comparison.decisions} />
      {comparison.market && <p>{comparison.market.symbol} · 63-session return {percentage(comparison.market.recent_return_pct)} · Daily volatility {comparison.market.recent_daily_vol_pct.toFixed(2)}% vs {comparison.market.prior_daily_vol_pct.toFixed(2)}% earlier</p>}
    </details>}
    {learning.evidence && <details className="mt-3">
      <summary className="cursor-pointer font-medium">Evidence across all trained models</summary>
      <EvidenceLines evidence={learning.evidence} />
    </details>}
  </section>;
}

function names(symbols: string[]): string {
  return [...new Set(symbols)].join(", ");
}

export function DayPanel({ day }: { day?: OverviewDay | null }) {
  if (!day) return null;
  const { orders, trades, buys } = day;
  const when = day.is_today ? "Today" : `Last session, ${dateOnly(`${day.session}T12:00:00Z`)}`;
  const placed = orders.buy + orders.sell;
  const change = day.account ? signedMoney(String(day.account.change)) : null;
  return <section className="ov-headline" aria-label="The day so far">
    <div className="ov-section-head compact"><h2>{when}</h2><Link href="/portfolio/ledger" className="text-link">Orders and fills</Link></div>
    <div className="px-4 py-3 text-sm">
      {day.account && <p className="mb-2">Whole account <strong className={change?.tone}>{change?.text}</strong> since {dateTime(day.account.from)}{day.account.unpaid_dividends ? `, and ${money(String(day.account.unpaid_dividends))} of dividends the paper broker did not pay` : ""}</p>}
      <p>{placed === 0 ? "No orders" : `${orders.buy} buy and ${orders.sell} sell order${placed === 1 ? "" : "s"}`}{orders.not_filled ? ` (${orders.not_filled} cancelled or refused)` : ""} · {trades.length} filled · {buys.skipped} BUY signal{buys.skipped === 1 ? "" : "s"} not taken</p>
      {trades.length > 0 && <ul className="mt-2 divide-y divide-slate-100" aria-label="Trades of the session">
        {trades.map((trade, index) => <li className="py-2 break-words" key={`${trade.symbol}-${trade.at}-${index}`}>
          <strong>{trade.side === "buy" ? "Bought" : "Sold"} {quantity(trade.quantity)} {trade.symbol}</strong> at {money(trade.price)} · {trade.strategy || "Unattributed"}{trade.exit === "stop_loss" ? " · stop" : trade.exit === "take_profit" ? " · target" : ""} · {timeOnly(trade.at)}
        </li>)}
      </ul>}
      {buys.skipped_by_reason.length > 0 && <>
        <p className="mt-3 text-slate-600">BUY signals not taken, by the reason that decided it</p>
        <ul className="mt-1 divide-y divide-slate-100" aria-label="BUY signals not taken">
          {buys.skipped_by_reason.map(row => <li className="py-2 break-words" key={row.code}><strong>{row.symbols.length}</strong> · {row.label} · {names(row.symbols)}</li>)}
        </ul>
      </>}
      {(buys.already_held.length > 0 || buys.research_only > 0) && <p className="mt-2 text-slate-600">
        Not counted as missed: {[
          buys.already_held.length ? `${buys.already_held.length} already held (${names(buys.already_held)})` : "",
          buys.research_only ? `${buys.research_only} from research-only strategies` : "",
        ].filter(Boolean).join(" · ")}
      </p>}
    </div>
  </section>;
}

function DecisionPanel({ overview }: { overview: PaperOverview }) {
  const evidence = overview.decisions;
  if (!evidence) return null;
  const submitted = evidence.buys.filter(row => row.status === "submitted").length;
  const fill = overview.activity.find(row => row.kind === "buy" || row.kind === "sell");
  const reasons = [...new Set(evidence.blockers)];
  if (overview.session.state === "closed") reasons.unshift("Market closed for regular-session entries");
  if (overview.bot.reason && ["Stopped", "Paused", "Blocked", "Unknown", "Not initialized"].includes(overview.bot.state))
    reasons.unshift(overview.bot.reason);
  return <section className="ov-headline" aria-label="Paper decisions">
    <div className="ov-section-head compact">
      <h2>{reasons.length ? "What’s holding up entries" : "Paper decisions"}</h2>
      <Link href="/risk/recovery" className="text-link">Recovery details</Link>
    </div>
    <div className="px-4 py-3">
    {reasons.length > 0 && <ul className="list-disc pl-5 text-sm text-amber-900">
      {[...new Set(reasons)].map(reason => <li key={reason}>{reason}</li>)}
    </ul>}
    {fill && <p className="my-2 text-sm">Latest fill in recent activity · {fill.kind.toUpperCase()} {fill.symbol} · {fill.strategy || "Unattributed"} · {dateTime(fill.at)}</p>}
    {evidence.buys.length ? <div className="mt-2 text-sm">
      <p className="text-slate-600">Last change to BUY decisions · {dateTime(evidence.changed_at)} · {submitted} of {evidence.buys.length} submitted</p>
      <ul className="mt-2 max-h-56 overflow-y-auto divide-y divide-slate-100" aria-label="Buy decisions" tabIndex={0}>
        {evidence.buys.map((row, i) => <li className="py-2 break-words" key={i}>
          <strong>{row.symbol}</strong> · {row.strategy || "Strategy unknown"} · {row.status}
          {row.reason ? ` — ${row.reason}` : row.status === "submitted" ? " — see Activity for fills" : " — no reason recorded"}
        </li>)}
      </ul>
    </div> : <p className="mt-2 text-sm text-slate-600">No change to BUY decisions recorded today.</p>}
    </div>
  </section>;
}

export function PaperOverviewPanel() {
  const { data, error, isPending, refetch, isFetching } = useQuery({
    queryKey: ["paper-overview"],
    queryFn: getPaperOverview,
    refetchInterval: 30_000,
    retry: 1,
  });
  if (isPending && !data) return <section className="ov-state-message" aria-live="polite"><h2>Loading paper overview</h2><p>Retrieving the latest account and strategy snapshot.</p></section>;
  if (error && !data) return <section className="ov-state-message is-error" role="alert"><h2>Paper overview unavailable</h2><p>{getErrorMessage(error, "The paper overview could not be loaded.")}</p><button type="button" onClick={() => void refetch()} disabled={isFetching}>Retry</button></section>;
  if (!data) return <section className="ov-state-message"><h2>No overview data</h2><p>The service returned no paper overview.</p></section>;
  return <>
    <div className="ov-heading"><div><div className="eyebrow">FROZEN STOCK / PAPER BOOK</div><h1>Overview</h1><p>Holdings, ownership and today’s operating state in one view.</p></div><div className="ov-heading-actions"><span className="ov-authority">READ ONLY</span><button className="icon-button refresh-button" aria-label="Refresh overview" title="Refresh overview" disabled={isFetching} onClick={() => void refetch()}><RefreshCw size={18} className={isFetching ? "animate-spin" : ""} /></button></div></div>
    {error && <div className="ov-refresh-warning" role="status">The latest refresh failed. Showing the last successfully loaded snapshot. <button type="button" onClick={() => void refetch()}>Retry</button></div>}
    <StatusStrip overview={data} />
    <DayPanel day={data.day} />
    <DecisionPanel overview={data} />
    <HeadlinePanel overview={data} />
    <LearningPanel learning={data.learning} />
    <PositionsPanel overview={data} />
    <EquityPanel overview={data} />
    <div className="ov-lower-grid">
      <StrategiesPanel overview={data} />
      <aside className="ov-side-column"><AccountPanel overview={data} /><ActivityPanel overview={data} /></aside>
    </div>
    <nav className="ov-related-links" aria-label="Related workspace pages"><Link href="/portfolio">Portfolio</Link><Link href="/research/library"><BookOpen size={14} />Research library</Link><Link href="/risk/recovery"><ShieldCheck size={14} />Recovery</Link><Link href="/activity/notifications"><Bell size={14} />Notifications</Link><Link href="/activity"><Activity size={14} />Activity</Link><Link href="/portfolio/ledger"><ChartNoAxesCombined size={14} />Ledger</Link></nav>
  </>;
}

