import {type Context, HttpError, readBodyBytes} from "../router";
import {hmac, safeHashEqual} from "../utils/crypto";
import {REPO} from "../utils/validate";
import {resolveGitHubAuth, type FetchLike} from "./prGate";

const GH = "https://api.github.com";
const PR_SMOKE_WORKFLOW = "lite_actions_pr_smoke.yml";
const MAX_WEBHOOK_BYTES = 1024 * 1024;
const PROFILES: Record<string, string> = {
  "/pr-test": "full",
  "/pr-test full": "full",
  "/pr-test blue": "blue-only",
  "/pr-test blue-only": "blue-only",
  "/pr-test cpu-only": "cpu-only",
};

const asObj = (v: unknown): Record<string, unknown> | null =>
  v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;

const posInt = (v: unknown): number | null =>
  typeof v === "number" && Number.isSafeInteger(v) && v > 0 ? v : null;

async function postRejectionFeedback(
  fetchFn: FetchLike,
  headers: HeadersInit,
  repo: string,
  prNumber: number,
  commentId: number,
  reason: string,
): Promise<void> {
  const jsonHeaders = {...headers, "Content-Type": "application/json"};
  await Promise.all([
    fetchFn(`${GH}/repos/${repo}/issues/comments/${commentId}/reactions`, {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({content: "confused"}),
      signal: AbortSignal.timeout(8000),
    }).catch(() => undefined),
    fetchFn(`${GH}/repos/${repo}/issues/${prNumber}/comments`, {
      method: "POST",
      headers: jsonHeaders,
      body: JSON.stringify({body: `Unable to start \`/pr-test\`: ${reason}`}),
      signal: AbortSignal.timeout(8000),
    }).catch(() => undefined),
  ]);
}

export async function handleGitHubWebhook(
  context: Context,
  fetchFn: FetchLike = fetch,
): Promise<Record<string, unknown>> {
  const secret = context.env.GITHUB_WEBHOOK_SECRET?.trim();
  if (!secret) throw new HttpError(503, "WEBHOOK_NOT_CONFIGURED");

  const sigMatch = context.request.headers.get("X-Hub-Signature-256")?.match(/^sha256=([0-9a-f]{64})$/i);
  if (!sigMatch) throw new HttpError(401, "INVALID_SIGNATURE");

  const rawBody = await readBodyBytes(context.request, MAX_WEBHOOK_BYTES);
  if (!safeHashEqual(await hmac(secret, rawBody), sigMatch[1].toLowerCase())) {
    throw new HttpError(401, "INVALID_SIGNATURE");
  }

  let payload: Record<string, unknown> | null;
  try {
    payload = asObj(JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(rawBody)));
  } catch {
    throw new HttpError(400, "INVALID_JSON");
  }
  if (!payload) throw new HttpError(400, "INVALID_JSON");

  const event = (context.request.headers.get("X-GitHub-Event") ?? "").trim().toLowerCase();
  if (event === "ping") return {ok: true, event: "ping"};
  if (event !== "issue_comment") return {ok: true, ignored: true, reason: "unsupported_event"};
  if (payload.action !== "created") return {ok: true, ignored: true, reason: "ignored_action"};

  const issue = asObj(payload.issue);
  if (!issue?.pull_request) return {ok: true, ignored: true, reason: "not_pull_request"};

  const repo = typeof asObj(payload.repository)?.full_name === "string"
    ? String(asObj(payload.repository)!.full_name).trim()
    : "";
  if (!REPO.test(repo)) return {ok: true, ignored: true, reason: "invalid_repo"};

  const comment = asObj(payload.comment);
  const trimmed = (typeof comment?.body === "string" ? comment.body : "").replace(/\r/g, "").trim();
  if (!/^\/pr-test(?:\s|$)/.test(trimmed)) return {ok: true, ignored: true, reason: "not_command"};

  const prNumber = posInt(issue.number);
  const commentId = posInt(comment?.id);
  const triggerActor = typeof asObj(comment?.user)?.login === "string"
    ? String(asObj(comment?.user)!.login).trim()
    : "";
  if (prNumber === null || commentId === null || !triggerActor) {
    return {ok: true, ignored: true, reason: "invalid_comment_metadata"};
  }

  const auth = await resolveGitHubAuth(context.env, repo, context.now, fetchFn);
  if (!auth) throw new HttpError(503, "GITHUB_AUTH_NOT_CONFIGURED");

  const profile = PROFILES[trimmed.replace(/\s+/g, " ")];
  if (!profile) {
    await postRejectionFeedback(
      fetchFn, auth.headers, repo, prNumber, commentId,
      "Unsupported /pr-test command; expected '/pr-test', '/pr-test full', '/pr-test blue', '/pr-test blue-only', or '/pr-test cpu-only'",
    );
    return {ok: true, rejected: true, reason: "unsupported_command"};
  }

  const prState = typeof issue.state === "string" ? issue.state.trim().toLowerCase() : "unknown";
  if (prState !== "open") {
    await postRejectionFeedback(fetchFn, auth.headers, repo, prNumber, commentId, `PR #${prNumber} is not open (${prState})`);
    return {ok: true, rejected: true, reason: "pr_not_open"};
  }

  let resp: Response;
  try {
    resp = await fetchFn(
      `${GH}/repos/${repo}/actions/workflows/${PR_SMOKE_WORKFLOW}/dispatches`,
      {
        method: "POST",
        headers: {...auth.headers, "Content-Type": "application/json"},
        body: JSON.stringify({
          ref: "main",
          inputs: {
            pr_number: String(prNumber),
            profile,
            comment_id: String(commentId),
            trigger_actor: triggerActor,
          },
        }),
        signal: AbortSignal.timeout(8000),
      },
    );
  } catch {
    throw new HttpError(502, "PLATFORM_UNREACHABLE");
  }
  if (!resp.ok) throw new HttpError(502, "PLATFORM_HTTP_ERROR", `GitHub dispatch HTTP ${resp.status}`);

  return {
    ok: true,
    dispatched: true,
    repo,
    workflow: PR_SMOKE_WORKFLOW,
    pr_number: prNumber,
    profile,
    comment_id: commentId,
    trigger_actor: triggerActor,
  };
}
