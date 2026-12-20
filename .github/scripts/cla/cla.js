// CLA gate for pull requests — run by .github/workflows/cla.yml through
// actions/github-script. See that workflow's header for why this replaced the
// archived contributor-assistant/github-action.
//
// Trust model: this module only ever runs from the default branch (workflow_run
// and issue_comment both use default-branch workflow files) and never checks
// out or executes pull request code. Everything it reads from the pull request
// (commit authors, comment bodies) is treated as data.
//
// The authoritative result is the commit status `CLA` on the PR head SHA. The
// job itself fails only on real errors, because its own check run is attached
// to the default branch, not to the pull request.

"use strict";

const SIGNATURES_BRANCH = "cla-signatures";
const SIGNATURES_PATH = "signatures/version1/cla.json";
const DOCUMENT_URL =
  "https://github.com/Open-Source-Legal/OpenContracts/blob/main/CLA.md";
const SIGN_PHRASE = "I have read the CLA Document and I hereby sign the CLA";
// Same matching rule as contributor-assistant/github-action v2.6.1, applied to
// the trimmed, lower-cased comment body.
const SIGN_PATTERN =
  /^.*i \s*have \s*read \s*the \s*cla \s*document \s*and \s*i \s*hereby \s*sign \s*the \s*cla.*$/;
const RECHECK_COMMAND = "recheck";
// Maintainer-operated automation accounts exempt from signing. Exact names
// only: a wildcard would also exempt any future look-alike account. CLA.md
// ("How to sign") documents this list; keep the two in step.
const ALLOWLIST = Object.freeze(["dependabot[bot]", "claude"]);
const GITHUB_ACTIONS_BOT_ID = 41898282;
const GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]";
const STATUS_CONTEXT = "CLA";
const COMMENT_MARKER = "<!-- opencontracts-cla-assistant -->";
// Comments left by the archived action on pull requests opened before this
// workflow replaced it. Matched so they are updated, not duplicated.
const LEGACY_COMMENT_PATTERN = /CLA Assistant Lite bot/;
// GET /pulls/{n}/commits returns at most 250 commits. Beyond that the author
// list would be incomplete, so the check fails closed.
const MAX_COMMITS = 250;
const PER_PAGE = 100;
const STATUS_DESCRIPTION_LIMIT = 140;

function isSignatureComment(body) {
  return SIGN_PATTERN.test(String(body || "").trim().toLowerCase());
}

function isBotUser(user) {
  return (
    !!user &&
    (user.id === GITHUB_ACTIONS_BOT_ID || user.login === GITHUB_ACTIONS_BOT_LOGIN)
  );
}

// Who a commit counts as: its GitHub author, else its GitHub committer, else
// the raw git author name with no id (an "unknown" contributor who cannot sign
// until the commit email is linked to a GitHub account). Same order as the
// archived action.
function extractContributor(commit) {
  const user = commit.author || commit.committer;
  if (user && user.login) {
    return { name: user.login, id: user.id };
  }
  const gitAuthor = (commit.commit && commit.commit.author) || {};
  return { name: gitAuthor.name || gitAuthor.email || "unknown", id: null };
}

function collectContributors(commits) {
  const byName = new Map();
  for (const commit of commits) {
    const contributor = extractContributor(commit);
    if (contributor.id === GITHUB_ACTIONS_BOT_ID) continue;
    if (ALLOWLIST.includes(contributor.name)) continue;
    if (!byName.has(contributor.name)) byName.set(contributor.name, contributor);
  }
  return [...byName.values()];
}

function evaluate(contributors, signedContributors) {
  const signedIds = new Set(signedContributors.map((s) => s.id));
  const signed = contributors.filter((c) => c.id !== null && signedIds.has(c.id));
  const unsigned = contributors.filter((c) => !signed.includes(c));
  const unknown = contributors.filter((c) => c.id === null);
  return { contributors, signed, unsigned, unknown, allSigned: unsigned.length === 0 };
}

