import React from "react";
import test from "node:test";
import assert from "node:assert/strict";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { Router } from "wouter";
import { AttributionEvidenceBlock, DayPanel, DecisionLines, EvidenceLines, PaperOverviewPanel } from "./paper-overview-panel";
import type { AttributionEvidence, PaperOverview } from "@/lib/paper-overview-api";

const ownedEvidence: AttributionEvidence = {
  broker_quantity: "32", fill_count: 1, strategy_net_quantity: "32", fill_net_quantity: "32", unexplained_quantity: "0",
  issues: [], summary: "1 fill from strategy orders net exactly to the broker quantity of 32.", owner_assigned_automatically: false,
};
const externalEvidence: AttributionEvidence = {
  broker_quantity: "32", fill_count: 2, strategy_net_quantity: "0", fill_net_quantity: "30", unexplained_quantity: "2",
  issues: [
    { code: "external_orders", fills: 2, quantity: "30", detail: "2 fills netting 30 shares came from broker orders submitted outside this app and imported during reconciliation; no strategy placed them.", proposed_review: "Confirm who submitted these broker orders; ownership can only be added through an explicit, reviewed attribution record." },
    { code: "quantity_mismatch", fills: 0, quantity: null, detail: "Persisted fills net 30 shares but the broker reports 32; 2 shares are not covered by same-account fill history.", proposed_review: "Compare broker activity history with the imported fill window; missing fills enter only through reconciliation review, never by assumption." },
  ],
  summary: "2 fills netting 30 shares came from broker orders submitted outside this app and imported during reconciliation; no strategy placed them. Persisted fills net 30 shares but the broker reports 32; 2 shares are not covered by same-account fill history.",
  owner_assigned_automatically: false,
};

const overview: PaperOverview = {
  generated_at: "2026-10-30T14:30:00Z",
  mode: "paper",
  session: { state: "open", opens_at: null, closes_at: null, entry_start: null, entry_end: null },
  bot: { state: "unknown", reason: null, kill_switch: null, mandate_status: "active" },
  bounds: { starts_at: null, ends_at: null, max_positions: 4, max_gross: "40000", per_symbol: null },
  account: { status: "available", last_reconciled_at: "2026-10-30T14:20:00Z", stale: false, equity: "50842.16", cash: "1234.50", exposure: "49607.66", exposure_pct: 97.57, pnl_verified: false, broker_unrealized_pl: "206.08" },
  positions: [{
    symbol: "NVDA", quantity: "32", entry_price: "118.42", current_price: "124.86", market_value: "3995.52",
    unrealized_pl: "206.08", unrealized_pl_pct: 5.43, observed_at: "2026-10-30T14:20:00Z",
    attribution: "attributed", strategy: "Channel Breakout", strategy_ids: [8], attribution_evidence: ownedEvidence, entry_at: "2026-10-21T13:42:00Z",
    sessions_held: 7, horizon_sessions: 20, exit_intent: "Horizon exit", stop_price: "113.68",
  }],
  strategies: [{
    id: 8, name: "Channel Breakout", status: "paper_trading_active", open_positions: 1, position_limit: null,
    last_signal: { action: "BUY", symbol: "NVDA", at: "2026-10-30T13:42:00Z", withheld: true, reason: "Entry window closed" },
  }],
  research_count: 1,
  equity_curve: [],
  activity: [{ id: "event-1", kind: "withheld", symbol: "AAPL", strategy: null, at: null, detail: "Entry window closed" }],
};

test("Overview separates current blockers from the last BUY decisions", () => {
  const html = render({ ...overview, decisions: {
    blockers: ["Monitor heartbeat is stale"], changed_at: overview.generated_at,
    buys: [{symbol: "SPY", strategy: "Pullback", status: "blocked", reason: "Daily limit reached"}],
  }});
  assert.match(html, /Monitor heartbeat is stale/);
  assert.match(html, /Daily limit reached/);
  assert.match(html, /0 of 1 submitted/);
});

function render(data: PaperOverview): string {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["paper-overview"], data);
  const html = renderToStaticMarkup(<Router ssrPath="/"><QueryClientProvider client={client}><PaperOverviewPanel /></QueryClientProvider></Router>);
  client.clear();
  return html;
}

