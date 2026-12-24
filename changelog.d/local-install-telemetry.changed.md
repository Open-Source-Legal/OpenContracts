- **The desktop app and the lite profile no longer send usage statistics by
  default** (`config/settings/lite.py`, `lite.yml`). People keep confidential
  documents on their own machine there. Set `TELEMETRY_ENABLED=true` to send them;
  other deployments are unchanged.
