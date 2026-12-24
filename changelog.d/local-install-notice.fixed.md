- **A local install no longer shows the hosted demo's terms.** The first-start
  dialog said that "accounts and data may be deleted at any time" and asked for
  agreement to share label sets under CC0. In the desktop app and the lite profile
  it now says that the data stays on the computer the app runs on and, unless
  `TELEMETRY_ENABLED` is `false`, which usage statistics are sent and how to turn
  them off (`frontend/src/components/cookies/CookieConsent.tsx::LocalInstallNotice`).
  The lite server announces itself with `REACT_APP_LOCAL_INSTALL` in
  `/env-config.js` (`opencontractserver/lite/views.py::env_config`); other
  deployments are unchanged.
- **The desktop app keeps what the frontend remembers between starts.** Each start
  used another port, and the browser stores such settings by address, so the
  dialog came back every time. The app now uses the port of its last run while it
  is free (`desktop/backend.js::choosePort`).
