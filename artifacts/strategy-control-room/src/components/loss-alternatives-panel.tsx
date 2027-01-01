import { useQuery } from "@tanstack/react-query";
import { Undo2 } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";
import { StatusPill } from "@/components/status-pill";

type Summary = { blocked: number; scored: number; open: number; valued?: number; mean_net_bps: number | null; win_rate: number | null; verdict: string; evidence: string; versus_bps?: number | null; compared_with?: string };
export type LossAlternative = { symbol: string; strategy: string; gate: string; net_return: number; entry_date?: string; exit_date?: string; barrier?: string; status?: string };
export type LossWithAlternatives = {
  attribution_id: number; symbol: string; strategy: string; entry_session: string; closed_at: string; exit_cause: string;
  loss_net_bps: number; cause: string | null; alternatives: number; stocks?: number; scored: number; open: number; no_price?: number; valued?: number; profitable: number;
  mean_net_bps: number | null; mean_vs_loss_bps: number | null; average_alternative_profitable: boolean | null;
  best: LossAlternative | null; winners: LossAlternative[];
};
export type LossAlternatives = {
  status: "ok" | "waiting"; verdict: string; method: string; min_days: number; gate_costs_as_of: string | null;
  window?: { sessions: number; first_session: string; last_session: string } | null;
  totals: {
    losses: number; losses_with_alternatives: number; losses_with_scored_alternatives: number;
    losses_with_a_profitable_alternative: number; losses_where_average_alternative_was_profitable: number;
    mean_loss_bps: number | null; alternatives: Summary;
  } | null;
  by_gate: ({ gate: string } & Summary)[];
  lessons: { gate: string; scored: number; mean_net_bps: number; win_rate: number | null; lesson: string }[];
  losses: LossWithAlternatives[]; losses_truncated?: number; alternatives_truncated?: number;
};

