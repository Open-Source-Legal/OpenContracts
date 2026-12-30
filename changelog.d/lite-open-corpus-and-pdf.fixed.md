- **"My Documents" can be opened in a lite or desktop install.** The bootstrap
  creates it with `corpuses.0038_create_personal_corpuses`, whose historical model
  skips `Corpus.save()`, so it had no slug; a click on it did nothing until a
  document was uploaded without choosing a corpus.
  `opencontractserver/lite/seeds.py::assign_missing_slugs` now gives accounts and
  corpuses without a slug one. `opencontractserver/lite/bootstrap.py` also runs it
  on every start, so existing installs are repaired when they are upgraded. The
  standard stack was not affected (`corpuses.0043` did this there).
- **PDFs open from their corpus in a lite or desktop install.** They failed with
  `Unexpected server response (0) while retrieving PDF "blob:..."`: the viewer
  reads the browser's cached copy (`getCachedPDFUrl` in
  `frontend/src/components/annotator/api/cachedRest.ts`), and the
  Content-Security-Policy, which covers the page only where Django serves it, did
  not allow that. `config/settings/lite.py` adds `blob:` to `connect-src`.
  `desktop/e2e/installed-app.js` opened the PDF outside its corpus, which uses
  the server's URL; it now does both, and opens "My Documents".
- **The Word viewer and the map work in a lite or desktop install.** The same
  policy stopped the Word viewer's WebAssembly, which left the page blank, and the
  map's OpenStreetMap tiles. `config/settings/lite.py` allows both:
  `'wasm-unsafe-eval'` (not JavaScript's `eval`) and
  `https://*.tile.openstreetmap.org`. OpenStreetMap is contacted only while a map
  is open, and can then tell which area the map shows
  (`docs/configuration/lite_profile.md`).
