import React from "react";

/** One tap used to take every stop-loss away or sell everything, while the milder kill switch asked first. */
export function AskFirst({ asking, busy, onYes, onNo }: {
  asking: "none" | "positions" | null;
  busy: boolean;
  onYes: (policy: "none" | "positions") => void;
  onNo: () => void;
}) {
  if (!asking) return null;
  const flatten = asking === "positions";
  return (
    <div className="flex w-full flex-wrap items-center gap-2 rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-950" data-testid="ask-before-cancel" role="alertdialog">
      <span className="flex-1">{flatten
        ? "This removes every stop-loss and sells every holding. Go ahead?"
        : "This removes every stop-loss and keeps the holdings. Go ahead?"}</span>
      <button className="focus-ring h-9 rounded-md bg-coral px-3 font-semibold text-white disabled:opacity-60" disabled={busy} onClick={() => onYes(asking)} type="button">
        {flatten ? "Yes, sell everything" : "Yes, cancel orders"}
      </button>
      <button className="focus-ring h-9 rounded-md border border-line bg-white px-3" onClick={onNo} type="button">No</button>
    </div>
  );
}
