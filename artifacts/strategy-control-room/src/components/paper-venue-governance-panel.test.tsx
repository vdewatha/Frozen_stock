import React from "react";
import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { QualificationSubmit } from "./paper-venue-governance-panel";

const render = (untouched: boolean, inForce: boolean, replace: boolean) => renderToStaticMarkup(
  <QualificationSubmit untouched={untouched} inForce={inForce} replace={replace} onReplace={() => {}} onSubmit={() => {}} disabled={false} />,
);

test("the empty form cannot be sent", () => {
  const html = render(true, false, false);
  assert.match(html, /disabled/);
  assert.match(html, /Fill in the evidence above first/);
});

test("replacing the qualification in force needs a tick and says what it does", () => {
  const html = render(false, true, false);
  assert.match(html, /disabled/);
  assert.match(html, /Paper trading stops until the new package passes and is activated again/);
  assert.doesNotMatch(render(false, true, true), /disabled/);
});

test("without a qualification in force filled-in evidence goes straight through", () => {
  const html = render(false, false, false);
  assert.doesNotMatch(html, /disabled/);
  assert.doesNotMatch(html, /checkbox/);
});
