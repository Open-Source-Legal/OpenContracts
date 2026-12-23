"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { versionFromTag } = require("../scripts/version");

test("release tags become semantic versions", () => {
  assert.equal(versionFromTag("v3.1.1"), "3.1.1");
  assert.equal(versionFromTag("v3.0.0.b4"), "3.0.0-b4");
  assert.equal(versionFromTag("v3.2.0-rc.1"), "3.2.0-rc.1");
  assert.throws(() => versionFromTag("main"), /Not a release tag/);
});
