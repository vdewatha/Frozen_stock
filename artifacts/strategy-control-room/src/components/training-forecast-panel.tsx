import { useQuery } from "@tanstack/react-query";
import { CalendarClock } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

type Run = {
  data_through: string; run_session: string; sessions_to_wait: number; sessions_since_previous_run: number;
  holdout_start: string; holdout_end: string; holdout_sessions: number; development_dates: number;
};
type Lane = {
  holdout_rule: string; eligible_now: boolean; blocked_by: number[];
  holdout_if_run_now: { start: string; end: string; sessions: number } | null; runs: Run[];
};
export type TrainingForecast = {
  status: "ok" | "unavailable"; reason?: string | null; scope: string; symbols?: string[]; horizon_days?: number;
  provider?: string | null; last_completed_session?: string;
  history?: { first: string; last: string; dates: number; usable_dates: number; warm_up_dates: number; label_dates: number };
  reservations: {
    id: number; kind: "qualified" | "research"; start: string; end: string; symbols: string[]; provider: string | null;
    cutoff: string | null; trigger: string | null; job_status: string | null; model: string | null;
  }[];
  qualified?: Lane; research?: Lane;
};

async function loadTrainingForecast(): Promise<TrainingForecast> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock/training/forecast`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Training forecast unavailable (${response.status})`);
  return readJson(response);
}

const KIND = { qualified: "Can be bound to a paper trial", research: "Research only" };

function sessions(count: number) { return `${count} ${count === 1 ? "session" : "sessions"}`; }

function LaneRow({ name, lane }: { name: string; lane: Lane }) {
  const [next, after] = lane.runs;
  return <tr>
    <th scope="row">{name}<small className="block font-normal">holds out {lane.holdout_rule}</small></th>
    <td>{lane.eligible_now ? "Yes" : "No"}
      <small className="block">{lane.eligible_now ? "nothing reserved overlaps it"
        : lane.blocked_by.length ? `overlaps reservation ${lane.blocked_by.join(" and ")}` : "not enough history yet"}</small></td>
    <td>{next ? <>{next.run_session}<small className="block">{next.sessions_to_wait === 0 ? "the next session" : `after ${sessions(next.sessions_to_wait)} more of data, through ${next.data_through}`}</small></> : "Not within ten years"}</td>
    <td>{next ? <>{next.holdout_start} to {next.holdout_end}<small className="block">{sessions(next.holdout_sessions)} held out · {next.development_dates} dates to learn from</small></> : "n/a"}</td>
    <td>{after ? <>{after.run_session}<small className="block">{sessions(after.sessions_since_previous_run)} after the one before</small></> : "n/a"}</td>
  </tr>;
}

export function TrainingForecastView({ report }: { report: TrainingForecast }) {
  const { history, qualified, research } = report;
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><CalendarClock size={17} className="mr-2 inline" />When can the next model train?</h2>
        <span className="section-meta">{report.symbols?.join(", ")}{report.provider ? ` · ${report.provider} prices` : ""}
          {report.last_completed_session ? ` · data through ${report.last_completed_session}` : ""}</span></div>
      {report.status !== "ok" && <p>{report.reason ?? "The forecast is unavailable."}</p>}
      {qualified && <p><b>{qualified.eligible_now ? "A model that can be bound to a paper trial can train on the next session."
        : qualified.runs[0] ? `The next model that can be bound to a paper trial can train on ${qualified.runs[0].run_session}, after ${sessions(qualified.runs[0].sessions_to_wait)} more of data.`
          : "No model that can be bound to a paper trial can train within ten years."}</b>
        {!qualified.eligible_now && qualified.holdout_if_run_now && ` Trained today it would hold out ${qualified.holdout_if_run_now.start} to ${qualified.holdout_if_run_now.end}, which overlaps ${qualified.blocked_by.length === 1 ? "an earlier holdout" : `${qualified.blocked_by.length} earlier holdouts`}.`}</p>}
      {history && <p className="section-meta">{history.dates} daily bars a symbol from {history.first} to {history.last} · {history.usable_dates} usable dates
        (the first {history.warm_up_dates} warm up the signals, the last {history.label_dates} have no finished result yet).</p>}
      <p className="section-meta">{report.scope}</p>
    </section>

    {qualified && research && <section>
      <div className="section-heading"><h2>Next training dates</h2>
        <span className="section-meta">a new holdout must start after every earlier one ends</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Kind of model</th><th>Could train today</th><th>Earliest run</th><th>What that run holds out</th><th>The run after</th></tr></thead>
        <tbody><LaneRow name="Can be bound to a paper trial" lane={qualified} /><LaneRow name="Research only, started by hand" lane={research} /></tbody>
      </table></div>
    </section>}

    <section>
      <div className="section-heading"><h2>Holdouts already reserved</h2>
        <span className="section-meta">each period is scored once and never reused for these symbols</span></div>
      {report.reservations.length ? <div className="short-monitor-table"><table>
        <thead><tr><th>Reservation</th><th>Period</th><th>Kind</th><th>Reserved by</th></tr></thead>
        <tbody>{report.reservations.map(row => <tr key={row.id}>
          <th scope="row">{row.id}<small className="block font-normal">{row.symbols.join(", ")}</small></th>
          <td>{row.start} to {row.end}</td>
          <td>{KIND[row.kind]}<small className="block">{row.provider ?? "unknown source"}{row.cutoff ? ` · data through ${row.cutoff}` : ""}</small></td>
          <td>{row.trigger ?? "unknown"} run<small className="block">{row.job_status ?? "no job"}{row.model ? ` · model ${row.model}` : ""}</small></td>
        </tr>)}</tbody></table></div>
        : <p className="section-meta">Nothing is reserved for these symbols.</p>}
    </section>
  </div>;
}

export function TrainingForecastPanel() {
  const query = useQuery({ queryKey: ["training-forecast"], queryFn: loadTrainingForecast, refetchInterval: 900_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Training forecast unavailable")}</p>;
  if (!query.data) return <p role="status">Loading the training forecast...</p>;
  return <TrainingForecastView report={query.data} />;
}
