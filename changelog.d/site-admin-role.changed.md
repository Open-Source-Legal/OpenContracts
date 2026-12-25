- **One function says who administers the installation.** Services, the authorization
  package, the rate limits and `mint_worker_token` ask `roles.py::site_admin` where they
  read `is_superuser` themselves. A test refuses the direct check, in queries too,
  everywhere but in the modules that hand out the role or pick an account for seeds
  (`test_authorization_consumers.py`). `AuthorityKeyEquivalenceService.is_superuser`, a second
  name for `is_authority_admin`, is gone. Nobody gains or loses a right.
