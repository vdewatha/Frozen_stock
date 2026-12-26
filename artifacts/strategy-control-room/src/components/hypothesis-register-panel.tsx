import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ClipboardList } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";
import { StatusPill } from "@/components/status-pill";

export type HypothesisStatus = "passed" | "failed" | "inconclusive" | "collecting" | "registered" | "rejected";
type RowAbility = { strategy_type?: string | null; status: string | null; can_place: boolean; detail: string };

type CitedText = { text: string; source: string };

export type HypothesisResearch = {
  kind: string;
  tried_because: CitedText | null;
  signal: string;
  parameters: Record<string, unknown> | null;
  searches: { id: string; configurations: number | null; unit: string; tally: string; counted_in: string[] }[];
  data_used: { asset: string; universe: string | null; symbols: string[] | null; start: string | null; end: string | null; kind: string; role: string }[];
  disposition: { state: string; text: string | null };
  uncertain: CitedText[];
};

export type HypothesisEntry = {
  id: string;
  source: "report" | "forward_experiment" | "strategy_discovery" | "experiment_engine";
  family: string;
  title: string;
  hypothesis: string | null;
  data: string;
  status: HypothesisStatus;
  result: string;
  why: string;
  caveat?: string;
  decided_on: string | null;
  next_decision: { date: string | null; note?: string } | null;
  sample?: { required: number | null; observed: number | null; expected_trades_per_year: number | null; years_to_verdict: number | null };
  revisit_if: string;
  sources: { reports: string[]; notes: string | null; pr: number | null };
  origin?: "backfill" | "session";
  superseded_by?: string | null;
  research?: HypothesisResearch | null;
  dataset?: { snapshots: { name: string; snapshot_id: string }[]; note: string } | null;
  can_place_paper_orders: boolean;
  paper_orders: { can_place: boolean; detail: string; rows: RowAbility[]; linked?: boolean };
};

export type HypothesisRegister = {
  as_of: string;
  updated: string | null;
  statuses: HypothesisStatus[];
  counts: Partial<Record<HypothesisStatus, number>>;
  can_place_paper_orders: number;
  closed_families: Record<string, string[]>;
  searched?: { at_least: number; at_most: number; looks: number; size_not_recorded: string[] };
  entries: HypothesisEntry[];
  unavailable: { source: string; error: string }[];
  note: string;
};

async function loadRegister(): Promise<HypothesisRegister> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/hypothesis-register`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Hypothesis register unavailable (${response.status})`);
  return readJson(response);
}

const STATUS_LABEL: Record<HypothesisStatus, string> = {
  passed: "Passed", failed: "Failed", inconclusive: "Inconclusive", collecting: "Collecting evidence",
  registered: "Written down, not tested", rejected: "Turned down without a test",
};
const SOURCE_LABEL: Record<HypothesisEntry["source"], string> = {
  report: "Study", forward_experiment: "Forward experiment", strategy_discovery: "Discovery", experiment_engine: "Learning engine",
};

const PAGE = 40;

export type HypothesisFilters = { text: string; status: HypothesisStatus | "all"; family: string; outcome: string; origin: "all" | "register" | "backfill" };
export const NO_FILTERS: HypothesisFilters = { text: "", status: "all", family: "all", outcome: "all", origin: "all" };

function label(value: string) { return value.replaceAll("_", " "); }

function searchText(entry: HypothesisEntry) {
  const research = entry.research;
  return [entry.id, entry.title, entry.family, label(entry.family), entry.hypothesis, entry.data, entry.result, entry.why, entry.revisit_if,
    ...entry.sources.reports, research?.signal, research?.tried_because?.text, research?.disposition.text,
    ...(research?.uncertain.map(item => item.text) ?? []),
    ...(research?.data_used.flatMap(item => [item.universe, ...(item.symbols ?? [])]) ?? [])].filter(Boolean).join(" ").toLowerCase();
}

/** Every word must appear somewhere in the record; the other filters narrow further. Records that name the words in their title or idea come first. */
export function filterEntries(entries: HypothesisEntry[], filters: HypothesisFilters) {
  const words = filters.text.toLowerCase().split(/\s+/).filter(Boolean);
  const named = (entry: HypothesisEntry) => {
    const idea = [entry.title, label(entry.family), entry.hypothesis, entry.research?.signal].filter(Boolean).join(" ").toLowerCase();
    return words.filter(word => idea.includes(word)).length;
  };
  const found = entries.filter(entry => (filters.status === "all" || entry.status === filters.status)
    && (filters.family === "all" || entry.family === filters.family)
    && (filters.outcome === "all" || entry.research?.disposition.state === filters.outcome)
    && (filters.origin === "all" || (entry.origin === "backfill") === (filters.origin === "backfill"))
    && (words.length === 0 || words.every(word => searchText(entry).includes(word))));
  // A replaced record is kept for history, after every current one.
  return found.sort((a, b) => Number(Boolean(a.superseded_by)) - Number(Boolean(b.superseded_by)) || (words.length === 0 ? 0 : named(b) - named(a)));
}

