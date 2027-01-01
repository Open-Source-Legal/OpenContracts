- **People who accepted the cookie terms are not asked again on a new device.**
  The dialog only looked at what the browser remembered. It now waits for the
  session check and stays closed if the signed-in account has accepted
  (`frontend/src/components/cookies/CookieConsentPrompt.tsx`). The dialog also
  covered the login page, so nobody could sign in on a new device before they
  accepted. It now offers **Sign in** and leaves the login page free.
- An acceptance that comes from the account does not turn on usage analytics in
  the new browser.
