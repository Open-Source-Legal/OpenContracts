- **The audit trail records who makes a corpus or an analysis public or private**, who joins or
  leaves a group, and changes of the superuser, staff and active flags of an account
  (`opencontractserver/shared/access_events.py`, admin: **Walls → Audit events**). Publishing a
  corpus opened it to everyone and left no entry, and its log line named nobody.
- The storage guide says how long a link to a file works, and that `AWS_S3_CUSTOM_DOMAIN`
  makes links that carry no signature and never expire.
