"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { DOCUMENTATION_URL, menuTemplate } = require("../menu");

const roles = (template) => template.map((entry) => entry.role);

test("every platform has the edit menu, and macOS its application menu", () => {
  assert.deepEqual(roles(menuTemplate({ platform: "linux" })), [
    "fileMenu",
    "editMenu",
    "viewMenu",
    "windowMenu",
    "help",
  ]);
  assert.equal(roles(menuTemplate({ platform: "darwin" }))[0], "appMenu");
});

test("the help menu runs the shell's actions", () => {
  const calls = [];
  const record = (name) => (argument) => calls.push([name, argument]);
  const help = menuTemplate({
    platform: "win32",
    signInAgain: record("signInAgain"),
    openDataFolder: record("openDataFolder"),
    openLog: record("openLog"),
    openLink: record("openLink"),
  }).at(-1).submenu;
  for (const item of help) item.click?.(item, "focused window");
  assert.deepEqual(calls, [
    ["openLink", DOCUMENTATION_URL],
    ["signInAgain", "focused window"],
    ["openDataFolder", undefined],
    ["openLog", undefined],
  ]);
});
