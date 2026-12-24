"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { linkDestination } = require("../links");

const BACKEND = "http://127.0.0.1:8123";

test("the backend's own pages stay in the app", () => {
  assert.equal(linkDestination(`${BACKEND}/corpuses`, BACKEND), "app");
});

test("web and mail links open in the user's browser", () => {
  for (const target of [
    "https://example.com/statute",
    "http://127.0.0.1:9999/", // another program on this machine
    "mailto:counsel@example.com",
  ]) {
    assert.equal(linkDestination(target, BACKEND), "browser", target);
  }
});

test("other schemes go nowhere", () => {
  for (const target of ["file:///etc/passwd", "javascript:alert(1)", "calc:", "not a url"]) {
    assert.equal(linkDestination(target, BACKEND), "nowhere", target);
  }
});

test("before the backend is up, nothing counts as the app", () => {
  assert.equal(linkDestination("https://example.com/", null), "browser");
});
