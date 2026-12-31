import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ResearchShadowView, type ResearchShadow, type ShadowLearner } from "./research-shadow-panel";

const row = (horizon: number, sessions: number, independent: number, primary = false) => ({
  horizon, sessions, independent_sessions: independent, top_pct: 0.41, all_pct: 0.12, bottom_pct: -0.2, spy_pct: 0.05,
  top_worst_pct: -2.1, all_worst_pct: -2.6, signalled_pct: 0.3,
  comparisons: {
    top_vs_all: { mean_pct: 0.29, sessions: independent, role: primary ? "the test" : "description only",
      ...(primary ? { test: { verdict: "collecting", effective_count: 4.2, minimum_trades: 30, low_pct: -1, high_pct: 1.6 } } : {}) },
  },
});

const report: ResearchShadow = {
  scope: "Research only.", enabled: true, rank_version: "rank-v1", horizons: [1, 3, 5, 10, 20], round_trip_cost_bps: 25,
  primary: { horizon: 5, comparison: "top_vs_all" },
  universe: { symbols: 100, sectors: 11, eligible_latest: 97, eligible_by_sector: { Energy: 8, Technology: 16 } },
  coverage: { symbols_with_bars: 100, bars: 38500, first_session: "2025-06-23", last_session: "2027-01-29",
    not_current: ["RIG"], not_current_count: 1, rejections_latest: { "price under $5": 2, "no bar for the session": 1 } },
  sessions: { forward: 23, historical: 1, forward_scored: 22, integrity_failed: 1, first_forward: "2026-12-28" },
  daily: [{ session: "2027-01-29", phase: "forward", frozen_at: "2027-01-29T23:21:07+00:00", candidates: 100, eligible: 97, rejected: 3,
    with_buy_signal: 12, horizons_scored: [], digest: "ab12cd34ef56",
    market: { spy_above_sma_200: true, spy_ret_5: 0.01, breadth_above_sma_50: 0.62 } }],
  evaluation: { horizons: [row(1, 22, 22), row(5, 18, 4, true)] },
  historical_evaluation: { horizons: [row(1, 1, 1)] },
  latest_picks: { session: "2027-01-29", rows: [
    { symbol: "KO", sector: "Consumer staples", rank: 1, score: 0.871, bucket: "top", buy_signals: 1 },
    { symbol: "AAL", sector: "Industrials", rank: 97, score: 0.102, bucket: "bottom", buy_signals: 0 }] },
  runs: [{ session: "2027-01-29", started_at: "2027-01-29T23:20:00+00:00", status: "completed", stage: "outcomes", reason: null,
    bars_added: 101, requests: 5, fetch_errors: 0, seconds: 6.4, peak_rss_mb: 312.4, vm_used_fraction_peak: 0.61 },
  { session: "2027-01-28", started_at: "2027-01-28T23:20:00+00:00", status: "suspended", stage: "bars", reason: "server memory at 85%, limit 80%",
    bars_added: null, requests: null, fetch_errors: 0, seconds: 1.1, peak_rss_mb: 290, vm_used_fraction_peak: 0.85 }],
  limits: { vm_used_fraction: 0.8, run_memory_mb: 700, run_seconds: 900, batch_symbols: 25 },
};

test("the shadow book leads with independent sessions and names its one test", () => {
  const html = renderToStaticMarkup(<ResearchShadowView report={report} />);
  assert.match(html, /100 stocks in 11 sectors · observed after the close · no orders/);
  assert.match(html, /<b>23 sessions recorded as they happened, 22 with results so far\.<\/b> Too few sessions to judge: worth about 4 of the 30 independent sessions a verdict needs\./);
  assert.match(html, /held 5 sessions, on sessions far enough apart not to overlap/);
  assert.match(html, /5 sessions<small class="block font-normal">the test<\/small><\/th><td>18<small class="block">4 that do not overlap/);
  assert.match(html, /\+0\.41%<\/td><td>\+0\.12%<\/td><td>-0\.20%<\/td><td>\+0\.05%/);
  assert.match(html, /-2\.10% \/ -2\.60%/);
  assert.match(html, /Recorded late \(1 session\): kept apart and never part of the test/);
  assert.match(html, /1 session no longer matches the picks frozen at its close and is excluded/);
  assert.match(html, /2027-01-29<small class="block font-normal">as it happened/);
  assert.match(html, /62% of stocks above their 50-day average/);
  assert.match(html, /digest ab12cd34ef56/);
  assert.match(html, /<td>KO<\/td><td>Consumer staples<\/td><td>Top tenth<\/td><td>0\.871/);
  assert.match(html, /100 of 100 stocks have daily bars, 2025-06-23 to 2027-01-29 \(38,500 bars\)\. 97 were eligible/);
  assert.match(html, /1 not up to date: RIG\./);
  assert.match(html, /2 price under \$5 · 1 no bar for the session/);
  assert.match(html, /stops itself at 80% server memory, 700 MB of its own, or 900 s/);
  assert.match(html, /suspended<small class="block">server memory at 85%, limit 80%/);
  assert.match(html, /312 MB<small class="block">server at 61%/);
});

