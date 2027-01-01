import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";

import type { AccessRole, HoldingSettlementReview } from "@/lib/api";
import { AccessRoleProvider } from "./access-control";
import { HoldingSettlement, likelyCash } from "./holding-settlement";

const show = (review: HoldingSettlementReview, role: AccessRole = "admin") => renderToStaticMarkup(
  <AccessRoleProvider role={role}><HoldingSettlement busy={false} onSettle={() => undefined} review={review} /></AccessRoleProvider>);
const gone = [{ symbol: "SPY", shares: "10", cash_reported: "1250.00" }];

test("a bought-out holding offers the cash the broker reported, and needs a day and a reason first", () => {
  const html = show({ gone, appeared: [], cash_unexplained: "0" });
  assert.match(html, /10 SPY are gone at Alpaca/);
  assert.match(html, /value="1250\.00"/);
  assert.match(html, /<button[^>]*disabled=""[^>]*>Settle this holding/);
  assert.doesNotMatch(html, /Became another stock|Cash also differs/);
});

test("cash without a record is added and named", () => {
  const review = { gone: [{ ...gone[0], cash_reported: "0.00" }], appeared: [], cash_unexplained: "1250" };
  assert.equal(likelyCash(review, "SPY"), "1250.00");
  assert.match(show(review), /Cash also differs by \$1250\.00/);
});

test("a new stock in place of the old one starts as an exchange", () => {
  const html = show({ gone, appeared: [{ symbol: "NEW", shares: "5" }], cash_unexplained: "0" });
  assert.match(html, /5 NEW were added without a purchase/);
  assert.match(html, /<option value="became" selected="">/);
  assert.match(html, /for old shares/);
});

test("only an admin can settle", () => {
  assert.doesNotMatch(show({ gone, appeared: [], cash_unexplained: "0" }, "viewer"), /<button/);
});
