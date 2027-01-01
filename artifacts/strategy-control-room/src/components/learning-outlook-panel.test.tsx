import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { LearningOutlookView, when, type OutlookRow } from "./learning-outlook-panel";

const now = "2027-02-10T21:00:00+00:00";
const row = (change: Partial<OutlookRow> = {}): OutlookRow => ({
  part: "Trade review", question: "Did we buy the right stock?", have: 17.9, needed: 30, unit: "separate days", since: "2026-12-14",
  state: "date", earliest: "2027-05-14", answer: null, note: null, ...change,
});

test("a date is a month while it is near and a year when it is far", () => {
  assert.equal(when(row(), now), "About May 2027");
  assert.equal(when(row({ earliest: "2029-01-20" }), now), "About January 2029");
  assert.equal(when(row({ earliest: "2036-04-05" }), now), "About 2036");
  assert.equal(when(row({ earliest: "2027-06-01" }), now), "About June 2027");   // not May in a New York browser
});

test("no date is said in words, never shown as a date", () => {
  assert.equal(when(row({ state: "nothing_yet", earliest: null }), now), "No date: nothing counted yet");
  assert.equal(when(row({ state: "no_pace", earliest: null }), now), "No date: too little to see a pace");
  assert.equal(when(row({ state: "out_of_reach", earliest: null }), now), "Not reachable at this pace");
  assert.equal(when(row({ state: "enough", earliest: null }), now), "Enough now");
});

test("the table never rounds the evidence up to what is needed", () => {
  const html = renderToStaticMarkup(<LearningOutlookView outlook={{ generated_at: now, rows: [row({ have: 29.9 }),
    row({ question: "Closed one", state: "answered", earliest: null, answer: "closed: stop rule" })], unread: [] }} />);
  assert.match(html, /<td>29 of 30<small/);
  assert.match(html, /About May 2027/);
  assert.match(html, /Answered<small class="block">closed: stop rule/);
  assert.doesNotMatch(html, /Could not be read/);
});

test("a part that could not be read is named", () => {
  const html = renderToStaticMarkup(<LearningOutlookView outlook={{ generated_at: now, rows: [], unread: [{ part: "Frozen experiments", error: "KeyError" }] }} />);
  assert.match(html, /role="alert"[^>]*>Could not be read: Frozen experiments\./);
});
