# Outgoing mail

OpenContracts sends mail about server errors to its administrators (`mail_admins` in
`config/settings/production.py`). Set these in the environment of the Django containers.
They are read in `config/settings/base.py` and, for the sender and the subject, in
`config/settings/production.py`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DJANGO_ADMINS` | `JSv4 <support@opensource.legal>` | Who gets the mail: `Name <address>` or an address, separated by commas. Empty for nobody. Set your own. |
| `DJANGO_EMAIL_HOST` | `localhost` | Mail server |
| `DJANGO_EMAIL_PORT` | `25` | Its port |
| `DJANGO_EMAIL_HOST_USER` | empty | Account on the server. Empty to send without signing in. |
| `DJANGO_EMAIL_HOST_PASSWORD` | empty | Its password |
| `DJANGO_EMAIL_USE_TLS` | `false` | STARTTLS, usually on port 587 |
| `DJANGO_EMAIL_USE_SSL` | `false` | TLS from the start, usually on port 465. Not together with `DJANGO_EMAIL_USE_TLS`. |
| `DJANGO_EMAIL_TIMEOUT` | `5` | Seconds to wait for the server |
| `DJANGO_EMAIL_BACKEND` | SMTP; the console in the local stack | Django mail backend |
| `DJANGO_DEFAULT_FROM_EMAIL` | `OpenContractServer <noreply@opensource.legal>` | Sender (production) |
| `DJANGO_SERVER_EMAIL` | the sender above | Sender of the mail about errors (production) |
| `DJANGO_EMAIL_SUBJECT_PREFIX` | `[OpenContractServer]` | Start of its subject (production) |

To try it out: `python manage.py sendtestemail --admins`.
