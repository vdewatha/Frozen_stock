import { useQuery } from "@tanstack/react-query";
import { CalendarClock } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

export type OutlookRow = {
  part: string; question: string; have: number; needed: number; unit: string; since: string | null;
  state: "answered" | "enough" | "date" | "out_of_reach" | "no_pace" | "nothing_yet";
  earliest: string | null; answer: string | null; note: string | null;
};
export type LearningOutlook = { generated_at: string; rows: OutlookRow[]; unread: { part: string; error: string }[] };

async function loadOutlook(): Promise<LearningOutlook> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/learning-outlook`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Learning outlook unavailable (${response.status})`);
  return readJson(response);
}

const day = (value: string) => new Date(`${value.slice(0, 10)}T12:00:00Z`);

/** The further away, the vaguer: a pace measured over weeks says little about a month five years from now. */
export function when(row: OutlookRow, now: string): string {
  if (row.state === "answered") return "Answered";
  if (row.state === "enough") return "Enough now";
  if (row.state === "nothing_yet") return "No date: nothing counted yet";
  if (row.state === "no_pace") return "No date: too little to see a pace";
  if (row.state === "out_of_reach" || !row.earliest) return "Not reachable at this pace";
  const months = (day(row.earliest).getTime() - day(now).getTime()) / (30.4 * 86_400_000);
  return `About ${day(row.earliest).toLocaleDateString("en-US", { timeZone: "UTC", year: "numeric", ...(months <= 24 ? { month: "long" } : {}) })}`;
}

export function LearningOutlookView({ outlook }: { outlook: LearningOutlook }) {
  return <div className="short-monitor"><section>
    <div className="section-heading"><h2><CalendarClock size={17} className="mr-2 inline" />When can we know?</h2>
      <span className="section-meta">evidence per question</span></div>
    <p className="section-meta">No answer before the date shown is normal. The date is an estimate from the pace so far. It says when there is enough evidence, not that the answer will be clear.</p>
    {outlook.rows.length ? <div className="short-monitor-table"><table>
      <thead><tr><th>Question</th><th>Evidence</th><th>Enough evidence</th></tr></thead>
      <tbody>{outlook.rows.map(row => <tr key={`${row.part}-${row.question}`}>
        <th scope="row">{row.question}<small className="block font-normal">{row.part}{row.since ? ` · since ${row.since}` : ""}</small></th>
        <td>{Math.floor(row.have)} of {row.needed}<small className="block">{row.unit}</small></td>
        <td>{when(row, outlook.generated_at)}{row.answer && <small className="block">{row.answer}</small>}{row.note && <small className="block">{row.note}</small>}</td>
      </tr>)}</tbody></table></div> : <p className="section-meta">Nothing is being measured yet.</p>}
    {outlook.unread.length > 0 && <p role="alert" className="workspace-error">Could not be read: {outlook.unread.map(item => item.part).join(", ")}.</p>}
  </section></div>;
}

export function LearningOutlookPanel() {
  const query = useQuery({ queryKey: ["learning-outlook"], queryFn: loadOutlook, refetchInterval: 900_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Learning outlook unavailable")}</p>;
  if (!query.data) return <p role="status">Loading when each answer can come...</p>;
  return <LearningOutlookView outlook={query.data} />;
}
