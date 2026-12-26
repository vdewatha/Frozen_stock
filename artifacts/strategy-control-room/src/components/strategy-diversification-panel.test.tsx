import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { StrategyDiversificationView, type Diversification } from "./strategy-diversification-panel";

const pair = (a: string, b: string, verdict: string, overlap: number, correlation: number) => ({
  a, b, verdict, similarity: Math.max(overlap, correlation), shared_stock_days: 5400, buy_overlap: overlap, a_buys_also_b: overlap,
  b_buys_also_a: 0.9, same_day_entries: 0.7, return_correlation: correlation, days_compared: 118, drawdown_together: 0.66,
  sector_similarity: 0.95, shared_indicators: 0.5,
});
const strategy = (name: string, compared = true) => ({
  name, type: "rsi", status: "shadow", recorded_stock_days: 5400, buy_stock_days: 212, buy_days: 64, scored_trades: 205,
  mean_net_bps: -12.4, market_correlation: 0.52, market_beta: 1.31, sectors: [{ sector: "Technology", share: 0.42 }],
  indicators: ["rsi_14", "sma_200"], compared,
});

const report: Diversification = {
  status: "ok", scope: "Research only.", limits: "Few independent periods.", hold_sessions: 5, round_trip_cost_bps: 25,
  window: { first: "2026-07-06", last: "2026-12-24", sessions: 120, scored_sessions: 115 },
  strategies: [strategy("Bollinger"), strategy("Breakout"), strategy("RSI 14"), strategy("Quiet", false)],
  pairs: [pair("Bollinger", "RSI 14", "duplicates", 0.62, 0.91), pair("Bollinger", "Breakout", "complementary", 0.03, 0.08),
    pair("Breakout", "RSI 14", "related", 0.12, 0.4)],
  matrix: { names: ["Bollinger", "Breakout", "RSI 14"], similarity: [[1, 0.08, 0.91], [0.08, 1, 0.4], [0.91, 0.4, 1]] },
  clusters: [{ members: ["Bollinger", "RSI 14"], size: 2 }, { members: ["Breakout"], size: 1 }],
  independent: { strategies_compared: 3, strategies_recorded: 4, groups: 2, effective: 1.84, effective_low: 1.4, effective_high: 2.3 },
  duplicates: [pair("Bollinger", "RSI 14", "duplicates", 0.62, 0.91)],
  complements: [pair("Bollinger", "Breakout", "complementary", 0.03, 0.08)],
  contributions: [{ name: "Breakout", verdict: "adds in both halves", first_half_bps_a_day: 0.42, second_half_bps_a_day: 0.31, t: 1.1, return_per_risk_change: 0.02 }],
};

test("the audit leads with the effective number and names duplicates", () => {
  const html = renderToStaticMarkup(<StrategyDiversificationView report={report} selected={["RSI 14", "Bollinger"]} />);
  assert.match(html, /<b>3 strategies behave like about 1\.8 independent ones \(likely 1\.4 to 2\.3\)\.<\/b> They fall into 2 groups by what they actually did\. 1 more fired too rarely to compare\./);
  assert.match(html, /2026-07-06 to 2026-12-24 · 120 sessions · nothing here changes a strategy/);
  assert.match(html, /<li>Bollinger · RSI 14<\/li><li>Breakout<small> \(on its own\)<\/small><\/li>/);
  assert.match(html, /aria-label="Bollinger and RSI 14" aria-pressed="true">0\.91<\/button>/);
  assert.match(html, /Bollinger and RSI 14: <b>Duplicates<\/b>/);
  assert.match(html, /BUYs on the same stock and day<\/th><td>62%<small class="block">62% of Bollinger&#x27;s · 90% of RSI 14&#x27;s/);
  assert.match(html, /Bollinger and Breakout: 3% of BUYs shared, results moving together 0\.08\./);
  assert.match(html, /-12\.4 bps<small class="block">205 scored/);
  assert.match(html, /0\.52<small class="block">1\.31 of each market move/);
  assert.match(html, /Quiet<small class="block font-normal">shadow · too few BUYs to compare/);
  assert.match(html, /adds in both halves<\/td><td>\+0\.42 bps a day<\/td><td>\+0\.31 bps a day<\/td><td>1\.10/);
});

test("no signals and failures are stated plainly", () => {
  const empty: Diversification = { status: "no signals", scope: "Research only.", limits: "", strategies: [], pairs: [], matrix: null, clusters: [] };
  assert.match(renderToStaticMarkup(<StrategyDiversificationView report={empty} />), /No signals recorded in the window yet\./);
  const failed: Diversification = { ...empty, status: "unavailable", reason: "The audit could not be calculated (OperationalError)" };
  assert.match(renderToStaticMarkup(<StrategyDiversificationView report={failed} />), /could not be calculated \(OperationalError\)/);
});
