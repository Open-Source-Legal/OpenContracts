import React from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MockedProvider, MockedResponse } from "@apollo/client/testing";
import { CookieConsentDialog } from "../CookieConsent";
import { ACCEPT_COOKIE_CONSENT } from "../../../graphql/mutations";
import { showCookieAcceptModal, userObj } from "../../../graphql/cache";

const request = { query: ACCEPT_COOKIE_CONSENT };
const answer = (ok: boolean): MockedResponse => ({
  request,
  result: { data: { acceptCookieConsent: { ok } } },
});

/** Accept the terms, then wait for the dialog to be dismissed. */
const accept = async (mocks: MockedResponse[]) => {
  render(
    <MockedProvider mocks={mocks} addTypename={false}>
      <CookieConsentDialog />
    </MockedProvider>
  );
  await userEvent.click(
    screen.getByRole("button", { name: /accept and continue/i })
  );
  await waitFor(() => expect(showCookieAcceptModal()).toBe(false));
};

// `App.tsx` shows the dialog on every load until this key is set.
const isRemembered = () => localStorage.getItem("oc_cookieAccepted") === "true";

describe("CookieConsentDialog", () => {
  beforeEach(() => {
    localStorage.clear();
    showCookieAcceptModal(true);
  });

  afterEach(() => {
    userObj(null);
    showCookieAcceptModal(false);
  });

  it("does not come back for a signed-in user whose consent was recorded", async () => {
    userObj({ id: "1", username: "admin" } as ReturnType<typeof userObj>);
    await accept([answer(true)]);
    expect(isRemembered()).toBe(true);
  });

  it.each([
    ["is refused", answer(false)],
    ["fails", { request, error: new Error("offline") }],
  ])("does not come back when recording consent %s", async (_case, mock) => {
    userObj({ id: "1", username: "admin" } as ReturnType<typeof userObj>);
    await accept([mock]);
    expect(isRemembered()).toBe(true);
  });

  it("remembers an anonymous visitor without calling the server", async () => {
    await accept([]);
    expect(isRemembered()).toBe(true);
  });
});

it("the hosted demo's dialog has a name for screen readers, and its terms", () => {
  render(
    <MockedProvider mocks={[]} addTypename={false}>
      <CookieConsentDialog />
    </MockedProvider>
  );
  const dialog = screen.getByRole("dialog", { name: "Cookies and terms" });
  expect(dialog).toHaveTextContent(/demo system.*may be deleted at any time/i);
  expect(dialog).toHaveTextContent(/CC0 1\.0/);
});

describe("CookieConsentDialog in a local install", () => {
  const originalEnv = window._env_;

  /** Show the dialog with the settings the lite server sends. */
  const open = (sendsUsageStatistics: boolean) => {
    Object.assign(window, {
      _env_: {
        REACT_APP_LOCAL_INSTALL: true,
        REACT_APP_USAGE_STATISTICS: sendsUsageStatistics,
      },
    });
    // No mocks: a request to the server would fail and show an error.
    render(
      <MockedProvider mocks={[]} addTypename={false}>
        <CookieConsentDialog />
      </MockedProvider>
    );
    return screen.getByRole("dialog", { name: "Where your data is kept" });
  };

  beforeEach(() => {
    localStorage.clear();
    showCookieAcceptModal(true);
    userObj({ id: "1", username: "admin" } as ReturnType<typeof userObj>);
  });

  afterEach(() => {
    cleanup();
    window._env_ = originalEnv;
    userObj(null);
    showCookieAcceptModal(false);
  });

  it("says where the data is and shows none of the hosted demo's terms", () => {
    const dialog = open(false);
    expect(dialog).toHaveTextContent(/on the computer it runs on/i);
    expect(dialog).toHaveTextContent(/without warranty of any kind/i);
    expect(dialog).not.toHaveTextContent(/demo|deleted|CC0|cookie|agree/i);
  });

  it("names the usage statistics, and how to turn them off, only when they are sent", () => {
    expect(open(true)).toHaveTextContent(/PostHog.*TELEMETRY_ENABLED/);
    cleanup();
    expect(open(false)).not.toHaveTextContent(/PostHog|TELEMETRY_ENABLED/);
  });

  it("closes for good without recording a consent", async () => {
    open(true);
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(showCookieAcceptModal()).toBe(false);
    expect(isRemembered()).toBe(true);
  });
});
