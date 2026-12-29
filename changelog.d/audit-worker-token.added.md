- **The audit trail says which upload token a worker used, and who made it.** Many people can
  make tokens for one worker account, so a refusal that named only the account did not say
  who caused it. `write_refused` and `read_refused` entries now have `token_id`, `token` (the
  start of the key), `issued_by` and `issued_by_id` in `detail`, and the admin lists them.
  `CorpusAccessToken.issued_by` is new (migration `worker_uploads.0010`). Tokens from before
  the upgrade have no issuer. Who may list workers and make tokens stays the same.