// Signature records for unsigned contributors who posted the sign phrase on
// this pull request. One record per contributor (their first such comment), in
// the schema the signatures file already uses.
function findNewSignatures(comments, unsigned, { repoId, pullRequestNo }) {
  const unsignedIds = new Set(unsigned.filter((c) => c.id !== null).map((c) => c.id));
  const records = [];
  const seen = new Set();
  for (const comment of comments) {
    // Only unsigned contributors count, so the bot's own comment (which quotes
    // the phrase) never can: collectContributors excludes the bot.
    const user = comment.user;
    if (!user || !unsignedIds.has(user.id) || seen.has(user.id)) continue;
    if (!isSignatureComment(comment.body)) continue;
    seen.add(user.id);
    records.push({
      name: user.login,
      id: user.id,
      comment_id: comment.id,
      created_at: comment.created_at,
      repoId,
      pullRequestNo,
    });
  }
  return records;
}

function findBotComment(comments) {
  return (
    comments.find(
      (c) =>
        isBotUser(c.user) &&
        typeof c.body === "string" &&
        (c.body.includes(COMMENT_MARKER) || LEGACY_COMMENT_PATTERN.test(c.body))
    ) || null
  );
}

// Git author names come from the pull request, so they go into the comment as
// inline code with backticks removed: no markdown, links or @-mentions.
function inlineCode(text) {
  return "`" + String(text).replace(/`/g, "'").replace(/\s+/g, " ") + "`";
}

function renderComment(evaluation) {
  const footer = "<sub>Posted by the CLA Assistant workflow.</sub>";
  if (evaluation.allSigned) {
    return `${COMMENT_MARKER}\nAll contributors have signed the CLA ✍️ ✅\n\n${footer}`;
  }
  const total = evaluation.contributors.length;
  const you = total > 1 ? "you all" : "you";
  const lines = [
    COMMENT_MARKER,
    `Thank you for your submission, we really appreciate it. Like many open-source projects, we ask that ${you} sign our [Contributor License Agreement](${DOCUMENT_URL}) before we can accept your contribution. You can sign the CLA by posting a comment on this pull request containing exactly:`,
    "",
    "```",
    SIGN_PHRASE,
    "```",
    "",
  ];
  if (total > 1) {
    lines.push(
      `**${evaluation.signed.length}** out of **${total}** committers have signed the CLA.`
    );
    for (const c of evaluation.signed) lines.push(`:white_check_mark: @${c.name}`);
    for (const c of evaluation.unsigned) {
      if (c.id !== null) lines.push(`:x: @${c.name}`);
    }
    lines.push("");
  }
  if (evaluation.unknown.length > 0) {
    const names = evaluation.unknown.map((c) => inlineCode(c.name)).join(", ");
    const seem = evaluation.unknown.length > 1 ? "seem" : "seems";
    lines.push(
      `${names} ${seem} not to be a GitHub user. You need a GitHub account to be able to sign the CLA. If you already have one, please [add the email address used for this commit to your account](https://docs.github.com/en/pull-requests/committing-changes-to-your-project/troubleshooting-commits/why-are-my-commits-linked-to-the-wrong-user#commits-are-not-linked-to-any-user).`,
      ""
    );
  }
  lines.push(
    `<sub>You can retrigger this check by commenting **${RECHECK_COMMAND}** on this pull request.</sub>`,
    footer
  );
  return lines.join("\n");
}

function statusFor(evaluation) {
  if (evaluation.allSigned) {
    return { state: "success", description: "All contributors have signed the CLA" };
  }
  const n = evaluation.unsigned.length;
  return {
    state: "failure",
    description: `${n} contributor${n === 1 ? "" : "s"} must sign the CLA`,
  };
}

function signedCommitMessage(records, owner, repo, pullRequestNo) {
  const names = records.map((r) => `@${r.name}`);
  const who =
    names.length === 1
      ? `${names[0]} has`
      : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]} have`;
  return `${who} signed the CLA in ${owner}/${repo}#${pullRequestNo}`;
}

