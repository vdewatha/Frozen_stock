import type { StockMonitoringCheck } from "@/lib/api";

type Window = { hit_rate: number; brier: number; periods: number; sessions: number; predictions: number;
  first_session: string; last_session: string };
export type HorizonReading = {
  horizon_days: number; status: string; reason?: string; evidence_through?: string; comparable_stocks?: number;
  recent?: Window; baseline?: Window; hit_rate_delta?: number; brier_degradation?: number;
  hit_rate_noise?: number; brier_noise?: number; tripped?: string[]; sessions_matured?: number;
  windows?: { sessions_needed: number };
};

const percent = (value: number) => `${(value * 100).toFixed(1)}%`;
const points = (value: number) => `${value > 0 ? "+" : ""}${(value * 100).toFixed(1)} pts`;
const signed = (value: number) => `${value > 0 ? "+" : ""}${value.toFixed(3)}`;

function side(window: Window): string {
  return `${percent(window.hit_rate)} hit rate, Brier ${window.brier.toFixed(3)}; ${window.sessions} sessions `
    + `(${window.first_session} to ${window.last_session}), ${window.periods} periods, ${window.predictions} predictions`;
}

/** What the model-performance check compared: the figures behind its one-word status. */
export function ModelPerformanceEvidence({ check, counted }: { check: StockMonitoringCheck; counted?: number }) {
  const horizons = ((check.details?.horizons as HorizonReading[] | undefined) ?? []);
  const limit = check.threshold as Record<string, number | string>;
  if (!horizons.length) return null;
  return (
    <div className="rounded-md border border-line p-3 text-sm md:col-span-2">
      <div className="font-semibold">Model performance: what was compared</div>
      <p className="mt-1 text-slate-600">
        Whole sessions of predictions, each horizon on its own, the same stocks on both sides, with a gap of one
        horizon between the windows. A breach needs a change beyond the limit (hit rate down
        {" "}{Math.abs(Number(limit.breach_hit_rate_drop) * 100).toFixed(0)} points or Brier up
        {" "}{Number(limit.breach_brier_degradation).toFixed(2)}) and beyond the noise between periods
        ({String(limit.confidence)}). It is counted once for each newly matured session
        {counted ? `: ${counted} in a row so far` : ""}.
      </p>
      <table className="mt-2 w-full text-left text-xs">
        <thead>
          <tr className="text-slate-500">
            <th className="py-1 pr-2">Horizon</th><th className="py-1 pr-2">Status</th><th className="py-1 pr-2">Recent</th>
            <th className="py-1 pr-2">Baseline</th><th className="py-1 pr-2">Change</th><th className="py-1">Noise to clear</th>
          </tr>
        </thead>
        <tbody>
          {horizons.map((item) => (
            <tr className="border-t border-line align-top" key={item.horizon_days}>
              <td className="py-1 pr-2">{item.horizon_days} session{item.horizon_days === 1 ? "" : "s"}</td>
              <td className="py-1 pr-2">{item.status === "unknown" ? "not enough evidence" : item.status}{item.tripped?.length ? ` (${item.tripped.join(", ").replace("_", " ")})` : ""}</td>
              {item.recent && item.baseline ? (
                <>
                  <td className="py-1 pr-2">{side(item.recent)}</td>
                  <td className="py-1 pr-2">{side(item.baseline)}</td>
                  <td className="py-1 pr-2">{points(item.hit_rate_delta ?? 0)}, Brier {signed(item.brier_degradation ?? 0)}</td>
                  <td className="py-1">{((item.hit_rate_noise ?? 0) * 100).toFixed(1)} pts, Brier {(item.brier_noise ?? 0).toFixed(3)}; {item.comparable_stocks} stocks</td>
                </>
              ) : (
                <td className="py-1" colSpan={4}>
                  {item.reason ?? "No reading."}{item.evidence_through ? ` Matured through ${item.evidence_through}.` : ""}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