test("sessions that were missed or lack results are named and left out", () => {
  const html = renderToStaticMarkup(<ResearchShadowView report={{ ...report, sessions: { ...report.sessions, missed: 3 },
    evaluation: { horizons: [{ ...row(5, 18, 4, true), incomplete_sessions: 2 }] } }} />);
  assert.match(html, /2 not counted: over a tenth of the results missing/);
  assert.match(html, /3 sessions since the first were recorded late or not at all, and are not part of the test\./);
  assert.doesNotMatch(renderToStaticMarkup(<ResearchShadowView report={report} />), /not counted|recorded late or not at all/);
});

test("an empty book says when the first record arrives", () => {
  const empty: ResearchShadow = { ...report, sessions: { forward: 0, historical: 0, forward_scored: 0, integrity_failed: 0, first_forward: null },
    daily: [], runs: [], latest_picks: { session: null, rows: [] }, historical_evaluation: null,
    evaluation: { horizons: [{ ...row(5, 0, 0), comparisons: {}, top_pct: null, all_pct: null, bottom_pct: null, spy_pct: null, top_worst_pct: null, all_worst_pct: null, signalled_pct: null }] },
    coverage: { ...report.coverage, symbols_with_bars: 0, bars: 0, first_session: null, last_session: null, not_current: [], not_current_count: 0, rejections_latest: {} },
    universe: { ...report.universe, eligible_latest: null, eligible_by_sector: {} } };
  const html = renderToStaticMarkup(<ResearchShadowView report={empty} />);
  assert.match(html, /0 sessions recorded as they happened, 0 with results so far/);
  assert.match(html, /No result has come in yet/);
  assert.match(html, /Nothing recorded yet\. The first run is after the next session&#x27;s close\./);
  assert.match(html, /No run yet\./);
  assert.doesNotMatch(html, /Latest ranking/);
});

const waiting: ShadowLearner = {
  enabled: true, version: "learner-v1", recipe_digest: "9f775c885f9c", fits: 0, learned_from: { completed_sessions: 18, needed: 60, not_recorded: 3 }, model: null,
  record: { sessions: 0, judged_sessions: 504, first_session: null, missed: 0, incomplete: 0, integrity_failed: 0 },
  evaluation: { sessions: 0, independent_sessions: 0, top_pct: null, bottom_pct: null, beat_random_share: null, comparisons: {} },
  latest_picks: { session: null, frozen_at: null, digest: null, top: [] },
};

test("the learner says how far it is from its first fit and makes no claim", () => {
  const html = renderToStaticMarkup(<ResearchShadowView report={{ ...report, learner: waiting }} />);
  assert.match(html, /Collecting its first lessons: 18 of 60 finished sessions\.<\/b> It makes no picks until then\. The book missed 3 sessions since it started, which cannot be learned from\./);
  assert.match(html, /Nothing that trades reads it/);
  assert.doesNotMatch(html, /Compared with|Current model|Latest top tenth/);
});

test("the learner is compared with random, the formula, BUY signals and SPY, and one comparison is the test", () => {
  const gap = (gap_pct: number | null, other_pct: number | null, role = "description only") => ({ gap_pct, other_pct, sessions: 6, role });
  const learner: ShadowLearner = { ...waiting, fits: 7,
    model: { through_session: "2027-05-14", sessions: 92, protected_left_out: 1240, weights: { ret_5: -0.03, ibs: 0.001, momentum_126: 0.02, volatility_20: -0.01 } },
    record: { sessions: 34, judged_sessions: 504, first_session: "2027-04-01", missed: 1, incomplete: 2, integrity_failed: 1 },
    evaluation: { sessions: 29, independent_sessions: 6, top_pct: 0.31, bottom_pct: -0.1, beat_random_share: 0.57, comparisons: {
      random: { ...gap(0.12, 0.19, "the test"), test: { verdict: "collecting", effective_count: 5.6, minimum_trades: 30, low_pct: null, high_pct: null } },
      fixed_formula: gap(0.05, 0.26), buy_signals: gap(null, null), spy: gap(-0.08, 0.39) } },
    latest_picks: { session: "2027-05-14", frozen_at: "2027-05-14T22:21:00+00:00", digest: "0a1b2c3d4e5f", top: ["KO", "PEP"] } };
  const html = renderToStaticMarkup(<ResearchShadowView report={{ ...report, learner }} />);
  assert.match(html, /<b>Too few sessions to judge\.<\/b> 34 of at most 504 sessions ranked before the next open, 29 with results, worth about 6 of the 30 independent sessions/);
  assert.match(html, /Random pick from the same stocks<small class="block font-normal">the test<\/small><\/th><td>\+0\.31%<\/td><td>\+0\.19%<\/td><td>\+0\.12%/);
  assert.match(html, /Stocks with a strategy BUY signal<\/th><td>\+0\.31%<\/td><td>n\/a<\/td><td>n\/a/);
  assert.match(html, /SPY<\/th><td>\+0\.31%<\/td><td>\+0\.39%<\/td><td>-0\.08%/);
  assert.match(html, /beat 57% of random picks of the same size; luck alone gives 50%/);
  assert.match(html, /Leans most on lower last week&#x27;s return, higher six-month momentum, lower volatility\./);
  assert.match(html, /1,240 protected stock-days were left out/);
  assert.match(html, /Latest top tenth \(2027-05-14, digest 0a1b2c3d4e5f\): KO, PEP/);
  assert.match(html, /1 session was not ranked in time and will not be filled in/);
  assert.match(html, /2 sessions are missing more than a tenth of the results and do not count\./);
});
