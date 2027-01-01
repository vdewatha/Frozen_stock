import assert from "node:assert/strict";
import { test } from "node:test";

import { readRoleMappings } from "./role-mappings";

test("a good setting names its administrators and reports nothing", () => {
  assert.deepEqual(readRoleMappings('{"user_a":"admin","user_b":"viewer"}'), { mappings: { user_a: "admin", user_b: "viewer" } });
});

test("a setting that leaves nobody in charge gives no rights and says so", () => {
  for (const raw of [undefined, "", "{}", '{"user_a":"admin",}', '["user_a"]', "null", '{"user_a":"operator"}']) {
    const { mappings, problem } = readRoleMappings(raw);
    assert.ok(!Object.values(mappings).includes("admin"), String(raw));
    assert.match(problem ?? "", /no account is an administrator/, String(raw));
    assert.doesNotMatch(problem ?? "", /user_a/);
  }
});

test("an unknown role is ignored and counted", () => {
  const { mappings, problem } = readRoleMappings('{"user_a":"admin","user_b":"Admin","user_c":1}');
  assert.deepEqual(mappings, { user_a: "admin" });
  assert.match(problem ?? "", /2 line\(s\) ignored/);
});
