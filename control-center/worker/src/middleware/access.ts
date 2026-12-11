import {type Context, HttpError} from "../router";
import {pepper, principal} from "../services/auth";
import {hmac, safeHashEqual} from "../utils/crypto";
import {CLI_USER_ID, isTestWorkerId, string} from "../utils/validate";

const ALLOWED_TEST_PATHS = new Set(["/api/v1/worker/events", "/api/v1/worker/snapshots"]);

async function verifyBearer<T extends string>(
  context: Context,
  candidates: Record<T, string | undefined>,
  maxLen = 128,
): Promise<{present: boolean; matched: T[]}> {
  const header = context.request.headers.get("Authorization");
  if (!header) return {present: false, matched: []};
  const credential = header.match(new RegExp(`^Bearer ([!-~]{16,${maxLen}})$`))?.[1];
  if (!credential) return {present: true, matched: []};
  const hash = await hmac(pepper(context), credential);
  const matched = (Object.entries(candidates) as [T, string | undefined][])
    .filter(([, expected]) => safeHashEqual(hash, expected))
    .map(([name]) => name);
  return {present: true, matched};
}

export async function authorize(context: Context): Promise<void> {
  const path = context.url.pathname;
  if (path.startsWith("/api/v1/admin/")) {
    const actor = await principal(context);
    if (!actor) throw new HttpError(401, "ADMIN_REQUIRED");
    if (/^\/api\/v1\/admin\/users(?:\/|$)/.test(path) && actor.role !== "super") {
      throw new HttpError(403, "SUPER_REQUIRED");
    }
    context.principal = actor;
  }
  if (path.startsWith("/api/v1/worker/")) {
    const {matched} = await verifyBearer(context, {
      blue: context.env.WORKER_BLUE_KEY_HASH,
      yellow: context.env.WORKER_YELLOW_KEY_HASH,
    }, 64);
    if (matched.length !== 1) throw new HttpError(401, "WORKER_REQUIRED");
    context.workerId = matched[0];
    const declaredWorker = context.request.headers.get("X-Lite-Worker-Id") ?? context.url.searchParams.get("w");
    if (isTestWorkerId(declaredWorker) && !ALLOWED_TEST_PATHS.has(path)) {
      throw new HttpError(403, "TEST_WORKER_FORBIDDEN");
    }
  }
  if (path.startsWith("/api/v1/host/")) {
    const {matched} = await verifyBearer(context, {host: context.env.HOST_REPORTER_KEY_HASH});
    if (!matched.length) throw new HttpError(401, "HOST_AUTH_REQUIRED");
    context.hostAuthorized = true;
  }
  if (path.startsWith("/api/v1/pr-gate/")) {
    const {present, matched} = await verifyBearer(context, {gate: context.env.GATE_COORD_KEY_HASH});
    if (present) {
      if (!matched.length) throw new HttpError(401, "GATE_AUTH_REQUIRED");
      context.gateAuthorized = true;
      return;
    }
    const actor = await principal(context);
    if (!actor) throw new HttpError(401, "GATE_AUTH_REQUIRED");
    context.principal = actor;
    context.gateAuthorized = true;
  }
  if (path === "/api/v1/tasks" || path.startsWith("/api/v1/tasks/")) {
    const {present, matched} = await verifyBearer(context, {
      node: context.env.NODE_AGENT_KEY_HASH,
      host: context.env.HOST_REPORTER_KEY_HASH,
      blue: context.env.WORKER_BLUE_KEY_HASH,
      yellow: context.env.WORKER_YELLOW_KEY_HASH,
    });
    if (present) {
      const workers = matched.filter((key): key is "blue" | "yellow" => key === "blue" || key === "yellow");
      const isHost = matched.includes("node") || matched.includes("host");
      if (!isHost && workers.length !== 1) throw new HttpError(401, "TASK_AUTH_REQUIRED");
      if (isHost) context.hostAuthorized = true;
      if (workers.length === 1) context.workerId = workers[0];
      const headerUser = context.request.headers.get("X-Lite-User-Id");
      if (headerUser !== null) {
        context.taskUserId = string(headerUser.trim(), "user_id", 64, CLI_USER_ID);
      }
      context.taskAuthorized = true;
      return;
    }
    const actor = await principal(context);
    if (!actor) throw new HttpError(401, "TASK_AUTH_REQUIRED");
    context.principal = actor;
    context.taskAuthorized = true;
  }
}
