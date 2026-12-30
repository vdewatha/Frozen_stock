import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { AccountingReconstructionView, type AccountingReconstruction } from "./accounting-reconstruction-panel";

const report: AccountingReconstruction = {
  status: "ok", scope: "Read-only.",
  confidence_meanings: { exact: "Exact: added up from broker records to the cent.", modelled: "Modelled: never confirmed by the broker." },
  account: { broker: "alpaca_paper", reconciled_by_the_app: true, app_reports_unexplained_residual: false },
  period: { from: "2026-09-11T14:02:00+00:00", to: "2026-12-24", snapshot_days: 72, activities: 1284, activities_unread: 1 },
  summary: { unresolved: 1, explained: 1, first_unresolved_date: "2026-12-08", opening_cash_implied: "100000.00",
    unrealized_check_difference: "-3.10", headline_profit: "-369.69", profit_with_unpaid_dividends: "104.93" },
  figures: [{ name: "Total profit", value: "-369.69", confidence: "exact", source: "equity now less starting equity less money paid in" },
    { name: "Dividends due but not paid by the paper broker", value: "474.62", confidence: "modelled", source: "the app's modelled distributions" }],
  discrepancies: [
    { kind: "cash", what: "Broker cash moved by 12.50 with no stored broker activity to explain it.", first_date: "2026-12-08", amount: "12.50",
      share_of_starting_equity_pct: 0.0125, effect: "Realized profit is off by this amount.", status: "unresolved", confidence: "exact" },
    { kind: "dividend", what: "SGOV: 417.76 of dividends were due; the paper broker paid 0.00.", first_date: "2026-10-01", amount: "417.76",
      share_of_starting_equity_pct: 0.4178, effect: "Not a bookkeeping error: the paper broker does not pay these.", status: "explained", confidence: "modelled" }],
  daily: [{ day: "2026-12-24", broker_cash: "41250.10", rebuilt_cash: "41237.60", cash_difference: "12.50", broker_equity: "99630.31",
    rebuilt_equity: null, equity_difference: null }],
};

test("the rebuild leads with what is unresolved and when it began", () => {
  const html = renderToStaticMarkup(<AccountingReconstructionView report={report} />);
  assert.match(html, /2026-09-11 to 2026-12-24 · 1,284 broker activities · nothing is corrected here/);
  assert.match(html, /<p role="alert"><b>1 unresolved difference between the broker&#x27;s records and the app, the first on 2026-12-08\.<\/b> 1 more is explained\./);
  assert.match(html, /With the dividends the paper broker did not pay, profit would be \$104\.93\./);
  assert.match(html, /1 broker activity could not be read/);
  assert.match(html, /Cash<small class="block font-normal">Broker cash moved by 12\.50[^<]*<\/small><\/th><td>2026-12-08<\/td><td>\$12\.50<\/td><td>0\.0125%/);
  assert.match(html, /Dividends<small class="block font-normal">SGOV: 417\.76[^<]*<\/small><\/th><td>2026-10-01<\/td><td>\$417\.76<\/td><td>Not a bookkeeping error/);
  assert.match(html, /Total profit<\/th><td>−\$369\.69<\/td><td>Exact/);
  assert.match(html, /\$474\.62<\/td><td>Modelled/);
  assert.match(html, /Unrealized profit two ways differ by −\$3\.10/);
  assert.match(html, /2026-12-24<\/th><td>\$41,250\.10<\/td><td>\$41,237\.60<\/td><td>\$12\.50<\/td><td>\$99,630\.31<\/td><td>n\/a<\/td><td>n\/a/);
});

test("agreement and missing data are stated plainly", () => {
  const clean = { ...report, summary: { ...report.summary!, unresolved: 0, explained: 0, first_unresolved_date: null }, discrepancies: [],
    period: { ...report.period!, activities_unread: 0 } };
  const html = renderToStaticMarkup(<AccountingReconstructionView report={clean} />);
  assert.match(html, /<p><b>The broker&#x27;s records and the app&#x27;s figures agree: no unresolved difference\.<\/b><\/p>/);
  assert.match(html, /Nothing unresolved\./);
  const none: AccountingReconstruction = { status: "no snapshots", scope: "Read-only.", confidence_meanings: {}, figures: [], discrepancies: [], daily: [] };
  assert.match(renderToStaticMarkup(<AccountingReconstructionView report={none} />), /equity has not been recorded yet/);
});

test("the current cash check is shown line by line, with what is left over", () => {
  const check = { checked_at: "2026-12-30T08:03:00+00:00", matched: false, shares_match: true, account_status: "halted",
    halt_reason: "Broker cash does not match", broker_cash: "3428.76", replayed_cash: "3428.74552", difference: "0.01448", rounding: "-0.00552",
    rounding_measured: true, rounding_note: null, fees_awaiting_debit: "0", unexplained: "0.02",
    recent_fees: [{ date: "2026-12-29", amount: "-0.01", description: "TAF fee", awaiting_debit: false }] };
  const html = renderToStaticMarkup(<AccountingReconstructionView report={{ ...report, check }} />);
  assert.match(html, /The account is halted: Broker cash does not match\./);
  assert.match(html, /Cash from replaying every broker record<\/th><td>\$3428\.74552/);
  assert.match(html, /Of which cent rounding<\/th><td>−\$0\.00552/);
  assert.match(html, /Unexplained<\/th><td><b>\$0\.02<\/b><\/td><td>this is what keeps the account halted/);
  assert.match(html, /2026-12-29: -0\.01, TAF fee<\/li>/);
  const held = renderToStaticMarkup(<AccountingReconstructionView report={{ ...report, check: { ...check, matched: true, account_status: "reconciled",
    halt_reason: null, fees_awaiting_debit: "0.02", unexplained: "0" } }} />);
  assert.match(held, /Cash and shares match\./);
  assert.match(held, /nothing left over/);
});
