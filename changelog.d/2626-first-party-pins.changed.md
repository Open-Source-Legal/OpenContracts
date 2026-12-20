- **First-party packages are pinned to one exact release** (issue #2626).
  `@os-legal/react-contract-annotate` (`0.1.4`), `@os-legal/caml` and
  `@os-legal/caml-react` (`0.1.2`) were declared with `^` ranges in
  `frontend/package.json`; they and the `@os-legal/caml` entry in
  `resolutions` are now exact, like `@os-legal/ui`, `docxodus` and the Python
  packages. The resolved versions in `frontend/yarn.lock` are unchanged. The
  rule, the package list and what must be bumped together are in
  `docs/development/dependency_pinning.md`.
- Dependabot groups `@os-legal/caml` and `@os-legal/caml-react`
  (`.github/dependabot.yml`).
