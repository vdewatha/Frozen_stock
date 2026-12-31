import { useQuery } from "@tanstack/react-query";
import { Telescope } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

type Comparison = {
  mean_pct: number | null; sessions: number; role: string;
  test?: { verdict: string; effective_count: number; minimum_trades: number; low_pct: number | null; high_pct: number | null };
};
type HorizonRow = {
  horizon: number; sessions: number; independent_sessions: number; incomplete_sessions?: number; top_pct: number | null; all_pct: number | null;
  bottom_pct: number | null; spy_pct: number | null; top_worst_pct: number | null; all_worst_pct: number | null;
  signalled_pct: number | null; comparisons: Record<string, Comparison>;
};
type Evaluation = { horizons: HorizonRow[] };
type LearnerComparison = {
  other_pct: number | null; gap_pct: number | null; sessions: number; role: string; test?: Comparison["test"];
};
export type ShadowLearner = {
  enabled: boolean; version: string; recipe_digest: string; fits: number;
  learned_from: { completed_sessions: number; needed: number; not_recorded: number };
  model: { through_session: string; sessions: number; protected_left_out: number; weights: Record<string, number> } | null;
  record: { sessions: number; judged_sessions: number; first_session: string | null; missed: number; incomplete: number; integrity_failed: number };
  evaluation: {
    sessions: number; independent_sessions: number; top_pct: number | null; bottom_pct: number | null;
    beat_random_share: number | null; comparisons: Record<string, LearnerComparison>;
  };
  latest_picks: { session: string | null; frozen_at: string | null; digest: string | null; top: string[] };
};
export type ResearchShadow = {
  learner?: ShadowLearner;
  scope: string; enabled: boolean; rank_version: string; horizons: number[]; round_trip_cost_bps: number;
  primary: { horizon: number; comparison: string };
  universe: { symbols: number; sectors: number; eligible_latest: number | null; eligible_by_sector: Record<string, number> };
  coverage: {
    symbols_with_bars: number; bars: number; first_session: string | null; last_session: string | null;
    not_current: string[]; not_current_count: number; rejections_latest: Record<string, number>;
  };
  sessions: { forward: number; historical: number; forward_scored: number; integrity_failed: number; first_forward: string | null; missed?: number };
  daily: {
    session: string; phase: string; frozen_at: string; candidates: number; eligible: number; rejected: number;
    with_buy_signal: number | null; horizons_scored: number[]; digest: string;
    market: { spy_above_sma_200: boolean; spy_ret_5: number; breadth_above_sma_50: number | null } | null;
  }[];
  evaluation: Evaluation; historical_evaluation: Evaluation | null;
  latest_picks: { session: string | null; rows: { symbol: string; sector: string; rank: number; score: number; bucket: string; buy_signals: number }[] };
  runs: {
    session: string; started_at: string; status: string; stage: string; reason: string | null; bars_added: number | null;
    requests: number | null; fetch_errors: number; seconds?: number; peak_rss_mb?: number; vm_used_fraction_peak?: number | null;
  }[];
  limits: { vm_used_fraction: number; run_memory_mb: number; run_seconds: number; batch_symbols: number };
};

async function loadResearchShadow(): Promise<ResearchShadow> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/research-shadow`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Research shadow book unavailable (${response.status})`);
  return readJson(response);
}

const pct = (value: number | null | undefined, digits = 2) =>
  value === null || value === undefined ? "n/a" : `${value > 0 ? "+" : ""}${value.toFixed(digits)}%`;
const VERDICT: Record<string, string> = {
  none: "No scored sessions yet", collecting: "Too few sessions to judge", undecided: "No difference shown",
  adds_value: "Top-ranked stocks did better", loses_value: "Top-ranked stocks did worse",
};

