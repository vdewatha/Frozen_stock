import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Network } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

type Pair = {
  a: string; b: string; verdict: string; similarity: number | null; shared_stock_days: number; buy_overlap: number | null;
  a_buys_also_b: number | null; b_buys_also_a: number | null; same_day_entries: number | null; return_correlation: number | null;
  days_compared: number; drawdown_together: number | null; sector_similarity: number | null; shared_indicators: number | null;
};
export type Diversification = {
  status: string; reason?: string; scope: string; limits: string; hold_sessions?: number; round_trip_cost_bps?: number;
  window?: { first: string; last: string; sessions: number; scored_sessions: number };
  strategies: {
    name: string; type: string; status: string; recorded_stock_days: number; buy_stock_days: number; buy_days: number;
    scored_trades: number; mean_net_bps: number | null; market_correlation: number | null; market_beta: number | null;
    sectors: { sector: string; share: number | null }[]; indicators: string[]; compared: boolean;
  }[];
  pairs: Pair[];
  matrix: { names: string[]; similarity: (number | null)[][] } | null;
  clusters: { members: string[]; size: number }[];
  independent?: { strategies_compared: number; strategies_recorded: number; groups: number; effective: number | null;
    effective_low: number | null; effective_high: number | null };
  duplicates?: Pair[]; complements?: Pair[];
  contributions?: { name: string; verdict: string; first_half_bps_a_day: number | null; second_half_bps_a_day: number | null;
    t: number | null; return_per_risk_change: number | null }[];
};

const WINDOWS = [60, 120, 250];

