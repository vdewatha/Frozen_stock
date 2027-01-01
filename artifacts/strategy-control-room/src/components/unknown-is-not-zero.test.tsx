import assert from "node:assert/strict";
import test from "node:test";
import type { ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { AccessRoleProvider } from "./access-control";
import { AuditHistoryPanel } from "./audit-history-panel";
import { BrokerSafetyLab } from "./broker-safety-lab";
import { DeploymentMonitorPanel } from "./deployment-monitor-panel";
import { LiveMandatePanel } from "./live-mandate-panel";
import { LiveOperationsPanel } from "./live-operations-panel";
import { LivePilotPanel } from "./live-pilot-panel";
import { LossFeedbackPanel } from "./loss-feedback-panel";
import { MemoryReplayPanel } from "./memory-replay-panel";
import { NewsSentimentLab } from "./news-sentiment-lab";
import { NotificationCenter } from "./notification-center";
import { PaperMandatePanel } from "./paper-mandate-panel";
import { PaperVenueGovernancePanel } from "./paper-venue-governance-panel";
import { ReadinessChecklist } from "./readiness-checklist";
import { StockLearningCyclePanel } from "./stock-learning-cycle-panel";
import { StockPaperLedgerPanel } from "./stock-paper-ledger-panel";
import { StockMonitoringPanel } from "./stock-monitoring-panel";
import { StockTrainingLab } from "./stock-training-lab";
import { asOf, latestOnly, statusLine } from "../lib/snapshot-state";

/** What a panel says before it has an answer, which is also what it says when the answer never comes. */
const text = (panel: ReactElement) =>
  renderToStaticMarkup(<AccessRoleProvider role="admin">{panel}</AccessRoleProvider>).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");

const claims: [string, ReactElement, RegExp, RegExp][] = [
  ["account ledger", <StockPaperLedgerPanel />, /0 reported|0 retained|0 unknown cost|have been imported/, /Positions not loaded/],
  ["monitoring", <StockMonitoringPanel />, /No persistent breaches|0 breaches/, /Checks not loaded/],
  ["deployment", <DeploymentMonitorPanel />, /None|Live trading locked|Not deployable|gated/, /Live trading unknown/],
  ["readiness", <ReadinessChecklist />, /Blocked 0|Warnings 0|gated/, /Blocked unknown/],
  ["live operations", <LiveOperationsPanel />, /Live orders blocked|No alert observations/, /Live orders unknown/],
  ["live pilot", <LivePilotPanel />, /not approved|\$0\.00|Symbols: none/, /Primary: unknown/],
  ["live mandate", <LiveMandatePanel />, /No standing mandate|No suspensions/, /has not been loaded/],
  ["broker safety", <BrokerSafetyLab />, /live enabled|enabled No/, /Live enabled Unknown/],
  ["paper mandate", <PaperMandatePanel />, /none recorded|No cycle is currently waiting/, /unknown/],
  ["venue", <PaperVenueGovernancePanel />, /missing/, /unknown/],
  ["learning schedule", <StockLearningCyclePanel />, /Running on its normal schedule|> Active </, /has not been loaded/],
  ["training", <StockTrainingLab />, /No active paper binding|No durable jobs returned/, /whether a model is bound is unknown/],
  ["notifications", <NotificationCenter />, /Critical 0|No notifications match/, /Critical unknown/],
  ["audit", <AuditHistoryPanel />, /Risk 0|No audit events match/, /Risk unknown/],
  ["losses", <LossFeedbackPanel />, /No losing trades have been attributed/, /Loading/],
  ["memory replay", <MemoryReplayPanel />, /Pending 0|0 \/ 0/, /Pending unknown/],
  ["news", <NewsSentimentLab />, /neutral|0\.00/, /unknown/i],
];

for (const [name, panel, falseClaim, honest] of claims) {
  test(`${name}: an answer that has not arrived is unknown, not zero or none`, () => {
    const shown = text(panel);
    assert.doesNotMatch(shown, falseClaim);
    assert.match(shown, honest);
  });
}

test("figures kept after a failed refresh say when they are from", () => {
  const now = new Date(2026, 11, 31, 15, 0);
  assert.match(statusLine("Internal Server Error", new Date(2026, 11, 28, 15, 0).toISOString(), now), /^Internal Server Error · figures from .*Dec 28, 2026/);
  assert.equal(statusLine("Internal Server Error", null, now), "Internal Server Error");
  assert.equal(statusLine("Updated 3:00:00 PM", "2026-12-31T20:00:00Z", now), "Updated 3:00:00 PM");
});

test("only today's figures are shown by clock time alone", () => {
  const now = new Date(2026, 11, 31, 15, 0);
  assert.doesNotMatch(asOf(new Date(2026, 11, 31, 9, 30).toISOString(), now), /Dec/);
  assert.match(asOf(new Date(2026, 11, 30, 23, 59).toISOString(), now), /Dec 30, 2026/);
});

test("a slow answer for the last filter is ignored", () => {
  const next = latestOnly();
  const ninetyDays = next();
  const sevenDays = next();
  assert.equal(ninetyDays(), false);
  assert.equal(sevenDays(), true);
});
