import { useQuery } from "@tanstack/react-query";
import { Scale } from "lucide-react";
import { API_BASE_URL, authenticatedFetch, getErrorMessage, readJson } from "@/lib/api";

export type AccountingReconstruction = {
  status: string; reason?: string; scope: string; confidence_meanings: Record<string, string>;
  account?: { broker: string; reconciled_by_the_app: boolean; app_reports_unexplained_residual: boolean };
  period?: { from: string; to: string; snapshot_days: number; activities: number; activities_unread: number };
  summary?: { unresolved: number; explained: number; first_unresolved_date: string | null; opening_cash_implied: string | null;
    unrealized_check_difference: string | null; headline_profit: string | null; profit_with_unpaid_dividends: string | null };
  figures: { name: string; value: string | null; confidence: string; source: string; as_of?: string }[];
  discrepancies: { kind: string; what: string; first_date: string | null; amount: string | null; share_of_starting_equity_pct: number | null;
    effect: string; status: string; confidence: string }[];
  daily: { day: string; broker_cash: string | null; rebuilt_cash: string | null; cash_difference: string | null; broker_equity: string | null;
    rebuilt_equity: string | null; equity_difference: string | null }[];
};

async function loadReconstruction(): Promise<AccountingReconstruction> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/accounting-reconstruction`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Account rebuild unavailable (${response.status})`);
  return readJson(response);
}

