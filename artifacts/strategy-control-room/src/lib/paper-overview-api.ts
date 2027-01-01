import { API_BASE_URL, authenticatedFetch, ApiError, readJson } from "./api";

export type AttributionIssueCode =
  | "external_orders" | "missing_order_link" | "unowned_fills" | "quantity_mismatch" | "no_fill_history";
export type AttributionIssue = {
  code: AttributionIssueCode;
  fills: number;
  quantity: string | null;
  detail: string;
  proposed_review: string;
};
export type AttributionEvidence = {
  broker_quantity: string;
  fill_count: number;
  /** Fills before the symbol was last flat; they do not bear on the current holding. */
  earlier_fill_count?: number;
  /** Shares held by the cost probe (owned by the probe, not a strategy). */
  probe_quantity?: string;
  strategy_net_quantity: string;
  fill_net_quantity: string;
  unexplained_quantity: string;
  issues: AttributionIssue[];
  summary: string;
  owner_assigned_automatically: false;
};
export type OverviewPosition = {
  symbol: string;
  quantity: string;
  entry_price: string | null;
  current_price: string | null;
  market_value: string | null;
  unrealized_pl: string | null;
  unrealized_pl_pct: number | null;
  /** The broker's own mark-to-market before fees; shown when the fee-verified value is masked. */
  broker_unrealized_pl?: string | null;
  broker_unrealized_pl_pct?: number | null;
  observed_at: string | null;
  attribution: "attributed" | "multiple" | "cost_probe" | "unknown";
  strategy: string | null;
  strategy_ids: number[];
  attribution_evidence: AttributionEvidence;
  entry_at: string | null;
  sessions_held: number | null;
  horizon_sessions: number | null;
  /**
   * "lot" (this holding's lot), "lots" (shared by its lots), "strategy_time_stop" (owner strategy policy),
   * "target_weight" (slow book: held to target, no time stop) or "cost_probe" (sold by the probe).
   */
  horizon_source?: "lot" | "lots" | "strategy_time_stop" | "target_weight" | "cost_probe" | null;
  exit_intent: string | null;
  stop_price: string | null;
  /** Shares without a working stop-loss ("No stop-loss"); empty when all are covered or none is due. */
  stop_warning?: string | null;
};
export type OverviewStrategy = {
  id: number; name: string; status: string;
  open_positions: number; position_limit: number | null;
  last_signal: { action: string; symbol: string; at: string | null; withheld: boolean | null; reason: string | null } | null;
};
/** Whole-account result since the first recorded equity, against the same money held in the index fund. */
export type OverviewHeadline = {
  status: "ok" | "unavailable";
  reason?: string | null;
  benchmark_symbol?: string;
  start_at?: string;
  days?: number;
  start_equity?: string;
  equity?: string;
  net_funding?: string;
  profit?: string;
  return_pct?: number;
  basis?: string;
  benchmark?: {
    status: "ok" | "unavailable"; reason?: string;
    from_date?: string; to_date?: string; return_pct?: number; profit?: string;
    includes_dividends?: boolean; basis?: string;
  } | null;
  versus_benchmark?: { profit: string; return_pct_points: number; ahead: boolean } | null;
  invested?: { stocks_pct: number; bills_pct: number; note: string | null };
  unpaid_distributions?: { amount: string; entries: number; symbols: string[]; profit_with_distributions: string; note: string };
};
export type DecisionSummary = {
  count: number; mean_pct: number | null; low_pct: number | null; high_pct: number | null;
  verdict: "better" | "worse" | "no_difference" | "too_few" | "none";
};

/** Did the candidate pick better trades than a fair same-day alternative? Diagnostic only. */
export type DecisionDiagnostic = {
  status: "ok" | "unavailable"; reason?: string; scope: string;
  model_trades?: number; universe_size?: number; minimum_pairs_for_verdict?: number;
  vs_market?: DecisionSummary;
  differing?: DecisionSummary & { same_pick: number };
  timing?: { trade_day_market_pct: number | null; any_day_market_pct: number };
};

type EvidenceGroup = { group: string; trades: number; net_pct: number | null; excess_pct: number | null };