test("paper overview renders API holdings and nullable schedule and limit values", () => {
  const html = render(overview);
  assert.match(html, /Open positions <span>1<\/span>/);
  assert.match(html, /NVDA/);
  assert.match(html, /\$118\.42/);
  assert.match(html, /\$124\.86/);
  assert.match(html, /7 \/ 20 sessions/);
  assert.match(html, /Unknown max/);
  // The per-strategy cap is enforced for approved strategies only, so no other row quotes one.
  const trial = render({ ...overview, strategies: [{ ...overview.strategies[0], status: "paper_trading_candidate", position_limit: 5 }] });
  assert.match(trial, /1 attributed<\/small>/);
  assert.doesNotMatch(html, /Next eval|NEXT EVALUATION/);
  assert.match(html, /BUY withheld · entry window/);
  assert.match(html, /OPEN P\/L<\/small><strong class="ov-unverified">\+\$206\.08<\/strong><em>Broker marks · before fees/);
  assert.match(html, /Mandate: active/);
});

test("a holding without a stop-loss says so beside its planned exit, in the table and on a phone", () => {
  const html = render({ ...overview, positions: [{ ...overview.positions[0], stop_warning: "No stop-loss" }] });
  assert.match(html, /Horizon exit/);
  assert.equal(html.match(/No stop-loss/g)?.length, 2);
  assert.doesNotMatch(render(overview), /stop-loss/i);
});

test("labels that used to read Unknown say what is true instead", () => {
  const probe: PaperOverview["positions"][number] = {
    ...overview.positions[0], symbol: "QQQ", quantity: "1", attribution: "cost_probe", strategy: "Cost probe", strategy_ids: [],
    unrealized_pl: null, unrealized_pl_pct: null, broker_unrealized_pl: "4.61", broker_unrealized_pl_pct: 0.68,
    sessions_held: null, horizon_sessions: null, horizon_source: "cost_probe", exit_intent: "Probe sell at the next probe tick",
    attribution_evidence: { ...ownedEvidence, broker_quantity: "1", strategy_net_quantity: "0", probe_quantity: "1", summary: "The 1-share holding is the cost probe's own." },
  };
  const book: PaperOverview["positions"][number] = {
    ...overview.positions[0], symbol: "VOO", strategy: "Passive Arm", sessions_held: 2, horizon_sessions: null,
    horizon_source: "target_weight", exit_intent: "Held at target weight · rebalanced by the slow book",
  };
  const html = render({
    ...overview,
    bot: { ...overview.bot, mandate_status: null },
    positions: [probe, book],
    strategies: [
      { ...overview.strategies[0], last_signal: { action: "HOLD", symbol: "XOM", at: null, withheld: null, reason: null } },
      { ...overview.strategies[0], id: 9, name: "Market Hedge", last_signal: null },
    ],
  });
  assert.match(html, /Cost probe/);
  assert.match(html, /\+\$4\.61/);
  assert.match(html, /\+0\.68% · before fees/);
  assert.match(html, /Probe round trip/);
  assert.match(html, /2 held · no time stop/);
  assert.match(html, /rebalanced by the slow book/);
  assert.match(html, /No entry · HOLD/);
  assert.match(html, /No signal yet/);
  assert.match(html, /No mandate/);
  assert.doesNotMatch(html, /Unattributed<\/strong>|horizon Unknown|Mandate status unknown|Stop Unknown/);
});

test("an empty API position list has an explicit empty state", () => {
  const html = render({ ...overview, positions: [] });
  assert.match(html, /No open positions/);
  assert.doesNotMatch(html, /class="ov-symbol">NVDA/);
});

test("unknown attribution and stale values are explicitly warned, with null P\/L unverified", () => {
  const position = { ...overview.positions[0], attribution: "unknown" as const, strategy: null, strategy_ids: [], attribution_evidence: externalEvidence };
  const html = render({
    ...overview,
    positions: [position],
    account: { ...overview.account, stale: true, equity: null, cash: null, exposure: null, exposure_pct: null, broker_unrealized_pl: null, pnl_verified: false },
  });
  assert.match(html, /Unattributed/);
  assert.match(html, /submitted outside this app/);
  assert.match(html, /last known holdings/i);
  assert.match(html, /Stale account values shown as last known/);
  assert.match(html, /OPEN P\/L<\/small><strong class="ov-unverified">Unknown<\/strong><em>No broker marks/);
  assert.doesNotMatch(html, /\$0\.00/);
});

