- Cleared the open Dependabot alerts:
  - `frontend/package.json` `resolutions`: `glob` 10.5.0 → `^15.0.14`
    (GHSA-w4g8-mp59-hhc3, GHSA-ph72-6qx5-m2gq), `js-yaml` → `^4.3.3`
    (GHSA-2xrw-5p2q-h55j), and `minimatch` → `^11.0.33`, which `glob` 15 needs.
  - `cloudflare-og-worker`: `ws` → `^8.23.4` through `overrides`
    (GHSA-25qv-j4h4-x525, GHSA-w7p6-25gg-jppr), and `semver` → 7.8.6 in the
    lockfile (GHSA-rfgr-cjwv-66j6). All are development dependencies.
