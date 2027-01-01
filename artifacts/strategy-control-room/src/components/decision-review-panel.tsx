import { useQuery } from "@tanstack/react-query";
import { Scale } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

type Test = {
  sessions: number; effective_sessions: number; minimum_sessions: number; serial_correlation: number | null;
  mean_bps: number | null; low_bps: number | null; high_bps: number | null;
  verdict: "adds_value" | "loses_value" | "undecided" | "collecting" | "none";
};
export type DecisionReview = {
  status: "ok" | "waiting"; reason: string | null; scope: string; trades: number; replays_as_of?: string | null;
  replays_truncated?: number;
  window?: { sessions: number; first_session: string; last_session: string } | null;
  selection: {
    sessions_with_a_taken_trade: number; sessions_compared: number; first_session?: string | null; taken_mean_bps: number | null; withheld_mean_bps: number | null;
    sessions_taken_did_better: number; sessions_withheld_did_better: number; sessions_best_withheld_beat_taken: number;
    test: Test; answer: string;
    recent: { session: string; taken: number; withheld: number; taken_net_bps: number; withheld_mean_bps: number; difference_bps: number; best_withheld_bps: number }[];
  } | null;
  timing: {
    exits_followed_to_horizon: number; mean_move_after_exit_bps: number | null;
    by_exit_cause: { exit_cause: string; exits: number; mean_move_after_exit_bps: number; price_rose_after: number }[];
    paths_measured: number; losses_that_had_been_1pct_ahead: number; wins_that_had_been_1pct_behind: number;
    test: Test; answer: string;
  };
  filters: { gate: string; replays: number; mean_net_bps: number; blocked_winners: number; blocked_losers: number; test: Test; answer: string }[];
  signals: { strategy: string; trades: number | null; candidates: string[] }[];
};

async function loadDecisionReview(): Promise<DecisionReview> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/decision-review`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Decision review unavailable (${response.status})`);
  return readJson(response);
}

function label(value: string) { return value.replaceAll("_", " "); }
// Basis points to a signed percentage: -300 -> "-3.00%".
function pct(bps: number | null | undefined) {
  if (bps === null || bps === undefined) return "n/a";
  return `${bps > 0 ? "+" : ""}${(bps / 100).toFixed(2)}%`;
}
/** "12 sessions (worth about 8), range -1.20% to +0.40%". The range is omitted until there is one. */
function evidence(test: Test) {
  const worth = Math.floor(test.effective_sessions) < test.sessions ? ` (results ran in streaks: worth about ${Math.floor(test.effective_sessions)})` : "";
  const range = test.low_bps !== null && test.high_bps !== null ? `, range ${pct(test.low_bps)} to ${pct(test.high_bps)}` : "";
  return `${test.sessions} ${test.sessions === 1 ? "session" : "sessions"}${worth}${range}`;
}
function sentence(text: string) { return text.charAt(0).toUpperCase() + text.slice(1); }