test("invalid nullable decimal strings never become fabricated zero amounts", () => {
  const position = { ...overview.positions[0], current_price: null, unrealized_pl: null, stop_price: null };
  const html = render({ ...overview, positions: [position] });
  assert.match(html, /<small>MARK<\/small><strong>Unknown<\/strong>/);
  assert.match(html, /<td class="numeric ov-number">Unknown<\/td>/);
  assert.match(html, /class="ov-unknown">Unverified<\/strong>/);
  assert.doesNotMatch(html, /\$0\.00|\$NaN/);
});

test("equity history is empty-stated without snapshots and labelled last-known when not reconciled", () => {
  assert.match(render(overview), /No equity history yet/);
  const html = render({
    ...overview,
    account: { ...overview.account, status: "halted" },
    equity_curve: [{ observed_at: "2026-10-30T14:00:00Z", equity: "99999.93" }, { observed_at: null, equity: "1" }, { observed_at: "2026-10-30T15:00:00Z", equity: null }],
  });
  assert.match(html, /Account status: halted\. Showing last known broker snapshots/);
  assert.doesNotMatch(html, /No equity history yet/);
});

test("expanded attribution evidence names each diagnostic and its proposed review without assigning an owner", () => {
  const position = { ...overview.positions[0], attribution: "unknown" as const, strategy: null, strategy_ids: [], attribution_evidence: externalEvidence };
  const html = renderToStaticMarkup(<AttributionEvidenceBlock position={position} overview={overview} />);
  assert.match(html, /Unattributed — imported external orders, quantity mismatch/);
  assert.match(html, /2 same-account fills in the current holding · strategy fills net 0 of 32 broker shares · 2 not covered by fill history/);
  assert.match(html, /Imported external orders<\/b> \(2 fills\)/);
  assert.match(html, /Quantity mismatch<\/b>: Persisted fills net 30/);
  assert.match(html, /Proposed review \(not performed\): Confirm who submitted/);
  assert.match(html, /No owner is inferred from signals or assigned automatically/);
  assert.doesNotMatch(html, /Channel Breakout/);
  const owned = renderToStaticMarkup(<AttributionEvidenceBlock position={overview.positions[0]} overview={overview} />);
  assert.match(owned, /Attribution: <b>Channel Breakout<\/b>/);
  assert.match(owned, /net exactly to the broker quantity/);
  assert.doesNotMatch(owned, /Proposed review/);
});

test("the headline sets the account's profit against the same money held in the index", () => {
  const html = render({ ...overview, headline: {
    status: "ok", benchmark_symbol: "VOO", start_at: "2026-09-11T15:00:00Z", days: 87,
    start_equity: "100000.00", equity: "99192.00", net_funding: "0.00", profit: "-808.00", return_pct: -0.808,
    basis: "Broker-reported paper equity.",
    benchmark: { status: "ok", from_date: "2026-09-11", to_date: "2026-12-07", return_pct: 6.0099, profit: "6009.90", includes_dividends: true, basis: "Held in VOO." },
    versus_benchmark: { profit: "-6817.90", return_pct_points: -6.8179, ahead: false },
  } });
  assert.match(html, /Profit against holding VOO/);
  assert.match(html, /PAPER ACCOUNT<\/small><strong class="ov-negative">−\$808\.00<\/strong><em>-0\.81% on \$100,000\.00<\/em>/);
  assert.match(html, /SAME MONEY IN VOO<\/small><strong class="ov-positive">\+\$6,009\.90<\/strong><em>\+6\.01% · dividends included/);
  assert.match(html, /DIFFERENCE<\/small><strong class="ov-negative">−\$6,817\.90<\/strong><em>Behind holding VOO · -6\.82 pts/);
});