function Outcomes({ evaluation, primary }: { evaluation: Evaluation; primary?: ResearchShadow["primary"] }) {
  return <div className="short-monitor-table"><table>
    <thead><tr><th>Held</th><th>Sessions scored</th><th>Top tenth</th><th>All eligible</th><th>Bottom tenth</th><th>SPY</th>
      <th>With a BUY signal</th><th>Worst dip, top / all</th><th>Top minus all</th></tr></thead>
    <tbody>{evaluation.horizons.map(row => {
      const gap = row.comparisons.top_vs_all;
      return <tr key={row.horizon}>
        <th scope="row">{row.horizon} {row.horizon === 1 ? "session" : "sessions"}{primary?.horizon === row.horizon && <small className="block font-normal">the test</small>}</th>
        <td>{row.sessions}<small className="block">{row.independent_sessions} that do not overlap</small>
          {(row.incomplete_sessions ?? 0) > 0 && <small className="block">{row.incomplete_sessions} not counted: over a tenth of the results missing</small>}</td>
        <td>{pct(row.top_pct)}</td><td>{pct(row.all_pct)}</td><td>{pct(row.bottom_pct)}</td><td>{pct(row.spy_pct)}</td>
        <td>{pct(row.signalled_pct)}</td><td>{pct(row.top_worst_pct)} / {pct(row.all_worst_pct)}</td>
        <td>{pct(gap?.mean_pct)}<small className="block">{gap ? `${gap.sessions} separate sessions` : ""}</small></td>
      </tr>;
    })}</tbody></table></div>;
}

const LEARNER_VERDICT: Record<string, string> = {
  none: "No finished picks yet", collecting: "Too few sessions to judge", undecided: "No difference from a random pick shown",
  adds_value: "Its picks did better than random", loses_value: "Its picks did worse than random",
};
const COMPARED: [string, string][] = [["random", "Random pick from the same stocks"], ["fixed_formula", "The book's fixed formula"],
  ["buy_signals", "Stocks with a strategy BUY signal"], ["spy", "SPY"]];
const INPUT: Record<string, string> = {
  momentum_126: "six-month momentum", ret_5: "last week's return", ret_20: "last month's return", volatility_20: "volatility",
  dollar_volume_20: "trading volume in dollars", distance_sma_200: "distance from the 200-day average",
  ibs: "where it closed in the day's range", buy_signals: "strategy BUY signals",
};

function Learner({ learner }: { learner: ShadowLearner }) {
  const { evaluation, model, record, learned_from: progress } = learner;
  const test = evaluation.comparisons.random?.test;
  const weights = model ? Object.entries(model.weights).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])) : [];
  return <section>
    <div className="section-heading"><h2>Weekly learner</h2>
      <span className="section-meta">refits every five sessions · judged on later sessions only · no orders</span></div>
    {!learner.enabled && <p role="status">The weekly learner is switched off.</p>}
    {model
      ? <p><b>{test && record.sessions ? LEARNER_VERDICT[test.verdict] ?? test.verdict : LEARNER_VERDICT.none}.</b>
        {" "}{record.sessions} of at most {record.judged_sessions} sessions ranked before the next open, {evaluation.sessions} with results
        {test ? `, worth about ${Math.round(test.effective_count)} of the ${test.minimum_trades} independent sessions a verdict needs` : ""}.</p>
      : <p><b>Collecting its first lessons: {Math.min(progress.completed_sessions, progress.needed)} of {progress.needed} finished sessions.</b>
        {" "}It makes no picks until then.{progress.not_recorded > 0 && ` The book missed ${progress.not_recorded} ${progress.not_recorded === 1 ? "session" : "sessions"} since it started, which cannot be learned from.`}</p>}
    <p className="section-meta">The one test: its top tenth minus a random pick from the same stocks, held 5 sessions, on sessions that do not overlap.
      It learns only from what this book recorded, and leaves out every stock on a date reserved for a protected holdout. Nothing that trades reads it.</p>
    {evaluation.sessions > 0 && <>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Compared with</th><th>Learner&apos;s picks</th><th>The other</th><th>Difference</th></tr></thead>
        <tbody>{COMPARED.map(([key, label]) => {
          const row = evaluation.comparisons[key];
          return row && <tr key={key}>
            <th scope="row">{label}{row.role === "the test" && <small className="block font-normal">the test</small>}</th>
            <td>{pct(evaluation.top_pct)}</td><td>{pct(row.other_pct)}</td>
            <td>{pct(row.gap_pct)}<small className="block">{row.sessions} separate sessions</small></td></tr>;
        })}</tbody></table></div>
      {evaluation.beat_random_share !== null && <p className="section-meta">Its picks beat {Math.round(evaluation.beat_random_share * 100)}% of random picks of the same size; luck alone gives 50%.</p>}
    </>}
    {model && <p className="section-meta">Current model: learned from {model.sessions} sessions up to {model.through_session} (fit {learner.fits}). Leans most on {weights.slice(0, 3)
      .map(([name, value]) => `${value >= 0 ? "higher" : "lower"} ${INPUT[name] ?? name}`).join(", ")}.
      {model.protected_left_out > 0 && ` ${model.protected_left_out.toLocaleString("en-US")} protected stock-days were left out.`}</p>}
    {learner.latest_picks.top.length > 0 && <p className="section-meta">Latest top tenth ({learner.latest_picks.session}, digest {learner.latest_picks.digest}): {learner.latest_picks.top.join(", ")}.</p>}
    {record.missed > 0 && <p className="section-meta">{record.missed} {record.missed === 1 ? "session was" : "sessions were"} not ranked in time and will not be filled in.</p>}
    {record.incomplete > 0 && <p className="section-meta">{record.incomplete} {record.incomplete === 1 ? "session is" : "sessions are"} missing more than a tenth of the results and {record.incomplete === 1 ? "does" : "do"} not count.</p>}
    {record.integrity_failed > 0 && <p role="alert">{record.integrity_failed} {record.integrity_failed === 1 ? "session no longer matches" : "sessions no longer match"} the picks frozen before the open: excluded.</p>}
    <p className="section-meta">Recipe {learner.version}, digest {learner.recipe_digest}, fixed before the first fit.</p>
  </section>;
}

