import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { WeeklyReportView, type WeeklyReport } from "./weekly-report-panel";

const report: WeeklyReport = {
  week: "2026-W45", generated_at: "2026-11-07T14:07:00Z",
  this_week: { trades: 4, win_rate: 0.75, total_pnl: 12, avg_pnl: 3 },
  all_time: { trades: 36, win_rate: 0.6, total_pnl: 97.4, avg_pnl: 2.7, paper_bps: 8 },
  goal: { target: "profit_after_costs", label: "Profit after costs; win rate is context", min_trades_for_evidence: 30 },
  strategies: [{ strategy_id: 9, strategy_name: "RSI(2) Pullback", status: "paper_trading_candidate", week_trades: 4, week_pnl: 12,
    trades: 34, win_rate: 0.62, total_pnl: 105.4, paper_bps: 9, backtest_bps: 15, backtest_source: "reports/rsi2-scope-20261102.md",
    verdict: "on track with its backtest" }],
  blocked_buys: { submitted_buys: 1, blocked_buys: 2, top_reasons: [{ reason: "earnings on <date> fall within the <n>-session hold window", count: 2 }] },
  short_pilot: { enabled: true, gross_pl: "-0.01", filled_orders: 2 },
  open_unrealized_pnl: 14.5,
};

test("weekly report shows paper results next to the backtest and the blocked reasons", () => {
  const html = renderToStaticMarkup(<WeeklyReportView report={report} stored />);
  assert.match(html, /Week 2026-W45/);
  assert.match(html, /Stored weekly report/);
  assert.match(html, /RSI\(2\) Pullback/);
  assert.match(html, /\+9\.0 bps/);
  assert.match(html, /\+15\.0 bps/);
  assert.match(html, /on track with its backtest/);
  assert.match(html, /earnings on &lt;date&gt;/);
  assert.match(html, /costs unverified/);
  assert.doesNotMatch(html, /app off/);
  const off = renderToStaticMarkup(<WeeklyReportView report={{ ...report, missed_sessions: ["2026-11-05", "2026-11-06"] }} stored />);
  assert.match(off, /app off on 2 trading days/);
});

test("an empty account shows no invented trades", () => {
  const html = renderToStaticMarkup(<WeeklyReportView report={{ ...report, strategies: [], blocked_buys: { submitted_buys: 0, blocked_buys: 0, top_reasons: [] }, short_pilot: null }} stored={false} />);
  assert.match(html, /No closed trades yet/);
  assert.match(html, /No blocked buy signals recorded this week/);
  assert.match(html, /Live preview of the last 7 days/);
  assert.match(html, /^<div class="short-monitor /); // the class that gives its tables their columns
  assert.doesNotMatch(html, /Short automation/);
});

test("the week of the whole account and of the slow book stand beside the strategies' trades", () => {
  const html = renderToStaticMarkup(<WeeklyReportView stored report={{ ...report, open_trades_unrealized_pnl: 3.25,
    account: { change: -210.4, equity: 99630.31, unpaid_dividends: 247.09 },
    slow_book: { value: 93660.39, first_session: "2026-11-10", this_week: { sessions: 5, pnl: 40.1, return: 0.0004, distributions: 247.09 },
      since_start: { sessions: 32, pnl: 566.97, return: 0.0047, distributions: 474.62 } } }} />).replace(/<[^>]+>/g, "");
  assert.match(html, /Whole account, this week-\$210\.40now \$99,630\.31 · plus \$247\.09 of dividends the paper broker did not pay/);
  assert.match(html, /Slow book, this week\$40\.10dividends included · \$566\.97 since 2026-11-10/);
  assert.match(html, /Open trades\$3\.25/);
  assert.doesNotMatch(html, /\$14\.50/);
});

test("a report stored before says that its open positions include the slow book", () => {
  assert.match(renderToStaticMarkup(<WeeklyReportView stored report={report} />), /slow book included, not in totals/);
});
