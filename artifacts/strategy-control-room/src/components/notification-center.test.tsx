import assert from "node:assert/strict";
import { test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { AccessRoleProvider } from "./access-control";
import { ExternalDeliverySummary, testAlertLines } from "./notification-center";
import type { AlertDeliveryStatus } from "@/lib/api";

const status: AlertDeliveryStatus = { channels: [], min_severity: "critical", dedupe_window_minutes: 60, max_attempts: 5, recent: [] };
const show = (delivery: AlertDeliveryStatus) =>
  renderToStaticMarkup(<AccessRoleProvider role="admin"><ExternalDeliverySummary delivery={delivery} /></AccessRoleProvider>);

test("without a channel there is nothing to test, and the page to follow is named", () => {
  const markup = show(status);
  assert.doesNotMatch(markup, /Send a test message/);
  assert.match(markup, /owner-alerts-on-your-phone/);
});

test("a channel can be tested, and a half-filled one says what it needs", () => {
  const markup = show({ ...status, channels: ["telegram"], missing: ["Email still needs ALERT_EMAIL_TO."] });
  assert.match(markup, /Send a test message/);
  assert.match(markup, /Email still needs ALERT_EMAIL_TO\./);
});

test("the answer of a test names each channel", () => {
  assert.deepEqual(testAlertLines({
    results: [{ channel: "telegram", sent: true, problem: null }, { channel: "email", sent: false, problem: "The mail server refused the user name or password." }],
    missing: [],
  }), ["telegram: sent. Look at your phone or mailbox.", "email: The mail server refused the user name or password."]);
});
