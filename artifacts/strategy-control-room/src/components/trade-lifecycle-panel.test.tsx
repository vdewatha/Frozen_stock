import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { TradeLifecycleView, type TradeLifecycle } from "./trade-lifecycle-panel";

const summary = (name: string | undefined, positions: number) => ({
  name, positions, with_a_path: positions, mean_result: -0.004, mean_best: 0.021, mean_worst: -0.018, median_sessions_to_best: 2,
  median_sessions_to_worst: 3, median_kept_share: 0.31, mean_given_back: 0.025, mean_under_water_share: 0.46, mean_sessions_held: 4.2,
  losers_that_were_up_1pct: 9, mean_against_spy: -0.006, dollars: -212.4, dollars_against_spy: -318.05, mean_after_exit_5: 0.007,
  rose_after_exit_5_share: 0.58,
});

const report: TradeLifecycle = {
  status: "ok", scope: "Research only.", limits: "Seven rules at once.", ceiling_note: "It is a ceiling, not a result any rule could have earned.",
  window_sessions: 20, counts: { closed: 41, open: 3, without_bars: 1 }, closed: summary(undefined, 41), open: summary(undefined, 3),
  policies: [{ id: "time_5", label: "Sell at the close after 5 sessions", positions: 38, mean: 0.002, actual_mean: -0.004, difference: 0.006,
    better_share: 0.55, entry_days: 17, t: 1.2, win_rate: 0.5 }],
  ceiling: { positions: 36, mean: 0.052 },
  by_strategy: [summary("RSI 2", 30)], by_exit: [summary("stop", 22)],
  positions: [
    { lot_id: 7, symbol: "NVDA", strategy: "RSI 2", status: "closed", entry_session: "2026-12-01", exit_session: "2026-12-04", exit_reason: "stop",
      why: null, policies: {}, path: { sessions_held: 4, result: -0.021, best: 0.034, worst: -0.03, sessions_to_best: 1, sessions_to_worst: 3,
        kept_share: -0.618, given_back: 0.055, under_water_share: 0.5, against_spy: -0.03, after_exit: { "1": 0.01, "5": null } } },
    { lot_id: 8, symbol: "XYZ", strategy: "Unattributed", status: "open", entry_session: "2026-12-20", exit_session: null, exit_reason: null,
      why: "no daily bar for the entry session", policies: {}, path: null }],
  positions_listed: 2, positions_total: 44,
};

test("the review leads with the gain given back and labels the ceiling", () => {
  const html = renderToStaticMarkup(<TradeLifecycleView report={report} />);
  assert.match(html, /41 closed · 3 open · nothing here changes an exit/);
  assert.match(html, /<b>Closed positions were up \+2\.10% at their best and ended at -0\.40% on average\.<\/b> The typical exit kept 31% of the best gain\. 9 losses were up 1% or more first\./);
  assert.match(html, /best price came after a median of 2 sessions and the worst after 3/);
  assert.match(html, /on 46% of the days they were held/);
  assert.match(html, /\+0\.70% from the exit price, higher in 58% of cases/);
  assert.match(html, /-0\.60% a position, −\$318\.05 in all \(the positions made −\$212\.40\)/);
  assert.match(html, /1 position has no stored daily bars/);
  assert.match(html, /Sell at the close after 5 sessions<\/th><td>38<small class="block">17 entry days<\/small><\/td><td>\+0\.20%<small class="block">50% gained<\/small><\/td><td>-0\.40%<\/td><td>\+0\.60%<\/td><td>55%<\/td><td>1\.20/);
  assert.match(html, /Ceiling, 36 positions: \+5\.20%\. It is a ceiling, not a result any rule could have earned\./);
  assert.match(html, /NVDA<small class="block font-normal">RSI 2 · 2026-12-01 · stop/);
  assert.match(html, /\+1\.00% \/ n\/a/);
  assert.match(html, /XYZ<small class="block font-normal">Unattributed · 2026-12-20 · open<\/small><\/th><td colSpan="8">no daily bar for the entry session/i);
  assert.match(html, /3 open: -0\.40% on average so far/);
});

test("no positions and failures are stated plainly", () => {
  const empty: TradeLifecycle = { status: "no positions", scope: "Research only.", limits: "", ceiling_note: "", policies: [], by_strategy: [], by_exit: [], positions: [] };
  assert.match(renderToStaticMarkup(<TradeLifecycleView report={empty} />), /No paper position has been opened yet\./);
  assert.match(renderToStaticMarkup(<TradeLifecycleView report={{ ...empty, status: "unavailable", reason: "The review could not be calculated (X)" }} />), /could not be calculated \(X\)/);
});
