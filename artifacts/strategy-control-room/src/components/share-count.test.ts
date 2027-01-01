import assert from "node:assert/strict";
import test from "node:test";

import { shareCount } from "@/lib/utils";

test("a share count is shown without the broker's nine decimals", () => {
  assert.equal(shareCount("24.000000000"), "24");
  assert.equal(shareCount("167.957000000"), "167.957");
  assert.equal(shareCount("0.000000001"), "0.000000001");
  assert.equal(shareCount("1234"), "1,234");
  for (const missing of [null, undefined, "", "abc"]) assert.equal(shareCount(missing), "unknown");
});
