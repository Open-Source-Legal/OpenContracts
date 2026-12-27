- **Accepting the cookie terms is saved on the account.** `acceptCookieConsent`
  set `has_accepted_cookies`, which is not a field of the user, so the site said
  "Consent recorded" and saved nothing. It now sets `cookie_consent_accepted` and
  `cookie_consent_date` (`config/graphql/user_mutations.py`). Earlier answers were
  never saved and cannot be recovered; those people are not asked again as long as
  their browser remembers the answer.
- **Dismissing the getting-started guide is saved, too.** `dismissGettingStarted`
  had the same mistake, so the guide came back on every visit of a signed-in user.
