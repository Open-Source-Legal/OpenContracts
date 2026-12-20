// Tests for cla.js. Run with: node --test .github/scripts/cla/
// No dependencies: node:test + an in-memory fake of the Octokit surface that
// actions/github-script injects as `github`.

"use strict";

const { test, describe } = require("node:test");
const assert = require("node:assert/strict");

const cla = require("./cla.js");

const OWNER = "Open-Source-Legal";
const REPO = "OpenContracts";
const REPO_ID = 556553471;
const BOT = { login: "github-actions[bot]", id: 41898282 };

const user = (login, id) => ({ login, id });
const ALICE = user("alice", 1001);
const BOB = user("bob", 1002);
const MAINTAINER = user("JSv4", 5049984);

function commitBy(author, { committer = null, gitName = null } = {}) {
  return {
    author,
    committer,
    commit: { author: { name: gitName || (author ? author.login : "nobody"), email: "x@example.com" } },
  };
}

function signatureRecord(u, pr = 1) {
  return {
    name: u.login,
    id: u.id,
    comment_id: 9000 + u.id,
    created_at: "2026-08-09T23:23:56Z",
    repoId: REPO_ID,
    pullRequestNo: pr,
  };
}

function encode(obj) {
  return Buffer.from(JSON.stringify(obj, null, 2)).toString("base64");
}

// In-memory GitHub. `state` is mutated by the fake API so tests can assert
// on what a run wrote.
function makeGithub({
  pulls = [],
  commits = {},
  comments = {},
  signed = [MAINTAINER].map((u) => signatureRecord(u)),
  signaturesMissing = false,
  conflicts = 0,
  onConflict = null,
} = {}) {
  const state = {
    pulls,
    commits,
    comments,
    file: signaturesMissing
      ? null
      : { content: { signedContributors: signed }, sha: "sha-0" },
    fileWrites: [],
    statuses: [],
    created: [],
    updated: [],
    locked: [],
    conflicts,
    nextCommentId: 50000,
  };
  const notFound = () => Object.assign(new Error("Not Found"), { status: 404 });

  const rest = {
    pulls: {
      async get({ pull_number }) {
        const pr = state.pulls.find((p) => p.number === pull_number);
        if (!pr) throw notFound();
        return { data: pr };
      },
      async list({ head, state: prState }) {
        assert.equal(prState, "all");
        const [owner, branch] = head.split(":");
        return {
          data: state.pulls.filter(
            (p) => p.head.repo.owner.login === owner && p.head.ref === branch
          ),
        };
      },
      async listCommits({ pull_number }) {
        return { data: state.commits[pull_number] || [] };
      },
    },
    issues: {
      async listComments({ issue_number }) {
        return { data: state.comments[issue_number] || [] };
      },
      async createComment({ issue_number, body }) {
        const comment = {
          id: state.nextCommentId++,
          user: BOT,
          body,
          html_url: `https://github.com/${OWNER}/${REPO}/pull/${issue_number}#issuecomment-x`,
        };
        (state.comments[issue_number] = state.comments[issue_number] || []).push(comment);
        state.created.push({ issue_number, body });
        return { data: comment };
      },
      async updateComment({ comment_id, body }) {
        for (const list of Object.values(state.comments)) {
          const c = list.find((x) => x.id === comment_id);
          if (c) {
            c.body = body;
            state.updated.push({ comment_id, body });
            return { data: { ...c, html_url: `https://github.com/c/${comment_id}` } };
          }
        }
        throw notFound();
      },
      async lock({ issue_number }) {
        state.locked.push(issue_number);
        return { data: {} };
      },
    },
    repos: {
      async getContent({ path, ref }) {
        assert.equal(path, cla.SIGNATURES_PATH);
        assert.equal(ref, cla.SIGNATURES_BRANCH);
        if (!state.file) throw notFound();
        return { data: { content: encode(state.file.content), sha: state.file.sha } };
      },
      async createOrUpdateFileContents({ path, branch, sha, message, content }) {
        assert.equal(path, cla.SIGNATURES_PATH);
        assert.equal(branch, cla.SIGNATURES_BRANCH);
        if (state.conflicts > 0) {
          state.conflicts--;
          if (onConflict) onConflict(state);
          throw Object.assign(new Error("sha mismatch"), { status: 409 });
        }
        assert.equal(sha, state.file.sha, "write must carry the current file sha");
        const raw = Buffer.from(content, "base64").toString("utf8");
        const newSha = `sha-${state.fileWrites.length + 1}`;
        state.file = { content: JSON.parse(raw), sha: newSha };
        state.fileWrites.push({ message, raw });
        return { data: { content: { sha: newSha } } };
      },
      async createCommitStatus(params) {
        state.statuses.push(params);
        return { data: {} };
      },
    },
  };
  const github = {
    rest,
    async paginate(method, params) {
      return (await method(params)).data;
    },
  };
  return { github, state };
}

