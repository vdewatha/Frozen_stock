import assert from "node:assert/strict";
import test from "node:test";
import type { ReactElement } from "react";
import { renderToStaticMarkup as render } from "react-dom/server";
import { Router } from "wouter";
import { MorningBriefingView, type MorningBriefing } from "./morning-briefing-panel";

const renderToStaticMarkup = (node: ReactElement) => render(<Router ssrPath="/">{node}</Router>);

const briefing: MorningBriefing = {
  status: "ok", scope: "Research only.", enabled: true, session: "2026-12-10", written_at: "2026-12-11T00:12:00+00:00", stale: false,
  last_cycle: { session: "2026-12-10", status: "completed", stage: "experiments" },
  items: [
    { key: "regime", label: "Market regime", value: "Rising, elevated volatility", state: "ok", detail: "SPY +4.2% against its 200-day average", screen: "research/similar-markets" },
    { key: "accounting", label: "Unresolved accounting discrepancies", value: "1", state: "problem", detail: "first on 2026-12-08", screen: "portfolio/rebuild" },
    { key: "independent", label: "Independent strategy exposure", value: "about 3.2 of 8 strategies", state: "watch", detail: "4 groups by behaviour", screen: "research/independence" }],
  sections: { changed: ["Independent strategies: 3.2 → 2.6."], learned: ["Comparable past sessions still do not forecast better than the plain average."],
    wrong: ["NVDA (RSI(2), closed 2026-12-09, stop) lost 3.1%; it was up +2.4% first and gave it back."], unusual: [], investigate: [],
    uncertain: ["Counts of hypothetical trades are not independent samples."], operations: ["No operational problem found by the cycle."] },
};

test("the briefing lists each reading with its screen and the seven questions", () => {
  const html = renderToStaticMarkup(<MorningBriefingView briefing={briefing} />);
  assert.match(html, /Morning briefing<\/h2><span class="section-meta">after the close of 2026-12-10 · research only/);
  assert.match(html, /<a href="\/research\/similar-markets">Market regime<\/a><\/th><td><b>Rising, elevated volatility<\/b><\/td>/);
  assert.match(html, /<a href="\/portfolio\/rebuild">Unresolved accounting discrepancies<\/a><\/th><td><b>1<\/b><small class="ml-2">Problem<\/small>/);
  assert.match(html, /about 3\.2 of 8 strategies<\/b><small class="ml-2">Watch<\/small>/);
  assert.match(html, /What changed overnight<\/h3><ul[^>]*><li>Independent strategies: 3\.2 → 2\.6\.<\/li>/);
  assert.match(html, /Which predictions were wrong, and why<\/h3><ul[^>]*><li>NVDA/);
  assert.doesNotMatch(html, /Strategies behaving unusually/);          // an empty section is left out
  assert.doesNotMatch(html, /role="alert"/);
});

test("a missing, stale or interrupted briefing says so", () => {
  const none: MorningBriefing = { status: "none yet", scope: "Research only.", enabled: true, last_cycle: null, items: [], sections: {} };
  assert.match(renderToStaticMarkup(<MorningBriefingView briefing={none} />), /No briefing yet\. The overnight research cycle writes the first one after the next market close\./);
  assert.match(renderToStaticMarkup(<MorningBriefingView briefing={{ ...none, enabled: false }} />), /switched off/);
  const stopped = { ...briefing, stale: true, last_cycle: { session: "2026-12-15", status: "suspended", stage: "market", reason: "run time over 900 s" } };
  const html = renderToStaticMarkup(<MorningBriefingView briefing={stopped} />);
  assert.match(html, /more than four days old/);
  assert.match(html, /The latest cycle \(2026-12-15\) ended suspended: run time over 900 s\. The briefing below is the last one written\./);
  const partial = { ...briefing, last_cycle: { session: "2026-12-10", status: "partial", stage: "experiments", failed_steps: ["market"],
    attempts: 1, max_attempts: 3 } };
  const text = renderToStaticMarkup(<MorningBriefingView briefing={partial} />);
  assert.match(text, /The cycle for 2026-12-10 could not read one step \(market\)\. It will be tried again \(try 1 of 3 done\)\. The briefing below leaves those readings out\./);
  const spent = { ...partial, last_cycle: { ...partial.last_cycle, attempts: 3 } };
  assert.match(renderToStaticMarkup(<MorningBriefingView briefing={spent} />),
    /It was tried 3 times and will not be tried again for that session\./);
});

test("every run for the session is listed with who or what started it", () => {
  const withRuns = { ...briefing, last_cycle: { ...briefing.last_cycle!, attempt_log: [
    { at: "2026-12-11T00:10:00+00:00", status: "partial", failed: ["market"], by: "schedule" },
    { at: "2026-12-11T02:10:00+00:00", status: "partial", failed: ["market"] },
    { at: "2026-12-11T13:05:00+00:00", status: "completed", failed: [], by: "admin@example.test" },
  ] } };
  const html = renderToStaticMarkup(<MorningBriefingView briefing={withRuns} />);
  assert.match(html, /Runs for (<!-- -->)?2026-12-10(<!-- -->)? \((<!-- -->)?3(<!-- -->)?\)/);
  assert.match(html, /Dec 10, 7:10 PM(<!-- -->)? ET: (<!-- -->)?partial(<!-- -->)?, could not read market(<!-- -->)?,\s*(<!-- -->)?\s*(<!-- -->)?started by the schedule/);
  assert.match(html, /Dec 11, 8:05 AM(<!-- -->)? ET: (<!-- -->)?completed(<!-- -->)?,\s*(<!-- -->)?\s*(<!-- -->)?asked for by admin@example\.test/);
  assert.doesNotMatch(renderToStaticMarkup(<MorningBriefingView briefing={briefing} />), /Runs for/);
});

test("a halt since the briefing was written is shown first and replaces the old readiness", () => {
  const ready = { ...briefing, items: [...briefing.items,
    { key: "readiness", label: "Trading readiness", value: "Ready", state: "ok", detail: "account status: reconciled", screen: "risk/readiness" }] };
  const html = renderToStaticMarkup(<MorningBriefingView briefing={{ ...ready, readiness_now: { value: "Halted", tradable: false,
    reason: "Broker cash does not match", checked_at: "2026-12-11T08:00:00+00:00" } }} />);
  assert.match(html, /<p role="alert"><b>Right now paper trading is halted<\/b>: Broker cash does not match \(checked Dec 11, 3:00 AM ET\)\./);
  assert.match(html, /written Dec 10, 7:12 PM ET and does not know about anything since/);
  assert.match(html, /<b>Halted now<\/b><small class="ml-2">Problem<\/small><\/td><td>Broker cash does not match\. When written: Ready/);
  assert.doesNotMatch(html, /<b>Ready<\/b>/);
  const fine = renderToStaticMarkup(<MorningBriefingView briefing={{ ...ready, readiness_now: { value: "Ready", tradable: true, reason: null,
    checked_at: "2026-12-11T08:00:00+00:00" } }} />);
  assert.match(fine, /<b>Ready now<\/b><\/td><td>When written: Ready/);
  assert.doesNotMatch(fine, /role="alert"/);
});
