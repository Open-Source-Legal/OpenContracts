# OpenContracts desktop app

OpenContracts as an ordinary app for one person: installers for macOS, Windows
and Linux, no Docker, no server, no account. It is an Electron shell around the
[lite run profile](../docs/configuration/lite_profile.md) with its own Python,
parser, embedding model and frontend. Reading, annotating and searching documents
works offline. AI features need the API key of a provider, which you enter under
**System Settings** in the user menu.

## Install

Download the file for your system from the
[latest release](https://github.com/Open-Source-Legal/OpenContracts/releases/latest).

| System | File | Notes |
|---|---|---|
| macOS 15 or later, Apple Silicon | `…-mac-arm64.dmg` | Drag the app to Applications. macOS refuses the first start; allow it under **System Settings → Privacy & Security → Open Anyway**. |
| Windows 10 or later, 64-bit | `…-win-x64.exe` | Installs for the current user, without administrator rights. SmartScreen warns first: **More info → Run anyway**. |
| Debian, Ubuntu | `…-linux-amd64.deb` | `sudo apt install ./<file>` |
| Other Linux, 64-bit | `…-linux-x86_64.AppImage` | Make it executable and run it. |

macOS and Windows warn because the installers are not signed with a developer
certificate. `OpenContracts-SHA256SUMS.txt` in the release has their checksums.

Intel Macs are not supported: `cryptography` and `onnxruntime` no longer publish
packages for them. Word documents need the Docxodus service, which the app does
not include (`DOCXODUS_PARSER_SERVICE_URL`).

## Your data

Everything is in one folder (**Help → Open Data Folder**). Back up all of it, with
the app closed. Uninstalling the app keeps it.

| System | Folder |
|---|---|
| macOS | `~/Library/Application Support/OpenContracts` |
| Windows | `%LOCALAPPDATA%\OpenContracts` |
| Linux | `~/.config/OpenContracts` |

The app creates a local administrator on its first start and signs in with it. The
password is in `data/admin-credentials.json`, readable by you only. Installing a
newer version over the old one upgrades the database on the next start; that
cannot be undone, so make a backup first.

The app sends no usage statistics unless `TELEMETRY_ENABLED` is `true`. The dialog
of the first start then lists what is sent to PostHog
(`frontend/src/components/cookies/CookieConsent.tsx`). An open map fetches its
background from OpenStreetMap, which reveals the area it shows; set
`LITE_MAP_TILES` to `false` to prevent that.

| Variable | Purpose |
|---|---|
| `OC_DESKTOP_DATA_DIR` | Another data folder |
| `OC_DESKTOP_PYTHON`, `OC_DESKTOP_BACKEND_DIR` | Another Python or checkout, for development |

Any lite-profile variable (`LITE_EMBEDDER`, `OPENAI_API_KEY`,
`TELEMETRY_ENABLED`, ...) is passed on to the backend. The default embedding model
is part of the app; another one (`LOCAL_EMBEDDER_MODEL`) is downloaded into the data
folder when it is first used.

## Develop

Run the shell from a checkout, without packaging anything:

```bash
pip install -r requirements/lite.txt && python -m nltk.downloader stopwords punkt
(cd frontend && yarn install && yarn build)
cd desktop && npm install && npm start
```

Build the installers for the system you are on. This needs
[uv](https://docs.astral.sh/uv/) and the frontend build from above; the result is in
`desktop/dist/`.

```bash
cd desktop && npm install && npm run dist
```

- `main.js` — windows and app lifecycle.
- `backend.js` — backend lifecycle (free port, credentials, spawn, health check,
  stop). The backend stops when its standard input closes, so it also stops if
  the shell crashes, on every platform.
- `session.js`, `preload.js` — sign-in. `links.js` — which links stay in the
  window. `menu.js` — the menu.
- `scripts/prepare-resources.js` — collects Python, the models and the backend in
  `staged/`, which `electron-builder.yml` packs.

`npm test` runs the unit tests. `npm run test:installed` drives an installed app
(`OC_DESKTOP_APP` is its executable): first start, upload, parsing, search, quit,
second start.

## Release

`.github/workflows/desktop-app.yml` runs when a release is published. It builds
the installers on each system, installs and tests them there, and adds them to the
release only if all of them work. To add them to a release that already exists, run
the workflow by hand with its tag, which must contain
`electron-builder.yml`. A pull request that changes the app builds them
too and keeps them as artifacts of the run.

Not done yet: signing (it needs an Apple Developer ID and a Windows
code-signing certificate) and automatic updates (which need signing on macOS).
