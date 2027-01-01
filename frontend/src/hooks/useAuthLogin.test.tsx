import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MockedProvider, type MockedResponse } from "@apollo/client/testing";
import {
  createPath,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  type InitialEntry,
} from "react-router-dom";

import { AuthGate } from "../components/auth/AuthGate";
import { CookieConsentPrompt } from "../components/cookies/CookieConsentPrompt";
import { CallToAction } from "../components/landing";
import { NavMenu } from "../components/layout/NavMenu";
import { ProfileRedirect } from "../components/routes/ProfileRedirect";
import {
  authStatusVar,
  showCookieAcceptModal,
  showSelectedAnnotationOnly,
} from "../graphql/cache";
import { LOGIN_MUTATION } from "../graphql/mutations";
import { GET_ME, RESOLVE_CORPUS_BY_SLUGS_FULL } from "../graphql/queries";
import { CentralRouteManager } from "../routing/CentralRouteManager";
import { clearAuthSession } from "../utils/authSession";
import { navigationCircuitBreaker } from "../utils/navigationCircuitBreaker";
import { Login } from "../views/Login";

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

const DEEP_LINK = "/d/alice/deals/lease?ann=12&view=notes#page-2";
const PRIVATE_CORPUS = "/c/alice/deals?tab=documents#top";

const user = {
  id: "1",
  username: "pat",
  slug: "pat",
  email: "pat@example.test",
  name: "Pat",
  isUsageCapped: false,
  isSuperuser: false,
  cookieConsentAccepted: true,
};
/** Like a real server, a login returns only what its query asks for. */
const userInLogin = Object.fromEntries(
  Object.entries(user).filter(([field]) =>
    LOGIN_MUTATION.loc?.source.body.includes(` ${field}\n`)
  )
);
const login = (
  password: string,
  answer: Pick<MockedResponse, "result" | "error">
): MockedResponse => ({
  request: {
    query: LOGIN_MUTATION,
    variables: { username: "pat", password },
  },
  ...answer,
});
const openPrivateCorpus = (
  answer: Pick<MockedResponse, "result" | "delay">
): MockedResponse => ({
  request: {
    query: RESOLVE_CORPUS_BY_SLUGS_FULL,
    variables: { userSlug: "alice", corpusSlug: "deals" },
  },
  ...answer,
});
const server: MockedResponse[] = [
  login("wrong", { error: new Error("Please enter valid credentials") }),
  login("secret", {
    result: {
      data: {
        tokenAuth: {
          token: "token",
          refreshExpiresIn: 1,
          payload: {},
          user: userInLogin,
        },
      },
    },
  }),
  // Hidden from a signed-out visitor, and still loading for the user.
  openPrivateCorpus({ result: { data: { corpusBySlugs: null } } }),
  openPrivateCorpus({ delay: 60_000, result: { data: {} } }),
  // The background check of the new session stays unanswered, as on a slow line.
  { request: { query: GET_ME }, result: { data: { me: user } }, delay: 60_000 },
];