async function loadLossAlternatives(): Promise<LossAlternatives> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/loss-alternatives`, { cache: "no-store" });
  if (!response.ok) throw new Error(`After-loss check unavailable (${response.status})`);
  return readJson(response);
}

function label(value: string | null | undefined) { return value ? value.replaceAll("_", " ") : "n/a"; }
// Basis points to a signed percentage: -300 -> "-3.00%".
function pct(bps: number | null | undefined) {
  if (bps === null || bps === undefined) return "n/a";
  return `${bps > 0 ? "+" : ""}${(bps / 100).toFixed(2)}%`;
}
function share(value: number | null | undefined) { return value === null || value === undefined ? "n/a" : `${Math.round(value * 100)}%`; }

function dayVerdict(loss: LossWithAlternatives) {
  if (!loss.alternatives) return "No other buy signal that day";
  if (!(loss.valued ?? loss.scored)) return "Still being replayed";
  return loss.average_alternative_profitable ? "The others made money on average" : "The others lost money on average";
}

export function LossAlternativesView({ report }: { report: LossAlternatives }) {
  const totals = report.totals;
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><Undo2 size={17} className="mr-2 inline" />After a loss: what else was on the table</h2>
        <span className="section-meta">{report.window ? `${report.window.first_session} to ${report.window.last_session}` : "waiting for the first evening report"}
          {report.gate_costs_as_of ? ` · replays through ${report.gate_costs_as_of}` : ""}</span></div>
      <p>{report.verdict}</p>
      <p className="section-meta">{report.method}</p>
      {totals && <dl className="short-monitor-metrics">
        <div><dt>Losing trades</dt><dd>{totals.losses}<small>average {pct(totals.mean_loss_bps)}</small></dd></div>
        <div><dt>Had other buy signals that day</dt><dd>{totals.losses_with_alternatives}<small>{totals.losses_with_scored_alternatives} with a replay</small></dd></div>
        <div><dt>At least one would have paid</dt><dd>{totals.losses_with_a_profitable_alternative}<small>hindsight: of 5 stocks picked blindly, one wins on 4 days in 5</small></dd></div>
        <div><dt>The others paid on average</dt><dd>{totals.losses_where_average_alternative_was_profitable}<small>the fair comparison</small></dd></div>
        <div><dt>All passed-over trades</dt><dd>{pct(totals.alternatives.mean_net_bps)}<small>{totals.alternatives.valued ?? totals.alternatives.scored} replayed · {share(totals.alternatives.win_rate)} won</small></dd></div>
      </dl>}
      {(report.alternatives_truncated ?? 0) > 0 && <p className="section-meta">{report.alternatives_truncated} older replays are not stored and are left out.</p>}
    </section>

    {report.status === "ok" && <section>
      <div className="section-heading"><h2>Lessons</h2>
        <span className="section-meta">a reason is flagged only if its trades beat their comparison beyond chance, over at least {report.min_days} separate days · nothing is changed automatically</span></div>
      {report.lessons.length ? <ul>{report.lessons.map(item => <li key={item.gate}>{item.lesson}</li>)}</ul>
        : <p className="section-meta">No reason for holding trades back has earned a lesson yet.</p>}
      {report.by_gate.length > 0 && <div className="short-monitor-table"><table>
        <thead><tr><th>Why the trade was held back</th><th>Replayed</th><th>Average result</th><th>Against its comparison</th><th>Won</th><th>Reading</th></tr></thead>
        <tbody>{report.by_gate.map(item => <tr key={item.gate}>
          <th scope="row">{label(item.gate)}<small className="block font-normal">{item.blocked} held back · {item.open} still open, counted at the latest price</small></th>
          <td>{item.valued ?? item.scored}</td><td>{pct(item.mean_net_bps)}</td>
          <td>{item.versus_bps === null || item.versus_bps === undefined ? "Not yet" : `${pct(item.versus_bps)} a day`}<small className="block">{item.compared_with ?? ""}</small></td>
          <td>{share(item.win_rate)}</td>
          <td><StatusPill status={item.verdict} /><small className="block">{item.evidence}</small></td>
        </tr>)}</tbody></table></div>}
    </section>}

    {report.status === "ok" && <section>
      <div className="section-heading"><h2>Loss by loss</h2>
        <span className="section-meta">{report.losses.length} shown, newest first{(report.losses_truncated ?? 0) > 0 ? ` · ${report.losses_truncated} older not shown` : ""}</span></div>
      {report.losses.length ? <div className="short-monitor-table"><table>
        <thead><tr><th>Losing trade</th><th>Result</th><th>Other buy signals that day</th><th>Their average</th><th>Best one (hindsight)</th></tr></thead>
        <tbody>{report.losses.map(loss => <tr key={loss.attribution_id}>
          <th scope="row">{loss.symbol}<small className="block font-normal">{label(loss.strategy)} · opened {loss.entry_session}</small>
            <small className="block font-normal">closed by {label(loss.exit_cause)}{loss.cause ? ` · cause: ${label(loss.cause)}` : ""}</small></th>
          <td>{pct(loss.loss_net_bps)}</td>
          <td>{loss.alternatives}{loss.stocks && loss.stocks < loss.alternatives ? ` in ${loss.stocks} stock${loss.stocks > 1 ? "s" : ""}` : ""}<small className="block">{loss.valued ?? loss.scored} replayed · {loss.profitable} would have paid{loss.open ? ` · ${loss.open} still open` : ""}{loss.no_price ? ` · ${loss.no_price} that could not be replayed` : ""}</small></td>
          <td>{pct(loss.mean_net_bps)}<small className="block">{dayVerdict(loss)}</small></td>
          <td>{loss.best ? <>{loss.best.symbol} {pct(loss.best.net_return * 10_000)}
            <small className="block">{label(loss.best.strategy)} · held back by {label(loss.best.gate)}{loss.best.status === "open" ? " · still open" : ""}</small></> : "None"}</td>
        </tr>)}</tbody></table></div>
        : <p className="section-meta">No losing trades in this window.</p>}
    </section>}
  </div>;
}

export function LossAlternativesPanel() {
  const query = useQuery({ queryKey: ["loss-alternatives"], queryFn: loadLossAlternatives, refetchInterval: 300_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "After-loss check unavailable")}</p>;
  if (!query.data) return <p role="status">Loading the after-loss check...</p>;
  return <LossAlternativesView report={query.data} />;
}