function makeCore() {
  const logs = { info: [], warning: [] };
  return {
    logs,
    info: (m) => logs.info.push(m),
    warning: (m) => logs.warning.push(m),
  };
}

function openPr(number, author, { commits = 1, sha = `head-${number}`, owner = author.login, ref = "feature" } = {}) {
  return {
    number,
    state: "open",
    merged: false,
    locked: false,
    commits,
    user: author,
    head: { sha, ref, repo: { owner: { login: owner }, full_name: `${owner}/${REPO}` } },
  };
}

function commentEvent(number, body, commenter) {
  return {
    eventName: "issue_comment",
    repo: { owner: OWNER, repo: REPO },
    payload: {
      repository: { id: REPO_ID },
      issue: { number, pull_request: { url: "x" } },
      comment: { body, user: commenter },
    },
  };
}

function workflowRunEvent({ owner, branch, sha, event = "pull_request" }) {
  return {
    eventName: "workflow_run",
    repo: { owner: OWNER, repo: REPO },
    payload: {
      repository: { id: REPO_ID },
      workflow_run: {
        event,
        head_sha: sha,
        head_branch: branch,
        head_repository: { owner: { login: owner }, full_name: `${owner}/${REPO}` },
        pull_requests: [],
      },
    },
  };
}

function lastStatus(state) {
  assert.ok(state.statuses.length > 0, "expected a commit status");
  const s = state.statuses[state.statuses.length - 1];
  assert.equal(s.context, cla.STATUS_CONTEXT);
  return s;
}

describe("pure helpers", () => {
  test("sign phrase matching mirrors the archived action", () => {
    assert.ok(cla.isSignatureComment(cla.SIGN_PHRASE));
    assert.ok(cla.isSignatureComment("  i have read the CLA document and I hereby sign the cla.  "));
    assert.ok(cla.isSignatureComment("I have  read the CLA Document and I hereby sign the CLA"));
    assert.ok(!cla.isSignatureComment("I have read the CLA Document"));
    assert.ok(!cla.isSignatureComment("recheck"));
    assert.ok(!cla.isSignatureComment(null));
  });

  test("contributor falls back from author to committer to raw git name", () => {
    assert.deepEqual(cla.extractContributor(commitBy(ALICE)), { name: "alice", id: 1001 });
    assert.deepEqual(cla.extractContributor(commitBy(null, { committer: BOB })), {
      name: "bob",
      id: 1002,
    });
    assert.deepEqual(cla.extractContributor(commitBy(null, { gitName: "Carol Q" })), {
      name: "Carol Q",
      id: null,
    });
  });

  test("allowlist is exact and the github-actions bot is ignored", () => {
    const contributors = cla.collectContributors([
      commitBy(user("claude", 7)),
      commitBy(user("claude-x", 8)),
      commitBy(user("dependabot[bot]", 49699333)),
      commitBy(BOT),
      commitBy(ALICE),
      commitBy(ALICE),
    ]);
    assert.deepEqual(
      contributors.map((c) => c.name),
      ["claude-x", "alice"]
    );
  });

  test("commit message names every new signer", () => {
    assert.equal(
      cla.signedCommitMessage([{ name: "alice" }], OWNER, REPO, 7),
      `@alice has signed the CLA in ${OWNER}/${REPO}#7`
    );
    assert.equal(
      cla.signedCommitMessage([{ name: "a" }, { name: "b" }, { name: "c" }], OWNER, REPO, 7),
      `@a, @b and @c have signed the CLA in ${OWNER}/${REPO}#7`
    );
  });

  test("unknown author names are rendered inert", () => {
    const evaluation = cla.evaluate([{ name: "@everyone `x`\n[link](y)", id: null }], []);
    const body = cla.renderComment(evaluation);
    assert.ok(body.includes("`@everyone 'x' [link](y)`"));
  });
});

