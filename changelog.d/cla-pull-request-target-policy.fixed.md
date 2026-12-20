- **CLA check runs again on pull requests.** GitHub now blocks the
  `pull_request_target` event on public repositories by default unless an
  Actions policy allows it, so from 2026-12-04 every run of
  `.github/workflows/cla.yml` ended in `startup_failure` before a job started.
  Pull requests got no CLA check, and new contributors were never asked to
  sign. Nothing in the repository had changed. The workflow now runs on
  `workflow_run` (fired by the new `.github/workflows/cla-trigger.yml`, a no-op
  `pull_request` workflow) and on PR comments (`issue_comment`). Both run the
  default branch's code with a write-capable token and never check out pull
  request code. The archived `contributor-assistant/github-action`, which
  could only be driven by `pull_request_target`, is replaced by
  `.github/scripts/cla/cla.js` (run through `actions/github-script`, pinned by
  SHA). The result is now the commit status **`CLA`** on the PR head rather
  than the job's check run. Signatures stay in
  `signatures/version1/cla.json` on the `cla-signatures` branch, in the same
  format. Sign-phrase matching, the `dependabot[bot]`/`claude` allowlist, the
  bot comment (an existing one is updated rather than duplicated) and locking
  merged PRs work as before. Sign-phrase comments posted while the check could
  not start are recorded on the next run. Tests:
  `.github/scripts/cla/cla.test.js`, run by `.github/workflows/cla-scripts.yml`.
