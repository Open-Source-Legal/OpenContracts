# OpenContracts desktop shell (reference)

A minimal Electron shell around the [lite run profile](../docs/configuration/lite_profile.md).
It starts `manage.py run_lite` on a free loopback port, shows it in a window and
stops it when the app quits. All application data lives in Electron's
`userData` folder.

It is a reference, not a distributable app: packaging (a bundled Python
runtime, installers, code signing, auto-update) is not done.

## Run it from a checkout

```bash
pip install -r requirements/lite.txt && python -m nltk.downloader stopwords punkt
(cd frontend && yarn install && yarn build)
cd desktop && npm install && npm start
```

On first start the shell creates a local administrator account and shows its
credentials once; they are also saved to `admin-credentials.json` (readable by
you only) in the data folder. You sign in on every launch.

| Variable | Default | Purpose |
|---|---|---|
| `OC_DESKTOP_PYTHON` | `python3` (bundled runtime when packaged) | Python that has `requirements/lite.txt` installed |
| `OC_DESKTOP_BACKEND_DIR` | the checkout (`resources/backend` when packaged) | Directory containing `manage.py` |

Any lite-profile variable (`LITE_EMBEDDER`, `OPENAI_API_KEY`, ...) set in the
environment is passed through to the backend.

## Layout

- `backend.js` — backend lifecycle (free port, credentials, spawn, health
  check, stop). No Electron imports; covered by `npm test` (`node --test`).
  The backend stops when its standard input closes, so it also stops if the
  shell crashes, on every platform.
- `links.js` — which links stay in the window and which go to the browser.
- `main.js` — windows and app lifecycle.

## What a packaged build expects

`main.js` looks under Electron's `resources/` for `python/` (a relocatable
Python with the lite requirements and NLTK data), `backend/` (this repository
without `frontend/`) and `frontend/` (the `yarn build` output).
