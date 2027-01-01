- **An account that has accepted the cookie terms is not asked again on a new
  device once it has signed in.** The dialog only looked at what the browser
  remembered. It now waits for the session check and stays closed if the signed-in
  account has accepted (`frontend/src/components/cookies/CookieConsentPrompt.tsx`).
  An account records an acceptance only while it is signed in: accepting while
  signed out is remembered by that browser alone, so other devices still ask.
- **The cookie dialog no longer blocks the login page.** Nobody could sign in on a
  new device before they accepted. The dialog now offers **Sign in**. It also no
  longer covers **Retry** when a restored session cannot be verified.
- An account's acceptance does not turn on usage analytics in the new browser, and
  does not answer for other people who use that browser.
