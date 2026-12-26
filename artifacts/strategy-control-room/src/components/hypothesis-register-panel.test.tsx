import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { filterEntries, HypothesisRegisterView, NO_FILTERS, type HypothesisEntry, type HypothesisRegister } from "./hypothesis-register-panel";

const failed: HypothesisEntry = {
  id: "earnings-drift", source: "report", family: "post_earnings_drift", title: "Post-earnings drift",
  hypothesis: "Stocks that jump on an earnings release keep rising.", data: "every US-listed filer since 2016, delisted included",
  status: "failed", result: "+0.76% a hold, -0.44% against SPY.", why: "With delisted stocks the drift does not beat SPY.",
  decided_on: "2026-11-11", next_decision: null, revisit_if: "Intraday reaction data.",
  sources: { reports: ["reports/earnings-drift-delisted-20261111.md"], notes: null, pr: 92 },
  dataset: { snapshots: [{ name: "earnings-drift-delisted-20261111", snapshot_id: "cb6f332389ecdf167f91141c085524f5ac77b4079a5d6d87825ac6c8662f00a2" }], note: "assigned after the study ran" },
  can_place_paper_orders: false, paper_orders: { can_place: false, detail: "research only: no strategy row", rows: [] },
};
const collecting: HypothesisEntry = {
  id: "forward-experiment-2", source: "forward_experiment", family: "weekly_reversal", title: "Forward experiment 2: rule_1cd460d679",
  hypothesis: "BUY when dist_sma_200 > 0 and ret_5 < -0.08", data: "the bot's own paper trades since registration",
  status: "collecting", result: "no review recorded yet; needs 800 trades", why: "Pre-registered and frozen.",
  decided_on: null, next_decision: { date: "2027-02-10", note: "first review no earlier than this date" },
  sample: { required: 800, observed: 12, expected_trades_per_year: 45, years_to_verdict: 17.8 },
  revisit_if: "Nothing on history.", sources: { reports: ["reports/local-sweep-20261110/forward-experiments.md"], notes: null, pr: null },
  can_place_paper_orders: true,
  paper_orders: { can_place: true, detail: "learning-sized exploration entries only",
    rows: [{ strategy_type: "rule_1cd460d679", status: "paper_trading_candidate", can_place: true, detail: "learning-sized exploration entries only" }] },
};
const passed: HypothesisEntry = { ...failed, id: "vix-gate", family: "market_timing_gates", title: "VIX fear gate", status: "passed",
  result: "Adopted for Channel Breakout only.", caveat: "In-sample on a survivor list.", sources: { reports: ["reports/vix-gate-20261106.md"], notes: null, pr: null } };

const past: HypothesisEntry = {
  ...failed, id: "etf-top3-relative-momentum", family: "trend_following_sleeve", title: "Top-3 relative momentum over 8 ETFs", origin: "backfill",
  hypothesis: "Holding the three strongest ETFs beats a static mix.", result: "6.6% a year at a -24.9% drawdown.", dataset: null, why: "Results depend on which day it trades.",
  research: {
    kind: "hypothesis_test", tried_because: null, signal: "rank 8 ETFs by past return", parameters: { lookback_months: [6, 12], top: 3 },
    searches: [{ id: "top3-rule", configurations: 1, unit: "one rule", tally: "configurations", counted_in: [] },
      { id: "top3-again", configurations: 3104, unit: "one rule", tally: "configurations", counted_in: ["sweep"] },
      { id: "top3-unknown", configurations: null, unit: "one rebalance day", tally: "configurations", counted_in: [] }],
    data_used: [{ asset: "us_equity", universe: "cross_asset_etfs", symbols: ["GLD", "TLT"], start: "2008-07-01", end: null, kind: "daily_bars", role: "all" }],
    disposition: { state: "dropped", text: "Dropped for turnover." }, uncertain: [{ text: "No delisted funds in the list.", source: "reports/x.md" }],
  },
  paper_orders: { can_place: false, linked: false, detail: "not linked to a strategy row: this record describes past research", rows: [] },
};

const register: HypothesisRegister = {
  as_of: "2026-11-16T15:00:00Z", updated: "2026-11-16", statuses: ["passed", "failed", "inconclusive", "collecting"],
  counts: { passed: 1, failed: 1, inconclusive: 0, collecting: 1 }, can_place_paper_orders: 1,
  closed_families: { post_earnings_drift: ["earnings-drift"] }, entries: [failed, collecting, passed],
  unavailable: [{ source: "strategy_discovery", error: "RuntimeError: boom" }],
  note: "passed means a pre-set rule was met on the data named; it is not a claim of profit.",
};

