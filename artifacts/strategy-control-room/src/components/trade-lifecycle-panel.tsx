import { useQuery } from "@tanstack/react-query";
import { Route } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

type Summary = {
  name?: string; positions: number; with_a_path: number; mean_result: number | null; mean_best: number | null; mean_worst: number | null;
  median_sessions_to_best: number | null; median_sessions_to_worst: number | null; median_kept_share: number | null;
  mean_given_back: number | null; mean_under_water_share: number | null; mean_sessions_held: number | null;
  losers_that_were_up_1pct: number; mean_against_spy: number | null; dollars: number | null; dollars_against_spy: number | null;
  mean_after_exit_5: number | null; rose_after_exit_5_share: number | null;
};
type Rule = { return: number; sessions: number; how: string } | null;
export type TradeLifecycle = {
  status: string; reason?: string; scope: string; limits: string; ceiling_note: string; window_sessions?: number;
  counts?: { closed: number; open: number; without_bars: number };
  closed?: Summary; open?: Summary;
  policies: { id: string; label: string; positions: number; mean: number | null; actual_mean: number | null; difference: number | null;
    better_share: number | null; entry_days: number; t: number | null; win_rate: number | null }[];
  ceiling?: { positions: number; mean: number | null };
  by_strategy: Summary[]; by_exit: Summary[];
  positions: {
    lot_id: number; symbol: string; strategy: string; status: string; entry_session: string; exit_session: string | null;
    exit_reason: string | null; why: string | null; ceiling?: number | null; policies: Record<string, Rule>;
    path: { sessions_held: number; result: number; best: number; worst: number; sessions_to_best: number; sessions_to_worst: number;
      kept_share: number | null; given_back: number; under_water_share: number; against_spy: number | null;
      after_exit?: Record<string, number | null> } | null;
  }[];
  positions_listed?: number; positions_total?: number;
};

async function loadLifecycle(): Promise<TradeLifecycle> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/trade-lifecycle`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Trade lifecycle review unavailable (${response.status})`);
  return readJson(response);
}

const pct = (value: number | null | undefined, digits = 2) =>
  value === null || value === undefined ? "n/a" : `${value > 0 ? "+" : ""}${(value * 100).toFixed(digits)}%`;
