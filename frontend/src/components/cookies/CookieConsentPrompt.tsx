import { useEffect } from "react";
import { useReactiveVar } from "@apollo/client";
import { useMatch, useNavigate } from "react-router-dom";

import {
  authStatusVar,
  authToken,
  backendUserObj,
  showCookieAcceptModal,
} from "../../graphql/cache";
import { useAuthLogin } from "../../hooks/useAuthLogin";
import { useEnv } from "../hooks/UseEnv";
import { CookieConsentDialog, isAcceptanceRemembered } from "./CookieConsent";

const LOGIN_PATH = "/login";

/**
 * Asks for consent unless this browser or the signed-in account has accepted.
 *
 * On a new device everyone starts signed out, so the dialog offers to sign in
 * and stays off the login page. An account's answer is its owner's alone: it is
 * not remembered for others who use this browser, and does not turn analytics on.
 */
export const CookieConsentPrompt = () => {
  const { REACT_APP_LOCAL_INSTALL, REACT_APP_USE_AUTH0 } = useEnv();
  const visible = useReactiveVar(showCookieAcceptModal);
  const status = useReactiveVar(authStatusVar);
  const accountAccepted = useReactiveVar(backendUserObj)?.cookieConsentAccepted;
  // A failed session check reports ANONYMOUS, but keeps the token for a retry.
  const hasToken = Boolean(useReactiveVar(authToken));
  const isSignedOut = status === "ANONYMOUS" && !hasToken;
  const onLoginPage = useMatch(LOGIN_PATH) !== null;
  const navigate = useNavigate();
  const { doLogin } = useAuthLogin();

  useEffect(() => {
    const mustAsk =
      // A notice about this computer. No account can have read it elsewhere.
      REACT_APP_LOCAL_INSTALL ||
      (isSignedOut && !onLoginPage) ||
      (status === "AUTHENTICATED" && accountAccepted === false);
    showCookieAcceptModal(mustAsk && !isAcceptanceRemembered());
  }, [
    REACT_APP_LOCAL_INSTALL,
    isSignedOut,
    onLoginPage,
    status,
    accountAccepted,
  ]);

  if (!visible) return null;
  const canSignIn = isSignedOut && !REACT_APP_LOCAL_INSTALL;
  const signIn = REACT_APP_USE_AUTH0 ? doLogin : () => navigate(LOGIN_PATH);
  return <CookieConsentDialog onSignIn={canSignIn ? signIn : undefined} />;
};
