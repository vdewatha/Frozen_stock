import React from "react";
import test from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";

import type { StockRecoveryActionResult } from "@/lib/api";
import { FlattenResult } from "./stock-recovery-panel";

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

test("a complete flatten is green, and a plain cancel shows nothing", () => {
  assert.match(renderToStaticMarkup(<FlattenResult result={result("revalidation_required", "sold", "Sold: SPY 2.")} />), /bg-emerald-50/);
  assert.match(renderToStaticMarkup(<FlattenResult result={result("revalidation_required", "already_closed", "No longer held: SPY 2.")} />), /bg-emerald-50/);
  assert.equal(renderToStaticMarkup(<FlattenResult result={{ ...result("failed", "sold"), summary: undefined }} />), "");
  assert.equal(renderToStaticMarkup(<FlattenResult result={null} />), "");
});