/** jsdom has no layout to observe. */
class NoResizes {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const Browser = () => {
  const navigate = useNavigate();
  return (
    <>
      <output aria-label="Location">{createPath(useLocation())}</output>
      <button onClick={() => navigate(-1)}>Back</button>
      <button onClick={() => navigate(1)}>Forward</button>
    </>
  );
};

/**
 * The menu, the session check and the login page as `App.tsx` arranges them, and
 * on request the route manager, which looks up addresses and rewrites queries.
 */
function openApp(
  entry: InitialEntry,
  { useAuth0 = false, routing = false } = {}
) {
  window._env_ = {
    REACT_APP_USE_AUTH0: useAuth0,
  } as unknown as typeof window._env_;
  render(
    <MockedProvider mocks={server} addTypename={false}>
      <MemoryRouter initialEntries={["/before", entry]} initialIndex={1}>
        {routing && <CentralRouteManager />}
        <NavMenu />
        <CookieConsentPrompt />
        <Browser />
        <AuthGate useAuth0={useAuth0}>
          <Routes>
            <Route path="/login" element={<Login />} />
            <Route path="/profile" element={<ProfileRedirect />} />
            <Route path="/" element={<CallToAction />} />
            <Route path="*" element={<p>Page</p>} />
          </Routes>
        </AuthGate>
      </MemoryRouter>
    </MockedProvider>
  );
}

const location = () => screen.getByLabelText("Location").textContent;
const clickLoginInTheMenu = async () =>
  userEvent.click((await screen.findAllByRole("button", { name: "Login" }))[0]);

async function submit(password: string) {
  const fields = ["Username", "Password"].map((name) =>
    screen.getByLabelText<HTMLInputElement>(name)
  );
  for (const field of fields) await userEvent.clear(field);
  await userEvent.type(fields[0], "pat");
  await userEvent.type(fields[1], `${password}{Enter}`);
}

async function signIn() {
  await screen.findByLabelText("Username");
  await submit("secret");
  await waitFor(() => expect(authStatusVar()).toBe("AUTHENTICATED"));
}

/** The login form is gone from the history, where "Go back" would find it. */
async function expectBackToSkipTheLogin() {
  await userEvent.click(screen.getByText("Back"));
  await waitFor(() => expect(location()).toMatch(/^\/before/));
}

describe("useAuthLogin", () => {
  const originalEnv = window._env_;

  beforeEach(() => {
    sessionStorage.clear();
    navigationCircuitBreaker.reset();
    localStorage.setItem("oc_cookieAccepted", "true");
    clearAuthSession();
    authStatusVar("LOADING");
    vi.clearAllMocks();
    // The desktop menu, which shows its Login button without a drawer.
    vi.stubGlobal("innerWidth", 1280);
    vi.stubGlobal("ResizeObserver", NoResizes);
  });

  afterEach(() => {
    window._env_ = originalEnv;
    vi.unstubAllGlobals();
    localStorage.clear();
    showCookieAcceptModal(false);
  });

  it("returns to the page, query and fragment after a password login", async () => {
    openApp(DEEP_LINK);
    await screen.findByText("Page");
    await clickLoginInTheMenu();
    expect(location()).toBe("/login");
    await signIn();
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
    await screen.findByText("Page");
    await expectBackToSkipTheLogin();
  });

  it("shows no login form to a signed-in user who goes forward", async () => {
    openApp(DEEP_LINK);
    await screen.findByText("Page");
    await clickLoginInTheMenu();
    await signIn();
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
    await userEvent.click(screen.getByText("Forward"));
    await waitFor(() => expect(location()).toBe("/"));
    expect(screen.queryByLabelText("Password")).toBeNull();
  });

  it("opens the login page once when Login is clicked twice at once", async () => {
    openApp(DEEP_LINK);
    await screen.findByText("Page");
    const [button] = screen.getAllByRole("button", { name: "Login" });
    act(() => {
      button.click();
      button.click();
    });
    await signIn();
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
    await expectBackToSkipTheLogin();
  });

  it("opens the login page again for a visitor who went back", async () => {
    openApp(DEEP_LINK);
    await screen.findByText("Page");
    await clickLoginInTheMenu();
    await userEvent.click(screen.getByText("Back"));
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
    await clickLoginInTheMenu();
    expect(location()).toBe("/login");
  });

  it("remembers the page through a wrong password and another click on Login", async () => {
    openApp(DEEP_LINK);
    await screen.findByText("Page");
    await clickLoginInTheMenu();
    await screen.findByLabelText("Username");
    await submit("wrong");
    await clickLoginInTheMenu();
    expect(location()).toBe("/login");
    await signIn();
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
  });

  it("returns to the page after a sign-in from the cookie dialog", async () => {
    localStorage.clear();
    openApp(DEEP_LINK);
    await userEvent.click(
      await screen.findByRole("button", { name: "Sign in" })
    );
    await signIn();
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
  });

  it("returns to a page that cannot be opened signed out", async () => {
    openApp(PRIVATE_CORPUS, { routing: true });
    await waitFor(() => expect(location()).toBe("/404"));
    await clickLoginInTheMenu();
    await screen.findByLabelText("Username");
    await signIn();
    await waitFor(() => expect(location()).toBe(PRIVATE_CORPUS));
    await expectBackToSkipTheLogin();
  });

  it("remembers the page when /404 is reloaded", async () => {
    openApp({ pathname: "/404", state: { returnTo: DEEP_LINK } });
    await screen.findByText("Page");
    await clickLoginInTheMenu();
    await signIn();
    await waitFor(() => expect(location()).toBe(DEEP_LINK));
  });

  it("remembers the page when the login page is reloaded", async () => {
    // A fresh app starts with this setting and writes it into the query.
    showSelectedAnnotationOnly(true);
    openApp(
      { pathname: "/login", state: { returnTo: "/about" } },
      { routing: true }
    );
    await waitFor(() =>
      expect(location()).toMatch(/^\/login\?.*selectedOnly=true/)
    );
    await signIn();
    await waitFor(() => expect(location()).toMatch(/^\/about/));
  });

  it("continues to the profile that a signed-out visitor asked for", async () => {
    openApp("/profile");
    await signIn();
    await waitFor(() => expect(location()).toBe("/users/pat"));
    await expectBackToSkipTheLogin();
  });

  it.each([
    ["was opened directly", undefined],
    ["has an address outside the app", { returnTo: "https://evil.test/" }],
    ["has a protocol-relative address", { returnTo: "//evil.test/" }],
  ])("leads to the start page when the login page %s", async (_case, state) => {
    openApp({ pathname: "/login", state });
    await signIn();
    await waitFor(() => expect(location()).toBe("/"));
  });

  it.each([false, true])(
    "starts a sign-in from the landing page (Auth0: %s)",
    async (useAuth0) => {
      auth0.loginWithRedirect.mockResolvedValue(undefined);
      openApp("/", { useAuth0 });
      await userEvent.click(
        await screen.findByRole("button", { name: /sign in/i })
      );
      expect(location()).toBe(useAuth0 ? "/" : "/login");
      expect(auth0.loginWithRedirect).toHaveBeenCalledTimes(useAuth0 ? 1 : 0);
    }
  );

  it("gives Auth0 the page to return to", async () => {
    auth0.loginWithRedirect.mockResolvedValue(undefined);
    openApp(DEEP_LINK, { useAuth0: true });
    await screen.findByText("Page");
    await clickLoginInTheMenu();
    expect(auth0.loginWithRedirect).toHaveBeenCalledWith({
      appState: { returnTo: DEEP_LINK },
    });
    expect(location()).toBe(DEEP_LINK);
  });

  it("gives Auth0 the address that led to /404", async () => {
    auth0.loginWithRedirect.mockResolvedValue(undefined);
    openApp(PRIVATE_CORPUS, { useAuth0: true, routing: true });
    await waitFor(() => expect(location()).toMatch(/^\/404/));
    await clickLoginInTheMenu();
    expect(auth0.loginWithRedirect).toHaveBeenCalledWith({
      appState: { returnTo: PRIVATE_CORPUS },
    });
  });
});