/** Across every trained model: does the pick keep adding value, and where do results come from? Diagnostic only. */
export type DecisionEvidence = {
  status: "ok" | "unavailable"; reason?: string | null; scope: string;
  models?: number; from?: string | null; through?: string | null;
  sequential?: {
    count: number; mean_pct: number | null; low_pct: number | null; high_pct: number | null;
    effective_count?: number; serial_correlation?: number | null;
    evidence_ratio: number | null; evidence_needed: number; minimum_trades: number;
    verdict: "adds_value" | "loses_value" | "undecided" | "collecting" | "none";
    models_with_trades: number; models_ahead: number; first_half_pct: number | null; second_half_pct: number | null;
  };
  attribution?: {
    trades: number;
    split?: { net_pct: number | null; market_pct: number | null; selection_pct: number | null; any_day_market_pct: number | null };
    confidence?: EvidenceGroup[]; market_days?: EvidenceGroup[];
    losses?: { trades: number; universe_also_fell: number; pick_trailed_universe: number };
    best_symbols?: { symbol: string; trades: number; total_net_pct: number }[];
    worst_symbols?: { symbol: string; trades: number; total_net_pct: number }[];
    signals?: { signal: string; high_trades: number; low_trades: number; high_excess_pct: number; low_excess_pct: number; gap_pct: number; t: number; verdict: "too_few" | "high_better" | "low_better" | "no_difference" }[];
    signals_known_for?: number;
  };
};

export type OverviewDay = {
  session: string;
  is_today: boolean;
  account?: { change: number; equity: number; from: string; to: string; unpaid_dividends: number } | null;
  orders: { buy: number; sell: number; not_filled: number };
  trades: { symbol: string; side: "buy" | "sell"; quantity: string; price: string; strategy: string | null; exit: string | null; at: string }[];
  buys: {
    sent: string[];
    already_held: string[];
    research_only: number;
    skipped: number;
    skipped_by_reason: { code: string; label: string; symbols: string[] }[];
  };
};

export type PaperOverview = {
  generated_at: string;
  mode: "paper";
  session: { state: "open" | "closed"; opens_at: string | null; closes_at: string | null; entry_start: string | null; entry_end: string | null };
  bot: { state: string; reason: string | null; kill_switch: boolean | null; mandate_status: string | null };
  learning?: {
    status: string; stage: string | null; reason: string | null; attempt: string | null;
    research_only: boolean; cutoff: string | null; trained_days_ago: number | null; bound_days_old: number | null;
    ledger: { verified: boolean; research_ready: boolean; missing_fees: number | null; broker_reports_fill_fees?: boolean | null; paper_eligible?: boolean };
    comparison: {
      from: string; through: string; model_trades: number; baseline_trades: number;
      model_mean_pct: number | null; stress_mean_pct: number | null; baseline_mean_pct: number | null;
      paper: { closed: number; known_costs: number; mean_net_pct: number | null; mean_gross_pct: number | null };
      market: { symbol: string; recent_return_pct: number; recent_daily_vol_pct: number; prior_daily_vol_pct: number } | null;
      decisions?: DecisionDiagnostic | null;
    } | null;
    evidence?: DecisionEvidence | null;
  };
  decisions?: {
    blockers: string[];
    changed_at: string | null;
    buys: { symbol: string; strategy: string | null; status: string; reason: string | null }[];
  };
  day?: OverviewDay | null;
  bounds: { starts_at: string | null; ends_at: string | null; max_positions: number | null; max_gross: string | null; per_symbol: string | null };
  account: { status: string; last_reconciled_at: string | null; stale: boolean; equity: string | null; cash: string | null; exposure: string | null; exposure_pct: number | null; pnl_verified: boolean; broker_unrealized_pl?: string | null };
  headline?: OverviewHeadline;
  equity_curve: { observed_at: string | null; equity: string | null }[];
  positions: OverviewPosition[];
  strategies: OverviewStrategy[];
  research_count: number;
  activity: { id: string; kind: "buy" | "sell" | "withheld"; symbol: string; strategy: string | null; at: string | null; detail: string; repeats?: number }[];
};

export async function getPaperOverview(): Promise<PaperOverview> {
  const response = await authenticatedFetch(`${API_BASE_URL}/stock-paper/overview`, { cache: "no-store" });
  if (!response.ok) throw new ApiError(response.status, "Paper overview unavailable");
  return readJson<PaperOverview>(response);
}
