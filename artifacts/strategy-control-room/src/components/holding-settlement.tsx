"use client";

import { useState } from "react";

import { RoleGate } from "@/components/access-control";
import type { HoldingSettlementRequest, HoldingSettlementReview } from "@/lib/api";

/** Cash to confirm for one holding: what the broker reported, plus cash it paid without a record. */
export function likelyCash(review: HoldingSettlementReview, symbol: string): string {
  const reported = Number(review.gone.find((row) => row.symbol === symbol)?.cash_reported ?? 0);
  return (reported + Number(review.cash_unexplained)).toFixed(2);
}

/** A holding that is gone at Alpaca, or a stock nobody bought: a person says what happened. Nothing is settled without this. */
export function HoldingSettlement({ review, busy, onSettle }: {
  review: HoldingSettlementReview; busy: boolean; onSettle: (request: HoldingSettlementRequest) => void;
}) {
  const gone = review.gone[0];
  const [outcome, setOutcome] = useState<HoldingSettlementRequest["outcome"]>(!gone ? "received" : review.appeared.length ? "became" : "paid");
  const [symbol, setSymbol] = useState(gone?.symbol ?? "");
  const [into, setInto] = useState(review.appeared[0]?.symbol ?? "");
  const [cash, setCash] = useState(likelyCash(review, gone?.symbol ?? ""));
  const [day, setDay] = useState("");
  const [newShares, setNewShares] = useState("1");
  const [oldShares, setOldShares] = useState("1");
  const [reason, setReason] = useState("");
  const added = review.appeared.find((row) => row.symbol === into);
  const exchanged = outcome !== "paid";
  const unexplained = Number(review.cash_unexplained);
  const ready = symbol.trim() !== "" && day !== "" && cash.trim() !== "" && Number(cash) >= 0 && reason.trim().length >= 3
    && (!exchanged || (added !== undefined && Number(newShares) > 0 && Number(oldShares) > 0));
  const input = "focus-ring h-9 rounded-md border border-amber-300 bg-white px-2 text-sm";
  return (
    <div className="grid w-full gap-2 rounded-md border border-amber-300 bg-amber-50 p-3 text-xs text-amber-950" data-testid="holding-settlement">
      <div className="font-semibold">
        {[...review.gone.map((row) => `${row.shares} ${row.symbol} are gone at Alpaca`),
          ...review.appeared.map((row) => `${row.shares} ${row.symbol} were added without a purchase`)].join("; ")}
      </div>
      <p>
        This happens when a company is bought, renamed, split up or taken off the exchange. Trading stays halted until you say what
        happened.{unexplained !== 0 ? ` Cash also differs by $${unexplained.toFixed(2)}.` : ""}
      </p>
      <RoleGate requires="admin" className="flex flex-wrap items-end gap-2">
        <label className="grid gap-1">What happened
          <select className={input} onChange={(event) => setOutcome(event.target.value as HoldingSettlementRequest["outcome"])} value={outcome}>
            {review.gone.length ? <option value="paid">Shares paid out in cash, or worthless</option> : null}
            {review.gone.length && review.appeared.length ? <option value="became">Became another stock</option> : null}
            {review.appeared.length ? <option value="received">New stock added, old one kept</option> : null}
          </select>
        </label>
        {outcome === "received" ? (
          <label className="grid gap-1">Stock it came from<input className={`${input} w-24`} onChange={(event) => setSymbol(event.target.value.toUpperCase())} value={symbol} /></label>
        ) : (
          <label className="grid gap-1">Stock that is gone
            <select className={input} onChange={(event) => { setSymbol(event.target.value); setCash(likelyCash(review, event.target.value)); }} value={symbol}>
              {review.gone.map((row) => <option key={row.symbol} value={row.symbol}>{row.symbol}</option>)}
            </select>
          </label>
        )}
        {exchanged ? (
          <>
            <label className="grid gap-1">New stock
              <select className={input} onChange={(event) => setInto(event.target.value)} value={into}>
                {review.appeared.map((row) => <option key={row.symbol} value={row.symbol}>{row.symbol}</option>)}
              </select>
            </label>
            <label className="grid gap-1">New shares<input className={`${input} w-20`} inputMode="decimal" onChange={(event) => setNewShares(event.target.value)} value={newShares} /></label>
            <label className="grid gap-1">for old shares<input className={`${input} w-20`} inputMode="decimal" onChange={(event) => setOldShares(event.target.value)} value={oldShares} /></label>
          </>
        ) : null}
        <label className="grid gap-1">Cash received ($)<input className={`${input} w-28`} inputMode="decimal" onChange={(event) => setCash(event.target.value)} value={cash} /></label>
        <label className="grid gap-1">Day it took effect<input className={input} onChange={(event) => setDay(event.target.value)} type="date" value={day} /></label>
        <label className="grid flex-1 gap-1">What you know about it<input className={`${input} w-full`} maxLength={500} onChange={(event) => setReason(event.target.value)} value={reason} /></label>
        <button
          className="focus-ring h-9 rounded-md border border-amber-400 bg-white px-3 text-sm font-semibold disabled:opacity-60"
          disabled={busy || !ready}
          onClick={() => onSettle({
            outcome, symbol: symbol.trim(), cash_received: cash.trim(), effective_date: day, reason: reason.trim(),
            ...(exchanged && added ? { into_symbol: added.symbol, into_shares: added.shares, new_shares: newShares, old_shares: oldShares } : {}),
          })}
          type="button"
        >
          Settle this holding
        </button>
      </RoleGate>
    </div>
  );
}
