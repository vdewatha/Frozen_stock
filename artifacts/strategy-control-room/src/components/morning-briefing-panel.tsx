import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Sunrise } from "lucide-react";
import { Link } from "wouter";
import { API_BASE_URL, authenticatedFetch, readJson } from "@/lib/api";
import { RoleGate } from "@/components/access-control";

export type MorningBriefing = {
  status: string; scope: string; enabled: boolean; session?: string; written_at?: string; stale?: boolean;
  last_cycle: { session: string; status: string; stage: string; reason?: string | null; failed_steps?: string[];
    attempts?: number; max_attempts?: number;
    attempt_log?: { at: string; status: string; failed?: string[]; by?: string }[] } | null;
  items: { key: string; label: string; value: string; state: string; detail: string; screen: string }[];
  sections: Record<string, string[]>;
  readiness_now?: { value: string; tradable: boolean; reason: string | null; checked_at: string };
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

const eastern = (at: string) => new Date(at).toLocaleString("en-US", { timeZone: "America/New_York", month: "short", day: "numeric",
  hour: "numeric", minute: "2-digit" });

export function MorningBriefingView({ briefing }: { briefing: MorningBriefing }) {
  const now = briefing.readiness_now;
  const held = now && !now.tradable
    ? <p role="alert"><b>Right now paper trading is {now.value.toLowerCase()}</b>{now.reason ? `: ${now.reason}` : ""} (checked {eastern(now.checked_at)} ET).
      {briefing.written_at ? ` The briefing below was written ${eastern(briefing.written_at)} ET and does not know about anything since.` : ""}</p> : null;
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
      {held}
      {stopped && <p role="alert">{stopped}</p>}
      <p className="section-meta">{briefing.scope}</p>
    </section>;
  }
  return <section className="short-monitor space-y-6" aria-label="Morning briefing">
    <div className="section-heading"><h2><Sunrise size={17} className="mr-2 inline" />Morning briefing</h2>
      <span className="section-meta">after the close of {briefing.session} · research only</span></div>
    {held}
    {briefing.stale && <p role="alert">This briefing is more than four days old: the overnight cycle has not completed since.</p>}
    {stopped && <p role="alert">{stopped} {below}</p>}
    <div className="short-monitor-table"><table>
      <tbody>{briefing.items.map(item => <tr key={item.key}>
        <th scope="row"><Link href={`/${item.screen}`}>{item.label}</Link></th>
        {item.key === "readiness" && now
          ? <td><b>{now.value} now</b>{now.tradable ? null : <small className="ml-2">Problem</small>}</td>
          : <td><b>{item.value}</b>{MARK[item.state] ? <small className="ml-2">{MARK[item.state]}</small> : null}</td>}
        <td>{item.key === "readiness" && now ? `${now.reason ? `${now.reason}. ` : ""}When written: ${item.value}` : item.detail}</td></tr>)}</tbody></table></div>
    {SECTIONS.map(([key, title]) => (briefing.sections[key] ?? []).length > 0 && <div key={key}>
      <h3 className="text-sm font-semibold">{title}</h3>
      <ul className="list-disc pl-5">{briefing.sections[key].map((line, index) => <li key={index}>{line}</li>)}</ul>
    </div>)}
    <BriefingRuns briefing={briefing} />
    <p className="section-meta">{briefing.scope}</p>
  </section>;
}

/** Every run of the cycle for the latest session: when, how it ended, and who or what started it. */
export function BriefingRuns({ briefing }: { briefing: MorningBriefing }) {
  const runs = briefing.last_cycle?.attempt_log ?? [];
  if (!runs.length) return null;
  return <details><summary className="text-sm">Runs for {briefing.last_cycle!.session} ({runs.length})</summary>
    <ul className="list-disc pl-5 text-sm">{runs.map((run, index) => <li key={index}>
      {eastern(run.at)} ET: {run.status}{run.failed?.length ? `, could not read ${run.failed.join(", ")}` : ""},
      {" "}{!run.by || run.by === "schedule" ? "started by the schedule" : `asked for by ${run.by}`}</li>)}</ul>
  </details>;
}

export async function askForRegeneration(): Promise<string> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/morning-briefing/regenerate`, { method: "POST" });
  if (!response.ok) return `The request was not accepted (${response.status}).`;
  const answer = await readJson<{ status: string; reason?: string }>(response);
  return answer.status === "queued" ? "Queued. The research worker runs the cycle now; it takes about three minutes, then reload."
    : answer.reason ?? "The request was refused.";
}

function Regenerate() {
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  return <p className="section-meta">
    <button type="button" className="focus-ring rounded-md border border-line px-3 py-1 text-sm" disabled={busy}
      onClick={async () => { setBusy(true); try { setNote(await askForRegeneration()); } catch { setNote("The request could not be sent."); } finally { setBusy(false); } }}>
      Run the cycle again</button>
    {note ? <span className="ml-2" role="status">{note}</span>
      : <span className="ml-2">Rebuilds the report for the latest closed session. Not available during the regular session.</span>}
  </p>;
}

export function MorningBriefingPanel() {
  const query = useQuery({ queryKey: ["morning-briefing"], queryFn: loadBriefing, refetchInterval: 60_000, retry: 1 });
  if (query.error) return <p role="status" className="section-meta">The morning briefing could not be loaded.</p>;
  if (!query.data) return null;
  return <><MorningBriefingView briefing={query.data} /><RoleGate requires="admin"><Regenerate /></RoleGate></>;
}
