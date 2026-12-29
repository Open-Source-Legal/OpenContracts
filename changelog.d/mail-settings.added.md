- **Administrators and the mail server come from the environment.** `DJANGO_ADMINS` replaces
  the address that was written into `config/settings/base.py`, and `DJANGO_EMAIL_HOST`,
  `_PORT`, `_HOST_USER`, `_HOST_PASSWORD`, `_USE_TLS`, `_USE_SSL` and `_TIMEOUT` set the
  mail server, which was always `localhost`. The defaults stay. See
  `docs/configuration/email.md`.
