import {type Context, type Env, HttpError} from "../router";
import {hmac, safeHashEqual} from "../utils/crypto";
import {REPO} from "../utils/validate";
import {resolveGitHubAuth, type FetchLike} from "./prGate";

const GH = "https://api.github.com";
const DEFAULT_WEBHOOK_REPOS = "depeng1994/lite-actions";
const DEFAULT_WORKFLOW = "lite_actions_pr_smoke.yml";
const MAX_WEBHOOK_BYTES = 1024 * 1024;

export type SmokeProfile = "full" | "blue-only" | "cpu-only";

export interface ParsedPrTestCommand {
  isCommand: boolean;
  profile?: SmokeProfile;
}

export function parsePrTestCommand(rawBody: string): ParsedPrTestCommand {
  const trimmed = rawBody.replace(/\r/g, "").trim();
  if (!/^\/pr-test(?:\s|$)/.test(trimmed)) return {isCommand: false};
  const normalized = trimmed.replace(/\s+/g, " ");
  if (normalized === "/pr-test" || normalized === "/pr-test full") {
    return {isCommand: true, profile: "full"};
  }
  if (normalized === "/pr-test blue" || normalized === "/pr-test blue-only") {
    return {isCommand: true, profile: "blue-only"};
  }
  if (normalized === "/pr-test cpu-only") {
    return {isCommand: true, profile: "cpu-only"};
  }
  return {isCommand: true};
}

function allowedRepos(env: Env): Set<string> {
  return new Set(
    (env.GITHUB_WEBHOOK_REPOS ?? DEFAULT_WEBHOOK_REPOS)
      .split(",")
      .map(s => s.trim().toLowerCase())
      .filter(Boolean),
  );
}

async function readRawBytes(request: Request, maxBytes = MAX_WEBHOOK_BYTES): Promise<Uint8Array> {
  const reader = request.body?.getReader();
  if (!reader) throw new HttpError(400, "INVALID_JSON");
  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const {value, done} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > maxBytes) {
      await reader.cancel();
      throw new HttpError(413, "BODY_TOO_LARGE");
    }
    chunks.push(value);
  }
  const combined = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return combined;
}

export async function verifyGitHubSignature(
  secret: string,
  rawBody: Uint8Array,
  signatureHeader: string | null,
): Promise<boolean> {
  const match = signatureHeader?.match(/^sha256=([0-9a-f]{64})$/i);
  if (!match) return false;
  const expected = await hmac(secret, rawBody);
  return safeHashEqual(expected, match[1].toLowerCase());
}

async function postRejectionFeedback(
  fetchFn: FetchLike,
  headers: HeadersInit,
  repo: string,
  prNumber: number,
  commentId: number | null,
  reason: string,
): Promise<void> {
  const jsonHeaders = {...headers, "Content-Type": "application/json"};
  if (commentId !== null) {
    await fetchFn(`${GH}/repos/${repo}/issues/comments/${commentId}/reactions`, {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({content: "confused"}),
      signal: AbortSignal.timeout(8000),
    }).catch(() => undefined);
  }
  await fetchFn(`${GH}/repos/${repo}/issues/${prNumber}/comments`, {
    method: "POST",
    headers: jsonHeaders,
    body: JSON.stringify({body: `Unable to start \`/pr-test\`: ${reason}`}),
    signal: AbortSignal.timeout(8000),
  }).catch(() => undefined);
}