export function ResearchShadowView({ report }: { report: ResearchShadow }) {
  const { universe, coverage, sessions, evaluation } = report;
  const primaryRow = evaluation.horizons.find(row => row.horizon === report.primary.horizon);
  const test = primaryRow?.comparisons[report.primary.comparison]?.test;
  const last = report.runs[0];
  const rejections = Object.entries(coverage.rejections_latest);
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><Telescope size={17} className="mr-2 inline" />Research shadow book</h2>
        <span className="section-meta">{universe.symbols} stocks in {universe.sectors} sectors · observed after the close · no orders</span></div>
      <p><b>{sessions.forward} {sessions.forward === 1 ? "session" : "sessions"} recorded as they happened, {sessions.forward_scored} with results so far.</b>
        {" "}{test ? `${VERDICT[test.verdict] ?? test.verdict}: worth about ${Math.round(test.effective_count)} of the ${test.minimum_trades} independent sessions a verdict needs.`
          : "No result has come in yet; the first arrives one session after the first recording."}</p>
      <p className="section-meta">The one test: the top tenth by rank minus all eligible stocks, held {report.primary.horizon} sessions, on sessions far enough apart not to overlap.
        Every other figure is description. Ranking formula {report.rank_version}, fixed before any result. Returns are after {report.round_trip_cost_bps} bps a round trip.</p>
      <p className="section-meta">{report.scope}</p>
      {!report.enabled && <p role="status">The shadow book is switched off.</p>}
    </section>

    <section>
      <div className="section-heading"><h2>Results after costs</h2>
        <span className="section-meta">bought at the next open · sessions recorded as they happened only</span></div>
      <Outcomes evaluation={evaluation} primary={report.primary} />
      {report.historical_evaluation && <>
        <p className="section-meta">Recorded late ({sessions.historical} {sessions.historical === 1 ? "session" : "sessions"}): kept apart and never part of the test.</p>
        <Outcomes evaluation={report.historical_evaluation} /></>}
      {(sessions.missed ?? 0) > 0 && <p className="section-meta">{sessions.missed} {sessions.missed === 1 ? "session" : "sessions"} since the first {sessions.missed === 1 ? "was" : "were"} recorded late or not at all, and {sessions.missed === 1 ? "is" : "are"} not part of the test.</p>}
      {sessions.integrity_failed > 0 && <p role="alert">{sessions.integrity_failed} {sessions.integrity_failed === 1 ? "session no longer matches" : "sessions no longer match"} the picks frozen at its close and is excluded.</p>}
    </section>

    {report.learner && <Learner learner={report.learner} />}

    <section>
      <div className="section-heading"><h2>Daily record</h2><span className="section-meta">every stock of the list is recorded, taken or not</span></div>
      {report.daily.length ? <div className="short-monitor-table"><table>
        <thead><tr><th>Session</th><th>Recorded</th><th>Eligible</th><th>Rejected</th><th>With a BUY signal</th><th>Market</th><th>Results in</th><th>Frozen</th></tr></thead>
        <tbody>{report.daily.map(day => <tr key={day.session}>
          <th scope="row">{day.session}<small className="block font-normal">{day.phase === "forward" ? "as it happened" : "recorded late"}</small></th>
          <td>{day.candidates}</td><td>{day.eligible}</td><td>{day.rejected}</td><td>{day.with_buy_signal ?? "n/a"}</td>
          <td>{day.market ? <>{day.market.spy_above_sma_200 ? "SPY above its 200-day average" : "SPY below its 200-day average"}
            <small className="block">{day.market.breadth_above_sma_50 === null ? "" : `${Math.round(day.market.breadth_above_sma_50 * 100)}% of stocks above their 50-day average`}</small></> : "n/a"}</td>
          <td>{day.horizons_scored.length ? day.horizons_scored.join(", ") : "none yet"}</td>
          <td>{day.frozen_at.slice(0, 16).replace("T", " ")} UTC<small className="block">digest {day.digest}</small></td>
        </tr>)}</tbody></table></div> : <p className="section-meta">Nothing recorded yet. The first run is after the next session's close.</p>}
    </section>

    {report.latest_picks.rows.length > 0 && <section>
      <div className="section-heading"><h2>Latest ranking</h2><span className="section-meta">{report.latest_picks.session} · top and bottom tenth · observation only</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Rank</th><th>Stock</th><th>Sector</th><th>Group</th><th>Score</th><th>BUY signals</th></tr></thead>
        <tbody>{report.latest_picks.rows.map(row => <tr key={row.symbol}><th scope="row">{row.rank}</th><td>{row.symbol}</td><td>{row.sector}</td>
          <td>{row.bucket === "top" ? "Top tenth" : "Bottom tenth"}</td><td>{row.score.toFixed(3)}</td><td>{row.buy_signals}</td></tr>)}</tbody></table></div>
    </section>}

    <section>
      <div className="section-heading"><h2>Data coverage</h2><span className="section-meta">checked every session before a stock is ranked</span></div>
      <p>{coverage.symbols_with_bars} of {universe.symbols} stocks have daily bars{coverage.first_session ? `, ${coverage.first_session} to ${coverage.last_session}` : ""} ({coverage.bars.toLocaleString("en-US")} bars).
        {" "}{universe.eligible_latest === null ? "" : `${universe.eligible_latest} were eligible on the latest session.`}</p>
      {coverage.not_current_count > 0 && <p>{coverage.not_current_count} not up to date: {coverage.not_current.join(", ")}{coverage.not_current_count > coverage.not_current.length ? " and more" : ""}.</p>}
      {rejections.length > 0 && <p className="section-meta">Rejected on the latest session: {rejections.map(([reason, count]) => `${count} ${reason}`).join(" · ")}.</p>}
      {Object.keys(universe.eligible_by_sector).length > 0 && <p className="section-meta">Eligible by sector: {Object.entries(universe.eligible_by_sector).sort().map(([name, count]) => `${name} ${count}`).join(" · ")}.</p>}
    </section>

    <section>
      <div className="section-heading"><h2>Resource use</h2>
        <span className="section-meta">stops itself at {Math.round(report.limits.vm_used_fraction * 100)}% server memory, {report.limits.run_memory_mb} MB of its own, or {report.limits.run_seconds} s</span></div>
      {last ? <div className="short-monitor-table"><table>
        <thead><tr><th>Session</th><th>Outcome</th><th>Time</th><th>Memory</th><th>Bars added</th><th>Requests</th></tr></thead>
        <tbody>{report.runs.map(run => <tr key={run.started_at}>
          <th scope="row">{run.session}</th>
          <td>{run.status}<small className="block">{run.reason ?? `through ${run.stage}`}</small></td>
          <td>{run.seconds === undefined ? "n/a" : `${run.seconds} s`}</td>
          <td>{run.peak_rss_mb === undefined ? "n/a" : `${Math.round(run.peak_rss_mb)} MB`}
            <small className="block">{run.vm_used_fraction_peak ? `server at ${Math.round(run.vm_used_fraction_peak * 100)}%` : ""}</small></td>
          <td>{run.bars_added ?? "n/a"}</td>
          <td>{run.requests ?? "n/a"}<small className="block">{run.fetch_errors ? `${run.fetch_errors} failed` : ""}</small></td>
        </tr>)}</tbody></table></div> : <p className="section-meta">No run yet.</p>}
    </section>
  </div>;
}

export function ResearchShadowPanel() {
  const query = useQuery({ queryKey: ["research-shadow"], queryFn: loadResearchShadow, refetchInterval: 900_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Research shadow book unavailable")}</p>;
  if (!query.data) return <p role="status">Loading the research shadow book...</p>;
  return <ResearchShadowView report={query.data} />;
}
