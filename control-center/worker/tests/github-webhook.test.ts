import {afterEach, beforeAll, expect, test, vi} from "vitest";
import {handleRequest} from "../src/app";
import type {Env} from "../src/router";
import {hmac} from "../src/utils/crypto";
import {bindings, db, migrate} from "./db";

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

afterEach(() => {
  vi.restoreAllMocks();
});

async function sendWebhook(
  event: string,
  payload: unknown,
  opts: {secret?: string; rawBody?: string | null; env?: Partial<Env>} = {},
): Promise<Response> {
  const secret = opts.secret ?? webhookSecret;
  const raw = opts.rawBody === undefined ? JSON.stringify(payload) : opts.rawBody;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-GitHub-Event": event,
  };
  if (secret !== "") {
    headers["X-Hub-Signature-256"] = "sha256=" + await hmac(secret, raw ?? "");
  }
  return handleRequest(
    new Request("https://example.test/api/v1/webhooks/github", {
      method: "POST",
      headers,
      body: raw,
    }),
    {...config, ...opts.env},
    {clientIp: "192.0.2.1", now},
  );
}

test("github webhook rejects invalid/missing signatures and ignores non-PR or non-command events end-to-end", async () => {
  const fetchSpy = vi.spyOn(globalThis, "fetch");

  // Unauthenticated empty body must fail with 401 INVALID_SIGNATURE, never 400 INVALID_JSON.
  const emptyUnauth = await sendWebhook("issue_comment", null, {secret: "", rawBody: null});
  expect(emptyUnauth.status).toBe(401);
  expect((await emptyUnauth.json() as {code: string}).code).toBe("INVALID_SIGNATURE");

  const badSig = await sendWebhook("issue_comment", {action: "created"}, {secret: "wrong-secret"});
  expect(badSig.status).toBe(401);

  // Regular Issue #103 (no pull_request object) must return 200 ignored with zero GitHub dispatches.
  const issueRes = await sendWebhook("issue_comment", {
    action: "created",
    repository: {full_name: "depeng1994/lite-actions"},
    issue: {number: 103, state: "open"},
    comment: {id: 1001, body: "/pr-test", user: {login: "hit-wdy"}},
  });
  expect(issueRes.status).toBe(200);
  expect(await issueRes.json()).toMatchObject({ok: true, ignored: true, reason: "not_pull_request"});

  // Normal PR comment and pull_request_review must be ignored without dispatching.
  const normalPr = await sendWebhook("issue_comment", {
    action: "created",
    repository: {full_name: "depeng1994/lite-actions"},
    issue: {number: 126, state: "open", pull_request: {url: "https://api.github.com/repos/depeng1994/lite-actions/pulls/126"}},
    comment: {id: 1002, body: "LGTM, nice change!", user: {login: "depeng1994"}},
  });
  expect(normalPr.status).toBe(200);
  expect(await normalPr.json()).toMatchObject({ok: true, ignored: true, reason: "not_command"});

  const reviewRes = await sendWebhook("pull_request_review", {action: "submitted"});
  expect(reviewRes.status).toBe(200);
  expect(await reviewRes.json()).toMatchObject({ok: true, ignored: true, reason: "unsupported_event"});

  // Missing comment metadata must be ignored rather than dispatching empty trigger_actor.
  const missingMeta = await sendWebhook("issue_comment", {
    action: "created",
    repository: {full_name: "depeng1994/lite-actions"},
    issue: {number: 126, state: "open", pull_request: {}},
    comment: {id: 1003, body: "/pr-test", user: {}},
  });
  expect(missingMeta.status).toBe(200);
  expect(await missingMeta.json()).toMatchObject({ok: true, ignored: true, reason: "invalid_comment_metadata"});

  expect(fetchSpy).not.toHaveBeenCalled();
});

test("github webhook dispatches workflow (even when write quota is exhausted) and rejects bad subcommands cleanly", async () => {
  const calls: Array<{url: string; body: Record<string, unknown>}> = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    calls.push({url: String(input), body: init?.body ? JSON.parse(String(init.body)) : {}});
    return new Response(null, {status: 204});
  });

  // Mark SQLite write quota exhausted for today; webhook reads no DB and must still dispatch 202.
  const today = String(Math.floor(now / 86400));
  await db.prepare(
    "INSERT OR REPLACE INTO system_meta(meta_key, meta_value, updated_at) VALUES('quota_exhausted_day', ?, ?)",
  ).bind(today, now).run();
  try {
    const dispatched = await sendWebhook("issue_comment", {
      action: "created",
      repository: {full_name: "depeng1994/lite-actions"},
      issue: {number: 126, state: "open", pull_request: {url: "https://api.github.com/repos/depeng1994/lite-actions/pulls/126"}},
      comment: {id: 778899, body: "/pr-test blue\r\n", user: {login: "hit-wdy"}},
    });
    expect(dispatched.status).toBe(202);
    expect(await dispatched.json()).toMatchObject({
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
  } finally {
    await db.prepare("DELETE FROM system_meta WHERE meta_key='quota_exhausted_day'").run();
  }

  // Unsupported /pr-test subcommand posts confused reaction + explanation concurrently without dispatching.
  calls.length = 0;
  const rejected = await sendWebhook("issue_comment", {
    action: "created",
    repository: {full_name: "depeng1994/lite-actions"},
    issue: {number: 126, state: "open", pull_request: {}},
    comment: {id: 778900, body: "/pr-test invalid-mode", user: {login: "hit-wdy"}},
  });
  expect(rejected.status).toBe(200);
  expect(await rejected.json()).toMatchObject({ok: true, rejected: true, reason: "unsupported_command"});
  expect(calls.some(c => c.url.endsWith("/issues/comments/778900/reactions") && c.body.content === "confused")).toBe(true);
  expect(calls.some(c => c.url.endsWith("/issues/126/comments") && String(c.body.body).includes("Unable to start `/pr-test`:"))).toBe(true);
  expect(calls.some(c => c.url.includes("/dispatches"))).toBe(false);

  // Network/timeout failure on GitHub dispatch maps cleanly to 502 PLATFORM_UNREACHABLE.
  vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("network down"));
  const unreachable = await sendWebhook("issue_comment", {
    action: "created",
    repository: {full_name: "depeng1994/lite-actions"},
    issue: {number: 126, state: "open", pull_request: {}},
    comment: {id: 778901, body: "/pr-test", user: {login: "depeng1994"}},
  });
  expect(unreachable.status).toBe(502);
  expect((await unreachable.json() as {code: string}).code).toBe("PLATFORM_UNREACHABLE");
});
