import {type Context, HttpError} from "../router";
import type {SqlStore} from "../storage/sqlStore";
import type {CliTaskStatus, CliTaskView, WorkerId} from "../types/api";
import {auditStatement} from "./audit";
import {
  array, CLI_GIT_REF, CLI_IMAGE_REF, CLI_TASK_ID, CLI_TASK_STATUSES, CLI_USER_ID, CLI_VERSION_ID,
  GIT_COMMIT, IMAGE_DIGEST, integer, invalid, member, nullableInt, nullableString, object, POOL,
  REPO, string,
} from "../utils/validate";

export const MAX_RUNNING_PER_USER = 2;
export const MAX_UNFINISHED_PER_USER = 4;

const MAX_NNODES = 16;
const MAX_NGPUS_PER_NODE = 16;
const MAX_TIMEOUT_MINUTE = 240;
const REPORT_CAS_ATTEMPTS = 3;

const RUNNING_STATUSES = new Set<CliTaskStatus>(["staging", "running", "cancelling"]);
const ACTIVE_STATUSES = new Set<CliTaskStatus>(["queued", "staging", "running", "cancelling"]);
const TERMINAL_STATUSES = new Set<CliTaskStatus>(["passed", "failed", "timed_out", "cancelled"]);
const WORKER_REPORT_STATUSES = [
  "queued", "staging", "running", "passed", "failed", "timed_out", "cancelled",
] as const;

const NO_CTRL = /^[^\x00-\x1f\x7f]+$/;
const STAGE_KEY = /^[A-Za-z0-9_.-]{1,64}$/;
const RANK_KEY = /^[A-Za-z0-9_.:-]{1,64}$/;

const BEIJING_PARTS = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

export interface CliTaskRow {
  task_id: string;
  version_id: string;
  user_id: string;
  task_name: string;
  pool: string;
  status: CliTaskStatus;
  nnodes: number;
  ngpus_per_node: number;
  timeout_minute: number;
  image_ref: string;
  image_digest: string;
  gitea_repo: string;
  git_ref: string;
  git_commit: string;
  commands_json: string;
  env_json: string;
  allocated_nodes_json: string;
  exit_codes_json: string;
  result_dir: string | null;
  stage_timings_json: string;
  queue_priority: number;
  created_at: number;
  updated_at: number;
  started_at: number | null;
  finished_at: number | null;
}

const CANONICAL_ORDER_SQL = `
  ORDER BY
    CASE
      WHEN status IN ('running', 'staging', 'cancelling') THEN 0
      WHEN status = 'queued' THEN 1
      ELSE 2
    END ASC,
    CASE WHEN status IN ('running', 'staging', 'cancelling') THEN COALESCE(started_at, created_at) END ASC,
    CASE WHEN status = 'queued' THEN queue_priority END ASC,
    CASE WHEN status = 'queued' THEN created_at END ASC,
    CASE WHEN status NOT IN ('queued', 'staging', 'running', 'cancelling') THEN COALESCE(finished_at, updated_at) END DESC,
    created_at DESC,
    task_id ASC
`;

