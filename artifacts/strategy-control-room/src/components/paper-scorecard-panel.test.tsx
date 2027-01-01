import React from "react";
import test from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";
import { PaperScorecardPanel, ScorecardMoney, formatPct, formatUsd } from "./paper-scorecard-panel";
import type { PaperScorecard } from "../lib/api";
import { resolveWorkspacePage } from "../lib/workspace-navigation";

test("scorecard formatters never show NaN", () => {
  assert.equal(formatPct(0.8), "80.0%");
  assert.equal(formatPct(null), "n/a");
  assert.equal(formatUsd(-2), "-$2.00");
  assert.equal(formatUsd(Number.NaN), "n/a");
});

test("scorecard panel renders a read-only loading state under Portfolio", () => {
  const html = renderToStaticMarkup(<PaperScorecardPanel />);
  assert.match(html, /Paper trade scorecard/);
  assert.match(html, /Read-only/);
  assert.doesNotMatch(html, /Submit|Place order|Close position/);
  assert.equal(resolveWorkspacePage("/portfolio/scorecard")?.section, "scorecard");
});

const stats = { trades: 61, wins: 18, losses: 43, total_pnl: -439.43 };
const card = {
  days: 90, headline: stats, by_source: [{ key: "probe", trades: 13, total_pnl: -21.54 }],
  benchmark: { symbol: "SPY", status: "available", benchmark_return: -0.032, bot_return_on_equity: -0.0044,
    same_days: { symbol: "SPY", trades: 60, trades_without_a_price: 1, bot_pnl: -430.1, benchmark_pnl: -385.2 } },
  open_mark_to_market: { positions: 11, unrealized_pnl: 92.35, unmarked_positions: 0, note: "", strategy_trades: { positions: 2, unrealized_pnl: 4.5, unmarked_positions: 0 } },
  books: { slow_book: { status: "available", value: 93660.39, first_session: "2026-11-10", last_session: "2026-12-24",
    window: { sessions: 20, pnl: 310.2, return: 0.003, distributions: 474.62 }, since_start: { sessions: 32, pnl: 566.97, return: 0.0047, distributions: 474.62 } } },
} as unknown as PaperScorecard;

test("the trades are compared with the same money on the same days, apart from the slow book", () => {
  const html = renderToStaticMarkup(<ScorecardMoney card={card} />).replace(/<[^>]+>/g, "");
  assert.match(html, /same money on the same days-\$430\.10 trades · -\$385\.20 SPY60 trades compared, 1 without an index price/);
  assert.match(html, /2 open · \$4\.50/);
  assert.match(html, /\$310\.20 in 90 days · \$566\.97 since 2026-11-10held \$93,660\.39 at the close of 2026-12-24 · \$474\.62 of dividends counted/);
  assert.match(html, /13 closed · -\$21\.54/);
  // A few percent of the account against all of it in the index made idle money look like skill.
  assert.doesNotMatch(html, /-3\.2%|-0\.4%|11 open|92\.35/);
});

test("the comparison says so when there is nothing to compare", () => {
  const html = renderToStaticMarkup(<ScorecardMoney card={{ ...card, benchmark: undefined, books: { slow_book: { status: "not_started", reason: "the slow book has no recorded daily P&L yet" } }, by_source: [] }} />);
  assert.match(html, /No trade to compare/);
  assert.match(html, /no recorded daily P&amp;L yet/);
});
