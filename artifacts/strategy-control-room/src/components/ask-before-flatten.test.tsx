import React from "react";
import test from "node:test";
import assert from "node:assert/strict";
import { renderToStaticMarkup } from "react-dom/server";
import { AskFirst } from "./stock-recovery-panel";

const render = (asking: "none" | "positions" | null) => renderToStaticMarkup(
  <AskFirst asking={asking} busy={false} onYes={() => {}} onNo={() => {}} />,
);

test("nothing is asked until a cancel button is pressed", () => assert.equal(render(null), ""));

test("each question names what its own button does", () => {
  assert.match(render("positions"), /removes every stop-loss and sells every holding.*Yes, sell everything.*No/);
  assert.match(render("none"), /removes every stop-loss and keeps the holdings.*Yes, cancel orders.*No/);
});

test("yes sends the action that was asked about, and only yes sends it", () => {
  const sent: string[] = [];
  const panel = AskFirst({ asking: "positions", busy: false, onYes: policy => sent.push(policy), onNo: () => sent.push("no") });
  const buttons = (panel!.props.children as React.ReactElement[]).filter(child => child.type === "button");
  (buttons[1].props as { onClick: () => void }).onClick();
  (buttons[0].props as { onClick: () => void }).onClick();
  assert.deepEqual(sent, ["no", "positions"]);
});