test("dividends the paper broker did not pay are named in the difference", () => {
  const html = render({ ...overview, headline: {
    status: "ok", benchmark_symbol: "VOO", start_at: "2026-09-11T15:00:00Z", days: 90,
    start_equity: "100000.00", equity: "99220.30", net_funding: "0.00", profit: "-779.70", return_pct: -0.7797,
    basis: "Broker-reported paper equity.",
    benchmark: { status: "ok", from_date: "2026-09-11", to_date: "2026-12-09", return_pct: -4.9487, profit: "-4948.65", includes_dividends: true, basis: "Held in VOO." },
    versus_benchmark: { profit: "4339.62", return_pct_points: 4.3396, ahead: true },
    unpaid_distributions: { amount: "170.67", entries: 1, symbols: ["SGOV"], profit_with_distributions: "-609.03", note: "Dividends the paper broker did not pay in cash." },
  } });
  assert.match(html, /PAPER ACCOUNT<\/small><strong class="ov-negative">−\$779\.70<\/strong>/);
  assert.match(html, /Ahead of holding VOO · \+4\.34 pts · counts \$170\.67 of unpaid dividends/);
  assert.match(html, /Dividends the paper broker did not pay in cash\. \(SGOV\)\./);
});

test("a headline that cannot be computed says why and shows no number", () => {
  const html = render({ ...overview, headline: { status: "unavailable", reason: "no account equity has been recorded yet", benchmark_symbol: "VOO" } });
  assert.match(html, /Not available: no account equity has been recorded yet\./);
  assert.doesNotMatch(html, /PAPER ACCOUNT<\/small>/);
  assert.doesNotMatch(render(overview), /overview-headline/);
});

test("learning distinguishes model age, simulated costs and unknown net returns", () => {
  const html = render({ ...overview, learning: {
    status: "complete", stage: "validation", attempt: null, research_only: true, reason: "Research evaluated",
    cutoff: "2026-10-28", trained_days_ago: 1, bound_days_old: null,
    ledger: { research_ready: true, verified: false, missing_fees: 4 },
    comparison: {
      from: "2026-08-01", through: "2026-10-28", model_trades: 2, baseline_trades: 0,
      model_mean_pct: -1, stress_mean_pct: -1.2, baseline_mean_pct: null, market: null,
      paper: { closed: 3, known_costs: 1, mean_gross_pct: 1, mean_net_pct: null },
    },
  } });
  assert.match(html, /Last trained yesterday/);
  assert.match(html, /No model bound/);
  assert.match(html, /Fills with unknown fees: 4/);
  assert.match(html, /Average net Unknown/);
  assert.match(html, /Candidate -1.00%/);
  assert.match(html, /slippage · -1.20%/);
});

test("a paper broker that reports no per-fill fee is named instead of calling the fees unknown", () => {
  const html = render({ ...overview, learning: {
    status: "deferred", stage: "training", attempt: null, research_only: true, reason: null,
    cutoff: "2026-12-22", trained_days_ago: 2, bound_days_old: null,
    ledger: { research_ready: true, verified: false, missing_fees: 279, broker_reports_fill_fees: false },
    comparison: null,
  } });
  assert.match(html, /Fills without a broker-reported fee: 279\./);
  assert.match(html, /covers every fill and cannot fall/);
  assert.doesNotMatch(html, /Fills with unknown fees/);
});

test("says models can qualify under the paper commission policy", () => {
  const html = render({ ...overview, learning: {
    status: "deferred", stage: "training", attempt: null, research_only: true, reason: null,
    cutoff: "2026-12-22", trained_days_ago: 2, bound_days_old: null,
    ledger: { research_ready: true, verified: false, missing_fees: 279, broker_reports_fill_fees: false, paper_eligible: true },
    comparison: null,
  } });
  assert.match(html, /Fills without a broker-reported fee: 279\./);
  assert.match(html, /covers every fill and cannot fall/);
  assert.match(html, /Models can qualify for paper trading under the paper commission policy/);
  assert.match(html, /modeled costs and slippage/);
  assert.doesNotMatch(html, /Accounting or costs unverified/);
});

test("the fairer comparison names the sample, the likely range and what it cannot yet say", () => {
  const html = renderToStaticMarkup(<DecisionLines decisions={{
    status: "ok", scope: "Diagnostic only.", model_trades: 8, universe_size: 45, minimum_pairs_for_verdict: 30,
    vs_market: { count: 8, mean_pct: -0.41, low_pct: -1.9, high_pct: 1.08, verdict: "too_few" },
    differing: { same_pick: 2, count: 6, mean_pct: 0.3, low_pct: -1.2, high_pct: 1.8, verdict: "too_few" },
    timing: { trade_day_market_pct: -0.2, any_day_market_pct: -0.35 },
  }} />);
  assert.match(html, /average of all 45 stocks that day · -0\.41% a trade over 8 trades, likely range -1\.90% to \+1\.08% · Too few to judge \(needs 30\)/);
  assert.match(html, /picked different stocks · \+0\.30% a trade over 6 days/);
  assert.match(html, /Same stock on 2 more days \(not counted\)/);
  assert.match(html, /averaged -0\.20% on the days it traded and -0\.35% on any day/);
  assert.match(html, /No admission or promotion rule reads these figures/);
});

