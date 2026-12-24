import React from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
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
