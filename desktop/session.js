"use strict";

/**
 * Signs the user in with the local account the shell created, so that the app
 * opens like any other desktop app. No Electron imports; covered by
 * `node --test`.
 */

// How the frontend stores a session: frontend/src/utils/localAuthSession.ts.
// It checks the token with the backend before it shows anything.
const SESSION_KEY = "oc_local_auth_session";
const SESSION_LIFETIME_MS = 24 * 60 * 60 * 1000;

const TOKEN_MUTATION = `mutation ($username: String!, $password: String!) {
  tokenAuth(username: $username, password: $password) { token }
}`;

/**
 * The session-storage entry of a signed-in user, or null when the account does
 * not work (for example because its password was changed): the user then signs
 * in on the login page.
 */
async function signIn({ url, credentials }) {
  try {
    const response = await fetch(`${url}/graphql/`, {
      method: "POST",
      redirect: "error",
      signal: AbortSignal.timeout(30_000),
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query: TOKEN_MUTATION,
        variables: { username: credentials.username, password: credentials.password },
      }),
    });
    const token = (await response.json()).data?.tokenAuth?.token;
    if (!token) return null;
    return {
      key: SESSION_KEY,
      value: JSON.stringify({
        token,
        api: url,
        expiresAt: Date.now() + SESSION_LIFETIME_MS,
      }),
    };
  } catch {
    return null;
  }
}

module.exports = { SESSION_KEY, SESSION_LIFETIME_MS, signIn };