const money = (value: string | null | undefined) => {
  if (value === null || value === undefined) return "n/a";
  const amount = Number(value);
  return `${amount < 0 ? "−" : ""}$${Math.abs(amount).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
};
const LABEL: Record<string, string> = { exact: "Exact", approximate: "Approximate", modelled: "Modelled", by_subtraction: "By subtraction" };
const KIND: Record<string, string> = { cash: "Cash", activity: "Unread record", funding: "Funding", position: "Shares", fill: "Fills",
  dividend: "Dividends", report: "Reported profit" };

export function AccountingReconstructionView({ report }: { report: AccountingReconstruction }) {
  if (report.status !== "ok" || !report.summary || !report.period) {
    return <div className="short-monitor space-y-8"><section>
      <div className="section-heading"><h2><Scale size={17} className="mr-2 inline" />Account rebuilt from broker records</h2></div>
      <p role="status">{report.status === "no account" ? "No paper account has been set up." : report.status === "no snapshots"
        ? "The broker's equity has not been recorded yet." : report.reason ?? "The rebuild is unavailable."}</p>
      <p className="section-meta">{report.scope}</p></section></div>;
  }
  const { summary, period } = report;
  const open = report.discrepancies.filter(item => item.status === "unresolved");
  const explained = report.discrepancies.filter(item => item.status !== "unresolved");
  const used = [...new Set(report.figures.map(row => row.confidence))];
  return <div className="short-monitor space-y-8">
    <section>
      <div className="section-heading"><h2><Scale size={17} className="mr-2 inline" />Account rebuilt from broker records</h2>
        <span className="section-meta">{period.from.slice(0, 10)} to {period.to} · {period.activities.toLocaleString("en-US")} broker activities · nothing is corrected here</span></div>
      <p role={summary.unresolved ? "alert" : undefined}><b>{summary.unresolved === 0
        ? "The broker's records and the app's figures agree: no unresolved difference."
        : `${summary.unresolved} unresolved ${summary.unresolved === 1 ? "difference" : "differences"} between the broker's records and the app, the first on ${summary.first_unresolved_date ?? "an unknown date"}.`}</b>
        {summary.explained > 0 && ` ${summary.explained} more ${summary.explained === 1 ? "is" : "are"} explained.`}</p>
      {summary.profit_with_unpaid_dividends !== null && summary.explained > 0 &&
        <p>With the dividends the paper broker did not pay, profit would be {money(summary.profit_with_unpaid_dividends)}.</p>}
      {period.activities_unread > 0 && <p role="alert">{period.activities_unread} broker {period.activities_unread === 1 ? "activity" : "activities"} could not be read and are left out of every figure below.</p>}
      <p className="section-meta">{report.scope}</p>
    </section>

    <section>
      <div className="section-heading"><h2>Unresolved</h2><span className="section-meta">each with the first day it appears and what it distorts</span></div>
      {open.length ? <div className="short-monitor-table"><table>
        <thead><tr><th>What</th><th>First day</th><th>Amount</th><th>Of starting equity</th><th>What it affects</th></tr></thead>
        <tbody>{open.map((item, index) => <tr key={index}>
          <th scope="row">{KIND[item.kind] ?? item.kind}<small className="block font-normal">{item.what}</small></th>
          <td>{item.first_date ?? "n/a"}</td><td>{money(item.amount)}</td>
          <td>{item.share_of_starting_equity_pct === null ? "n/a" : `${item.share_of_starting_equity_pct}%`}</td><td>{item.effect}</td>
        </tr>)}</tbody></table></div> : <p className="section-meta">Nothing unresolved.</p>}
    </section>

    {explained.length > 0 && <section>
      <div className="section-heading"><h2>Explained</h2><span className="section-meta">known causes, kept on the page</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>What</th><th>First day</th><th>Amount</th><th>Why it is not an error</th></tr></thead>
        <tbody>{explained.map((item, index) => <tr key={index}>
          <th scope="row">{KIND[item.kind] ?? item.kind}<small className="block font-normal">{item.what}</small></th>
          <td>{item.first_date ?? "n/a"}</td><td>{money(item.amount)}</td><td>{item.effect}</td>
        </tr>)}</tbody></table></div>
    </section>}

    <section>
      <div className="section-heading"><h2>The figures and how far to trust each</h2>
        <span className="section-meta">change in equity less money paid in = realized + unrealized + dividends + interest − fees</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Figure</th><th>Amount</th><th>Confidence</th><th>Where it comes from</th></tr></thead>
        <tbody>{report.figures.map(row => <tr key={row.name}><th scope="row">{row.name}</th><td>{money(row.value)}</td>
          <td>{LABEL[row.confidence] ?? row.confidence}</td><td>{row.source}</td></tr>)}</tbody></table></div>
      {used.map(key => <p className="section-meta" key={key}>{report.confidence_meanings[key]}</p>)}
      {summary.unrealized_check_difference !== null && <p className="section-meta">Unrealized profit two ways differ by {money(summary.unrealized_check_difference)}: the gap between the broker's valuation and the stored daily closes.</p>}
    </section>

    <section>
      <div className="section-heading"><h2>Day by day</h2><span className="section-meta">the broker's last snapshot of each day against the rebuild · newest first</span></div>
      <div className="short-monitor-table"><table>
        <thead><tr><th>Day</th><th>Broker cash</th><th>Rebuilt cash</th><th>Difference</th><th>Broker equity</th><th>Rebuilt equity</th><th>Difference</th></tr></thead>
        <tbody>{report.daily.map(row => <tr key={row.day}><th scope="row">{row.day}</th><td>{money(row.broker_cash)}</td><td>{money(row.rebuilt_cash)}</td>
          <td>{money(row.cash_difference)}</td><td>{money(row.broker_equity)}</td><td>{money(row.rebuilt_equity)}</td><td>{money(row.equity_difference)}</td></tr>)}</tbody></table></div>
      <p className="section-meta">Cash is exact. Rebuilt equity uses the stored daily close, so a difference there on its own is expected.</p>
    </section>
  </div>;
}

export function AccountingReconstructionPanel() {
  const query = useQuery({ queryKey: ["accounting-reconstruction"], queryFn: loadReconstruction, refetchInterval: 900_000, retry: 1 });
  if (query.error) return <p role="alert" className="workspace-error">{getErrorMessage(query.error, "Account rebuild unavailable")}</p>;
  if (!query.data) return <p role="status">Rebuilding the account from broker records...</p>;
  return <AccountingReconstructionView report={query.data} />;
}
