import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { TrainingForecastView, type TrainingForecast } from "./training-forecast-panel";

const report: TrainingForecast = {
  status: "ok", reason: null, scope: "Forecast of the holdout rule only.", symbols: ["AAPL", "MSFT", "QQQ", "SPY"], horizon_days: 5,
  provider: "yfinance", last_completed_session: "2026-12-24",
  history: { first: "2021-10-12", last: "2026-12-24", dates: 1308, usable_dates: 1246, warm_up_dates: 56, label_dates: 6 },
  reservations: [
    { id: 1, kind: "qualified", start: "2024-09-16", end: "2026-09-17", symbols: ["AAPL", "MSFT", "QQQ", "SPY"], provider: "yahoo_chart", cutoff: "2026-09-11", trigger: "manual", job_status: "succeeded", model: "73c35ac8" },
    { id: 2, kind: "research", start: "2026-10-05", end: "2026-12-28", symbols: ["AAPL", "MSFT", "QQQ", "SPY"], provider: "yfinance", cutoff: "2026-12-22", trigger: "scheduled", job_status: "succeeded", model: "5f6ff062" },
  ],
  qualified: {
    holdout_rule: "the last 20% of usable dates", eligible_now: false, blocked_by: [1, 2],
    holdout_if_run_now: { start: "2025-12-18", end: "2026-12-30", sessions: 250 },
    runs: [
      { data_through: "2028-04-03", run_session: "2028-04-04", sessions_to_wait: 319, sessions_since_previous_run: 319, holdout_start: "2026-12-28", holdout_end: "2028-04-09", holdout_sessions: 313, development_dates: 1252 },
      { data_through: "2029-11-09", run_session: "2029-11-12", sessions_to_wait: 723, sessions_since_previous_run: 404, holdout_start: "2028-04-10", holdout_end: "2029-11-15", holdout_sessions: 394, development_dates: 1575 },
    ],
  },
  research: {
    holdout_rule: "the last 50 usable dates", eligible_now: false, blocked_by: [2],
    holdout_if_run_now: { start: "2026-10-06", end: "2026-12-30", sessions: 50 },
    runs: [{ data_through: "2027-03-18", run_session: "2027-03-19", sessions_to_wait: 56, sessions_since_previous_run: 56, holdout_start: "2026-12-28", holdout_end: "2027-03-24", holdout_sessions: 50, development_dates: 1252 }],
  },
};

test("the forecast leads with the next date and names what blocks it", () => {
  const html = renderToStaticMarkup(<TrainingForecastView report={report} />);
  assert.match(html, /When can the next model train\?/);
  assert.match(html, /AAPL, MSFT, QQQ, SPY · yfinance prices · data through 2026-12-24/);
  assert.match(html, /<b>The next model that can be bound to a paper trial can train on 2028-04-04, after 319 sessions more of data\.<\/b> Trained today it would hold out 2025-12-18 to 2026-12-30, which overlaps 2 earlier holdouts\./);
  assert.match(html, /1308 daily bars a symbol from 2021-10-12 to 2026-12-24 · 1246 usable dates/);
  assert.match(html, /overlaps reservation 1 and 2/);
  assert.match(html, /2028-04-04<small class="block">after 319 sessions more of data, through 2028-04-03/);
  assert.match(html, /2026-12-28 to 2028-04-09<small class="block">313 sessions held out · 1252 dates to learn from/);
  assert.match(html, /2029-11-12<small class="block">404 sessions after the one before/);
  assert.match(html, /Research only, started by hand<small class="block font-normal">holds out the last 50 usable dates/);
  assert.match(html, /2024-09-16 to 2026-09-17<\/td><td>Can be bound to a paper trial<small class="block">yahoo_chart · data through 2026-09-11<\/small><\/td><td>manual run<small class="block">succeeded · model 73c35ac8/);
});

test("an unavailable forecast says why and still lists what is reserved", () => {
  const html = renderToStaticMarkup(<TrainingForecastView report={{ status: "unavailable", scope: report.scope, reservations: [],
    reason: "No verified source has 756 daily bars for every symbol through 2026-12-24." }} />);
  assert.match(html, /No verified source has 756 daily bars/);
  assert.match(html, /Nothing is reserved for these symbols/);
  assert.doesNotMatch(html, /Next training dates/);
});
