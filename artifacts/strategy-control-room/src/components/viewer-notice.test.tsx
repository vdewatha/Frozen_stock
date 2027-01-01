import assert from "node:assert/strict";
import { test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { ViewerNoticeText } from "./viewer-notice";

test("an account without rights is told why the stop buttons are gone and what to do", () => {
  const html = renderToStaticMarkup(<ViewerNoticeText session={{ role: "viewer", identity: "user_other" }} onSignOut={() => {}} />);
  assert.match(html, /not on the list/);
  assert.match(html, /Sign out<\/button>/);
  assert.match(html, /user_other/);
  assert.match(html, /Alpaca/);
});

test("a visitor who is not signed in is told that instead", () => {
  const html = renderToStaticMarkup(<ViewerNoticeText session={{ role: "viewer", identity: "anonymous_viewer" }} />);
  assert.match(html, /You are not signed in/);
  assert.doesNotMatch(html, /anonymous_viewer|CLERK_ROLE_MAPPINGS/);
});

test("the owner sees nothing extra", () => {
  for (const role of ["researcher", "operator", "admin"] as const) {
    assert.equal(renderToStaticMarkup(<ViewerNoticeText session={{ role, identity: "user_owner" }} />), "");
  }
});