test("the fairer comparison says when it has a verdict, nothing to compare, or no stored predictions", () => {
  const settled = renderToStaticMarkup(<DecisionLines decisions={{
    status: "ok", scope: "Diagnostic only.", universe_size: 45,
    vs_market: { count: 40, mean_pct: 0.6, low_pct: 0.1, high_pct: 1.1, verdict: "better" },
    differing: { same_pick: 40, count: 0, mean_pct: null, low_pct: null, high_pct: null, verdict: "none" },
  }} />);
  assert.match(settled, /Better than chance alone would explain/);
  assert.match(settled, /picked different stocks · no days/);
  const missing = renderToStaticMarkup(<DecisionLines decisions={{ status: "unavailable", scope: "", reason: "Stored holdout predictions could not be read (FileNotFoundError)" }} />);
  assert.match(missing, /Fairer comparison unavailable · Stored holdout predictions could not be read/);
  assert.equal(renderToStaticMarkup(<DecisionLines decisions={null} />), "");
});

test("the evidence across models gives a verdict, its sample, and where results came from", () => {
  const html = renderToStaticMarkup(<EvidenceLines evidence={{
    status: "ok", scope: "Diagnostic only.", models: 4, from: "2026-10-05", through: "2026-12-22",
    sequential: { count: 12, effective_count: 7.6, serial_correlation: 0.3, mean_pct: 0.4, low_pct: -2.1, high_pct: 2.9, evidence_ratio: 0.9, evidence_needed: 20, minimum_trades: 30,
      verdict: "collecting", models_with_trades: 3, models_ahead: 2, first_half_pct: 0.9, second_half_pct: -0.1 },
    attribution: { trades: 12,
      split: { net_pct: 0.1, market_pct: -0.3, selection_pct: 0.4, any_day_market_pct: -0.2 },
      confidence: [{ group: "lowest third", trades: 4, net_pct: 0, excess_pct: -0.5 }, { group: "highest third", trades: 4, net_pct: 0, excess_pct: 1.2 }],
      market_days: [{ group: "universe rose", trades: 5, net_pct: 0, excess_pct: 0.2 }, { group: "universe fell", trades: 7, net_pct: 0, excess_pct: 0.5 }],
      losses: { trades: 6, universe_also_fell: 5, pick_trailed_universe: 2 },
      best_symbols: [{ symbol: "NVDA", trades: 2, total_net_pct: 3.1 }], worst_symbols: [{ symbol: "AAPL", trades: 3, total_net_pct: -2.4 }],
      signals: [{ signal: "rsi_14", high_trades: 6, low_trades: 6, high_excess_pct: 1, low_excess_pct: -0.2, gap_pct: 1.2, t: 1.1, verdict: "too_few" }],
      signals_known_for: 12 },
  }} />);
  assert.match(html, /Too few trades to judge<\/b> \(7 of 30\) · Pick against the average of all stocks \+0\.40% a trade over 12 trades from 4 models, range -2\.10% to \+2\.90%/);
  assert.match(html, /Results ran in streaks, so the 12 trades count as about 7 independent ones/);
  assert.match(html, /2 of 3 models ahead of the average · Earlier half \+0\.90%, later half -0\.10%/);
  assert.match(html, /Average trade \+0\.10% = all stocks -0\.30% \+ stock choice \+0\.40%/);
  assert.match(html, /6 losing trades · All stocks also fell on 5 · The pick trailed the average on 2/);
  assert.match(html, /Largest gains · NVDA \+3\.10% \(2\) · Largest losses · AAPL -2\.40% \(3\)/);
  assert.match(html, /rsi 14 \+1\.20% \(too few trades to judge\)/);
  const none = renderToStaticMarkup(<EvidenceLines evidence={{ status: "unavailable", scope: "", reason: "No trained model has stored predictions yet" }} />);
  assert.match(none, /Evidence across models unavailable · No trained model has stored predictions yet/);
  assert.equal(renderToStaticMarkup(<EvidenceLines evidence={null} />), "");
});