export function DecisionReviewView({ report }: { report: DecisionReview }) {
  const { selection, timing } = report;
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><Scale size={17} className="mr-2 inline" />Were the decisions right?</h2>
        <span className="section-meta">{report.window ? `${report.window.first_session} to ${report.window.last_session}` : "waiting for the first evening replay"}
          {report.replays_as_of ? ` · replays through ${report.replays_as_of}` : ""} · {report.trades} closed trades</span></div>
      <p className="section-meta">{report.scope}</p>
      {report.status !== "ok" && <p>{report.reason}</p>}
    </section>

    {selection && <section>
      <div className="section-heading"><h2>Did we buy the right stock?</h2>
        <span className="section-meta">trades taken against the average of the buy signals passed over the same day, both replayed the same way</span></div>
      <p><b>{sentence(selection.answer)}.</b> {selection.sessions_compared > 0
        ? `Taken minus passed over: ${pct(selection.test.mean_bps)} a session over ${evidence(selection.test)}${selection.first_session ? `, counted since ${selection.first_session}` : ""}.`
        : "No session yet has a replay of both a trade taken and a signal passed over."}</p>
      <dl className="short-monitor-metrics">
        <div><dt>Trades taken</dt><dd>{pct(selection.taken_mean_bps)}<small>average of their replays</small></dd></div>
        <div><dt>Trades passed over</dt><dd>{pct(selection.withheld_mean_bps)}<small>average of their replays</small></dd></div>
        <div><dt>Sessions the taken trades did better</dt><dd>{selection.sessions_taken_did_better}<small>of {selection.sessions_compared} compared</small></dd></div>
        <div><dt>Sessions the passed-over did better</dt><dd>{selection.sessions_withheld_did_better}<small>on average, the fair comparison</small></dd></div>
        <div><dt>Best passed-over trade beat ours</dt><dd>{selection.sessions_best_withheld_beat_taken}<small>hindsight: one of several usually wins</small></dd></div>
      </dl>
      {selection.recent.length > 0 && <div className="short-monitor-table"><table>
        <thead><tr><th>Session</th><th>Taken</th><th>Passed over</th><th>Difference</th><th>Best passed over (hindsight)</th></tr></thead>
        <tbody>{selection.recent.slice(0, 15).map(day => <tr key={day.session}>
          <th scope="row">{day.session}</th>
          <td>{pct(day.taken_net_bps)}<small className="block">{day.taken} {day.taken === 1 ? "trade" : "trades"}</small></td>
          <td>{pct(day.withheld_mean_bps)}<small className="block">{day.withheld} replayed</small></td>
          <td>{pct(day.difference_bps)}</td><td>{pct(day.best_withheld_bps)}</td>
        </tr>)}</tbody></table></div>}
    </section>}

    <section>
      <div className="section-heading"><h2>Did we exit too early?</h2>
        <span className="section-meta">the price move from each exit to the trade's planned end date</span></div>
      <p><b>{sentence(timing.answer)}.</b> {timing.exits_followed_to_horizon > 0
        ? `After our exits the price moved ${pct(timing.mean_move_after_exit_bps)} on average over ${timing.exits_followed_to_horizon} exits, ${evidence(timing.test)}.`
        : "No exit has been followed to its planned end date yet."}</p>
      {timing.paths_measured > 0 && <p>While held, across {timing.paths_measured} trades: {timing.losses_that_had_been_1pct_ahead} losses had been at least 1% ahead · {timing.wins_that_had_been_1pct_behind} wins had been at least 1% behind.</p>}
      {timing.by_exit_cause.length > 0 && <div className="short-monitor-table"><table>
        <thead><tr><th>How the trade was closed</th><th>Exits</th><th>Price move afterwards</th><th>Price rose afterwards</th></tr></thead>
        <tbody>{timing.by_exit_cause.map(item => <tr key={item.exit_cause}>
          <th scope="row">{label(item.exit_cause)}</th><td>{item.exits}</td><td>{pct(item.mean_move_after_exit_bps)}</td>
          <td>{item.price_rose_after} of {item.exits}</td>
        </tr>)}</tbody></table></div>}
    </section>

    {report.status === "ok" && <section>
      <div className="section-heading"><h2>Did a filter prevent a loss or block a profit?</h2>
        <span className="section-meta">every buy signal a filter held back, replayed with costs · judged against other stocks bought the same day, or against cash when a filter stops the whole day</span></div>
      {report.filters.length ? <div className="short-monitor-table"><table>
        <thead><tr><th>Filter</th><th>Replayed</th><th>Average result</th><th>Would have won / lost</th><th>Reading</th></tr></thead>
        <tbody>{report.filters.map(item => <tr key={item.gate}>
          <th scope="row">{label(item.gate)}</th><td>{item.replays}</td><td>{pct(item.mean_net_bps)}</td>
          <td>{item.blocked_winners} / {item.blocked_losers}</td>
          <td>{sentence(item.answer)}<small className="block">{evidence(item.test)}</small></td>
        </tr>)}</tbody></table></div>
        : <p className="section-meta">No held-back buy signal has a replay yet.</p>}
      {(report.replays_truncated ?? 0) > 0 && <p className="section-meta">{report.replays_truncated} older replays are not stored and are left out.</p>}
    </section>}

    <section>
      <div className="section-heading"><h2>Which signals separate wins from losses?</h2>
        <span className="section-meta">from the signal check: permutation test with a limit on false discoveries</span></div>
      {report.signals.some(item => item.candidates.length)
        ? <ul>{report.signals.filter(item => item.candidates.length).map(item => <li key={item.strategy}>{label(item.strategy)} ({item.trades ?? 0} trades): {item.candidates.join(" · ")}</li>)}</ul>
        : <p className="section-meta">No signal has separated wins from losses beyond chance yet{report.signals.length ? ` (${report.signals.length} strategies checked)` : ""}.</p>}
    </section>
  </div>;
}

export function DecisionReviewPanel() {
  const query = useQuery({ queryKey: ["decision-review"], queryFn: loadDecisionReview, refetchInterval: 300_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Decision review unavailable")}</p>;
  if (!query.data) return <p role="status">Loading the decision review...</p>;
  return <DecisionReviewView report={query.data} />;
}
