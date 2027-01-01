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
import {
  loadLocalAuthSession,
  saveLocalAuthSession,
} from "../../../utils/localAuthSession";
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

const ACCOUNT = { id: "1", username: "pat", email: "pat@example.test" };

/**
 * The session check, the login page and the prompt as `App.tsx` puts them
 * together, with a server whose session check waits for `answerSessionCheck`.
 */
function openApp({ useAuth0 = false, localInstall = false } = {}) {
  window._env_ = {
    REACT_APP_USE_AUTH0: useAuth0,
    REACT_APP_LOCAL_INSTALL: localInstall,
  } as unknown as typeof window._env_;
  const sent: string[] = [];
  let answer: ((cookieConsentAccepted: boolean) => void) | undefined;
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
          if (text.includes("tokenAuth")) {
            sent.push("login");
            const user = {
              ...ACCOUNT,
              name: "Pat",
              isUsageCapped: false,
              isSuperuser: false,
            };
            reply({
              tokenAuth: {
                token: "token",
                refreshExpiresIn: 1,
                payload: {},
                user,
              },
            });
          } else if (text.includes("acceptCookieConsent")) {
            sent.push("consent");
            reply({ acceptCookieConsent: { ok: true } });
          } else if (text.includes("query GetMe")) {
            sent.push("session check");
            answer = (cookieConsentAccepted) =>
              reply({ me: { ...ACCOUNT, cookieConsentAccepted } });
          }
        })
    ),
  });
  render(
    <ApolloProvider client={client}>
      <MemoryRouter initialEntries={["/"]}>
        <CookieConsentPrompt />
        <Link to="/">Home</Link>
        <AuthGate useAuth0={useAuth0}>
          <Routes>
            <Route path="/" element={<p>Discover</p>} />
            <Route path="/login" element={<Login />} />
          </Routes>
        </AuthGate>
      </MemoryRouter>
    </ApolloProvider>
  );
  return {
    sent,
    answerSessionCheck: async (accepted: boolean) => {
      await waitFor(() => expect(answer).toBeDefined());
      await act(async () => answer!(accepted));
    },
  };
}

const dialog = () => screen.queryByRole("dialog");
const button = (name: string | RegExp) =>
  screen.queryByRole("button", { name });
const isRemembered = () => localStorage.getItem("oc_cookieAccepted") === "true";

/** From the dialog of a signed-out visitor to a submitted login form. */
async function signInFromTheDialog() {
  await screen.findByRole("dialog", { name: "Cookies and terms" });
  await userEvent.click(button("Sign in")!);
  await userEvent.type(await screen.findByLabelText("Username"), "pat");
  expect(dialog()).toBeNull();
  await userEvent.type(screen.getByLabelText("Password"), "secret");
  await userEvent.click(button("Login")!);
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
    const app = openApp();
    await signInFromTheDialog();
    // The login does not say whether the account has accepted.
    expect(dialog()).toBeNull();
    await app.answerSessionCheck(true);
    await waitFor(() => expect(isRemembered()).toBe(true));
    expect(dialog()).toBeNull();
    expect(app.sent).toEqual(["login", "session check"]);
    // Nobody was asked about analytics on this device.
    expect(hasAnalyticsConsent()).toBe(false);
  });

  it("asks an account that has not accepted, and records its answer", async () => {
    const app = openApp();
    await signInFromTheDialog();
    await app.answerSessionCheck(false);
    await screen.findByRole("dialog");
    expect(button("Sign in")).toBeNull();
    await userEvent.click(button(/accept and continue/i)!);
    await waitFor(() => expect(dialog()).toBeNull());
    expect(app.sent).toContain("consent");
    expect(isRemembered()).toBe(true);
    expect(hasAnalyticsConsent()).toBe(true);
  });

  it.each([true, false])(
    "waits for the session check of a restored session (accepted: %s)",
    async (accepted) => {
      saveLocalAuthSession("token");
      const app = openApp();
      await waitFor(() => expect(app.sent).toEqual(["session check"]));
      expect(dialog()).toBeNull();
      await app.answerSessionCheck(accepted);
      await screen.findByText("Discover");
      expect(dialog() === null).toBe(accepted);
    }
  );

  it("asks a visitor who leaves the login page without signing in", async () => {
    openApp();
    await screen.findByRole("dialog");
    await userEvent.click(button("Sign in")!);
    await screen.findByLabelText("Username");
    await userEvent.click(screen.getByText("Home"));
    await screen.findByRole("dialog");
  });

  it("starts the Auth0 login from the dialog", async () => {
    openApp({ useAuth0: true });
    await screen.findByRole("dialog");
    await userEvent.click(button("Sign in")!);
    expect(auth0.loginWithRedirect).toHaveBeenCalledOnce();
  });

  it("does not ask again in a browser that remembers the answer", async () => {
    localStorage.setItem("oc_cookieAccepted", "true");
    openApp();
    await screen.findByText("Discover");
    expect(dialog()).toBeNull();
  });

  it("shows the notice of a local install whatever the account accepted", async () => {
    saveLocalAuthSession("token");
    expect(loadLocalAuthSession()).toBe("token");
    const app = openApp({ localInstall: true });
    await app.answerSessionCheck(true);
    await screen.findByText("Discover");
    expect(dialog()).toHaveAccessibleName("Where your data is kept");
    expect(button("Sign in")).toBeNull();
  });
});
