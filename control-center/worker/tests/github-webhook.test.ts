import {beforeAll, expect, test} from "vitest";
import {handleRequest} from "../src/app";
import type {Context, Env} from "../src/router";
import {handleGitHubWebhook} from "../src/services/githubWebhook";
import type {FetchLike} from "../src/services/prGate";
import {hmac} from "../src/utils/crypto";
import {bindings, migrate} from "./db";

const webhookSecret = "gh-webhook-secret-test-value";
const config: Env = {
  ...bindings,
  GITHUB_WEBHOOK_SECRET: webhookSecret,
  GITHUB_GATE_TOKEN: "gh-gate-test-token",
};
const now = Math.floor(Date.now() / 1000);

beforeAll(async () => {
  await migrate();
});

async function signedRequest(event: string, payload: unknown, secret = webhookSecret): Promise<Request> {
  const raw = JSON.stringify(payload);
  const sig = "sha256=" + await hmac(secret, raw);
  return new Request("https://example.test/api/v1/webhooks/github", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-GitHub-Event": event,
      "X-Hub-Signature-256": sig,
    },
    body: raw,
  });
}

function webhookCtx(request: Request, envOverride: Partial<Env> = {}): Context {
  return {
    request,
    env: {...config, ...envOverride},
    params: {},
    url: new URL(request.url),
    now,
    clientIp: "192.0.2.1",
  };
}

test("github webhook rejects invalid signature and ignores regular issues and non-command comments without dispatching", async () => {
  const badRes = await handleRequest(
    await signedRequest("issue_comment", {action: "created"}, "wrong-secret"),
    config,
    {clientIp: "192.0.2.1", now},
  );
  expect(badRes.status).toBe(401);

  const calls: Array<{url: string; body: unknown}> = [];
  const fetchMock: FetchLike = async (input, init) => {
    calls.push({url: String(input), body: init?.body ? JSON.parse(String(init.body)) : null});
    return new Response(null, {status: 204});
  };

  // Issue #103 (no pull_request object) must be ignored even if comment text says /pr-test.
  const issueRes = await handleGitHubWebhook(
    webhookCtx(await signedRequest("issue_comment", {
      action: "created",
      repository: {full_name: "depeng1994/lite-actions"},
      issue: {number: 103, state: "open"},
      comment: {id: 1001, body: "/pr-test", user: {login: "hit-wdy"}},
    })),
    fetchMock,
  );
  expect(issueRes).toMatchObject({ok: true, ignored: true, reason: "not_pull_request"});

  // Regular PR discussion comment must be ignored without creating a skipped Actions run.
  const normalPrRes = await handleGitHubWebhook(
    webhookCtx(await signedRequest("issue_comment", {
      action: "created",
      repository: {full_name: "depeng1994/lite-actions"},
      issue: {number: 126, state: "open", pull_request: {url: "https://api.github.com/repos/depeng1994/lite-actions/pulls/126"}},
      comment: {id: 1002, body: "LGTM, nice change!", user: {login: "depeng1994"}},
    })),
    fetchMock,
  );
  expect(normalPrRes).toMatchObject({ok: true, ignored: true, reason: "not_command"});

  // pull_request_review events are ignored cleanly.
  const reviewRes = await handleGitHubWebhook(
    webhookCtx(await signedRequest("pull_request_review", {action: "submitted"})),
    fetchMock,
  );
  expect(reviewRes).toMatchObject({ok: true, ignored: true, reason: "unsupported_event"});

  expect(calls).toHaveLength(0);
});

test("github webhook dispatches lite_actions_pr_smoke.yml for valid /pr-test PR comments and rejects invalid commands cleanly", async () => {
  const calls: Array<{url: string; body: Record<string, unknown>}> = [];
  const fetchMock: FetchLike = async (input, init) => {
    calls.push({url: String(input), body: init?.body ? JSON.parse(String(init.body)) : {}});
    return new Response(null, {status: 204});
  };

  const dispatched = await handleGitHubWebhook(
    webhookCtx(await signedRequest("issue_comment", {
      action: "created",
      repository: {full_name: "depeng1994/lite-actions"},
      issue: {number: 126, state: "open", pull_request: {url: "https://api.github.com/repos/depeng1994/lite-actions/pulls/126"}},
      comment: {id: 778899, body: "/pr-test blue\r\n", user: {login: "hit-wdy"}},
    })),
    fetchMock,
  );
  expect(dispatched).toMatchObject({
    ok: true,
    dispatched: true,
    pr_number: 126,
    profile: "blue-only",
    comment_id: 778899,
    trigger_actor: "hit-wdy",
  });
  expect(calls).toHaveLength(1);
  expect(calls[0].url).toBe(
    "https://api.github.com/repos/depeng1994/lite-actions/actions/workflows/lite_actions_pr_smoke.yml/dispatches",
  );
  expect(calls[0].body).toEqual({
    ref: "main",
    inputs: {
      pr_number: "126",
      profile: "blue-only",
      comment_id: "778899",
      trigger_actor: "hit-wdy",
    },
  });

  // Unsupported /pr-test subcommand posts confused reaction + explanation without creating a failed Actions run.
  calls.length = 0;
  const rejected = await handleGitHubWebhook(
    webhookCtx(await signedRequest("issue_comment", {
      action: "created",
      repository: {full_name: "depeng1994/lite-actions"},
      issue: {number: 126, state: "open", pull_request: {url: "https://api.github.com/repos/depeng1994/lite-actions/pulls/126"}},
      comment: {id: 778900, body: "/pr-test invalid-mode", user: {login: "hit-wdy"}},
    })),
    fetchMock,
  );
  expect(rejected).toMatchObject({ok: true, rejected: true, reason: "unsupported_command"});
  expect(calls.some(c => c.url.endsWith("/issues/comments/778900/reactions") && c.body.content === "confused")).toBe(true);
  expect(calls.some(c => c.url.endsWith("/issues/126/comments") && String(c.body.body).includes("Unable to start `/pr-test`:"))).toBe(true);
  expect(calls.some(c => c.url.includes("/dispatches"))).toBe(false);
});
