- **`react-router` and `react-router-dom` stay on the same release.**
  `react-router-dom` requires one exact `react-router`, but a `resolutions` entry
  in `frontend/package.json` overrode it and Dependabot bumped the two
  separately, so 7.18.8 ran against `react-router` 7.18.7. The entry is removed:
  nothing else depends on `react-router`, and `react-router-dom` now brings in the
  matching release. Guarded by `frontend/src/__tests__/routerVersions.test.ts`.