function range(low: number, high: number) {
  return low === high ? low.toLocaleString("en-US") : `${low.toLocaleString("en-US")} to ${high.toLocaleString("en-US")}`;
}

function setting(value: unknown): string {
  return Array.isArray(value) ? value.map(setting).join(", ") : value !== null && typeof value === "object" ? JSON.stringify(value) : String(value);
}

function ResearchDetails({ research }: { research: HypothesisResearch }) {
  return <details className="mt-2 font-normal"><summary className="cursor-pointer text-xs">Why it was tried, what was searched, which data</summary>
    <small className="block">Tried because: {research.tried_because?.text ?? "not recorded"}</small>
    <small className="block">Signal: {research.signal}</small>
    <small className="block">Settings: {research.parameters && Object.keys(research.parameters).length
      ? Object.entries(research.parameters).map(([name, value]) => `${label(name)} ${setting(value)}`).join("; ") : "not recorded"}</small>
    {research.searches.map(search => <small className="block" key={search.id}>Searched: {search.configurations?.toLocaleString("en-US") ?? "number not recorded"} × {search.unit}
      {search.counted_in.length > 0 && " (already counted in an earlier search)"}{search.tally !== "configurations" && " (not in the total)"}</small>)}
    {research.data_used.map((use, index) => <small className="block" key={index}>Data: {use.universe ? label(use.universe) : use.symbols?.join(", ") ?? "symbols not recorded"}, {label(use.kind)}, {use.start ?? "start not recorded"} to {use.end ?? "end not recorded"}</small>)}
    <small className="block">What became of it: {label(research.disposition.state)}{research.disposition.text ? `. ${research.disposition.text}` : ""}</small>
    {research.uncertain.map(item => <small className="block" key={item.text}>Still uncertain: {item.text}</small>)}
  </details>;
}

function nextDecision(entry: HypothesisEntry) {
  const parts: string[] = [];
  if (entry.next_decision?.date) parts.push(entry.next_decision.date);
  if (entry.next_decision?.note) parts.push(entry.next_decision.note);
  if (entry.sample?.required) {
    parts.push(`needs ${entry.sample.required} trades${entry.sample.observed === null ? "" : `, has ${entry.sample.observed}`}`);
    if (entry.sample.years_to_verdict) parts.push(`about ${entry.sample.years_to_verdict} years at the expected rate`);
  }
  return parts.length ? parts.join(" · ") : "None scheduled";
}

