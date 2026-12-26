import { useQuery } from "@tanstack/react-query";
import { History } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

type Outlook = { sessions: number; separate_episodes: number; mean: number | null; median: number | null; low: number | null;
  high: number | null; worst: number | null; up_share: number | null };
export type MarketSimilarity = {
  status: string; reason?: string; scope: string; limits: string; features?: Record<string, string>; methods?: Record<string, string>;
  today: null | {
    session: string; numbers: Record<string, number | null>; against_own_history: Record<string, number | null>;
    stands_out: { name: string; what: string; scaled: number | null }[]; outlook: Record<string, Record<string, Outlook>>;
  };
  validation: { method: string; label: string; horizon: number; forecasts: number; skill: number | null; t: number | null; verdict: string;
    below_low_estimate_share?: number | null; plain_below_low_estimate_share?: number | null }[];
  episodes: { session: string; distance: number | null; after: Record<string, number | null>; worst_on_the_way: number | null }[];
  sectors_after?: Record<string, number | null>;
  strategies?: { episodes_with_signals: number; rows: { name: string; buys: number; mean: number | null }[] };
  numbers_left_out?: string[];
  history?: { first: string; last: string; described_sessions: number; stored_first: string };
};

async function loadSimilarity(): Promise<MarketSimilarity> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/market-similarity`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Market similarity unavailable (${response.status})`);
  return readJson(response);
}

const pct = (value: number | null | undefined, digits = 2) =>
  value === null || value === undefined ? "n/a" : `${value > 0 ? "+" : ""}${(value * 100).toFixed(digits)}%`;
const share = (value: number | null | undefined) => value === null || value === undefined ? "n/a" : `${Math.round(value * 100)}%`;
const plain = (value: number | null | undefined, digits = 2) => value === null || value === undefined ? "n/a" : value.toFixed(digits);
const side = (scaled: number | null) => scaled === null ? "" : Math.abs(scaled) < 0.5 ? "about usual" : `${scaled > 0 ? "higher" : "lower"} than usual`;
const ROWS: [string, string][] = [["nearest", "Nearest sessions"], ["groups", "Same group"], ["grid", "Same trend and volatility"], ["all", "Every earlier session"]];

