import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";

import { SlowBookView, slowBookState } from "./slow-book-panel";
import type { SlowBook } from "@/lib/api";

const book: SlowBook = {
  engine: { enabled: true, paused: false, reason: null, since: null },
  holdings: { SGOV: { weight: 0.75003, target_weight: 0.75 }, VOO: { weight: null, target_weight: 0.19 } },
  schedule: { next: { tranche: 1, date: "2027-01-05" } },
};

test("a running book says when it trades next and what it holds", () => {
  const html = renderToStaticMarkup(<SlowBookView book={book} />);
  assert.match(html, /Running\./);
  assert.match(html, /Next date: 2027-01-05/);
  assert.match(html, /SGOV<\/td><td>75\.0%<\/td><td>75\.0%/);
  assert.match(html, /VOO<\/td><td>—/);
});

test("a paused book gives its reason and says that it waits for a person", () => {
  const html = renderToStaticMarkup(<SlowBookView book={{ ...book, engine: { ...book.engine, paused: true, reason: "paper return 1.03% vs replay 0.78%" } }} />);
  assert.match(html, /Paused\./);
  assert.match(html, /does not resume by itself/);
  assert.match(html, /paper return 1\.03% vs replay 0\.78%/);
  assert.doesNotMatch(html, /Next date/);
});

test("a book that is turned off is not called running", () => {
  assert.equal(slowBookState({ ...book.engine, enabled: false }).label, "Turned off");
});

test("a book that something else holds back is not called running and promises no date", () => {
  const held = { ...book, engine: { ...book.engine, held_back: "the Kill Switch is on." } };
  const html = renderToStaticMarkup(<SlowBookView book={held} />);
  assert.match(html, /Waiting\.<\/span> It places no orders now: the Kill Switch is on\./);
  assert.doesNotMatch(html, /Running|Next date/);
  const both = renderToStaticMarkup(<SlowBookView book={{ ...held, engine: { ...held.engine, paused: true, reason: "weights" } }} />);
  assert.match(both, /Paused\./);
  assert.match(both, /After that it still waits: the Kill Switch is on\./);
});