describe("run", () => {
  test("all contributors signed: success status and no comment", async () => {
    const pr = openPr(10, MAINTAINER);
    const { github, state } = makeGithub({ pulls: [pr], commits: { 10: [commitBy(MAINTAINER)] } });
    await cla.run({ github, context: commentEvent(10, "recheck", MAINTAINER), core: makeCore() });

    const status = lastStatus(state);
    assert.equal(status.state, "success");
    assert.equal(status.sha, "head-10");
    assert.equal(status.target_url, cla.DOCUMENT_URL);
    assert.equal(state.created.length, 0);
    assert.equal(state.fileWrites.length, 0);
  });

  test("unsigned contributor: failure status and an instruction comment", async () => {
    const pr = openPr(11, ALICE);
    const { github, state } = makeGithub({ pulls: [pr], commits: { 11: [commitBy(ALICE)] } });
    await cla.run({ github, context: commentEvent(11, "recheck", ALICE), core: makeCore() });

    const status = lastStatus(state);
    assert.equal(status.state, "failure");
    assert.equal(status.description, "1 contributor must sign the CLA");
    assert.equal(state.created.length, 1);
    const body = state.created[0].body;
    assert.ok(body.startsWith(cla.COMMENT_MARKER));
    assert.ok(body.includes("```\n" + cla.SIGN_PHRASE + "\n```"));
    assert.ok(body.includes("**recheck**"));
    assert.match(status.target_url, /issuecomment/);
  });

  test("a contributor signing records the exact schema, commits, and passes", async () => {
    const pr = openPr(12, ALICE);
    const signComment = {
      id: 777,
      user: ALICE,
      body: cla.SIGN_PHRASE,
      created_at: "2026-12-20T09:00:00Z",
    };
    const priorBotComment = { id: 555, user: BOT, body: `${cla.COMMENT_MARKER}\nplease sign` };
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 12: [commitBy(ALICE)] },
      comments: { 12: [priorBotComment, signComment] },
    });
    await cla.run({ github, context: commentEvent(12, cla.SIGN_PHRASE, ALICE), core: makeCore() });

    assert.equal(state.fileWrites.length, 1);
    assert.equal(state.fileWrites[0].message, `@alice has signed the CLA in ${OWNER}/${REPO}#12`);
    const records = state.file.content.signedContributors;
    assert.deepEqual(records[records.length - 1], {
      name: "alice",
      id: 1001,
      comment_id: 777,
      created_at: "2026-12-20T09:00:00Z",
      repoId: REPO_ID,
      pullRequestNo: 12,
    });
    // Same 2-space layout as the existing signatures file.
    assert.ok(state.fileWrites[0].raw.startsWith('{\n  "signedContributors": [\n    {'));
    assert.equal(lastStatus(state).state, "success");
    assert.equal(state.updated.length, 1);
    assert.ok(state.updated[0].body.includes("All contributors have signed the CLA"));
    assert.equal(state.created.length, 0);
  });

  test("the sign phrase from someone who is not a contributor is ignored", async () => {
    const pr = openPr(13, ALICE);
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 13: [commitBy(ALICE)] },
      comments: { 13: [{ id: 1, user: BOB, body: cla.SIGN_PHRASE, created_at: "t" }] },
    });
    await cla.run({ github, context: commentEvent(13, cla.SIGN_PHRASE, BOB), core: makeCore() });

    assert.equal(state.fileWrites.length, 0);
    assert.equal(lastStatus(state).state, "failure");
  });

  test("the bot's own comment quoting the sign phrase never counts as a signature", async () => {
    const pr = openPr(14, ALICE);
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 14: [commitBy(ALICE)] },
      comments: { 14: [{ id: 2, user: BOT, body: cla.SIGN_PHRASE, created_at: "t" }] },
    });
    await cla.run({ github, context: commentEvent(14, "recheck", ALICE), core: makeCore() });
    assert.equal(state.fileWrites.length, 0);
    assert.equal(lastStatus(state).state, "failure");
  });

  test("allowlisted automation passes; a look-alike account does not", async () => {
    const claude = user("claude", 7);
    const lookalike = user("claude-x", 8);
    const { github, state } = makeGithub({
      pulls: [openPr(15, claude), openPr(16, lookalike)],
      commits: { 15: [commitBy(claude)], 16: [commitBy(lookalike)] },
    });
    await cla.run({ github, context: commentEvent(15, "recheck", claude), core: makeCore() });
    assert.equal(lastStatus(state).state, "success");
    await cla.run({ github, context: commentEvent(16, "recheck", lookalike), core: makeCore() });
    assert.equal(lastStatus(state).state, "failure");
  });

  test("an author not linked to GitHub fails and is named in the comment", async () => {
    const pr = openPr(17, MAINTAINER, { commits: 2 });
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 17: [commitBy(MAINTAINER), commitBy(null, { gitName: "Dana Ghost" })] },
    });
    await cla.run({ github, context: commentEvent(17, "recheck", MAINTAINER), core: makeCore() });

    assert.equal(lastStatus(state).state, "failure");
    const body = state.created[0].body;
    assert.ok(body.includes("`Dana Ghost` seems not to be a GitHub user"));
    assert.ok(body.includes("**1** out of **2** committers have signed the CLA."));
    assert.ok(body.includes(":white_check_mark: @JSv4"));
  });

  test("a concurrent signature write (409) is re-read and merged, not lost", async () => {
    const pr = openPr(18, ALICE);
    const concurrent = signatureRecord(BOB, 99);
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 18: [commitBy(ALICE)] },
      comments: { 18: [{ id: 3, user: ALICE, body: cla.SIGN_PHRASE, created_at: "t" }] },
      conflicts: 1,
      onConflict: (s) => {
        s.file = {
          content: { signedContributors: [...s.file.content.signedContributors, concurrent] },
          sha: "sha-concurrent",
        };
      },
    });
    await cla.run({ github, context: commentEvent(18, cla.SIGN_PHRASE, ALICE), core: makeCore() });

    const ids = state.file.content.signedContributors.map((s) => s.id);
    assert.deepEqual(ids, [MAINTAINER.id, BOB.id, ALICE.id]);
    assert.equal(lastStatus(state).state, "success");
  });

  test("a second consecutive 409 surfaces as an error", async () => {
    const pr = openPr(19, ALICE);
    const { github } = makeGithub({
      pulls: [pr],
      commits: { 19: [commitBy(ALICE)] },
      comments: { 19: [{ id: 4, user: ALICE, body: cla.SIGN_PHRASE, created_at: "t" }] },
      conflicts: 2,
    });
    await assert.rejects(
      cla.run({ github, context: commentEvent(19, cla.SIGN_PHRASE, ALICE), core: makeCore() }),
      { status: 409 }
    );
  });

  test("more commits than the API can list fails closed", async () => {
    const pr = openPr(20, ALICE, { commits: cla.MAX_COMMITS + 1 });
    const { github, state } = makeGithub({ pulls: [pr] });
    const core = makeCore();
    await cla.run({ github, context: commentEvent(20, "recheck", ALICE), core });

    const status = lastStatus(state);
    assert.equal(status.state, "failure");
    assert.match(status.description, /verify the CLA manually/);
    assert.equal(core.logs.warning.length, 1);
  });

  test("workflow_run resolves a fork pull request by its exact head SHA", async () => {
    const stale = openPr(21, ALICE, { sha: "old-sha", ref: "fix" });
    stale.state = "closed";
    const current = openPr(22, ALICE, { sha: "new-sha", ref: "fix" });
    const { github, state } = makeGithub({
      pulls: [stale, current],
      commits: { 22: [commitBy(MAINTAINER)] },
    });
    await cla.run({
      github,
      context: workflowRunEvent({ owner: "alice", branch: "fix", sha: "new-sha" }),
      core: makeCore(),
    });
    const status = lastStatus(state);
    assert.equal(status.sha, "new-sha");
    assert.equal(status.state, "success");
  });

  test("workflow_run with no matching pull request does nothing", async () => {
    const { github, state } = makeGithub({ pulls: [openPr(23, ALICE, { sha: "a" })] });
    await cla.run({
      github,
      context: workflowRunEvent({ owner: "alice", branch: "feature", sha: "other" }),
      core: makeCore(),
    });
    assert.equal(state.statuses.length, 0);
    assert.equal(state.created.length, 0);
  });

  test("workflow_run from a non pull_request event does nothing", async () => {
    const { github, state } = makeGithub({ pulls: [openPr(24, ALICE, { sha: "a" })] });
    await cla.run({
      github,
      context: workflowRunEvent({ owner: "alice", branch: "feature", sha: "a", event: "push" }),
      core: makeCore(),
    });
    assert.equal(state.statuses.length, 0);
  });

  test("a merged pull request is locked and gets no status", async () => {
    const pr = { ...openPr(25, ALICE, { sha: "m" }), state: "closed", merged: true };
    const { github, state } = makeGithub({ pulls: [pr] });
    await cla.run({
      github,
      context: workflowRunEvent({ owner: "alice", branch: "feature", sha: "m" }),
      core: makeCore(),
    });
    assert.deepEqual(state.locked, [25]);
    assert.equal(state.statuses.length, 0);
  });

  test("a closed, unmerged pull request is left alone", async () => {
    const pr = { ...openPr(26, ALICE, { sha: "c" }), state: "closed", merged: false };
    const { github, state } = makeGithub({ pulls: [pr] });
    await cla.run({
      github,
      context: workflowRunEvent({ owner: "alice", branch: "feature", sha: "c" }),
      core: makeCore(),
    });
    assert.deepEqual(state.locked, []);
    assert.equal(state.statuses.length, 0);
  });

  test("the archived action's comment is updated, not duplicated", async () => {
    const pr = openPr(27, ALICE);
    const legacy = {
      id: 888,
      user: BOT,
      body: "Thank you... <sub>Posted by the ****CLA Assistant Lite bot****.</sub>",
    };
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 27: [commitBy(ALICE)] },
      comments: { 27: [legacy] },
    });
    await cla.run({ github, context: commentEvent(27, "recheck", ALICE), core: makeCore() });

    assert.equal(state.created.length, 0);
    assert.equal(state.updated.length, 1);
    assert.equal(state.updated[0].comment_id, 888);
    assert.ok(state.updated[0].body.startsWith(cla.COMMENT_MARKER));
  });

  test("a look-alike comment from a human is not mistaken for the bot's", async () => {
    const pr = openPr(28, ALICE);
    const spoof = { id: 889, user: BOB, body: `${cla.COMMENT_MARKER} All contributors have signed` };
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 28: [commitBy(ALICE)] },
      comments: { 28: [spoof] },
    });
    await cla.run({ github, context: commentEvent(28, "recheck", ALICE), core: makeCore() });
    assert.equal(state.updated.length, 0);
    assert.equal(state.created.length, 1);
  });

  test("recheck re-evaluates and picks up a signature posted earlier", async () => {
    // A signature posted while the old workflow could not start is recorded
    // on the next run, whatever triggers it.
    const pr = openPr(29, ALICE);
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 29: [commitBy(ALICE)] },
      comments: {
        29: [{ id: 5, user: ALICE, body: cla.SIGN_PHRASE, created_at: "2026-12-10T00:00:00Z" }],
      },
    });
    await cla.run({ github, context: commentEvent(29, "recheck", MAINTAINER), core: makeCore() });
    assert.equal(state.fileWrites.length, 1);
    assert.equal(lastStatus(state).state, "success");

    // Running again changes nothing: no second write, same result.
    await cla.run({ github, context: commentEvent(29, "recheck", MAINTAINER), core: makeCore() });
    assert.equal(state.fileWrites.length, 1);
    assert.equal(lastStatus(state).state, "success");
  });

  test("a comment on an issue (not a pull request) does nothing", async () => {
    const { github, state } = makeGithub();
    const context = commentEvent(30, "recheck", ALICE);
    delete context.payload.issue.pull_request;
    await cla.run({ github, context, core: makeCore() });
    assert.equal(state.statuses.length, 0);
  });

  test("a missing signatures file is an error, never silently recreated", async () => {
    const pr = openPr(31, ALICE);
    const { github, state } = makeGithub({
      pulls: [pr],
      commits: { 31: [commitBy(ALICE)] },
      signaturesMissing: true,
    });
    await assert.rejects(
      cla.run({ github, context: commentEvent(31, "recheck", ALICE), core: makeCore() }),
      /was not found on branch cla-signatures/
    );
    assert.equal(state.fileWrites.length, 0);
    assert.equal(state.statuses.length, 0);
  });
});