export function MarketSimilarityView({ report }: { report: MarketSimilarity }) {
  if (report.status !== "ok" || !report.today) {
    return <div className="short-monitor space-y-8"><section>
      <div className="section-heading"><h2><History size={17} className="mr-2 inline" />Similar past markets</h2></div>
      <p role="status">{report.status === "not enough history" ? "Not enough stored price history to compare sessions yet." : report.reason ?? "The comparison is unavailable."}</p>
      <p className="section-meta">{report.scope}</p></section></div>;
  }
  const { today, validation } = report;
  const better = validation.filter(row => row.verdict === "better than the plain average");
  const horizons = Object.keys(today.outlook);
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><History size={17} className="mr-2 inline" />Similar past markets</h2>
        <span className="section-meta">{today.session} · {report.history?.described_sessions} earlier sessions from {report.history?.first} · feeds no decision</span></div>
      <p><b>{better.length === 0
        ? "Comparable past sessions have not predicted what came next better than the plain average of all sessions."
        : `${better.map(row => `${row.label} over ${row.horizon} sessions`).join(" and ")} did better than the plain average in the walk-forward check.`}</b>
        {" "}{better.length === 0 ? "Read what follows as a description of the past, not a forecast." : "This is one check on a short history, not proof."}</p>
      <p>What stands out today: {today.stands_out.map(item => `${item.what} is ${side(item.scaled)}`).join("; ")}.</p>
      <p className="section-meta">{report.scope}</p>
      <p className="section-meta">{report.limits}</p>
      {(report.numbers_left_out?.length ?? 0) > 0 && <p className="section-meta">Left out for lack of stored data: {report.numbers_left_out!.map(name => report.features?.[name] ?? name).join("; ")}.</p>}
    </section>

    {horizons.map(horizon => <section key={horizon}>
      <div className="section-heading"><h2>SPY over the next {horizon} sessions, after comparable sessions</h2>
        <span className="section-meta">separate episodes are at least 20 sessions apart</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Compared with</th><th>Sessions</th><th>Separate episodes</th><th>Typical</th><th>Usual range</th><th>Worst</th><th>Rose</th></tr></thead>
        <tbody>{ROWS.filter(([key]) => today.outlook[horizon][key]).map(([key, label]) => {
          const row = today.outlook[horizon][key];
          return <tr key={key}><th scope="row">{label}</th><td>{row.sessions}</td><td>{row.separate_episodes}</td><td>{pct(row.median)}</td>
            <td>{pct(row.low)} to {pct(row.high)}</td><td>{pct(row.worst)}</td><td>{share(row.up_share)}</td></tr>;
        })}</tbody></table></div>
    </section>)}

    <section>
      <div className="section-heading"><h2>Does it forecast?</h2>
        <span className="section-meta">each method against the plain average of earlier sessions, walking forward · above 0 is better</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Method</th><th>Horizon</th><th>Forecasts</th><th>Gain over the plain average</th><th>Strength of evidence (t)</th><th>Reading</th></tr></thead>
        <tbody>{validation.map(row => <tr key={row.method + row.horizon}>
          <th scope="row">{row.label}</th><td>{row.horizon} sessions</td><td>{row.forecasts}</td>
          <td>{row.skill === null ? "n/a" : `${row.skill > 0 ? "+" : ""}${Math.round(row.skill * 100)}%`}</td><td>{plain(row.t)}</td><td>{row.verdict}</td>
        </tr>)}</tbody></table></div>
      {validation.filter(row => row.below_low_estimate_share != null).map(row => <p className="section-meta" key={row.horizon}>
        Downside over {row.horizon} sessions: the result fell below the nearest sessions' low estimate {share(row.below_low_estimate_share)} of the time
        (10% would be right; the plain average's low estimate was passed {share(row.plain_below_low_estimate_share)} of the time).</p>)}
    </section>

    {report.episodes.length > 0 && <section>
      <div className="section-heading"><h2>The closest separate episodes</h2><span className="section-meta">closest first · a smaller distance is more alike</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Session</th><th>Distance</th>{Object.keys(report.episodes[0].after).map(h => <th key={h}>SPY after {h}</th>)}<th>Worst on the way</th></tr></thead>
        <tbody>{report.episodes.map(row => <tr key={row.session}><th scope="row">{row.session}</th><td>{plain(row.distance)}</td>
          {Object.entries(row.after).map(([h, value]) => <td key={h}>{pct(value)}</td>)}<td>{pct(row.worst_on_the_way)}</td></tr>)}</tbody></table></div>
    </section>}

    {report.sectors_after && Object.keys(report.sectors_after).length > 0 && <section>
      <div className="section-heading"><h2>Sectors after those episodes</h2><span className="section-meta">against SPY over the same 20 sessions</span></div>
      <p>{Object.entries(report.sectors_after).map(([name, value]) => `${name} ${pct(value)}`).join(" · ")}</p>
    </section>}

    <section>
      <div className="section-heading"><h2>The strategies in those episodes</h2><span className="section-meta">BUYs recorded on those sessions · five sessions on, close to close</span></div>
      {report.strategies && report.strategies.rows.length > 0
        ? <div className="short-monitor-table"><table><thead><tr><th>Strategy</th><th>BUYs</th><th>Average after 5 sessions</th></tr></thead>
          <tbody>{report.strategies.rows.map(row => <tr key={row.name}><th scope="row">{row.name}</th><td>{row.buys}</td><td>{pct(row.mean)}</td></tr>)}</tbody></table></div>
        : <p className="section-meta">No strategy signal was being recorded on any of those sessions: they are older than the signal record.</p>}
    </section>
  </div>;
}

export function MarketSimilarityPanel() {
  const query = useQuery({ queryKey: ["market-similarity"], queryFn: loadSimilarity, refetchInterval: 3_600_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Market similarity unavailable")}</p>;
  if (!query.data) return <p role="status">Looking for similar past sessions...</p>;
  return <MarketSimilarityView report={query.data} />;
}
