import React from "react";
import test from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import { ApiError, type AccessRole, type StockPaperRecoveryStatus, type StockAutoResumeStatus, type StockRecoveryActionResult, type StockSplitReview } from "@/lib/api";
import { AccessRoleProvider } from "./access-control";
import {
  answerWasLost, recordedFlatten, AutoResumeSection, CancelOrdersWarning, FlattenResult, recoveryKillSwitchGuidance, SplitReview,
} from "./stock-recovery-panel";

function result(status: string, outcome: string, summary?: string): StockRecoveryActionResult {
  return {
    status,
    cancelled_order_ids: [],
    failures: [],
    flattened_order_ids: [],
    summary,
    positions: [{
      symbol: "SPY", quantity: "2", quantity_sold: "0", outcome, order_open: false, stop_active: false,
      order_id: null, order_status: null, reason: null,
    }],
  };
}

test("an incomplete flatten shows what was not sold, as a warning", () => {
  const html = renderToStaticMarkup(<FlattenResult result={result("failed", "not_sold", "NOT sold: SPY 2 (no current broker price).")} />);
  assert.match(html, /NOT sold: SPY 2 \(no current broker price\)/);
  assert.match(html, /bg-red-50/);
});

test("an accepted but unfilled sell is not shown as success", () => {
  const html = renderToStaticMarkup(<FlattenResult result={result("revalidation_required", "submitted", "Sell order at the broker, not filled yet: SPY 2.")} />);
  assert.match(html, /bg-red-50/);
});

test("the cancel buttons say beforehand that the stop-losses go too", () => {
  const html = renderToStaticMarkup(<CancelOrdersWarning />);
  assert.match(html, /remove every stop-loss/);
  assert.match(html, /use Kill Switch instead/);
});

test("a plain cancel names the positions it left without a stop-loss, as a warning", () => {
  const cancelled = (extra: Partial<StockRecoveryActionResult>): StockRecoveryActionResult => ({
    status: "revalidation_required", cancelled_order_ids: [1], failures: [], flattened_order_ids: [], ...extra });
  const bare = renderToStaticMarkup(<FlattenResult result={cancelled({ summary: "NO stop-loss now: SPY 2.", positions_without_stop: ["SPY"] })} />);
  assert.match(bare, /<strong>Cancel orders:<\/strong> NO stop-loss now: SPY 2\./);
  assert.match(bare, /bg-red-50/);
  assert.match(renderToStaticMarkup(<FlattenResult result={cancelled({ summary: "could not be listed" })} />), /bg-red-50/);
  assert.match(renderToStaticMarkup(<FlattenResult result={cancelled({ summary: "No position is held.", positions_without_stop: [] })} />), /bg-emerald-50/);
});

test("what a cancel left behind says when it was true", () => {
  const html = renderToStaticMarkup(<FlattenResult result={{ ...result("failed", "not_sold", "NOT sold: SPY 2."), at: "2026-12-23T16:02:09Z" }} />);
  assert.match(html, /As it was at [^<]*:02:09[^<]*Portfolio shows what is held now\./);
  assert.doesNotMatch(renderToStaticMarkup(<FlattenResult result={result("failed", "not_sold", "NOT sold: SPY 2.")} />), /As it was/);
});

test("a complete flatten is green, and a result without a summary shows nothing", () => {
  assert.match(renderToStaticMarkup(<FlattenResult result={result("revalidation_required", "sold", "Sold: SPY 2.")} />), /bg-emerald-50/);
  assert.match(renderToStaticMarkup(<FlattenResult result={result("revalidation_required", "already_closed", "No longer held: SPY 2.")} />), /bg-emerald-50/);
  assert.equal(renderToStaticMarkup(<FlattenResult result={{ ...result("failed", "sold"), summary: undefined }} />), "");
  assert.equal(renderToStaticMarkup(<FlattenResult result={null} />), "");
});

test("after an unfinished flatten the panel says why there is no Resume and what to press", () => {
  const unfinished = recoveryKillSwitchGuidance("paused", true);
  assert.equal(unfinished.canResume, false);
  assert.match(unfinished.hint, /Press Cancel and flatten again to sell the rest, or Cancel orders to keep the positions/);
  assert.match(recoveryKillSwitchGuidance("cooldown", true).hint, /Resume paper recovery also clears/);
});