async function resolvePullRequest({ github, context, core }) {
  const { owner, repo } = context.repo;
  let number = null;

  if (context.eventName === "issue_comment") {
    if (!context.payload.issue || !context.payload.issue.pull_request) {
      core.info("Comment is not on a pull request; nothing to check.");
      return null;
    }
    number = context.payload.issue.number;
  } else if (context.eventName === "workflow_run") {
    const run = context.payload.workflow_run;
    if (!run || run.event !== "pull_request" || !run.head_repository) {
      core.info("workflow_run did not come from a pull request; nothing to check.");
      return null;
    }
    // pull_requests[] is empty when the head is a fork, so look the pull
    // request up by its head branch and match the exact head SHA.
    const candidates = await github.paginate(github.rest.pulls.list, {
      owner,
      repo,
      state: "all",
      head: `${run.head_repository.owner.login}:${run.head_branch}`,
      per_page: PER_PAGE,
    });
    const match = candidates.find((pr) => pr.head && pr.head.sha === run.head_sha);
    if (!match) {
      core.info(
        `No pull request has head ${run.head_repository.full_name}@${run.head_sha}; nothing to check.`
      );
      return null;
    }
    number = match.number;
  } else {
    core.info(`Event ${context.eventName} is not handled.`);
    return null;
  }

  const { data } = await github.rest.pulls.get({ owner, repo, pull_number: number });
  return data;
}

async function readSignatures({ github, owner, repo }) {
  let response;
  try {
    response = await github.rest.repos.getContent({
      owner,
      repo,
      path: SIGNATURES_PATH,
      ref: SIGNATURES_BRANCH,
    });
  } catch (error) {
    if (error && error.status === 404) {
      throw new Error(
        `CLA signatures file ${SIGNATURES_PATH} was not found on branch ${SIGNATURES_BRANCH}. ` +
          "Restore it from that branch's history; this workflow does not recreate it, so recorded signatures are never silently discarded."
      );
    }
    throw error;
  }
  const content = JSON.parse(Buffer.from(response.data.content, "base64").toString("utf8"));
  if (!content || !Array.isArray(content.signedContributors)) {
    throw new Error(`${SIGNATURES_PATH} has no signedContributors array.`);
  }
  return { content, sha: response.data.sha };
}

// Appends the records to the signatures file. A 409 means another run wrote
// the file first: read it again, keep only records still missing, retry once.
async function recordSignatures({ github, owner, repo, pullRequestNo, records, signatures }) {
  let current = signatures;
  for (let attempt = 0; attempt < 2; attempt++) {
    const existing = new Set(current.content.signedContributors.map((s) => s.id));
    const missing = records.filter((r) => !existing.has(r.id));
    if (missing.length === 0) return current;
    const content = {
      ...current.content,
      signedContributors: [...current.content.signedContributors, ...missing],
    };
    try {
      const { data } = await github.rest.repos.createOrUpdateFileContents({
        owner,
        repo,
        path: SIGNATURES_PATH,
        branch: SIGNATURES_BRANCH,
        sha: current.sha,
        message: signedCommitMessage(missing, owner, repo, pullRequestNo),
        content: Buffer.from(JSON.stringify(content, null, 2)).toString("base64"),
      });
      return { content, sha: data && data.content ? data.content.sha : current.sha };
    } catch (error) {
      if (!(error && error.status === 409) || attempt === 1) throw error;
      current = await readSignatures({ github, owner, repo });
    }
  }
  return current;
}

async function setStatus({ github, owner, repo, sha, state, description, targetUrl }) {
  await github.rest.repos.createCommitStatus({
    owner,
    repo,
    sha,
    state,
    context: STATUS_CONTEXT,
    description: description.slice(0, STATUS_DESCRIPTION_LIMIT),
    target_url: targetUrl,
  });
}

