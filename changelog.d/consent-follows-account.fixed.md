- **An account that has accepted the cookie terms is not asked again on a new
  device.** The dialog only looked at what the browser remembered. It now waits
  for the session check and stays closed if the signed-in account has accepted
  (`frontend/src/components/cookies/CookieConsentPrompt.tsx`). Accounts without a
  recorded consent are still asked once: accepting while signed out is remembered
  only by that browser.
- **The cookie dialog no longer blocks the login page.** Nobody could sign in on a
  new device before they accepted. The dialog now offers **Sign in**. It also no
  longer covers **Retry** when the session check has failed.
- An account's acceptance does not turn on usage analytics in the new browser, and
  does not answer for other people who use that browser.
