- **Signing in returns to the page where it started.** With a password it always
  led to the start page, so somebody who followed a link to a document and then
  signed in had to find it again. `frontend/src/hooks/useAuthLogin.ts` now passes
  the page on, as it already did for Auth0. `/profile` continues to the profile.
- **A link to a private page works after signing in.** Signed-out visitors are sent
  to `/404`, which lost the address, with a password and with Auth0. It is now kept
  (`frontend/src/routing/CentralRouteManager.tsx`), and signing in from there opens
  the page, or shows `/404` again to people without access.
