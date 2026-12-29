import { useQuery } from "@tanstack/react-query";
import { Sunrise } from "lucide-react";
import { Link } from "wouter";
import { API_BASE_URL, authenticatedFetch, readJson } from "@/lib/api";

export type MorningBriefing = {
  status: string; scope: string; enabled: boolean; session?: string; written_at?: string; stale?: boolean;
  last_cycle: { session: string; status: string; stage: string; reason?: string | null; failed_steps?: string[];
    attempts?: number; max_attempts?: number } | null;
  items: { key: string; label: string; value: string; state: string; detail: string; screen: string }[];
  sections: Record<string, string[]>;
};

async function loadBriefing(): Promise<MorningBriefing> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/morning-briefing`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Morning briefing unavailable (${response.status})`);
  return readJson(response);
}

const SECTIONS: [string, string][] = [["changed", "What changed overnight"], ["learned", "What the bot learned"],
  ["wrong", "Which predictions were wrong, and why"], ["unusual", "Strategies behaving unusually"],
  ["investigate", "Worth investigating"], ["uncertain", "What remains uncertain"], ["operations", "Operational problems"]];
const MARK: Record<string, string> = { ok: "", watch: "Watch", problem: "Problem", unknown: "Unknown" };

export function MorningBriefingView({ briefing }: { briefing: MorningBriefing }) {
  const cycle = briefing.last_cycle;
  const again = cycle && cycle.attempts != null && cycle.max_attempts != null
    ? cycle.attempts < cycle.max_attempts ? ` It will be tried again (try ${cycle.attempts} of ${cycle.max_attempts} done).`
      : ` It was tried ${cycle.attempts} times and will not be tried again for that session.` : "";
  const failed = cycle?.failed_steps ?? [];
  const stopped = !cycle || cycle.status === "completed" ? null
    : cycle.status === "partial"
      ? `The cycle for ${cycle.session} could not read ${failed.length === 1 ? "one step" : `${failed.length} steps`}${failed.length ? ` (${failed.join(", ")})` : ""}.${again}`
      : `The latest cycle (${cycle.session}) ended ${cycle.status}${cycle.reason ? `: ${cycle.reason}` : ""}.${again}`;
  const below = cycle && cycle.session === briefing.session ? "The briefing below leaves those readings out." : "The briefing below is the last one written.";
  if (briefing.status !== "ok") {
    return <section className="short-monitor" aria-label="Morning briefing">
      <div className="section-heading"><h2><Sunrise size={17} className="mr-2 inline" />Morning briefing</h2></div>
      <p role="status">{!briefing.enabled ? "The overnight research cycle is switched off."
        : "No briefing yet. The overnight research cycle writes the first one after the next market close."}</p>
      {stopped && <p role="alert">{stopped}</p>}
      <p className="section-meta">{briefing.scope}</p>
    </section>;
  }
  return <section className="short-monitor space-y-6" aria-label="Morning briefing">
    <div className="section-heading"><h2><Sunrise size={17} className="mr-2 inline" />Morning briefing</h2>
      <span className="section-meta">after the close of {briefing.session} · research only</span></div>
    {briefing.stale && <p role="alert">This briefing is more than four days old: the overnight cycle has not completed since.</p>}
    {stopped && <p role="alert">{stopped} {below}</p>}
    <div className="short-monitor-table"><table>
      <tbody>{briefing.items.map(item => <tr key={item.key}>
        <th scope="row"><Link href={`/${item.screen}`}>{item.label}</Link></th>
        <td><b>{item.value}</b>{MARK[item.state] ? <small className="ml-2">{MARK[item.state]}</small> : null}</td>
        <td>{item.detail}</td></tr>)}</tbody></table></div>
    {SECTIONS.map(([key, title]) => (briefing.sections[key] ?? []).length > 0 && <div key={key}>
      <h3 className="text-sm font-semibold">{title}</h3>
      <ul className="list-disc pl-5">{briefing.sections[key].map((line, index) => <li key={index}>{line}</li>)}</ul>
    </div>)}
    <p className="section-meta">{briefing.scope}</p>
  </section>;
}

export function MorningBriefingPanel() {
  const query = useQuery({ queryKey: ["morning-briefing"], queryFn: loadBriefing, refetchInterval: 900_000, retry: 1 });
  if (query.error) return <p role="status" className="section-meta">The morning briefing could not be loaded.</p>;
  if (!query.data) return null;
  return <MorningBriefingView briefing={query.data} />;
}