async function loadDiversification(days: number): Promise<Diversification> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/strategy-diversification?days=${days}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Strategy independence audit unavailable (${response.status})`);
  return readJson(response);
}

const share = (value: number | null | undefined) => value === null || value === undefined ? "n/a" : `${Math.round(value * 100)}%`;
const number = (value: number | null | undefined, digits = 2) => value === null || value === undefined ? "n/a" : value.toFixed(digits);
const signed = (value: number | null | undefined, digits = 1) =>
  value === null || value === undefined ? "n/a" : `${value > 0 ? "+" : ""}${value.toFixed(digits)}`;
const VERDICT: Record<string, string> = {
  duplicates: "Duplicates", complementary: "Complementary", related: "Related", "not enough shared history": "Too little shared history",
};

function PairDetail({ pair }: { pair: Pair }) {
  return <div className="short-monitor-table"><table>
    <caption className="text-left">{pair.a} and {pair.b}: <b>{VERDICT[pair.verdict] ?? pair.verdict}</b></caption>
    <tbody>
      <tr><th scope="row">BUYs on the same stock and day</th><td>{share(pair.buy_overlap)}<small className="block">{share(pair.a_buys_also_b)} of {pair.a}'s · {share(pair.b_buys_also_a)} of {pair.b}'s</small></td></tr>
      <tr><th scope="row">Days both entered something</th><td>{share(pair.same_day_entries)}</td></tr>
      <tr><th scope="row">Daily results moving together</th><td>{number(pair.return_correlation)}<small className="block">over {pair.days_compared} days both were recorded</small></td></tr>
      <tr><th scope="row">Losing stretches at the same time</th><td>{number(pair.drawdown_together)}</td></tr>
      <tr><th scope="row">Same sectors</th><td>{share(pair.sector_similarity)}</td></tr>
      <tr><th scope="row">Same indicators</th><td>{share(pair.shared_indicators)}</td></tr>
    </tbody></table></div>;
}

export function StrategyDiversificationView({ report, selected, onSelect }: {
  report: Diversification; selected?: [string, string] | null; onSelect?: (pair: [string, string]) => void;
}) {
  if (report.status !== "ok" || !report.matrix || !report.independent || !report.window) {
    return <div className="short-monitor space-y-8"><section>
      <div className="section-heading"><h2><Network size={17} className="mr-2 inline" />Strategy independence</h2></div>
      <p role="status">{report.status === "no signals" ? "No signals recorded in the window yet."
        : report.status === "no strategies" ? "No strategies to compare." : report.reason ?? "The audit is unavailable."}</p>
      <p className="section-meta">{report.scope}</p></section></div>;
  }
  const { independent, matrix, window } = report;
  const find = (a: string, b: string) => report.pairs.find(p => (p.a === a && p.b === b) || (p.a === b && p.b === a));
  const chosen = selected ? find(selected[0], selected[1]) : report.pairs[0];
  const range = independent.effective_low !== null && independent.effective_high !== null
    ? ` (likely ${number(independent.effective_low, 1)} to ${number(independent.effective_high, 1)})` : "";
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><Network size={17} className="mr-2 inline" />Strategy independence</h2>
        <span className="section-meta">{window.first} to {window.last} · {window.sessions} sessions · nothing here changes a strategy</span></div>
      <p><b>{independent.strategies_compared} {independent.strategies_compared === 1 ? "strategy behaves" : "strategies behave"} like {independent.effective === null ? "an unknown number of" : `about ${number(independent.effective, 1)}`} independent {independent.effective !== null && independent.effective < 1.5 ? "one" : "ones"}{range}.</b>
        {" "}They fall into {independent.groups} {independent.groups === 1 ? "group" : "groups"} by what they actually did.
        {independent.strategies_recorded > independent.strategies_compared && ` ${independent.strategies_recorded - independent.strategies_compared} more fired too rarely to compare.`}</p>
      <p className="section-meta">{report.scope}</p>
      <p className="section-meta">{report.limits}</p>
    </section>

    <section>
      <div className="section-heading"><h2>Groups</h2><span className="section-meta">strategies in one group largely duplicate each other</span></div>
      <ol>{report.clusters.map(cluster => <li key={cluster.members.join("|")}>{cluster.members.join(" · ")}
        {cluster.size === 1 && <small> (on its own)</small>}</li>)}</ol>
    </section>

    <section>
      <div className="section-heading"><h2>Similarity</h2><span className="section-meta">0 = unrelated, 1 = the same · select a cell for the detail</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th />{matrix.names.map((name, index) => <th key={name} title={name}>{index + 1}</th>)}</tr></thead>
        <tbody>{matrix.names.map((row, i) => <tr key={row}>
          <th scope="row">{i + 1}. {row}</th>
          {matrix.names.map((column, j) => {
            const value = matrix.similarity[i][j];
            const active = !!chosen && ((chosen.a === row && chosen.b === column) || (chosen.a === column && chosen.b === row));
            return <td key={column} style={{ background: value === null || i === j ? undefined : `rgba(220, 120, 40, ${Math.min(1, value) * 0.6})`, outline: active ? "2px solid currentColor" : undefined }}>
              {i === j ? "" : <button type="button" aria-label={`${row} and ${column}`} aria-pressed={active}
                onClick={() => onSelect?.([row, column])}>{number(value)}</button>}</td>;
          })}</tr>)}</tbody></table></div>
      {chosen && <PairDetail pair={chosen} />}
    </section>

    {(report.duplicates?.length ?? 0) > 0 && <section>
      <div className="section-heading"><h2>Duplicates</h2><span className="section-meta">consistently doing the same thing</span></div>
      <ul>{report.duplicates!.map(pair => <li key={pair.a + pair.b}>{pair.a} and {pair.b}: {share(pair.buy_overlap)} of BUYs shared, results moving together {number(pair.return_correlation)}.</li>)}</ul>
    </section>}
    {(report.complements?.length ?? 0) > 0 && <section>
      <div className="section-heading"><h2>Complementary</h2><span className="section-meta">rarely together and results unrelated</span></div>
      <ul>{report.complements!.map(pair => <li key={pair.a + pair.b}>{pair.a} and {pair.b}: {share(pair.buy_overlap)} of BUYs shared, results moving together {number(pair.return_correlation)}.</li>)}</ul>
    </section>}

    <section>
      <div className="section-heading"><h2>Each strategy</h2>
        <span className="section-meta">one common trade for all: next open to the close {report.hold_sessions} sessions on, after {report.round_trip_cost_bps} bps</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Strategy</th><th>BUY stock-days</th><th>Average result</th><th>Moves with the market</th><th>Main sectors</th><th>Indicators</th></tr></thead>
        <tbody>{report.strategies.map(row => <tr key={row.name}>
          <th scope="row">{row.name}<small className="block font-normal">{row.status}{row.compared ? "" : " · too few BUYs to compare"}</small></th>
          <td>{row.buy_stock_days}<small className="block">on {row.buy_days} days</small></td>
          <td>{row.mean_net_bps === null ? "n/a" : `${signed(row.mean_net_bps)} bps`}<small className="block">{row.scored_trades} scored</small></td>
          <td>{number(row.market_correlation)}<small className="block">{row.market_beta === null ? "" : `${number(row.market_beta)} of each market move`}</small></td>
          <td>{row.sectors.map(s => `${s.sector} ${share(s.share)}`).join(" · ") || "n/a"}</td>
          <td>{row.indicators.slice(0, 6).join(", ") || "n/a"}</td>
        </tr>)}</tbody></table></div>
    </section>

    {(report.contributions?.length ?? 0) > 0 && <section>
      <div className="section-heading"><h2>What each adds to the rest</h2>
        <span className="section-meta">equal mix of all compared strategies, with and without each · earlier half, then later half</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Strategy</th><th>Reading</th><th>Earlier half</th><th>Later half</th><th>Strength of evidence (t)</th></tr></thead>
        <tbody>{report.contributions!.map(row => <tr key={row.name}>
          <th scope="row">{row.name}</th><td>{row.verdict}</td>
          <td>{signed(row.first_half_bps_a_day, 2)} bps a day</td><td>{signed(row.second_half_bps_a_day, 2)} bps a day</td><td>{number(row.t)}</td>
        </tr>)}</tbody></table></div>
    </section>}
  </div>;
}

export function StrategyDiversificationPanel() {
  const [days, setDays] = useState(120);
  const [selected, setSelected] = useState<[string, string] | null>(null);
  const query = useQuery({ queryKey: ["strategy-diversification", days], queryFn: () => loadDiversification(days), refetchInterval: 1_800_000, retry: 1 });
  return <div className="space-y-4">
    <div role="group" aria-label="Window">{WINDOWS.map(option => <button key={option} type="button" aria-pressed={days === option}
      className={days === option ? "font-bold underline mr-3" : "mr-3"} onClick={() => { setDays(option); setSelected(null); }}>{option} sessions</button>)}</div>
    {query.error ? <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Strategy independence audit unavailable")}</p>
      : !query.data ? <p role="status">Comparing the strategies...</p>
      : <StrategyDiversificationView report={query.data} selected={selected} onSelect={setSelected} />}
  </div>;
}