export async function handleGitHubWebhook(
  context: Context,
  fetchFn: FetchLike = fetch,
): Promise<Record<string, unknown>> {
  const secret = context.env.GITHUB_WEBHOOK_SECRET?.trim();
  if (!secret) throw new HttpError(503, "WEBHOOK_NOT_CONFIGURED");

  const rawBody = await readRawBytes(context.request);
  const sigHeader = context.request.headers.get("X-Hub-Signature-256");
  if (!(await verifyGitHubSignature(secret, rawBody, sigHeader))) {
    throw new HttpError(401, "INVALID_SIGNATURE");
  }

  let payload: Record<string, unknown>;
  try {
    const parsed = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(rawBody));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new HttpError(400, "INVALID_JSON");
    }
    payload = parsed as Record<string, unknown>;
  } catch (error) {
    if (error instanceof HttpError) throw error;
    throw new HttpError(400, "INVALID_JSON");
  }

  const event = (context.request.headers.get("X-GitHub-Event") ?? "").trim().toLowerCase();
  if (event === "ping") return {ok: true, event: "ping"};
  if (event !== "issue_comment") {
    return {ok: true, ignored: true, reason: "unsupported_event"};
  }
  if (payload.action !== "created") {
    return {ok: true, ignored: true, reason: "ignored_action"};
  }

  const issue = payload.issue && typeof payload.issue === "object" && !Array.isArray(payload.issue)
    ? (payload.issue as Record<string, unknown>)
    : null;
  if (!issue || !issue.pull_request) {
    return {ok: true, ignored: true, reason: "not_pull_request"};
  }

  const repository = payload.repository && typeof payload.repository === "object" && !Array.isArray(payload.repository)
    ? (payload.repository as Record<string, unknown>)
    : null;
  const repo = typeof repository?.full_name === "string" ? repository.full_name.trim() : "";
  if (!REPO.test(repo) || !allowedRepos(context.env).has(repo.toLowerCase())) {
    return {ok: true, ignored: true, reason: "repo_not_allowed"};
  }

  const comment = payload.comment && typeof payload.comment === "object" && !Array.isArray(payload.comment)
    ? (payload.comment as Record<string, unknown>)
    : null;
  const commentBody = typeof comment?.body === "string" ? comment.body : "";
  const parsedCmd = parsePrTestCommand(commentBody);
  if (!parsedCmd.isCommand) {
    return {ok: true, ignored: true, reason: "not_command"};
  }

  const prNumber = typeof issue.number === "number" && Number.isSafeInteger(issue.number) && issue.number > 0
    ? issue.number
    : null;
  if (prNumber === null) {
    return {ok: true, ignored: true, reason: "invalid_pr_number"};
  }

  const commentId = typeof comment?.id === "number" && Number.isSafeInteger(comment.id) && comment.id > 0
    ? comment.id
    : null;
  const commentUser = comment?.user && typeof comment.user === "object" && !Array.isArray(comment.user)
    ? (comment.user as Record<string, unknown>)
    : null;
  const triggerActor = typeof commentUser?.login === "string" ? commentUser.login.trim() : "";

  const auth = await resolveGitHubAuth(context.env, repo, context.now, fetchFn);
  if (!auth) throw new HttpError(503, "GITHUB_AUTH_NOT_CONFIGURED");

  if (!parsedCmd.profile) {
    await postRejectionFeedback(
      fetchFn,
      auth.headers,
      repo,
      prNumber,
      commentId,
      "Unsupported /pr-test command; expected '/pr-test', '/pr-test full', '/pr-test blue', '/pr-test blue-only', or '/pr-test cpu-only'",
    );
    return {ok: true, rejected: true, reason: "unsupported_command"};
  }

  const prState = typeof issue.state === "string" ? issue.state.trim().toLowerCase() : "unknown";
  if (prState !== "open") {
    await postRejectionFeedback(
      fetchFn,
      auth.headers,
      repo,
      prNumber,
      commentId,
      `PR #${prNumber} is not open (${prState})`,
    );
    return {ok: true, rejected: true, reason: "pr_not_open"};
  }

  const workflow = (context.env.GITHUB_PR_SMOKE_WORKFLOW ?? DEFAULT_WORKFLOW).trim() || DEFAULT_WORKFLOW;
  const resp = await fetchFn(
    `${GH}/repos/${repo}/actions/workflows/${encodeURIComponent(workflow)}/dispatches`,
    {
      method: "POST",
      headers: {...auth.headers, "Content-Type": "application/json"},
      body: JSON.stringify({
        ref: "main",
        inputs: {
          pr_number: String(prNumber),
          profile: parsedCmd.profile,
          comment_id: commentId !== null ? String(commentId) : "",
          trigger_actor: triggerActor,
        },
      }),
      signal: AbortSignal.timeout(8000),
    },
  );
  if (!resp.ok) {
    throw new HttpError(502, "PLATFORM_HTTP_ERROR", `GitHub dispatch HTTP ${resp.status}`);
  }

  return {
    ok: true,
    dispatched: true,
    repo,
    workflow,
    pr_number: prNumber,
    profile: parsedCmd.profile,
    comment_id: commentId,
    trigger_actor: triggerActor || null,
  };
}
