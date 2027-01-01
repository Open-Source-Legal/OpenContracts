import { useEffect } from "react";
import { useReactiveVar } from "@apollo/client";
import { useLocation, useNavigate } from "react-router-dom";

import {
  authStatusVar,
  backendUserObj,
  showCookieAcceptModal,
} from "../../graphql/cache";
import { useAuthLogin } from "../../hooks/useAuthLogin";
import { useEnv } from "../hooks/UseEnv";
import {
  CookieConsentDialog,
  isAcceptanceRemembered,
  rememberAcceptance,
} from "./CookieConsent";

const LOGIN_PATH = "/login";

/**
 * Asks for consent unless this browser or the signed-in account has accepted.
 *
 * On a new device everyone starts signed out, so the dialog offers to sign in
 * and stays off the login page. The account does not say whether analytics was
 * part of what its owner accepted, so its answer does not turn analytics on.
 */
export const CookieConsentPrompt = () => {
  const { REACT_APP_LOCAL_INSTALL, REACT_APP_USE_AUTH0 } = useEnv();
  const visible = useReactiveVar(showCookieAcceptModal);
  const status = useReactiveVar(authStatusVar);
  // Undefined after a password login, until the session check has answered.
  const accepted = useReactiveVar(backendUserObj)?.cookieConsentAccepted;
  const onLoginPage = useLocation().pathname === LOGIN_PATH;
  const navigate = useNavigate();
  const { doLogin } = useAuthLogin();

  useEffect(() => {
    if (isAcceptanceRemembered()) return;
    if (REACT_APP_LOCAL_INSTALL) {
      // A notice about this computer. No account can have read it elsewhere.
      showCookieAcceptModal(true);
    } else if (status === "ANONYMOUS") {
      showCookieAcceptModal(!onLoginPage);
    } else if (status === "AUTHENTICATED" && accepted) {
      rememberAcceptance();
    } else if (status === "AUTHENTICATED" && accepted === false) {
      showCookieAcceptModal(true);
    }
  }, [REACT_APP_LOCAL_INSTALL, status, accepted, onLoginPage]);

  if (!visible) return null;
  const canSignIn = status === "ANONYMOUS" && !REACT_APP_LOCAL_INSTALL;
  const signIn = REACT_APP_USE_AUTH0 ? doLogin : () => navigate(LOGIN_PATH);
  return <CookieConsentDialog onSignIn={canSignIn ? signIn : undefined} />;
};
