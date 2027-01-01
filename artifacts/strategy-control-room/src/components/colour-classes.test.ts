import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import resolveConfig from "tailwindcss/resolveConfig";

import config from "../../tailwind.config";

/** A colour class that Tailwind does not know is dropped without a word: no warning colour, or white text on nothing. */
test("every shade a screen asks for exists", () => {
  const palette = resolveConfig(config).theme.colors as unknown as Record<string, string | Record<string, string>>;
  const source = join(process.cwd(), "src");
  const missing = new Set<string>();
  for (const file of readdirSync(source, { recursive: true }) as string[]) {
    if (!/\.tsx?$/.test(file) || /\.test\./.test(file)) continue;
    for (const [whole, name, shade] of readFileSync(join(source, file), "utf8")
      .matchAll(/\b(?:bg|text|border(?:-[trblxy])?|ring|divide|from|to|fill|stroke|accent|outline|decoration)-([a-z]+)-(\d{2,3})\b/g)) {
      if (!(name in palette)) continue;
      const scale = palette[name];
      if (typeof scale === "string" || !(shade in scale)) missing.add(whole);
    }
  }
  assert.deepEqual([...missing].sort(), []);
  assert.equal((palette.amber as Record<string, string>).DEFAULT, "#b87912");
});

/** "anywhere" let every table cell, button and badge shrink to a letter a line: "Clos e", "rea dy", "-$ 6.6 5". */
test("words stay whole, and every button class has a style", () => {
  const source = join(process.cwd(), "src");
  const css = readFileSync(join(source, "index.css"), "utf8");
  assert.doesNotMatch(css, /overflow-wrap:\s*anywhere|word-break:\s*break-all/);
  const used = new Set((readdirSync(source, { recursive: true }) as string[]).filter((file) => /\.tsx$/.test(file) && !/\.test\./.test(file))
    .flatMap((file) => [...readFileSync(join(source, file), "utf8").matchAll(/className="([a-z]+-action)\b/g)].map((match) => match[1])));
  assert.ok(used.size >= 2);
  for (const name of used) assert.match(css, new RegExp(`\\.${name} \\{`), `${name} has no style`);
});