export function HypothesisRegisterView({ register, filters = NO_FILTERS, onFilters, limit = PAGE, onMore }: {
  register: HypothesisRegister; filters?: HypothesisFilters; onFilters?: (value: HypothesisFilters) => void; limit?: number; onMore?: () => void;
}) {
  const matching = useMemo(() => filterEntries(register.entries, filters), [register, filters]);
  const families = useMemo(() => [...new Set(register.entries.map(entry => entry.family))].sort(), [register]);
  const outcomes = useMemo(() => [...new Set(register.entries.flatMap(entry => entry.research ? [entry.research.disposition.state] : []))].sort(), [register]);
  const shown = matching.slice(0, limit);
  const closed = Object.keys(register.closed_families);
  const { searched } = register;
  const set = (change: Partial<HypothesisFilters>) => onFilters?.({ ...filters, ...change });
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><ClipboardList size={17} className="mr-2 inline" />What the research has established</h2>
        <span className="section-meta">{register.entries.length} records · updated {register.updated ?? "n/a"}</span></div>
      <p className="section-meta">{register.note}</p>
      <dl className="short-monitor-metrics">
        {register.statuses.map(status => <div key={status}><dt>{STATUS_LABEL[status]}</dt><dd>{register.counts[status] ?? 0}</dd></div>)}
        {searched && <div><dt>Configurations searched</dt><dd style={{ textTransform: "none" }}>{range(searched.at_least, searched.at_most)}
          <small>different rules or models{searched.size_not_recorded.length > 0 && `, plus ${searched.size_not_recorded.length} searches of unrecorded size`}</small></dd></div>}
        <div><dt>Can place paper orders</dt><dd style={{ textTransform: "none" }}>{register.can_place_paper_orders}<small>of {register.entries.filter(entry => !entry.superseded_by).length}</small></dd></div>
      </dl>
      {register.unavailable.map(item => <p key={item.source} role="alert" className="workspace-error">{label(item.source)} unavailable: {item.error}</p>)}
      {closed.length > 0 && <p className="section-meta">Closed families (every counted study failed; a new proposal must name its new evidence): {closed.map(label).join(", ")}.</p>}
    </section>

    <section>
      <div className="section-heading"><h2>Hypotheses</h2>
        <span className="section-meta" role="status">{filters.status === "all" ? "All" : STATUS_LABEL[filters.status]} · {matching.length === 1 ? "1 record matches" : `${matching.length} records match`}</span></div>
      {onFilters && <>
        <div className="mb-3 mt-4 flex flex-wrap items-end gap-3 text-sm">
          <label className="grid min-w-0 flex-1 basis-64 gap-1"><span className="font-medium">Search</span>
            <input type="search" className="focus-ring h-10 w-full rounded-md border border-line px-3" value={filters.text}
              placeholder="Every word must match, for example: momentum" onChange={event => set({ text: event.target.value })} /></label>
          <label className="grid gap-1"><span className="font-medium">Family</span>
            <select className="focus-ring h-10 rounded-md border border-line px-2" value={filters.family} onChange={event => set({ family: event.target.value })}>
              <option value="all">All families</option>{families.map(family => <option key={family} value={family}>{label(family)}{family in register.closed_families ? " (closed)" : ""}</option>)}</select></label>
          <label className="grid gap-1"><span className="font-medium">What became of it</span>
            <select className="focus-ring h-10 rounded-md border border-line px-2" value={filters.outcome} onChange={event => set({ outcome: event.target.value })}>
              <option value="all">Anything</option>{outcomes.map(state => <option key={state} value={state}>{label(state)}</option>)}</select></label>
          <label className="grid gap-1"><span className="font-medium">Recorded</span>
            <select className="focus-ring h-10 rounded-md border border-line px-2" value={filters.origin} onChange={event => set({ origin: event.target.value as HypothesisFilters["origin"] })}>
              <option value="all">Any time</option><option value="register">When decided, or live</option><option value="backfill">Added later from old reports</option></select></label>
        </div>
        <div className="page-tabs" role="group" aria-label="Filter by verdict">
          {(["all", ...register.statuses] as const).map(value => <button key={value} type="button" aria-pressed={filters.status === value}
            onClick={() => set({ status: value })}>{value === "all" ? "All" : STATUS_LABEL[value]}</button>)}
        </div></>}
      {shown.length ? <div className="short-monitor-table"><table>
        <thead><tr><th>Hypothesis and data</th><th>Verdict and reason</th><th>Next decision</th><th>Paper orders</th></tr></thead>
        <tbody>{shown.map(entry => <tr key={entry.id}>
          <th scope="row">{entry.title}<small className="block font-normal">{entry.hypothesis ?? ""}</small>
            <small className="block font-normal">Tested on: {label(entry.data)}</small>
            {entry.dataset && <small className="block font-normal" title={entry.dataset.note}>Data snapshot: {entry.dataset.snapshots.map(snapshot => `${snapshot.name} (${snapshot.snapshot_id.slice(0, 12)})`).join(", ")}</small>}
            <small className="block font-normal">{entry.origin === "backfill" ? "Added later from old reports" : SOURCE_LABEL[entry.source]} · {label(entry.family)}{entry.sources.reports.length > 0 && ` · ${entry.sources.reports.join(", ")}`}{entry.sources.pr !== null ? ` · PR #${entry.sources.pr}` : ""}</small>
            {entry.research && <ResearchDetails research={entry.research} />}</th>
          <td><StatusPill status={entry.status} />{entry.decided_on && <small>decided {entry.decided_on}</small>}
            {entry.superseded_by && <small className="block">Replaced by {entry.superseded_by}; kept for history</small>}
            <span className="block">{entry.result}</span>
            <small className="block">Why: {entry.why}</small>
            {entry.caveat && <small className="block">Caveat: {entry.caveat}</small>}</td>
          <td>{nextDecision(entry)}<small className="block">Revisit if: {entry.revisit_if}</small></td>
          <td>{entry.paper_orders.linked === false ? "Not linked" : entry.can_place_paper_orders ? "Yes" : "No"}<small className="block">{entry.paper_orders.detail}</small></td>
        </tr>)}</tbody></table></div>
        : <p className="section-meta">No record matches. That means nothing is recorded here, not that it was never tried.</p>}
      {matching.length > shown.length && <p className="section-meta">Showing {shown.length} of {matching.length}.{" "}
        {onMore && <button type="button" className="underline" onClick={onMore}>Show more</button>}</p>}
    </section>
  </div>;
}

export function HypothesisRegisterPanel() {
  const [filters, setFilters] = useState<HypothesisFilters>(NO_FILTERS);
  const [limit, setLimit] = useState(PAGE);
  const query = useQuery({ queryKey: ["hypothesis-register"], queryFn: loadRegister, refetchInterval: 300_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Hypothesis register unavailable")}</p>;
  if (!query.data) return <p role="status">Loading hypothesis register...</p>;
  return <HypothesisRegisterView register={query.data} filters={filters} limit={limit} onMore={() => setLimit(limit + PAGE)}
    onFilters={value => { setFilters(value); setLimit(PAGE); }} />;
}
