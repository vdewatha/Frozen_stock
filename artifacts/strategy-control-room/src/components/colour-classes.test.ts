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
