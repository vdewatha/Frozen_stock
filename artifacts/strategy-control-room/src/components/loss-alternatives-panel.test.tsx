import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { LossAlternativesView, type LossAlternatives, type LossWithAlternatives } from "./loss-alternatives-panel";

const summary = { blocked: 4, scored: 3, open: 1, mean_net_bps: 100, win_rate: 0.6667, verdict: "too early", evidence: "3 days compared with other stocks the same day, worth 3 separate ones; 30 needed", versus_bps: -40, compared_with: "other stocks the same day" };
const loss: LossWithAlternatives = {
  attribution_id: 7, symbol: "AAPL", strategy: "rsi_mean_reversion", entry_session: "2026-11-02", closed_at: "2026-11-04T20:00:00+00:00",
  exit_cause: "catastrophe_stop", loss_net_bps: -300, cause: "signal_wrong", alternatives: 4, scored: 3, open: 1, profitable: 2,
  mean_net_bps: 100, mean_vs_loss_bps: 400, average_alternative_profitable: true,
  best: { symbol: "MSFT", strategy: "channel_breakout", gate: "entry_cap", net_return: 0.05 }, winners: [],
};
const report: LossAlternatives = {
  status: "ok", verdict: "1 of 1 losing trades had other BUY signals that session with a finished replay.",
  method: "Each losing trade is matched to the BUY signals the app saw and withheld.", min_days: 30, gate_costs_as_of: "2026-11-06",
  window: { sessions: 60, first_session: "2026-08-14", last_session: "2026-11-06" },
  totals: { losses: 1, losses_with_alternatives: 1, losses_with_scored_alternatives: 1, losses_with_a_profitable_alternative: 1,
    losses_where_average_alternative_was_profitable: 1, mean_loss_bps: -300, alternatives: summary },
  by_gate: [{ gate: "entry_cap", ...summary }], lessons: [], losses: [loss], losses_truncated: 0, alternatives_truncated: 0,
};

test("each loss is shown next to the day's other buy signals, with the best one marked as hindsight", () => {
  const html = renderToStaticMarkup(<LossAlternativesView report={report} />);
  assert.match(html, /After a loss: what else was on the table/);
  assert.match(html, /2026-08-14 to 2026-11-06 · replays through 2026-11-06/);
  assert.match(html, /AAPL/);
  assert.match(html, /rsi mean reversion · opened 2026-11-02/);
  assert.match(html, /closed by catastrophe stop · cause: signal wrong/);
  assert.match(html, /-3\.00%/);
  assert.match(html, /3 replayed · 2 would have paid · 1 still open/);
  assert.match(html, /\+1\.00%/);
  assert.match(html, /The others made money on average/);
  assert.match(html, /Best one \(hindsight\)/);
  assert.match(html, /MSFT \+5\.00%/);
  assert.match(html, /held back by entry cap/);
  assert.match(html, /No reason for holding trades back has earned a lesson yet/);
  assert.match(html, /worth 3 separate ones; 30 needed/);
  assert.match(html, /-0\.40% a day/);
  assert.match(html, /over at least 30 separate days/);
  assert.match(html, /67% won/);
});

test("a lesson is listed once a reason has earned one", () => {
  const html = renderToStaticMarkup(<LossAlternativesView report={{ ...report,
    lessons: [{ gate: "entry_cap", scored: 30, mean_net_bps: 200, win_rate: 1, lesson: "On 40 days the BUYs withheld for 'entry_cap' did 2.00% a day better than other stocks the same day: test this gate." }] }} />);
  assert.match(html, /did 2\.00% a day better than other stocks the same day/);
  assert.doesNotMatch(html, /has earned a lesson yet/);
});

test("days with nothing to compare say so instead of showing numbers", () => {
  const html = renderToStaticMarkup(<LossAlternativesView report={{ ...report, losses: [
    { ...loss, alternatives: 0, scored: 0, open: 0, profitable: 0, mean_net_bps: null, mean_vs_loss_bps: null, average_alternative_profitable: null, best: null },
    { ...loss, attribution_id: 8, symbol: "NVDA", scored: 0, profitable: 0, mean_net_bps: null, average_alternative_profitable: null, best: null },
    { ...loss, attribution_id: 9, symbol: "XOM", mean_net_bps: -50, average_alternative_profitable: false },
  ] }} />);
  assert.match(html, /No other buy signal that day/);
  assert.match(html, /Still being replayed/);
  assert.match(html, /The others lost money on average/);
  assert.match(html, /None/);
});

test("before the first evening report the screen explains the wait and shows no tables", () => {
  const html = renderToStaticMarkup(<LossAlternativesView report={{ status: "waiting", gate_costs_as_of: null, min_days: 30,
    verdict: "No gate-cost report yet; the first runs after the next session's close.", method: "m", totals: null, by_gate: [], lessons: [], losses: [] }} />);
  assert.match(html, /No gate-cost report yet/);
  assert.match(html, /waiting for the first evening report/);
  assert.doesNotMatch(html, /Loss by loss/);
  assert.doesNotMatch(html, /<table/);
});

test("several signals in one stock, missing prices and the luck of blind picks are said out loud", () => {
  const html = renderToStaticMarkup(<LossAlternativesView report={{ ...report, losses: [{ ...loss, stocks: 2, no_price: 1 }] }} />);
  assert.match(html, /4 in 2 stocks/);
  assert.match(html, /1 still open · 1 that could not be replayed/);
  assert.match(html, /of 5 stocks picked blindly, one wins on 4 days in 5/);
});