const day: NonNullable<PaperOverview["day"]> = {
  session: "2026-12-30", is_today: true, orders: { buy: 3, sell: 1, not_filled: 0 },
  trades: [
    { symbol: "KO", side: "buy", quantity: "5", price: "94.6600", strategy: "Model Predictive Long", exit: null, at: "2026-12-30T14:45:40Z" },
    { symbol: "GOOGL", side: "sell", quantity: "1", price: "281.0600", strategy: "Model Predictive Long", exit: "stop_loss", at: "2026-12-30T15:46:00Z" },
  ],
  buys: {
    sent: ["ABBV", "KO", "MRK"], already_held: ["ADBE", "MSFT"], research_only: 9, skipped: 3,
    skipped_by_reason: [
      { code: "exploration_date_cap", label: "daily limit on new positions reached", symbols: ["AAPL", "AMD"] },
      { code: "earnings_blackout", label: "earnings due while it would be held", symbols: ["JPM"] },
    ],
  },
};

test("the day panel adds up the session's orders, trades and missed BUYs", () => {
  const text = render({ ...overview, day }).replace(/<[^>]+>/g, "");
  assert.match(text, /3 buy and 1 sell orders · 2 filled · 3 BUY signals not taken/);
  assert.match(text, /Bought 5 KO at \$94\.66 · Model Predictive Long · 09:45/);
  assert.match(text, /Sold 1 GOOGL at \$281\.06 · Model Predictive Long · stop · 10:46/);
  assert.match(text, /2 · daily limit on new positions reached · AAPL, AMD/);
  assert.match(text, /Not counted as missed: 2 already held \(ADBE, MSFT\) · 9 from research-only strategies/);
});

test("before the open the day panel names the earlier session, and a quiet one reads plainly", () => {
  const quiet = renderToStaticMarkup(<Router ssrPath="/"><DayPanel day={{ ...day, is_today: false, orders: { buy: 0, sell: 0, not_filled: 0 }, trades: [],
    buys: { sent: [], already_held: [], research_only: 0, skipped: 0, skipped_by_reason: [] } }} /></Router>);
  assert.match(quiet, /Last session, Dec 30, 2026/);
  assert.match(quiet, /No orders · 0 filled · 0 BUY signals not taken/);
  assert.doesNotMatch(quiet, /Not counted as missed/);
  assert.equal(renderToStaticMarkup(<DayPanel day={null} />), "");
});

test("the comparison with the index says how little of the account is in stocks", () => {
  const headline = { status: "ok" as const, benchmark_symbol: "VOO", profit: "-369.69", return_pct: -0.3697, basis: "Broker-reported paper equity." };
  const note = "Now 19% of the account is in stocks and 75% in treasury bills, so it falls and rises far less than VOO does.";
  assert.match(render({ ...overview, headline: { ...headline, invested: { stocks_pct: 19, bills_pct: 75, note } } }), /Now 19% of the account is in stocks/);
  assert.doesNotMatch(render({ ...overview, headline: { ...headline, invested: { stocks_pct: 90, bills_pct: 0, note: null } } }), /of the account is in stocks|null/);
});

test("the day panel says what the whole account gained or lost, and nothing when that is not known", () => {
  const account = { change: -60.5, equity: 99939.5, from: "2026-12-29T21:05:00Z", to: "2026-12-30T21:05:00Z", unpaid_dividends: 56.86 };
  const text = render({ ...overview, day: { ...day, account } }).replace(/<[^>]+>/g, "");
  assert.match(text, /Whole account −\$60\.50 since Dec 29, 2026, 4:05 PM EST, and \$56\.86 of dividends the paper broker did not pay/);
  assert.doesNotMatch(render({ ...overview, day: { ...day, account: null } }), /Whole account/);
  assert.doesNotMatch(render({ ...overview, day }), /Whole account/);
});

test("a trial approved for several sessions shows its limits instead of no approval", () => {
  const bounds = { starts_at: "2027-01-04T15:00:00Z", ends_at: null, max_positions: null, max_gross: "10000", per_symbol: "2500" };
  const html = render({ ...overview, bounds });
  assert.match(html, /\$10,000(\.00)? gross/);
  assert.match(html, /Several sessions, since Jan 4, 2027/);
  assert.doesNotMatch(html, /No current session approval|Unknown positions/);
});
