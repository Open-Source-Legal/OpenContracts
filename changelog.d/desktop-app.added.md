- **OpenContracts as an installable desktop app for macOS, Windows and Linux.**
  `desktop/` packs the lite run profile with its own Python, the PDF parser, the
  embedding model and the frontend into a `.dmg` (Apple Silicon, macOS 15 or
  later), an `.exe`, a `.deb` and an `.AppImage`. Nothing else has to be installed,
  and documents can be parsed and searched offline. The installers are not signed
  yet, so macOS and Windows ask before the first start; see `desktop/README.md`.
  - **Built and tested on every release** by
    `.github/workflows/desktop-app.yml`: each installer is installed on its own
    system and used (upload, parse, search by meaning, open, restart) before all of
    them are added to the release.
  - **Opens signed in** with the local account it creates (`desktop/session.js`),
    instead of showing a password and asking for it at every start. The Help menu
    has the data folder and the log.
  - On Windows the data is in `%LOCALAPPDATA%`, not in the roaming profile
    (`desktop/main.js`).
  - **Other embedding models can be used.** The bundled one is read from
    `LOCAL_EMBEDDER_BUNDLED_DIR` without a download; any other is downloaded into
    the data folder
    (`opencontractserver/pipeline/embedders/local_onnx_embedder.py`).
