import { useEffect, useRef, useState } from "react";
import { useAuth0 } from "@auth0/auth0-react";
import {
  createPath,
  useLocation,
  useMatch,
  useNavigate,
} from "react-router-dom";
import { toast } from "react-toastify";
import { LOGIN_PATH, NOT_FOUND_PATH } from "../assets/configurations/constants";
import { safeReturnTo } from "../utils/authRedirect";

/**
 * The two ways to start signing in: `doLogin` with Auth0, `openLoginPage` where
 * the deployment has passwords of its own. Both return to the current page, or
 * to the one that led to /404 because it cannot be opened signed out.
 */
export function useAuthLogin() {
  const { loginWithRedirect } = useAuth0();
  const location = useLocation();
  const isNotFound = useMatch(NOT_FOUND_PATH) !== null;
  const returnTo = safeReturnTo(
    isNotFound ? location.state?.returnTo : createPath(location)
  );
  const onLoginPage = useMatch(LOGIN_PATH) !== null;
  const navigate = useNavigate();
  const inProgress = useRef(false);
  const [isLoggingIn, setIsLoggingIn] = useState(false);
  const doLogin = async () => {
    if (inProgress.current) return;
    inProgress.current = true;
    setIsLoggingIn(true);
    try {
      await loginWithRedirect({ appState: { returnTo } });
    } catch {
      toast.error("Sign-in could not be started. Please try again.", {
        toastId: "auth-sign-in",
      });
    } finally {
      inProgress.current = false;
      setIsLoggingIn(false);
    }
  };
  // A second click can come before the login page does.
  const isOpening = useRef(false);
  useEffect(() => {
    isOpening.current = false;
  }, [location]);
  const openLoginPage = () => {
    // The open login page already knows where its visitor came from.
    if (onLoginPage || isOpening.current) return;
    isOpening.current = true;
    if (isNotFound) {
      navigate(LOGIN_PATH, { replace: true, state: { returnTo } });
    } else {
      navigate(LOGIN_PATH, { state: { returnsToPrevious: true } });
    }
  };
  return { doLogin, openLoginPage, isLoggingIn };
}
