import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { CutoffWarning } from "./stock-training-lab";

const now = new Date("2027-03-20T15:00:00Z");

test("a past cutoff warns that the run uses up test dates", () => {
  assert.match(renderToStaticMarkup(<CutoffWarning cutoff="2027-03-19" now={now} />), /uses up test dates/);
});

test("today's cutoff and an empty one say nothing", () => {
  for (const cutoff of ["2027-03-20", ""]) assert.equal(renderToStaticMarkup(<CutoffWarning cutoff={cutoff} now={now} />), "");
});