const share = (value: number | null | undefined) => value === null || value === undefined ? "n/a" : `${Math.round(value * 100)}%`;
const money = (value: number | null | undefined) =>
  value === null || value === undefined ? "n/a" : `${value < 0 ? "−" : "+"}$${Math.abs(value).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const plain = (value: number | null | undefined, digits = 1) => value === null || value === undefined ? "n/a" : value.toFixed(digits);

function Groups({ title, note, rows }: { title: string; note: string; rows: Summary[] }) {
  if (!rows.length) return null;
  return <section>
    <div className="section-heading"><h2>{title}</h2><span className="section-meta">{note}</span></div>
    <div className="short-monitor-table"><table>
      <thead><tr><th>{title === "By strategy" ? "Strategy" : "Exit"}</th><th>Positions</th><th>Result</th><th>Best / worst on the way</th>
        <th>Share of best gain kept</th><th>Time under water</th><th>Against SPY</th><th>5 sessions after exit</th></tr></thead>
      <tbody>{rows.map(row => <tr key={row.name}>
        <th scope="row">{row.name}</th><td>{row.positions}</td><td>{pct(row.mean_result)}</td>
        <td>{pct(row.mean_best)} / {pct(row.mean_worst)}</td><td>{share(row.median_kept_share)}</td>
        <td>{share(row.mean_under_water_share)}</td><td>{pct(row.mean_against_spy)}</td><td>{pct(row.mean_after_exit_5)}</td>
      </tr>)}</tbody></table></div>
  </section>;
}

export function TradeLifecycleView({ report }: { report: TradeLifecycle }) {
  if (report.status !== "ok" || !report.closed || !report.counts) {
    return <div className="short-monitor space-y-8"><section>
      <div className="section-heading"><h2><Route size={17} className="mr-2 inline" />After the entry</h2></div>
      <p role="status">{report.status === "no positions" ? "No paper position has been opened yet." : report.reason ?? "The review is unavailable."}</p>
      <p className="section-meta">{report.scope}</p></section></div>;
  }
  const { closed, counts } = report;
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><Route size={17} className="mr-2 inline" />After the entry</h2>
        <span className="section-meta">{counts.closed} closed · {counts.open} open · nothing here changes an exit</span></div>
      <p><b>Closed positions were up {pct(closed.mean_best)} at their best and ended at {pct(closed.mean_result)} on average.</b>
        {" "}{closed.median_kept_share === null ? "" : `The typical exit kept ${share(closed.median_kept_share)} of the best gain. `}
        {closed.losers_that_were_up_1pct} {closed.losers_that_were_up_1pct === 1 ? "loss was" : "losses were"} up 1% or more first.</p>
      <p>The best price came after a median of {plain(closed.median_sessions_to_best, 0)} sessions and the worst after {plain(closed.median_sessions_to_worst, 0)}.
        Positions closed below their entry price on {share(closed.mean_under_water_share)} of the days they were held.
        {closed.mean_after_exit_5 !== null && ` Five sessions after the exit the price was ${pct(closed.mean_after_exit_5)} from the exit price, higher in ${share(closed.rose_after_exit_5_share)} of cases.`}</p>
      <p>Against the same money in SPY over the same days: {pct(closed.mean_against_spy)} a position, {money(closed.dollars_against_spy)} in all (the positions made {money(closed.dollars)}).</p>
      {counts.without_bars > 0 && <p className="section-meta">{counts.without_bars} {counts.without_bars === 1 ? "position has" : "positions have"} no stored daily bars and could not be followed.</p>}
      <p className="section-meta">{report.scope}</p>
      <p className="section-meta">{report.limits}</p>
    </section>

    <section>
      <div className="section-heading"><h2>The same entries under other exits</h2>
        <span className="section-meta">rules fixed in advance · same positions as the real exit in each row · before costs</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Exit rule</th><th>Positions</th><th>Rule</th><th>Real exits</th><th>Difference</th><th>Better on</th><th>Strength of evidence (t)</th></tr></thead>
        <tbody>{report.policies.map(row => <tr key={row.id}>
          <th scope="row">{row.label}</th><td>{row.positions}<small className="block">{row.entry_days} entry days</small></td>
          <td>{pct(row.mean)}<small className="block">{row.win_rate === null ? "" : `${share(row.win_rate)} gained`}</small></td>
          <td>{pct(row.actual_mean)}</td><td>{pct(row.difference)}</td><td>{share(row.better_share)}</td><td>{plain(row.t, 2)}</td>
        </tr>)}</tbody></table></div>
      {report.ceiling && report.ceiling.mean !== null && <p className="section-meta">Ceiling, {report.ceiling.positions} positions: {pct(report.ceiling.mean)}. {report.ceiling_note}</p>}
    </section>

    <Groups title="By strategy" note="closed positions" rows={report.by_strategy} />
    <Groups title="By exit" note="why the position was closed" rows={report.by_exit} />

    {report.open && report.open.positions > 0 && <section>
      <div className="section-heading"><h2>Still open</h2><span className="section-meta">marked at the latest stored close</span></div>
      <p>{report.open.positions} open: {pct(report.open.mean_result)} on average so far, best {pct(report.open.mean_best)}, worst {pct(report.open.mean_worst)}, held {plain(report.open.mean_sessions_held, 0)} sessions.</p>
    </section>}

    <section>
      <div className="section-heading"><h2>Each position</h2>
        <span className="section-meta">{report.positions_listed} of {report.positions_total}, newest first</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Position</th><th>Held</th><th>Result</th><th>Best</th><th>Worst</th><th>Kept</th><th>Under water</th><th>Against SPY</th><th>After exit (1 / 5)</th></tr></thead>
        <tbody>{report.positions.map(row => <tr key={row.lot_id}>
          <th scope="row">{row.symbol}<small className="block font-normal">{row.strategy} · {row.entry_session}{row.status === "open" ? " · open" : ` · ${row.exit_reason ?? "closed"}`}</small></th>
          {row.path ? <>
            <td>{row.path.sessions_held}</td><td>{pct(row.path.result)}</td>
            <td>{pct(row.path.best)}<small className="block">session {row.path.sessions_to_best}</small></td>
            <td>{pct(row.path.worst)}<small className="block">session {row.path.sessions_to_worst}</small></td>
            <td>{share(row.path.kept_share)}</td><td>{share(row.path.under_water_share)}</td><td>{pct(row.path.against_spy)}</td>
            <td>{row.path.after_exit ? `${pct(row.path.after_exit["1"])} / ${pct(row.path.after_exit["5"])}` : "n/a"}</td>
          </> : <td colSpan={8}>{row.why}</td>}
        </tr>)}</tbody></table></div>
    </section>
  </div>;
}

export function TradeLifecyclePanel() {
  const query = useQuery({ queryKey: ["trade-lifecycle"], queryFn: loadLifecycle, refetchInterval: 1_800_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Trade lifecycle review unavailable")}</p>;
  if (!query.data) return <p role="status">Following each position...</p>;
  return <TradeLifecycleView report={query.data} />;
}