test("a halted account is named even though no recovery pause is waiting", () => {
  const autoResume: StockAutoResumeStatus = { enabled: true, classes: {}, operator_only: [], history: [],
    current: { halted: false, explained: false, class: null, reason: "Recovery is not halted" } };
  const halted = renderToStaticMarkup(<AutoResumeSection autoResume={autoResume} accountStatus="halted"
    accountHaltReason="Broker cash does not match" cashDifference />);
  assert.match(halted, /halted by the account, not by recovery: Broker cash does not match\./);
  assert.match(halted, /ends by itself at the first broker check where cash and shares match again/);
  assert.match(halted, /bg-red-50/);
  assert.doesNotMatch(halted, /No halt is waiting/);
  // A split or a buyout ends only when a person says what became of the shares.
  const waiting = renderToStaticMarkup(<AutoResumeSection autoResume={autoResume} accountStatus="halted"
    accountHaltReason="Shares do not match" cashDifference needsYou />);
  assert.match(waiting, /ends when you say what became of the shares/);
  assert.doesNotMatch(waiting, /ends by itself/);
  assert.match(renderToStaticMarkup(<AutoResumeSection autoResume={autoResume} accountStatus="reconciled" />), /No halt is waiting for recovery\./);
});

test("a flatten whose answer was lost shows the result the server recorded", () => {
  // Safari gives up after a minute with a plain error; a refusal is an answer.
  assert.equal(answerWasLost(new TypeError("Load failed")), true);
  assert.equal(answerWasLost(new ApiError(504)), true);
  assert.equal(answerWasLost(new ApiError(409, "Stock paper account is not initialized")), false);

  const event = (id: number, action: string, status: string, reason: string, positions: unknown[] = []) =>
    ({ id, action, status, reason, actor: "owner", created_at: null, payload: { positions } });
  const recovery = { events: [
    event(9, "cooldown", "active", "later"), event(8, "flatten", "incomplete", "NOT sold: SPY 2.", [{ symbol: "SPY", outcome: "not_sold" }]),
    event(5, "flatten", "complete", "Sold: QQQ 1.", [{ symbol: "QQQ", outcome: "sold" }]),
  ] } as unknown as StockPaperRecoveryStatus;
  const shown = (after: number) => renderToStaticMarkup(<FlattenResult result={recordedFlatten(recovery, after)} />);
  assert.match(shown(5), /Cancel and flatten:<\/strong> NOT sold: SPY 2\./);
  assert.match(shown(5), /bg-red-50/);
  assert.match(renderToStaticMarkup(<FlattenResult result={recordedFlatten({ ...recovery, events: recovery.events.slice(2) }, 0)} />), /bg-emerald-50/);
  assert.equal(shown(8), "", "an earlier press is not this one's result");
  assert.equal(recordedFlatten(null, 0), null);
});

test("a changed share count shows both counts, and can only be accepted when cash matches", () => {
  const show = (extra: Partial<StockSplitReview>, role: AccessRole = "admin") => renderToStaticMarkup(
    <AccessRoleProvider role={role}>
      <SplitReview
        busy={false}
        onAccept={() => undefined}
        row={{ symbol: "SPY", expected_shares: "10", broker_shares: "20", listed_split: "2 for 1", ex_date: "2026-12-31",
          cash_matches: true, explained: true, why: "10 shares become 20", ...extra }}
      />
    </AccessRoleProvider>);
  const explained = show({});
  assert.match(explained, /SPY: Alpaca shows 20 shares, the recorded trades give 10/);
  assert.match(explained, /2 for 1 split on 2026-12-31\. 10 shares become 20\./);
  assert.match(explained, /<button[^>]*disabled=""[^>]*>Accept 20 shares/); // a reason comes first
  assert.doesNotMatch(explained, /for old shares/);
  assert.match(show({ explained: false, listed_split: null, ex_date: null, why: "no split of this stock is listed" }), /for old shares/);
  const cash = show({ cash_matches: false, explained: false });
  assert.match(cash, /Cash does not match either/);
  assert.doesNotMatch(cash, /<button/);
  assert.doesNotMatch(show({}, "viewer"), /<button/);
});