test("the register shows the verdict, the reason, the next decision and whether each hypothesis can trade", () => {
  const html = renderToStaticMarkup(<HypothesisRegisterView register={register} />);
  assert.match(html, /What the research has established/);
  assert.match(html, /3 records/);
  assert.match(html, /it is not a claim of profit/);
  assert.match(html, /Post-earnings drift/);
  assert.match(html, /With delisted stocks the drift does not beat SPY/);
  assert.match(html, /research only: no strategy row/);
  assert.match(html, /PR #92/);
  assert.match(html, /Data snapshot: earnings-drift-delisted-20261111 \(cb6f332389ec\)/);
  assert.match(html, /needs 800 trades, has 12/);
  assert.match(html, /about 17\.8 years at the expected rate/);
  assert.match(html, /learning-sized exploration entries only/);
  assert.match(html, /Caveat: In-sample on a survivor list/);
  assert.match(html, /Closed families[^<]*post earnings drift/);
  assert.match(html, /strategy discovery unavailable: RuntimeError: boom/);
});

test("filtering by verdict shows only those hypotheses", () => {
  const html = renderToStaticMarkup(<HypothesisRegisterView register={register} filters={{ ...NO_FILTERS, status: "collecting" }} onFilters={() => undefined} />);
  assert.match(html, /Forward experiment 2/);
  assert.doesNotMatch(html, /Post-earnings drift/);
  assert.match(html, /Collecting evidence · 1 record matches/);
  assert.match(html, /aria-pressed="true"[^>]*>Collecting evidence/);
  const empty = renderToStaticMarkup(<HypothesisRegisterView register={register} filters={{ ...NO_FILTERS, status: "inconclusive" }} />);
  assert.match(empty, /No record matches\. That means nothing is recorded here, not that it was never tried/);
});

test("search needs every word, reads the research details, and combines with the other filters", () => {
  const entries = [failed, collecting, passed, past];
  const ids = (change: Partial<typeof NO_FILTERS>) => filterEntries(entries, { ...NO_FILTERS, ...change }).map(entry => entry.id);
  assert.deepEqual(ids({}), entries.map(entry => entry.id));
  assert.deepEqual(ids({ text: "Momentum ETFs" }), ["etf-top3-relative-momentum"]);
  assert.deepEqual(ids({ text: "gld turnover" }), ["etf-top3-relative-momentum"]);
  assert.deepEqual(ids({ text: "momentum insider" }), []);
  // A record about the idea comes before one that only mentions it.
  const mentions = { ...failed, id: "mentions", why: "No relative momentum here." };
  assert.deepEqual(filterEntries([mentions, past], { ...NO_FILTERS, text: "relative momentum" }).map(entry => entry.id), [past.id, "mentions"]);
  assert.deepEqual(ids({ family: "market_timing_gates" }), ["vix-gate"]);
  const replaced: HypothesisEntry = { ...passed, id: "vix-gate-old", superseded_by: "vix-gate" };
  assert.deepEqual(filterEntries([replaced, passed], NO_FILTERS).map(entry => entry.id), ["vix-gate", "vix-gate-old"]);
  assert.deepEqual(ids({ outcome: "dropped" }), ["etf-top3-relative-momentum"]);
  assert.deepEqual(ids({ origin: "backfill" }), ["etf-top3-relative-momentum"]);
  assert.deepEqual(ids({ origin: "register", status: "failed" }), ["earnings-drift"]);
});

test("a past study shows why, what was searched, on which data, and never a yes or no on orders", () => {
  const old: HypothesisEntry = { ...passed, id: "vix-gate-old", superseded_by: "vix-gate" };
  const html = renderToStaticMarkup(<HypothesisRegisterView onFilters={() => undefined} register={{ ...register, entries: [past, old],
    searched: { at_least: 3757, at_most: 3906, looks: 10615, size_not_recorded: ["a", "b"] } }} />);
  assert.match(html, /3,757 to 3,906/);
  assert.match(html, /plus 2 searches of unrecorded size/);
  assert.match(html, /Tried because: not recorded/);
  assert.match(html, /Settings: lookback months 6, 12; top 3/);
  assert.match(html, /Searched: 1 × one rule/);
  assert.match(html, /3,104 × one rule[^<]*\(already counted in an earlier search\)/);
  assert.match(html, /number not recorded × one rebalance day/);
  assert.match(html, /Data: cross asset etfs, daily bars, 2008-07-01 to end not recorded/);
  assert.match(html, /What became of it: dropped\. Dropped for turnover/);
  assert.match(html, /Still uncertain: No delisted funds in the list/);
  assert.match(html, /<td>Not linked/);
  assert.match(html, /Added later from old reports · trend following sleeve/);
  assert.match(html, /Replaced by vix-gate; kept for history/);
  assert.match(html, /type="search"/);
});

test("a long list is shown in parts", () => {
  const many = Array.from({ length: 45 }, (_, index) => ({ ...failed, id: `study-${index}` }));
  const html = renderToStaticMarkup(<HypothesisRegisterView register={{ ...register, entries: many }} onMore={() => undefined} />);
  assert.match(html, /All · 45 records match/);
  assert.match(html, /Showing 40 of 45/);
  assert.match(html, /Show more/);
});
