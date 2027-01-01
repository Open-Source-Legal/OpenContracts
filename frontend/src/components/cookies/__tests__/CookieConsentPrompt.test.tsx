import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  ApolloClient,
  ApolloLink,
  ApolloProvider,
  InMemoryCache,
  Observable,
} from "@apollo/client";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";

import { AuthGate } from "../../auth/AuthGate";
import { Login } from "../../../views/Login";
import { CookieConsentPrompt } from "../CookieConsentPrompt";
import { authStatusVar, showCookieAcceptModal } from "../../../graphql/cache";
import { clearAuthSession } from "../../../utils/authSession";
import { saveLocalAuthSession } from "../../../utils/localAuthSession";
import { hasAnalyticsConsent } from "../../../utils/analytics";

const auth0 = vi.hoisted(() => ({
  isLoading: false,
  isAuthenticated: false,
  getAccessTokenSilently: vi.fn(),
  loginWithRedirect: vi.fn(),
  logout: vi.fn(),
}));
vi.mock("@auth0/auth0-react", () => ({ useAuth0: () => auth0 }));
vi.mock("react-toastify", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

interface AppOptions {
  /** What the server has on record for the account that signs in. */
  accountAccepted?: boolean;
  path?: string;
  useAuth0?: boolean;
  localInstall?: boolean;
}

/**
 * The session check, the login page and the prompt as `App.tsx` puts them
 * together. The server holds every session check until the test answers it.
 */
function openApp({
  accountAccepted = false,
  path = "/",
  useAuth0 = false,
  localInstall = false,
}: AppOptions = {}) {
  window._env_ = {
    REACT_APP_USE_AUTH0: useAuth0,
    REACT_APP_LOCAL_INSTALL: localInstall,
  } as unknown as typeof window._env_;
  const sent: string[] = [];
  const checks: Array<(online: boolean) => void> = [];
  const client = new ApolloClient({
    cache: new InMemoryCache(),
    link: new ApolloLink(
      ({ query }) =>
        new Observable((observer) => {
          const text = query.loc?.source.body ?? "";
          const reply = (data: Record<string, unknown>) => {
            observer.next({ data });
            observer.complete();
          };
          const user = {
            id: "1",
            username: "pat",
            email: "pat@example.test",
            name: "Pat",
            isUsageCapped: false,
            isSuperuser: false,
            // Like a real server, only for a query that asks for it.
            ...(text.includes("cookieConsentAccepted") && {
              cookieConsentAccepted: accountAccepted,
            }),
          };
          if (text.includes("tokenAuth")) {
            sent.push("login");
            const session = { token: "token", refreshExpiresIn: 1 };
            reply({ tokenAuth: { ...session, payload: {}, user } });
          } else if (text.includes("acceptCookieConsent")) {
            sent.push("consent");
            reply({ acceptCookieConsent: { ok: true } });
          } else if (text.includes("query GetMe")) {
            sent.push("session check");
            checks.push((online) =>
              online
                ? reply({ me: user })
                : observer.error(new Error("Offline"))
            );
          }
        })
    ),
  });
  render(
    <ApolloProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <CookieConsentPrompt />
        <Link to="/">Home</Link>
        <AuthGate useAuth0={useAuth0}>
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route path="*" element={<p>Discover</p>} />
          </Routes>
        </AuthGate>
      </MemoryRouter>
    </ApolloProvider>
  );
  return {
    sent,
    answerSessionCheck: async (online = true) => {
      await waitFor(() => expect(checks).not.toHaveLength(0));
      await act(async () => checks.shift()!(online));
    },
  };
}

const dialog = () => screen.queryByRole("dialog");
const click = async (name: string | RegExp) =>
  userEvent.click(await screen.findByRole("button", { name }));
const isRemembered = () => localStorage.getItem("oc_cookieAccepted") === "true";

/** From the dialog of a signed-out visitor to a submitted login form. */
async function signInFromTheDialog() {
  await screen.findByRole("dialog", { name: "Cookies and terms" });
  await click("Sign in");
  await userEvent.type(await screen.findByLabelText("Username"), "pat");
  expect(dialog()).toBeNull();
  await userEvent.type(screen.getByLabelText("Password"), "secret");
  await click("Login");
  await screen.findByText("Discover");
}

describe("CookieConsentPrompt", () => {
  const originalEnv = window._env_;

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    clearAuthSession();
    authStatusVar("LOADING");
    showCookieAcceptModal(false);
    vi.clearAllMocks();
  });

  afterEach(() => {
    window._env_ = originalEnv;
    showCookieAcceptModal(false);
  });

  it("does not ask an account that accepted on another device", async () => {
    const app = openApp({ accountAccepted: true });
    await signInFromTheDialog();
    expect(dialog()).toBeNull();
    await app.answerSessionCheck();
    expect(dialog()).toBeNull();
    expect(app.sent).toEqual(["login", "session check"]);
    // Nobody was asked about analytics on this device.
    expect(hasAnalyticsConsent()).toBe(false);
  });

  it("asks the next person in a browser where only an account had accepted", async () => {
    openApp({ accountAccepted: true });
    await signInFromTheDialog();
    act(() => clearAuthSession(undefined, "logout"));
    await screen.findByRole("dialog");
    expect(isRemembered()).toBe(false);
  });

  it("asks an account that has not accepted, and records its answer", async () => {
    const app = openApp();
    await signInFromTheDialog();
    // Also while the session check is pending or has failed.
    await screen.findByRole("dialog");
    await app.answerSessionCheck(false);
    expect(dialog()).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    await click(/accept and continue/i);
    await waitFor(() => expect(dialog()).toBeNull());
    expect(app.sent).toContain("consent");
    expect(isRemembered()).toBe(true);
    expect(hasAnalyticsConsent()).toBe(true);
  });

  it.each([true, false])(
    "waits for the session check of a restored session (accepted: %s)",
    async (accountAccepted) => {
      saveLocalAuthSession("token");
      const app = openApp({ accountAccepted });
      await waitFor(() => expect(app.sent).toEqual(["session check"]));
      expect(dialog()).toBeNull();
      await app.answerSessionCheck();
      await screen.findByText("Discover");
      expect(dialog() === null).toBe(accountAccepted);
    }
  );

  it("does not cover the retry of a failed session check", async () => {
    saveLocalAuthSession("token");
    const app = openApp({ accountAccepted: true });
    await app.answerSessionCheck(false);
    await screen.findByText(/couldn’t verify your session/i);
    expect(dialog()).toBeNull();
    await click("Retry");
    await app.answerSessionCheck();
    await screen.findByText("Discover");
    expect(dialog()).toBeNull();
  });

  it("asks a visitor who continues signed out after a failed check", async () => {
    saveLocalAuthSession("token");
    const app = openApp({ accountAccepted: true });
    await app.answerSessionCheck(false);
    await click("Continue signed out");
    await screen.findByRole("dialog");
  });

  it("asks a visitor who leaves the login page without signing in", async () => {
    openApp();
    await click("Sign in");
    await screen.findByLabelText("Username");
    await userEvent.click(screen.getByText("Home"));
    await screen.findByRole("dialog");
  });

  it.each(["/login", "/login/", "/Login"])(
    "leaves the login page free at %s",
    async (path) => {
      openApp({ path });
      await screen.findByLabelText("Username");
      expect(dialog()).toBeNull();
    }
  );

  it("starts the Auth0 login from the dialog", async () => {
    openApp({ useAuth0: true });
    await click("Sign in");
    expect(auth0.loginWithRedirect).toHaveBeenCalledOnce();
  });

  it("does not ask again in a browser that remembers the answer", async () => {
    localStorage.setItem("oc_cookieAccepted", "true");
    openApp();
    await screen.findByText("Discover");
    expect(dialog()).toBeNull();
  });

  it("closes when the visitor accepted in another tab before signing in here", async () => {
    openApp();
    await screen.findByRole("dialog");
    localStorage.setItem("oc_cookieAccepted", "true");
    await click("Sign in");
    await screen.findByLabelText("Username");
    expect(dialog()).toBeNull();
  });

  it.each([true, false])(
    "shows the notice of a local install without a sign-in (signed in: %s)",
    async (signedIn) => {
      if (signedIn) saveLocalAuthSession("token");
      const app = openApp({ accountAccepted: true, localInstall: true });
      if (signedIn) await app.answerSessionCheck();
      await screen.findByText("Discover");
      expect(dialog()).toHaveAccessibleName("Where your data is kept");
      expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    }
  );
});
