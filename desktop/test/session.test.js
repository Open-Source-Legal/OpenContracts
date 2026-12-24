"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { test } = require("node:test");

const { SESSION_KEY, SESSION_LIFETIME_MS, signIn } = require("../session");

const credentials = { username: "admin", password: "secret" };

/** Run `use` against a server that answers every GraphQL request with `body`. */
async function withServer(body, use) {
  const requests = [];
  const server = http.createServer((request, response) => {
    let data = "";
    request.on("data", (chunk) => (data += chunk));
    request.on("end", () => {
      requests.push({ path: request.url, ...JSON.parse(data) });
      response.end(body);
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    return await use(`http://127.0.0.1:${server.address().port}`, requests);
  } finally {
    server.close();
  }
}

test("signIn returns the session the frontend restores on load", async () => {
  const answer = JSON.stringify({ data: { tokenAuth: { token: "t0ken" } } });
  await withServer(answer, async (url, requests) => {
    const before = Date.now();
    const entry = await signIn({ url, credentials });
    assert.equal(requests[0].path, "/graphql/");
    assert.deepEqual(requests[0].variables, credentials);
    assert.equal(entry.key, SESSION_KEY);
    const { token, api, expiresAt } = JSON.parse(entry.value);
    assert.equal(token, "t0ken");
    assert.equal(api, url);
    assert.ok(expiresAt >= before + SESSION_LIFETIME_MS);
    assert.ok(expiresAt <= Date.now() + SESSION_LIFETIME_MS);
  });
});

test("signIn refuses redirects and bounds the wait for the backend", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", async () => {
    throw new Error("backend unavailable");
  });
  assert.equal(await signIn({ url: "http://localhost", credentials }), null);
  const options = fetch.mock.calls[0].arguments[1];
  assert.equal(options.redirect, "error");
  assert.ok(options.signal instanceof AbortSignal);
});

test("signIn gives up quietly when the account no longer works", async () => {
  const refused = JSON.stringify({ errors: [{ message: "no" }], data: { tokenAuth: null } });
  for (const answer of [refused, "<html>not json</html>"]) {
    assert.equal(await withServer(answer, (url) => signIn({ url, credentials })), null);
  }
  assert.equal(await signIn({ url: "http://127.0.0.1:1", credentials }), null);
});

test("the frontend still stores its session the way the shell writes it", () => {
  const source = fs.readFileSync(
    path.join(__dirname, "../../frontend/src/utils/localAuthSession.ts"),
    "utf8"
  );
  assert.ok(source.includes(`const KEY = "${SESSION_KEY}";`));
  assert.ok(source.includes("LOCAL_AUTH_SESSION_TTL_MS = 24 * 60 * 60 * 1000;"));
  for (const field of ["token", "api", "expiresAt"]) {
    assert.ok(source.includes(`session.${field}`), field);
  }
});
