import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import React from "react";
import { renderToPipeableStream, renderToStaticMarkup } from "react-dom/server";
import { Writable } from "node:stream";
import { lazyPanel, PanelError, PanelLoader } from "./lazy-panel";

const render = (node: React.ReactNode) => new Promise<string>((resolve, reject) => {
  let html = "";
  const sink = new Writable({ write(chunk, _encoding, done) { html += chunk; done(); }, final(done) { resolve(html); done(); } });
  const stream = renderToPipeableStream(node, { onAllReady: () => stream.pipe(sink), onError: reject });
});

test("a panel is downloaded when first shown, and once more after a dropped connection", async () => {
  let asked = 0;
  const Panel = lazyPanel(async () => {
    asked += 1;
    if (asked === 1) throw new TypeError("Failed to fetch dynamically imported module: /assets/x.js");
    return { Panel: ({ name }: { name: string }) => <p>Hello {name}</p> };
  }, "Panel");
  assert.equal(asked, 0);
  assert.match(await render(<PanelLoader><Panel name="there" /></PanelLoader>), /Hello (<!-- -->)?there/);
  assert.equal(asked, 2);
});

test("a missing file offers a reload; any other error offers another try", () => {
  const show = (message: string) => renderToStaticMarkup(<PanelError error={new Error(message)} resetError={() => {}} />);
  for (const message of ["Failed to fetch dynamically imported module: /assets/a.js", "Importing a module script failed.",
    "error loading dynamically imported module: /a.js", "Unable to preload CSS for /a.css"]) {
    assert.match(show(message), /new version may have been published.*Reload the page/);
  }
  assert.match(show("Cannot read properties of undefined"), /rest of the workspace is still running.*Try again/);
});

test("the controls used in an emergency are part of the main file", () => {
  const home = readFileSync(new URL("../pages/home.tsx", import.meta.url), "utf8");
  for (const name of ["PaperOverviewPanel", "StockRecoveryPanel", "RiskSettingsPanel"]) {
    assert.match(home, new RegExp(`^import \\{ ${name} \\} from`, "m"));
  }
  assert.doesNotMatch(home, /lazyPanel\(\(\) => import\("@\/components\/(stock-recovery|risk-settings|paper-overview)/);
});
