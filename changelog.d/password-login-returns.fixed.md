- **Signing in with a password returns to the page where it started.** It always led
  to the start page, so somebody who followed a link to a document and then signed
  in had to find it again. `/profile` continues to the profile. See
  `frontend/src/hooks/useAuthLogin.ts` and `frontend/src/views/Login.tsx`.
- **A link to a private corpus or document works after signing in.** These links,
  and others that lead signed-out visitors to `/404`, lost their address on the
  way, with a password and with Auth0. It is now kept
  (`frontend/src/routing/CentralRouteManager.tsx`), and signing in from there opens
  the page, or shows `/404` again to people without access.
- **A slow page no longer interrupts a sign-in.** When it turned out to be private
  after the visitor had already opened the login form, `/404` replaced the form and
  could discard a correct password. Answers for a page that was left are now ignored.
- **Retry brings a private page back.** When the session could not be verified, it led
  to `/404` and stayed there, even after **Retry** had worked.