function safeParseJson<T>(raw: string | null | undefined, fallback: T): T {
  if (!raw) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

function beijingTimestamp(epochSec: number): string {
  const parts = Object.fromEntries(
    BEIJING_PARTS.formatToParts(new Date(epochSec * 1000)).map(({type, value}) => [type, value]),
  );
  return `${parts.year}${parts.month}${parts.day}-${parts.hour}${parts.minute}${parts.second}`;
}

async function generateTaskId(db: SqlStore, userId: string, now: number): Promise<string> {
  const base = `${beijingTimestamp(now)}-${userId}`;
  const existing = await db.prepare("SELECT task_id FROM cli_tasks WHERE task_id=? OR task_id LIKE ?")
    .bind(base, `${base}-%`).all<{task_id: string}>();
  const taken = new Set(existing.results.map(row => row.task_id));
  if (!taken.has(base)) return base;
  for (let suffix = 2; suffix <= 99; suffix += 1) {
    const candidate = `${base}-${suffix}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `${base}-${crypto.randomUUID().slice(0, 8)}`;
}

function resolveBearerUserId(context: Context, input: Record<string, unknown>, required = true): string | null {
  const headerUser = context.taskUserId;
  let bodyUser: string | undefined;
  if (input.user_id !== undefined && input.user_id !== null) {
    bodyUser = string(String(input.user_id).trim(), "user_id", 64, CLI_USER_ID);
  }
  if (headerUser && bodyUser && headerUser !== bodyUser) {
    throw new HttpError(403, "USER_MISMATCH", "Header X-Lite-User-Id does not match user_id");
  }
  const resolved = headerUser ?? bodyUser ?? null;
  if (required && !resolved) invalid("user_id");
  return resolved;
}

function parseCommands(input: Record<string, unknown>, nnodes: number): string {
  let raw: unknown = input.commands;
  if (raw === undefined && typeof input.commands_json === "string") {
    try {
      raw = JSON.parse(input.commands_json);
    } catch {
      invalid("commands_json");
    }
  }
  const map = object(raw, "commands");
  const entries = Object.entries(map);
  if (entries.length !== nnodes) invalid("commands");
  const normalized: Record<string, string> = {};
  for (let rank = 0; rank < nnodes; rank += 1) {
    const key = String(rank);
    if (!Object.hasOwn(map, key)) invalid("commands");
    const cmd = string(map[key], "command", 4096);
    if (!cmd.trim()) invalid("command");
    normalized[key] = cmd;
  }
  return JSON.stringify(normalized);
}

function validateEnvObject(raw: unknown, depth = 0): Record<string, unknown> {
  const obj = object(raw, "env");
  const entries = Object.entries(obj);
  if (entries.length > 256) invalid("env");
  const result: Record<string, unknown> = {};
  for (const [key, value] of entries) {
    string(key, "env key", 128, NO_CTRL);
    if (typeof value === "string") {
      string(value, "env value", 4096);
      result[key] = value;
    } else if (depth < 2 && value && typeof value === "object" && !Array.isArray(value)) {
      result[key] = validateEnvObject(value, depth + 1);
    } else {
      invalid("env");
    }
  }
  return result;
}

function parseEnv(input: Record<string, unknown>): string {
  let raw: unknown = input.env;
  if (raw === undefined && typeof input.env_json === "string") {
    try {
      raw = JSON.parse(input.env_json);
    } catch {
      invalid("env_json");
    }
  }
  let normalized: Record<string, unknown> = raw === undefined || raw === null ? {} : validateEnvObject(raw);
  if (input.node_env !== undefined && input.node_env !== null) {
    const nodesEnv = validateEnvObject(input.node_env, 1);
    if (Object.hasOwn(normalized, "global") || Object.hasOwn(normalized, "nodes")) {
      normalized = {...normalized, nodes: nodesEnv};
    } else {
      normalized = {global: normalized, nodes: nodesEnv};
    }
  }
  const serialized = JSON.stringify(normalized);
  if (new TextEncoder().encode(serialized).length > 32 * 1024) invalid("env");
  return serialized;
}

function parseStageTimings(raw: unknown): Record<string, number> {
  if (raw === undefined || raw === null) return {};
  const obj = object(raw, "stage_timings");
  const entries = Object.entries(obj);
  if (entries.length > 64) invalid("stage_timings");
  const result: Record<string, number> = {};
  for (const [key, value] of entries) {
    string(key, "stage_timings key", 64, STAGE_KEY);
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) invalid("stage_timings");
    result[key] = Number(value.toFixed(4));
  }
  return result;
}

function parseAllocatedNodes(raw: unknown): unknown[] {
  const items = array(raw, "allocated_nodes", 256);
  return items.map(item => {
    if (typeof item === "string") {
      return string(item, "allocated_node", 128, NO_CTRL);
    }
    const entry = object(item, "allocated_node");
    const serialized = JSON.stringify(entry);
    if (new TextEncoder().encode(serialized).length > 1024) invalid("allocated_nodes");
    return entry;
  });
}

function parseExitCodes(raw: unknown): Record<string, number> {
  const obj = object(raw, "exit_codes");
  const entries = Object.entries(obj);
  if (entries.length > 256) invalid("exit_codes");
  const result: Record<string, number> = {};
  for (const [key, value] of entries) {
    string(key, "exit_codes key", 64, RANK_KEY);
    result[key] = integer(value, "exit_code", -255, 65535);
  }
  return result;
}

function parseStatusFilter(raw: string | null): CliTaskStatus[] | null {
  if (!raw) return null;
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed || trimmed === "all") return null;
  if (trimmed === "active") return ["queued", "staging", "running", "cancelling"];
  if (trimmed === "finished") return ["passed", "failed", "timed_out", "cancelled"];
  const allowed = new Set<string>(CLI_TASK_STATUSES);
  const parts = trimmed.split(",").map(item => item.trim()).filter(Boolean);
  if (!parts.length) throw new HttpError(400, "INVALID_STATUS");
  const out: CliTaskStatus[] = [];
  for (const part of parts) {
    if (!allowed.has(part)) throw new HttpError(400, "INVALID_STATUS");
    out.push(part as CliTaskStatus);
  }
  return [...new Set(out)];
}

async function loadQueuePositions(db: SqlStore, pool?: string | null): Promise<Map<string, number>> {
  const stmt = pool
    ? db.prepare("SELECT task_id, pool FROM cli_tasks WHERE status='queued' AND pool=? ORDER BY queue_priority ASC, created_at ASC, task_id ASC").bind(pool)
    : db.prepare("SELECT task_id, pool FROM cli_tasks WHERE status='queued' ORDER BY pool ASC, queue_priority ASC, created_at ASC, task_id ASC");
  const {results} = await stmt.all<{task_id: string; pool: string}>();
  const posByTask = new Map<string, number>();
  const counterByPool = new Map<string, number>();
  for (const row of results) {
    const next = (counterByPool.get(row.pool) ?? 0) + 1;
    counterByPool.set(row.pool, next);
    posByTask.set(row.task_id, next);
  }
  return posByTask;
}

async function loadUserRunningCounts(db: SqlStore): Promise<Map<string, number>> {
  const {results} = await db.prepare(`
    SELECT user_id, COUNT(*) AS count
    FROM cli_tasks
    WHERE status IN ('staging', 'running', 'cancelling')
    GROUP BY user_id
  `).all<{user_id: string; count: number}>();
  return new Map(results.map(row => [row.user_id, Number(row.count)]));
}

async function loadPoolOwners(db: SqlStore): Promise<Map<string, WorkerId>> {
  const row = await db.prepare("SELECT config_json FROM pools_configs ORDER BY revision DESC LIMIT 1")
    .first<{config_json: string}>();
  const owners = new Map<string, WorkerId>();
  if (!row?.config_json) return owners;
  try {
    const pools = JSON.parse(row.config_json) as Record<string, {owner?: unknown}>;
    for (const [poolName, pool] of Object.entries(pools)) {
      if (pool && (pool.owner === "blue" || pool.owner === "yellow")) {
        owners.set(poolName, pool.owner);
      }
    }
  } catch {
    return owners;
  }
  return owners;
}

function assertWorkerPoolOwnership(context: Context, pool: string, poolOwners: Map<string, WorkerId>): void {
  if (context.workerId && poolOwners.get(pool) !== context.workerId) {
    throw new HttpError(403, "FORBIDDEN_POOL_OWNER", `Worker ${context.workerId} does not own pool ${pool}`);
  }
}

function formatTaskRow(
  row: CliTaskRow,
  queuePositions: Map<string, number>,
  userRunningCounts: Map<string, number>,
  poolOwners: Map<string, WorkerId>,
  options: {publicView?: boolean} = {},
): CliTaskView {
  const queuePos = row.status === "queued" ? (queuePositions.get(row.task_id) ?? null) : null;
  const userRunning = userRunningCounts.get(row.user_id) ?? 0;
  const view: CliTaskView = {
    task_id: row.task_id,
    version_id: row.version_id,
    user_id: row.user_id,
    task_name: row.task_name,
    pool: row.pool,
    worker: poolOwners.get(row.pool) ?? null,
    status: row.status,
    nnodes: row.nnodes,
    ngpus_per_node: row.ngpus_per_node,
    shape: `${row.nnodes}x${row.ngpus_per_node}`,
    timeout_minute: row.timeout_minute,
    image_ref: row.image_ref,
    image_digest: row.image_digest,
    gitea_repo: row.gitea_repo,
    git_ref: row.git_ref,
    git_commit: row.git_commit,
    allocated_nodes: safeParseJson<unknown[]>(row.allocated_nodes_json, []),
    exit_codes: safeParseJson<Record<string, number>>(row.exit_codes_json, {}),
    result_dir: row.result_dir ?? null,
    stage_timings: safeParseJson<Record<string, number>>(row.stage_timings_json, {}),
    queue_priority: row.queue_priority,
    queue_pos: queuePos,
    can_move_up: row.status === "queued" && queuePos !== null && queuePos > 1,
    cancel_requested: row.status === "cancelling",
    can_start: row.status === "queued" && userRunning < MAX_RUNNING_PER_USER,
    created_at: row.created_at,
    updated_at: row.updated_at,
    started_at: row.started_at ?? null,
    finished_at: row.finished_at ?? null,
  };
  if (!options.publicView) {
    view.commands = safeParseJson<Record<string, string>>(row.commands_json, {});
    view.env = safeParseJson<Record<string, unknown>>(row.env_json, {});
  }
  return view;
}

async function formatSingleTask(
  db: SqlStore,
  row: CliTaskRow,
  options: {publicView?: boolean} = {},
  preloadedPoolOwners?: Map<string, WorkerId>,
): Promise<CliTaskView> {
  const [queuePositions, userRunningCounts, poolOwners] = await Promise.all([
    loadQueuePositions(db, row.pool),
    loadUserRunningCounts(db),
    preloadedPoolOwners ? Promise.resolve(preloadedPoolOwners) : loadPoolOwners(db),
  ]);
  return formatTaskRow(row, queuePositions, userRunningCounts, poolOwners, options);
}

function userConcurrencyLimitError(userId: string): HttpError {
  return new HttpError(
    429,
    "USER_CONCURRENCY_LIMIT",
    `User ${userId} reached the limit of ${MAX_UNFINISHED_PER_USER} unfinished tasks`,
  );
}

function userRunningLimitError(userId: string): HttpError {
  return new HttpError(
    409,
    "USER_RUNNING_LIMIT",
    `User ${userId} reached the limit of ${MAX_RUNNING_PER_USER} running tasks`,
  );
}

export async function submitCliTask(context: Context, input: Record<string, unknown>) {
  if (!context.hostAuthorized && !context.workerId) {
    throw new HttpError(403, "AGENT_AUTH_REQUIRED", "Node or worker bearer credential is required to submit tasks");
  }
  const userId = resolveBearerUserId(context, input, true)!;
  const versionId = string(input.version_id, "version_id", 64, CLI_VERSION_ID);
  const taskName = string(typeof input.task_name === "string" ? input.task_name.trim() : input.task_name, "task_name", 128, NO_CTRL);
  const pool = string(input.pool, "pool", 64, POOL);
  if (!pool) invalid("pool");
  const nnodes = integer(input.nnodes ?? 1, "nnodes", 1, MAX_NNODES);
  const ngpusPerNode = integer(input.ngpus_per_node ?? 8, "ngpus_per_node", 1, MAX_NGPUS_PER_NODE);
  const timeoutMinute = integer(input.timeout_minute ?? 30, "timeout_minute", 1, MAX_TIMEOUT_MINUTE);
  const imageRef = string(input.image_ref, "image_ref", 512, CLI_IMAGE_REF);
  if (imageRef.includes("..") || imageRef.includes("//")) invalid("image_ref");
  const imageDigest = string(input.image_digest, "image_digest", 128, IMAGE_DIGEST);
  const giteaRepo = string(input.gitea_repo, "gitea_repo", 256, REPO);
  if (giteaRepo.includes("..")) invalid("gitea_repo");
  const gitRef = string(input.git_ref, "git_ref", 256, CLI_GIT_REF);
  const gitCommit = string(input.git_commit, "git_commit", 64, GIT_COMMIT);
  const commandsJson = parseCommands(input, nnodes);
  const envJson = parseEnv(input);
  const stageTimings = parseStageTimings(input.stage_timings);

  const db = context.env.DB;
  const explicitTaskId = input.task_id !== undefined && input.task_id !== null
    ? string(input.task_id, "task_id", 128, CLI_TASK_ID)
    : null;
  const taskId = explicitTaskId ?? await generateTaskId(db, userId, context.now);

  if (explicitTaskId) {
    const existing = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(explicitTaskId).first<CliTaskRow>();
    if (existing) {
      if (existing.user_id !== userId) {
        throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
      }
      return {created: false, task: await formatSingleTask(db, existing)};
    }
  }

  let insertResult;
  try {
    insertResult = await db.prepare(`
      INSERT INTO cli_tasks(
        task_id, version_id, user_id, task_name, pool, status,
        nnodes, ngpus_per_node, timeout_minute,
        image_ref, image_digest, gitea_repo, git_ref, git_commit,
        commands_json, env_json, allocated_nodes_json, exit_codes_json,
        result_dir, stage_timings_json, queue_priority,
        created_at, updated_at, started_at, finished_at
      )
      SELECT
        ?, ?, ?, ?, ?, 'queued',
        ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, '[]', '{}',
        NULL, ?, COALESCE((SELECT MAX(queue_priority) FROM cli_tasks), 0) + 1,
        ?, ?, NULL, NULL
      WHERE (
        SELECT COUNT(*) FROM cli_tasks
        WHERE user_id=? AND status IN ('queued', 'staging', 'running', 'cancelling')
      ) < ?
    `).bind(
      taskId, versionId, userId, taskName, pool,
      nnodes, ngpusPerNode, timeoutMinute,
      imageRef, imageDigest, giteaRepo, gitRef, gitCommit,
      commandsJson, envJson, JSON.stringify(stageTimings),
      context.now, context.now,
      userId, MAX_UNFINISHED_PER_USER,
    ).run();
  } catch (error) {
    if (explicitTaskId && String(error).includes("UNIQUE constraint failed: cli_tasks.task_id")) {
      const winner = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(explicitTaskId).first<CliTaskRow>();
      if (winner) {
        if (winner.user_id !== userId) {
          throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
        }
        return {created: false, task: await formatSingleTask(db, winner)};
      }
    }
    throw error;
  }

  if (insertResult.meta.changes !== 1) {
    throw userConcurrencyLimitError(userId);
  }

  const inserted = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(taskId).first<CliTaskRow>();
  if (!inserted) throw new HttpError(500, "TASK_CREATE_FAILED");
  return {created: true, task: await formatSingleTask(db, inserted)};
}

export async function listCliTasks(context: Context, options: {publicView?: boolean; defaultStatus?: string | null} = {}) {
  const params = context.url.searchParams;
  const userShort = params.get("user");
  const userLong = params.get("user_id");
  if (userShort && userLong && userShort !== userLong) throw new HttpError(400, "INVALID_USER");
  const userParam = userShort ?? userLong;
  const poolParam = params.get("pool");
  const versionParam = params.get("version_id");
  const statusRaw = params.get("status") ?? options.defaultStatus ?? null;
  const limitRaw = params.get("limit");
  const dispatchableOnly = params.get("dispatchable") === "1";

  if (userParam && !CLI_USER_ID.test(userParam)) throw new HttpError(400, "INVALID_USER");
  if (poolParam && !POOL.test(poolParam)) throw new HttpError(400, "INVALID_POOL");
  if (versionParam && !CLI_VERSION_ID.test(versionParam)) throw new HttpError(400, "INVALID_VERSION_ID");
  const statuses = parseStatusFilter(statusRaw);

  const limit = limitRaw == null ? 200 : Number(limitRaw);
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > 500) {
    throw new HttpError(400, "INVALID_LIMIT");
  }

  const db = context.env.DB;
  const poolOwners = await loadPoolOwners(db);

  const clauses: string[] = [];
  const binds: unknown[] = [];
  if (context.workerId) {
    const ownedPools = [...poolOwners.entries()]
      .filter(([, owner]) => owner === context.workerId)
      .map(([name]) => name);
    if (!ownedPools.length || (poolParam && !ownedPools.includes(poolParam))) {
      const userRunningCounts = await loadUserRunningCounts(db);
      return {
        tasks: [],
        total: 0,
        user_running_counts: Object.fromEntries(userRunningCounts),
        now: context.now,
      };
    }
    if (!poolParam) {
      clauses.push(`pool IN (${ownedPools.map(() => "?").join(",")})`);
      binds.push(...ownedPools);
    }
  }
  if (userParam) {
    clauses.push("user_id=?");
    binds.push(userParam);
  }
  if (poolParam) {
    clauses.push("pool=?");
    binds.push(poolParam);
  }
  if (versionParam) {
    clauses.push("version_id=?");
    binds.push(versionParam);
  }
  if (statuses?.length) {
    clauses.push(`status IN (${statuses.map(() => "?").join(",")})`);
    binds.push(...statuses);
  }
  const whereSql = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";

  const [{results: rows}, queuePositions, userRunningCounts] = await Promise.all([
    db.prepare(`SELECT * FROM cli_tasks ${whereSql} ${CANONICAL_ORDER_SQL} LIMIT ?`)
      .bind(...binds, limit).all<CliTaskRow>(),
    loadQueuePositions(db, poolParam),
    loadUserRunningCounts(db),
  ]);

  let tasks = rows.map(row => formatTaskRow(row, queuePositions, userRunningCounts, poolOwners, {publicView: options.publicView}));
  if (dispatchableOnly) {
    tasks = tasks.filter(task => task.status !== "queued" || task.can_start);
  }
  return {
    tasks,
    total: tasks.length,
    user_running_counts: Object.fromEntries(userRunningCounts),
    now: context.now,
  };
}

export async function getCliTask(context: Context, taskId: string, options: {publicView?: boolean} = {}) {
  const id = string(taskId, "task_id", 128, CLI_TASK_ID);
  const db = context.env.DB;
  const [row, poolOwners] = await Promise.all([
    db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>(),
    loadPoolOwners(db),
  ]);
  if (!row) throw new HttpError(404, "TASK_NOT_FOUND");
  assertWorkerPoolOwnership(context, row.pool, poolOwners);
  return formatSingleTask(db, row, options, poolOwners);
}

export async function cancelCliTask(context: Context, taskId: string, input: Record<string, unknown>) {
  const id = string(taskId, "task_id", 128, CLI_TASK_ID);
  const db = context.env.DB;
  const task = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
  if (!task) throw new HttpError(404, "TASK_NOT_FOUND");

  const isAdmin = Boolean(context.principal);
  if (!isAdmin) {
    const actorUser = resolveBearerUserId(context, input, true)!;
    if (task.user_id !== actorUser) {
      throw new HttpError(403, "FORBIDDEN", "Only the task owner or an admin can cancel this task");
    }
  }

  if (task.status === "cancelled" || task.status === "cancelling") {
    return {ok: true, task: await formatSingleTask(db, task)};
  }
  if (TERMINAL_STATUSES.has(task.status)) {
    throw new HttpError(409, "TASK_ALREADY_FINISHED", `Task ${id} is already ${task.status}`);
  }

  const nextStatus: CliTaskStatus = task.status === "queued" ? "cancelled" : "cancelling";
  const nextFinishedAt = nextStatus === "cancelled" ? context.now : null;
  const updateResult = await db.prepare(`
    UPDATE cli_tasks
    SET status=?, finished_at=COALESCE(finished_at, ?), updated_at=?
    WHERE task_id=? AND status=?
  `).bind(nextStatus, nextFinishedAt, context.now, id, task.status).run();
  if (updateResult.meta.changes !== 1) {
    throw new HttpError(409, "TASK_STATE_CONFLICT");
  }
  if (isAdmin) {
    await (await auditStatement(context, "CANCEL_CLI_TASK", "cli_task", id, {
      summary: {previous_status: task.status, status: nextStatus, user_id: task.user_id, pool: task.pool},
    })).run();
  }
  const updated = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
  if (!updated) throw new HttpError(404, "TASK_NOT_FOUND");
  return {ok: true, task: await formatSingleTask(db, updated)};
}

export async function resubmitCliTask(context: Context, idOrVersion: string, input: Record<string, unknown>) {
  const lookup = string(idOrVersion, "id", 128, CLI_TASK_ID);
  const db = context.env.DB;
  let source = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(lookup).first<CliTaskRow>();
  if (!source) {
    source = await db.prepare("SELECT * FROM cli_tasks WHERE version_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1")
      .bind(lookup).first<CliTaskRow>();
  }
  if (!source) throw new HttpError(404, "TASK_NOT_FOUND");

  const isAdmin = Boolean(context.principal);
  let userId: string;
  if (isAdmin && !context.hostAuthorized && !context.workerId) {
    userId = input.user_id !== undefined && input.user_id !== null
      ? string(String(input.user_id).trim(), "user_id", 64, CLI_USER_ID)
      : source.user_id;
  } else {
    userId = resolveBearerUserId(context, input, true)!;
  }

  const explicitTaskId = input.task_id !== undefined && input.task_id !== null
    ? string(input.task_id, "task_id", 128, CLI_TASK_ID)
    : null;
  if (explicitTaskId) {
    if (explicitTaskId === source.task_id) {
      throw new HttpError(409, "TASK_ID_CONFLICT", "Resubmit requires a fresh task_id");
    }
    const existing = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(explicitTaskId).first<CliTaskRow>();
    if (existing) {
      if (existing.user_id !== userId) {
        throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
      }
      return {created: false, source_task_id: source.task_id, task: await formatSingleTask(db, existing)};
    }
  }

  const taskId = explicitTaskId ?? await generateTaskId(db, userId, context.now);
  const taskName = input.task_name !== undefined && input.task_name !== null
    ? string(String(input.task_name).trim(), "task_name", 128, NO_CTRL)
    : source.task_name;
  const pool = input.pool !== undefined && input.pool !== null
    ? string(input.pool, "pool", 64, POOL)
    : source.pool;
  if (!pool) invalid("pool");

  let insertResult;
  try {
    insertResult = await db.prepare(`
      INSERT INTO cli_tasks(
        task_id, version_id, user_id, task_name, pool, status,
        nnodes, ngpus_per_node, timeout_minute,
        image_ref, image_digest, gitea_repo, git_ref, git_commit,
        commands_json, env_json, allocated_nodes_json, exit_codes_json,
        result_dir, stage_timings_json, queue_priority,
        created_at, updated_at, started_at, finished_at
      )
      SELECT
        ?, ?, ?, ?, ?, 'queued',
        ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, '[]', '{}',
        NULL, '{}', COALESCE((SELECT MAX(queue_priority) FROM cli_tasks), 0) + 1,
        ?, ?, NULL, NULL
      WHERE (
        SELECT COUNT(*) FROM cli_tasks
        WHERE user_id=? AND status IN ('queued', 'staging', 'running', 'cancelling')
      ) < ?
    `).bind(
      taskId, source.version_id, userId, taskName, pool,
      source.nnodes, source.ngpus_per_node, source.timeout_minute,
      source.image_ref, source.image_digest, source.gitea_repo, source.git_ref, source.git_commit,
      source.commands_json, source.env_json,
      context.now, context.now,
      userId, MAX_UNFINISHED_PER_USER,
    ).run();
  } catch (error) {
    if (explicitTaskId && String(error).includes("UNIQUE constraint failed: cli_tasks.task_id")) {
      const winner = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(explicitTaskId).first<CliTaskRow>();
      if (winner) {
        if (winner.user_id !== userId) {
          throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
        }
        return {created: false, source_task_id: source.task_id, task: await formatSingleTask(db, winner)};
      }
    }
    throw error;
  }

  if (insertResult.meta.changes !== 1) {
    throw userConcurrencyLimitError(userId);
  }
  if (isAdmin) {
    await (await auditStatement(context, "RESUBMIT_CLI_TASK", "cli_task", taskId, {
      summary: {source_task_id: source.task_id, version_id: source.version_id, user_id: userId, pool},
    })).run();
  }
  const inserted = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(taskId).first<CliTaskRow>();
  if (!inserted) throw new HttpError(500, "TASK_CREATE_FAILED");
  return {created: true, source_task_id: source.task_id, task: await formatSingleTask(db, inserted)};
}

export async function moveCliTaskUp(context: Context, taskId: string) {
  if (!context.principal) {
    throw new HttpError(403, "ADMIN_REQUIRED", "Admin authentication is required to reorder queued tasks");
  }
  const id = string(taskId, "task_id", 128, CLI_TASK_ID);
  const db = context.env.DB;
  const task = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
  if (!task) throw new HttpError(404, "TASK_NOT_FOUND");
  if (task.status !== "queued") {
    throw new HttpError(409, "TASK_NOT_QUEUED", `Only queued tasks can be moved up (current: ${task.status})`);
  }

  const {results: queued} = await db.prepare(`
    SELECT task_id, queue_priority
    FROM cli_tasks
    WHERE status='queued' AND pool=?
    ORDER BY queue_priority ASC, created_at ASC, task_id ASC
  `).bind(task.pool).all<{task_id: string; queue_priority: number}>();

  const index = queued.findIndex(item => item.task_id === id);
  if (index < 0) throw new HttpError(409, "TASK_NOT_QUEUED");
  if (index === 0) {
    return {
      ok: true,
      status: "NOOP" as const,
      reason: "ALREADY_AT_HEAD",
      from_pos: 1,
      to_pos: 1,
      swapped_task_id: null,
      task: await formatSingleTask(db, task),
    };
  }

  const predecessor = queued[index - 1];
  if (predecessor.queue_priority < task.queue_priority) {
    const swapResult = await db.prepare(`
      UPDATE cli_tasks
      SET queue_priority = CASE task_id
            WHEN ? THEN ?
            WHEN ? THEN ?
          END,
          updated_at = ?
      WHERE task_id IN (?, ?)
        AND status = 'queued'
        AND EXISTS (
          SELECT 1 FROM cli_tasks
          WHERE task_id = ? AND status = 'queued' AND queue_priority = ?
        )
        AND EXISTS (
          SELECT 1 FROM cli_tasks
          WHERE task_id = ? AND status = 'queued' AND queue_priority = ?
        )
    `).bind(
      task.task_id, predecessor.queue_priority,
      predecessor.task_id, task.queue_priority,
      context.now,
      task.task_id, predecessor.task_id,
      task.task_id, task.queue_priority,
      predecessor.task_id, predecessor.queue_priority,
    ).run();
    if (swapResult.meta.changes !== 2) {
      throw new HttpError(409, "TASK_STATE_CONFLICT", "Queue order changed concurrently");
    }
  } else {
    const reordered = [...queued];
    reordered[index - 1] = queued[index];
    reordered[index] = predecessor;
    const basePriority = Math.min(...queued.map(item => item.queue_priority));
    const planJson = JSON.stringify(
      reordered.map((item, i) => ({task_id: item.task_id, priority: basePriority + i})),
    );
    const reorderResult = await db.prepare(`
      UPDATE cli_tasks
      SET queue_priority = (
            SELECT json_extract(j.value, '$.priority')
            FROM json_each(?) j
            WHERE json_extract(j.value, '$.task_id') = cli_tasks.task_id
          ),
          updated_at = ?
      WHERE status = 'queued'
        AND task_id IN (SELECT json_extract(value, '$.task_id') FROM json_each(?))
        AND (
          SELECT COUNT(*) FROM cli_tasks
          WHERE status = 'queued'
            AND task_id IN (SELECT json_extract(value, '$.task_id') FROM json_each(?))
        ) = ?
    `).bind(planJson, context.now, planJson, planJson, reordered.length).run();
    if (reorderResult.meta.changes !== reordered.length) {
      throw new HttpError(409, "TASK_STATE_CONFLICT", "Queue order changed concurrently");
    }
  }

  await (await auditStatement(context, "MOVE_UP_CLI_TASK", "cli_task", id, {
    summary: {
      pool: task.pool,
      from_pos: index + 1,
      to_pos: index,
      swapped_task_id: predecessor.task_id,
    },
  })).run();
  const refreshed = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
  if (!refreshed) throw new HttpError(404, "TASK_NOT_FOUND");
  return {
    ok: true,
    status: "APPLIED" as const,
    from_pos: index + 1,
    to_pos: index,
    swapped_task_id: predecessor.task_id,
    task: await formatSingleTask(db, refreshed),
  };
}

export async function reportWorkerCliTask(context: Context, taskId: string, input: Record<string, unknown>) {
  const id = string(taskId, "task_id", 128, CLI_TASK_ID);
  const requestedStatus = input.status !== undefined && input.status !== null
    ? member(input.status, "status", WORKER_REPORT_STATUSES)
    : undefined;
  const hasAllocatedNodes = input.allocated_nodes !== undefined;
  const allocatedNodesJson = hasAllocatedNodes
    ? JSON.stringify(parseAllocatedNodes(input.allocated_nodes))
    : null;
  const hasExitCodes = input.exit_codes !== undefined;
  const exitCodesJson = hasExitCodes
    ? JSON.stringify(parseExitCodes(input.exit_codes))
    : null;
  const hasResultDir = input.result_dir !== undefined;
  const resultDir = hasResultDir
    ? nullableString(input.result_dir, "result_dir", 512, NO_CTRL)
    : undefined;
  const hasStageTimings = input.stage_timings !== undefined;
  const incomingTimings = hasStageTimings ? parseStageTimings(input.stage_timings) : null;
  const startedAtInput = nullableInt(input.started_at, "started_at");
  const finishedAtInput = nullableInt(input.finished_at, "finished_at");

  const db = context.env.DB;
  const poolOwners = await loadPoolOwners(db);

  for (let attempt = 0; attempt < REPORT_CAS_ATTEMPTS; attempt += 1) {
    const task = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
    if (!task) throw new HttpError(404, "TASK_NOT_FOUND");
    assertWorkerPoolOwnership(context, task.pool, poolOwners);

    let nextStatus: CliTaskStatus = task.status;
    if (TERMINAL_STATUSES.has(task.status)) {
      if (requestedStatus && requestedStatus !== task.status) {
        throw new HttpError(409, "TASK_STATE_CONFLICT", `Task ${id} is already in terminal state ${task.status}`);
      }
    } else if (task.status === "cancelling") {
      if (requestedStatus && TERMINAL_STATUSES.has(requestedStatus)) {
        nextStatus = requestedStatus;
      } else {
        nextStatus = "cancelling";
      }
    } else if (requestedStatus) {
      nextStatus = requestedStatus;
    }

    const enteringRunning = task.status === "queued" && RUNNING_STATUSES.has(nextStatus);

    let nextStartedAt = task.started_at;
    if (startedAtInput !== null) {
      nextStartedAt = nextStartedAt ?? startedAtInput;
    } else if (RUNNING_STATUSES.has(nextStatus) && nextStartedAt === null) {
      nextStartedAt = context.now;
    }

    let nextFinishedAt = task.finished_at;
    if (TERMINAL_STATUSES.has(nextStatus)) {
      nextFinishedAt = finishedAtInput ?? nextFinishedAt ?? context.now;
    } else if (nextStatus === "queued") {
      nextFinishedAt = null;
    }

    let nextAllocatedNodesJson = task.allocated_nodes_json;
    if (allocatedNodesJson !== null) {
      nextAllocatedNodesJson = allocatedNodesJson;
    } else if (nextStatus === "queued" && task.status !== "queued") {
      nextAllocatedNodesJson = "[]";
    }

    const nextExitCodesJson = exitCodesJson ?? task.exit_codes_json;
    const nextResultDir = hasResultDir ? (resultDir ?? null) : task.result_dir;
    const mergedTimings = incomingTimings
      ? {...safeParseJson<Record<string, number>>(task.stage_timings_json, {}), ...incomingTimings}
      : safeParseJson<Record<string, number>>(task.stage_timings_json, {});

    const updateResult = enteringRunning
      ? await db.prepare(`
          UPDATE cli_tasks
          SET status=?, allocated_nodes_json=?, exit_codes_json=?, result_dir=?, stage_timings_json=?,
              started_at=?, finished_at=?, updated_at=?
          WHERE task_id=? AND status=?
            AND (
              SELECT COUNT(*) FROM cli_tasks
              WHERE user_id=? AND status IN ('staging', 'running', 'cancelling') AND task_id<>?
            ) < ?
        `).bind(
          nextStatus,
          nextAllocatedNodesJson,
          nextExitCodesJson,
          nextResultDir,
          JSON.stringify(mergedTimings),
          nextStartedAt,
          nextFinishedAt,
          context.now,
          id,
          task.status,
          task.user_id,
          task.task_id,
          MAX_RUNNING_PER_USER,
        ).run()
      : await db.prepare(`
          UPDATE cli_tasks
          SET status=?, allocated_nodes_json=?, exit_codes_json=?, result_dir=?, stage_timings_json=?,
              started_at=?, finished_at=?, updated_at=?
          WHERE task_id=? AND status=?
        `).bind(
          nextStatus,
          nextAllocatedNodesJson,
          nextExitCodesJson,
          nextResultDir,
          JSON.stringify(mergedTimings),
          nextStartedAt,
          nextFinishedAt,
          context.now,
          id,
          task.status,
        ).run();

    if (updateResult.meta.changes === 1) {
      const updated = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
      if (!updated) throw new HttpError(404, "TASK_NOT_FOUND");
      return {
        ok: true,
        cancel_requested: updated.status === "cancelling",
        task: await formatSingleTask(db, updated, {}, poolOwners),
      };
    }

    const latest = await db.prepare("SELECT status FROM cli_tasks WHERE task_id=?").bind(id).first<{status: CliTaskStatus}>();
    if (!latest) throw new HttpError(404, "TASK_NOT_FOUND");
    if (enteringRunning && latest.status === task.status) {
      throw userRunningLimitError(task.user_id);
    }
  }

  throw new HttpError(409, "TASK_STATE_CONFLICT", `Task ${id} changed concurrently`);
}

export {ACTIVE_STATUSES, RUNNING_STATUSES, TERMINAL_STATUSES};
