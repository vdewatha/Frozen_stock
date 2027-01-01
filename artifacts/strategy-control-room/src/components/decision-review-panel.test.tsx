import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { DecisionReviewView, type DecisionReview } from "./decision-review-panel";

const collecting = { sessions: 12, effective_sessions: 7.6, minimum_sessions: 30, serial_correlation: 0.3, mean_bps: -40, low_bps: -210, high_bps: 130, verdict: "collecting" as const };
const report: DecisionReview = {
  status: "ok", reason: null, scope: "Diagnostic only. Withheld trades are replays, not fills.", trades: 20, replays_as_of: "2026-11-06",
  window: { sessions: 60, first_session: "2026-08-14", last_session: "2026-11-06" },
  selection: {
    sessions_with_a_taken_trade: 15, sessions_compared: 12, taken_mean_bps: -20, withheld_mean_bps: 20,
    sessions_taken_did_better: 5, sessions_withheld_did_better: 7, sessions_best_withheld_beat_taken: 11,
    test: collecting, answer: "too few sessions to judge (7 of 30)",
    recent: [{ session: "2026-11-02", taken: 2, withheld: 3, taken_net_bps: -300, withheld_mean_bps: 100, difference_bps: -400, best_withheld_bps: 500 }],
  },
  timing: {
    exits_followed_to_horizon: 9, mean_move_after_exit_bps: 50,
    by_exit_cause: [{ exit_cause: "catastrophe_stop", exits: 6, mean_move_after_exit_bps: 80, price_rose_after: 4 }],
    paths_measured: 18, losses_that_had_been_1pct_ahead: 3, wins_that_had_been_1pct_behind: 2,
    test: { ...collecting, sessions: 9, effective_sessions: 9, mean_bps: 50 }, answer: "too few sessions to judge (9 of 30)",
  },
  filters: [{ gate: "market_trend", replays: 44, mean_net_bps: -60, blocked_winners: 15, blocked_losers: 29,
    test: { ...collecting, sessions: 40, effective_sessions: 40, verdict: "loses_value" }, answer: "it blocked trades that did worse than other stocks the same day, beyond chance" }],
  signals: [{ strategy: "rsi_mean_reversion", trades: 41, candidates: [] }],
};

test("the review answers each question with its evidence and keeps hindsight apart", () => {
  const html = renderToStaticMarkup(<DecisionReviewView report={report} />);
  assert.match(html, /Were the decisions right\?/);
  assert.match(html, /2026-08-14 to 2026-11-06 · replays through 2026-11-06 · 20 closed trades/);
  assert.match(html, /<b>Too few sessions to judge \(7 of 30\)\.<\/b> Taken minus passed over: -0\.40% a session over 12 sessions \(results ran in streaks: worth about 7\), range -2\.10% to \+1\.30%\./);
  assert.match(html, /Best passed-over trade beat ours<\/dt><dd>11<small>hindsight/);
  assert.match(html, /2026-11-02<\/th><td>-3\.00%<small class="block">2 trades<\/small><\/td><td>\+1\.00%<small class="block">3 replayed<\/small><\/td><td>-4\.00%<\/td><td>\+5\.00%/);
  assert.match(html, /After our exits the price moved \+0\.50% on average over 9 exits, 9 sessions, range/);
  assert.match(html, /3 losses had been at least 1% ahead · 2 wins had been at least 1% behind/);
  assert.match(html, /catastrophe stop<\/th><td>6<\/td><td>\+0\.80%<\/td><td>4 of 6/);
  assert.match(html, /market trend<\/th><td>44<\/td><td>-0\.60%<\/td><td>15 \/ 29<\/td><td>It blocked trades that did worse than other stocks the same day, beyond chance/);
  assert.match(html, /No signal has separated wins from losses beyond chance yet \(1 strategies checked\)/);
});

test("before the first replay report only exit timing is shown", () => {
  const html = renderToStaticMarkup(<DecisionReviewView report={{ ...report, status: "waiting", window: null, replays_as_of: null,
    reason: "No replay of withheld trades yet; the first runs after the next session's close.", selection: null, filters: [] }} />);
  assert.match(html, /waiting for the first evening replay/);
  assert.match(html, /No replay of withheld trades yet/);
  assert.doesNotMatch(html, /Did we buy the right stock/);
  assert.doesNotMatch(html, /Did a filter prevent a loss/);
  assert.match(html, /Did we exit too early/);
});
