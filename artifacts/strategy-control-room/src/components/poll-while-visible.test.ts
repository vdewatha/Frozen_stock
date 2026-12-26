import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import test, { mock } from "node:test";
import { pollWhileVisible } from "../lib/poll-while-visible";

function fakePage() {
  const listeners = new Set<() => void>();
  const page = {
    visibilityState: "visible" as DocumentVisibilityState,
    addEventListener: (_type: string, listener: () => void) => { listeners.add(listener); },
    removeEventListener: (_type: string, listener: () => void) => { listeners.delete(listener); },
  };
  const show = (state: DocumentVisibilityState) => { page.visibilityState = state; listeners.forEach((listener) => listener()); };
  return { page: page as unknown as Document, show, listeners };
}

test("a hidden tab asks for nothing and catches up once when shown", () => {
  mock.timers.enable({ apis: ["setInterval"] });
  try {
    const { page, show, listeners } = fakePage();
    let calls = 0;
    const stop = pollWhileVisible(() => { calls += 1; }, 30_000, page);
    mock.timers.tick(90_000);
    assert.equal(calls, 3);
    show("hidden");
    mock.timers.tick(8 * 60 * 60 * 1000);
    assert.equal(calls, 3);
    show("visible");
    assert.equal(calls, 4);
    show("hidden");
    show("visible");
    assert.equal(calls, 4, "nothing was missed, so nothing is asked early");
    mock.timers.tick(30_000);
    assert.equal(calls, 5);
    stop();
    mock.timers.tick(90_000);
    show("hidden");
    show("visible");
    assert.equal(calls, 5);
    assert.equal(listeners.size, 0);
  } finally {
    mock.timers.reset();
  }
});

test("no panel polls the server with a bare interval", () => {
  const folder = new URL("./", import.meta.url);
  const bare = readdirSync(folder).filter((name) => name.endsWith(".tsx") && !name.includes(".test."))
    .filter((name) => /setInterval\(/.test(readFileSync(new URL(name, folder), "utf8")));
  // The short pilot's timer only redraws the clock on screen.
  assert.deepEqual(bare, ["short-pilot-monitor.tsx"]);
});
