import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { MarketSimilarityView, type MarketSimilarity } from "./market-similarity-panel";

const outlook = (sessions: number, separate: number) => ({ sessions, separate_episodes: separate, mean: 0.011, median: 0.0186, low: -0.0454,
  high: 0.0579, worst: -0.308, up_share: 0.687 });
const check = (method: string, label: string, horizon: number, verdict: string, skill: number, t: number) =>
  ({ method, label, horizon, forecasts: 403, skill, t, verdict,
    ...(method === "nearest" ? { below_low_estimate_share: 0.132, plain_below_low_estimate_share: 0.102 } : {}) });

const report: MarketSimilarity = {
  status: "ok", scope: "Research only.", limits: "Few separate episodes.",
  features: { sector_spread: "how far apart the sectors' 20-session returns are" },
  today: { session: "2026-11-12", numbers: { volatility: 0.16 }, against_own_history: { volatility: 0.8 },
    stands_out: [{ name: "volatility", what: "20-session volatility", scaled: 0.8 }, { name: "trend", what: "SPY against its 200-day average", scaled: 0.2 },
      { name: "volume", what: "SPY volume against its own year", scaled: -0.72 }],
    outlook: { "20": { nearest: outlook(60, 12), all: outlook(2261, 114) } } },
  validation: [check("nearest", "Nearest sessions", 5, "worse than the plain average", -0.06, -2.81),
    check("grid", "Simple grid: trend and volatility", 5, "no better than the plain average", -0.035, -2.19)],
  episodes: [{ session: "2019-10-14", distance: 0.68, after: { "5": 0.0135, "20": 0.0416 }, worst_on_the_way: 0 }],
  sectors_after: { Technology: 0.012, Energy: -0.02 }, strategies: { episodes_with_signals: 0, rows: [] },
  numbers_left_out: ["sector_spread"], history: { first: "2017-10-17", last: "2026-11-12", described_sessions: 2281, stored_first: "2016-01-04" },
};

test("the screen says first whether similarity forecasts anything", () => {
  const html = renderToStaticMarkup(<MarketSimilarityView report={report} />);
  assert.match(html, /<b>Comparable past sessions have not predicted what came next better than the plain average of all sessions\.<\/b> Read what follows as a description of the past, not a forecast\./);
  assert.match(html, /20-session volatility is higher than usual; SPY against its 200-day average is about usual; SPY volume against its own year is lower than usual\./);
  assert.match(html, /Left out for lack of stored data: how far apart the sectors&#x27; 20-session returns are\./);
  assert.match(html, /Nearest sessions<\/th><td>60<\/td><td>12<\/td><td>\+1\.86%<\/td><td>-4\.54% to \+5\.79%<\/td><td>-30\.80%<\/td><td>69%/);
  assert.match(html, /Every earlier session<\/th><td>2261<\/td><td>114/);
  assert.match(html, /Nearest sessions<\/th><td>5 sessions<\/td><td>403<\/td><td>-6%<\/td><td>-2\.81<\/td><td>worse than the plain average/);
  assert.match(html, /low estimate 13% of the time\s+\(10% would be right; the plain average&#x27;s low estimate was passed 10% of the time\)/);
  assert.match(html, /2019-10-14<\/th><td>0\.68<\/td><td>\+1\.35%<\/td><td>\+4\.16%<\/td><td>0\.00%/);
  assert.match(html, /Technology \+1\.20% · Energy -2\.00%/);
  assert.match(html, /older than the signal record/);
});

test("a method that passes is named, and short history is said", () => {
  const passed = { ...report, validation: [check("grid", "Simple grid: trend and volatility", 5, "better than the plain average", 0.2, 3.1)] };
  assert.match(renderToStaticMarkup(<MarketSimilarityView report={passed} />), /<b>Simple grid: trend and volatility over 5 sessions did better than the plain average in the walk-forward check\.<\/b> This is one check on a short history, not proof\./);
  const short: MarketSimilarity = { status: "not enough history", scope: "Research only.", limits: "", today: null, validation: [], episodes: [] };
  assert.match(renderToStaticMarkup(<MarketSimilarityView report={short} />), /Not enough stored price history/);
});