async function upsertComment({ github, owner, repo, issueNumber, existing, evaluation }) {
  if (evaluation.allSigned && !existing) return null;
  const body = renderComment(evaluation);
  if (existing) {
    if (existing.body === body) return existing;
    const { data } = await github.rest.issues.updateComment({
      owner,
      repo,
      comment_id: existing.id,
      body,
    });
    return data;
  }
  const { data } = await github.rest.issues.createComment({
    owner,
    repo,
    issue_number: issueNumber,
    body,
  });
  return data;
}

async function checkPullRequest({ github, context, core, pr }) {
  const { owner, repo } = context.repo;
  const sha = pr.head.sha;

  if (pr.commits > MAX_COMMITS) {
    await setStatus({
      github,
      owner,
      repo,
      sha,
      state: "failure",
      description: `More than ${MAX_COMMITS} commits: verify the CLA manually`,
      targetUrl: DOCUMENT_URL,
    });
    core.warning(
      `PR #${pr.number} has ${pr.commits} commits; only ${MAX_COMMITS} can be listed, so the CLA check fails closed.`
    );
    return null;
  }

  const commits = await github.paginate(github.rest.pulls.listCommits, {
    owner,
    repo,
    pull_number: pr.number,
    per_page: PER_PAGE,
  });
  const contributors = collectContributors(commits);
  let signatures = await readSignatures({ github, owner, repo });
  const comments = await github.paginate(github.rest.issues.listComments, {
    owner,
    repo,
    issue_number: pr.number,
    per_page: PER_PAGE,
  });

  let evaluation = evaluate(contributors, signatures.content.signedContributors);
  const records = findNewSignatures(comments, evaluation.unsigned, {
    repoId: context.payload.repository.id,
    pullRequestNo: pr.number,
  });
  if (records.length > 0) {
    signatures = await recordSignatures({
      github,
      owner,
      repo,
      pullRequestNo: pr.number,
      records,
      signatures,
    });
    core.info(`Recorded CLA signature(s): ${records.map((r) => r.name).join(", ")}`);
    evaluation = evaluate(contributors, signatures.content.signedContributors);
  }

  const comment = await upsertComment({
    github,
    owner,
    repo,
    issueNumber: pr.number,
    existing: findBotComment(comments),
    evaluation,
  });
  const { state, description } = statusFor(evaluation);
  await setStatus({
    github,
    owner,
    repo,
    sha,
    state,
    description,
    targetUrl: (comment && comment.html_url) || DOCUMENT_URL,
  });
  core.info(`PR #${pr.number} @ ${sha}: ${state} (${description})`);
  return evaluation;
}

async function run({ github, context, core }) {
  const pr = await resolvePullRequest({ github, context, core });
  if (!pr) return null;

  if (pr.state === "closed") {
    // Parity with the archived action's lock-pullrequest-aftermerge: lock the
    // merged conversation so signature comments are preserved as posted.
    if (pr.merged && !pr.locked) {
      try {
        await github.rest.issues.lock({
          owner: context.repo.owner,
          repo: context.repo.repo,
          issue_number: pr.number,
        });
        core.info(`Locked merged PR #${pr.number}.`);
      } catch (error) {
        core.warning(`Could not lock merged PR #${pr.number}: ${error.message}`);
      }
    }
    return null;
  }

  return checkPullRequest({ github, context, core, pr });
}

module.exports = {
  run,
  ALLOWLIST,
  COMMENT_MARKER,
  DOCUMENT_URL,
  MAX_COMMITS,
  SIGNATURES_BRANCH,
  SIGNATURES_PATH,
  SIGN_PHRASE,
  STATUS_CONTEXT,
  collectContributors,
  evaluate,
  extractContributor,
  findBotComment,
  findNewSignatures,
  isSignatureComment,
  renderComment,
  signedCommitMessage,
  statusFor,
};
