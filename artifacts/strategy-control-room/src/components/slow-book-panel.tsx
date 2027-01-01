import { useEffect, useState } from "react";
import { Scale } from "lucide-react";

import { RoleGate } from "@/components/access-control";
import { getErrorMessage, getSlowBook, resumeSlowBook, type SlowBook } from "@/lib/api";
import { pollWhileVisible } from "@/lib/poll-while-visible";

const percent = (value: number | null) => (value === null ? "—" : `${(value * 100).toFixed(1)}%`);

/** What the book is doing, in one word and one sentence. */
export function slowBookState(engine: SlowBook["engine"]): { label: string; detail: string } {
  if (!engine.enabled) return { label: "Turned off", detail: "The book is turned off in the settings. It places no orders." };
  if (!engine.paused && engine.held_back) return { label: "Waiting", detail: `It places no orders now: ${engine.held_back}` };
  if (!engine.paused) return { label: "Running", detail: "It rebalances on its planned date each week." };
  return { label: "Paused", detail: "What it holds is kept and nothing is sold. It places no orders until an admin resumes it; it does not resume by itself." };
}

export function SlowBookView({ book }: { book: SlowBook }) {
  const state = slowBookState(book.engine);
  const next = book.schedule?.next;
  return <div className="mt-3 space-y-2 text-xs text-slate-700">
    <p><span className="font-semibold" data-testid="slow-book-state">{state.label}.</span> {state.detail}</p>
    {book.engine.paused ? <p className="text-amber-800">{book.engine.reason}</p> : null}
    {book.engine.paused && book.engine.held_back ? <p>After that it still waits: {book.engine.held_back}</p> : null}
    {!book.engine.paused && book.engine.enabled && !book.engine.held_back && next ? <p>Next date: {next.date}.</p> : null}
    <table className="w-full max-w-md text-left">
      <thead><tr><th>Fund</th><th>Share of the account</th><th>Planned</th></tr></thead>
      <tbody>{Object.entries(book.holdings).map(([symbol, row]) =>
        <tr key={symbol}><td>{symbol}</td><td>{percent(row.weight)}</td><td>{percent(row.target_weight)}</td></tr>)}</tbody>
    </table>
  </div>;
}

/** The VOO/SGOV book holds most of the account and can pause itself at a month's end; this shows it and ends it. */
export function SlowBookPanel() {
  const [book, setBook] = useState<SlowBook | null>(null);
  const [message, setMessage] = useState("Loading the slow book");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function refresh(done = "") {
    try {
      setBook(await getSlowBook());
      setMessage(done);
    } catch (error) {
      setMessage(getErrorMessage(error, "The slow book is unavailable."));
    }
  }
  useEffect(() => {
    void refresh();
    return pollWhileVisible(() => void refresh(), 60_000);
  }, []);

  async function resume() {
    setBusy(true);
    try {
      await resumeSlowBook(reason.trim());
      setReason("");
      await refresh("The slow book is running again.");
    } catch (error) {
      setMessage(getErrorMessage(error, "The slow book was not resumed."));
    } finally {
      setBusy(false);
    }
  }

  return <section className="mt-4 rounded border border-line p-3" data-testid="slow-book-panel">
    <div className="flex items-center gap-2 text-sm font-semibold text-ink"><Scale size={16} className="text-mint" />Slow book (VOO and SGOV)</div>
    {book ? <SlowBookView book={book} /> : null}
    {book?.engine.paused ? <RoleGate requires="admin" className="mt-3 flex flex-wrap gap-2">
      <input aria-label="Reason to resume the slow book" className="focus-ring h-8 min-w-64 rounded border border-line px-2 text-xs"
        placeholder="Why you resume it" maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} />
      <button type="button" className="focus-ring h-8 rounded border border-line px-3 text-xs font-semibold" disabled={busy || reason.trim().length < 3}
        onClick={() => void resume()}>Resume the slow book</button>
    </RoleGate> : null}
    <p className="mt-2 text-xs text-slate-500" role="status" aria-live="polite">{message}</p>
  </section>;
}
