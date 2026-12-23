- **The terms dialog came back on every page load for signed-in users.**
  `frontend/src/components/cookies/CookieConsent.tsx` stored the acceptance in
  the browser for anonymous visitors and after a failed request, but not after a
  successful one, and `App.tsx` only looks there. Every way of accepting now
  stores it.
