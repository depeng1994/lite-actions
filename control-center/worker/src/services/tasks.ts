import {type Context, HttpError} from "../router";
import type {SqlStore} from "../storage/sqlStore";
import type {
  CliTaskStatus,
  CliTaskView,
  StageAssetsGroupSummary,
  StageTimingKey,
  StageTimingStats,
  TaskTimingRow,
  TaskTimingsSummary,
  WorkerId,
} from "../types/api";
import {auditStatement} from "./audit";
import {loadLatestPools} from "./deviceState";
import {
  array, ASSETS_GROUP, CLI_GIT_REF, CLI_IMAGE_REF, CLI_TASK_STATUSES, CLI_USER_ID, CLI_VERSION_ID,
  IMAGE_DIGEST, integer, invalid, member, nullableInt, nullableString, object, POOL,
  REPO, RUN_ID, SHA40, string,
} from "../utils/validate";

export const MAX_RUNNING_PER_USER = 2;
export const MAX_UNFINISHED_PER_USER = 4;

const MAX_NNODES = 16;
const MAX_NGPUS_PER_NODE = 16;
const MAX_TIMEOUT_MINUTE = 240;
const REPORT_CAS_ATTEMPTS = 3;

const RUNNING_STATUSES = new Set<CliTaskStatus>(["staging", "running", "cancelling"]);
const TERMINAL_STATUSES = new Set<CliTaskStatus>(["passed", "failed", "timed_out", "cancelled"]);
const WORKER_REPORT_STATUSES = [
  "queued", "staging", "running", "passed", "failed", "timed_out", "cancelled",
] as const;

const NO_CTRL = /^[^\x00-\x1f\x7f]+$/;
const STAGE_KEY = /^[A-Za-z0-9_.-]{1,64}$/;
const RANK_KEY = /^[A-Za-z0-9_.:-]{1,64}$/;

export const STAGE_TIMING_SPECS: readonly {key: StageTimingKey; label: string; sla_ms: number}[] = [
  {key: "submit_ms", label: "提交", sla_ms: 15_000},
  {key: "stage_a_ms", label: "阶段 A（拉取/检出）", sla_ms: 30_000},
  {key: "stage_b_ms", label: "阶段 B（权重加载）", sla_ms: 60_000},
  {key: "stage_c_ms", label: "阶段 C（结果回传）", sla_ms: 30_000},
];
const STAGE_B_SPEC = STAGE_TIMING_SPECS[2];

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
  assets_group: string | null;
  stage_timings_json: string;
  queue_priority: number;
  created_at: number;
  updated_at: number;
  started_at: number | null;
  finished_at: number | null;
}

interface QueuedTaskSpec {
  explicitTaskId: string | null;
  versionId: string;
  userId: string;
  taskName: string;
  pool: string;
  nnodes: number;
  ngpusPerNode: number;
  timeoutMinute: number;
  imageRef: string;
  imageDigest: string;
  giteaRepo: string;
  gitRef: string;
  gitCommit: string;
  commandsJson: string;
  envJson: string;
  assetsGroup: string | null;
  stageTimingsJson: string;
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

function parseCommands(raw: unknown, nnodes: number): string {
  const map = object(raw, "commands");
  if (Object.keys(map).length !== nnodes) invalid("commands");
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

function parseEnv(raw: unknown): string {
  if (raw === undefined || raw === null) return "{}";
  const serialized = JSON.stringify(validateEnvObject(raw));
  if (new TextEncoder().encode(serialized).length > 32 * 1024) invalid("env");
  return serialized;
}

function parseAssetsGroup(raw: unknown): string | null {
  if (raw === undefined || raw === null) return null;
  const value = typeof raw === "string" ? raw.trim() : raw;
  return value === "" ? null : string(value, "assets_group", 64, ASSETS_GROUP);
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
  return array(raw, "allocated_nodes", 256).map(item => {
    if (typeof item === "string") return string(item, "allocated_node", 128, NO_CTRL);
    const entry = object(item, "allocated_node");
    if (new TextEncoder().encode(JSON.stringify(entry)).length > 1024) invalid("allocated_nodes");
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
  const pools = await loadLatestPools(db);
  const owners = new Map<string, WorkerId>();
  for (const [poolName, pool] of Object.entries(pools)) {
    if (pool && (pool.owner === "blue" || pool.owner === "yellow")) {
      owners.set(poolName, pool.owner);
    }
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
    assets_group: row.assets_group ?? null,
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

async function insertQueuedCliTask(
  db: SqlStore,
  spec: QueuedTaskSpec,
  now: number,
): Promise<{created: boolean; row: CliTaskRow}> {
  if (spec.explicitTaskId) {
    const existing = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(spec.explicitTaskId).first<CliTaskRow>();
    if (existing) {
      if (existing.user_id !== spec.userId) {
        throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
      }
      return {created: false, row: existing};
    }
  }

  let taskId = spec.explicitTaskId ?? await generateTaskId(db, spec.userId, now);
  let insertResult;
  for (let attempt = 0; attempt < 5; attempt += 1) {
    try {
      insertResult = await db.prepare(`
        INSERT INTO cli_tasks(
          task_id, version_id, user_id, task_name, pool, status,
          nnodes, ngpus_per_node, timeout_minute,
          image_ref, image_digest, gitea_repo, git_ref, git_commit,
          commands_json, env_json, allocated_nodes_json, exit_codes_json,
          result_dir, assets_group, stage_timings_json, queue_priority,
          created_at, updated_at, started_at, finished_at
        )
        SELECT
          ?, ?, ?, ?, ?, 'queued',
          ?, ?, ?,
          ?, ?, ?, ?, ?,
          ?, ?, '[]', '{}',
          NULL, ?, ?, COALESCE((SELECT MAX(queue_priority) FROM cli_tasks), 0) + 1,
          ?, ?, NULL, NULL
        WHERE (
          SELECT COUNT(*) FROM cli_tasks
          WHERE user_id=? AND status IN ('queued', 'staging', 'running', 'cancelling')
        ) < ?
      `).bind(
        taskId, spec.versionId, spec.userId, spec.taskName, spec.pool,
        spec.nnodes, spec.ngpusPerNode, spec.timeoutMinute,
        spec.imageRef, spec.imageDigest, spec.giteaRepo, spec.gitRef, spec.gitCommit,
        spec.commandsJson, spec.envJson, spec.assetsGroup, spec.stageTimingsJson,
        now, now,
        spec.userId, MAX_UNFINISHED_PER_USER,
      ).run();
      break;
    } catch (error) {
      if (String(error).includes("UNIQUE constraint failed: cli_tasks.task_id")) {
        if (spec.explicitTaskId) {
          const winner = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(spec.explicitTaskId).first<CliTaskRow>();
          if (winner) {
            if (winner.user_id !== spec.userId) {
              throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
            }
            return {created: false, row: winner};
          }
        } else if (attempt < 4) {
          taskId = `${beijingTimestamp(now)}-${spec.userId}-${crypto.randomUUID().slice(0, 4)}`;
          continue;
        }
      }
      throw error;
    }
  }
  if (!insertResult) throw new HttpError(500, "TASK_CREATE_FAILED");

  if (insertResult.meta.changes !== 1) {
    throw new HttpError(
      429,
      "USER_CONCURRENCY_LIMIT",
      `User ${spec.userId} reached the limit of ${MAX_UNFINISHED_PER_USER} unfinished tasks`,
    );
  }
  const inserted = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(taskId).first<CliTaskRow>();
  if (!inserted) throw new HttpError(500, "TASK_CREATE_FAILED");
  return {created: true, row: inserted};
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
  const gitCommit = string(input.git_commit, "git_commit", 64, SHA40);
  const commandsJson = parseCommands(input.commands, nnodes);
  const envJson = parseEnv(input.env);
  const assetsGroup = parseAssetsGroup(input.assets_group);
  const stageTimingsJson = JSON.stringify(parseStageTimings(input.stage_timings));
  const explicitTaskId = input.task_id !== undefined && input.task_id !== null
    ? string(input.task_id, "task_id", 128, RUN_ID)
    : null;

  const db = context.env.DB;
  const {created, row} = await insertQueuedCliTask(db, {
    explicitTaskId, versionId, userId, taskName, pool,
    nnodes, ngpusPerNode, timeoutMinute,
    imageRef, imageDigest, giteaRepo, gitRef, gitCommit,
    commandsJson, envJson, assetsGroup, stageTimingsJson,
  }, context.now);
  return {created, task: await formatSingleTask(db, row)};
}

export async function listCliTasks(context: Context, options: {publicView?: boolean; defaultStatus?: string | null} = {}) {
  const params = context.url.searchParams;
  const userParam = params.get("user_id");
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
  const id = string(taskId, "task_id", 128, RUN_ID);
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
  const id = string(taskId, "task_id", 128, RUN_ID);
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
  const lookup = string(idOrVersion, "id", 128, RUN_ID);
  const db = context.env.DB;
  let source = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(lookup).first<CliTaskRow>();
  if (!source) {
    source = await db.prepare("SELECT * FROM cli_tasks WHERE version_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1")
      .bind(lookup).first<CliTaskRow>();
  }
  if (!source) throw new HttpError(404, "TASK_NOT_FOUND");

  const isAdmin = Boolean(context.principal);
  const userId = isAdmin && !context.hostAuthorized && !context.workerId
    ? (input.user_id !== undefined && input.user_id !== null
      ? string(String(input.user_id).trim(), "user_id", 64, CLI_USER_ID)
      : source.user_id)
    : resolveBearerUserId(context, input, true)!;

  const explicitTaskId = input.task_id !== undefined && input.task_id !== null
    ? string(input.task_id, "task_id", 128, RUN_ID)
    : null;
  if (explicitTaskId === source.task_id) {
    throw new HttpError(409, "TASK_ID_CONFLICT", "Resubmit requires a fresh task_id");
  }

  const taskName = input.task_name !== undefined && input.task_name !== null
    ? string(String(input.task_name).trim(), "task_name", 128, NO_CTRL)
    : source.task_name;
  const pool = input.pool !== undefined && input.pool !== null
    ? string(input.pool, "pool", 64, POOL)
    : source.pool;
  if (!pool) invalid("pool");

  const {created, row} = await insertQueuedCliTask(db, {
    explicitTaskId,
    versionId: source.version_id,
    userId,
    taskName,
    pool,
    nnodes: source.nnodes,
    ngpusPerNode: source.ngpus_per_node,
    timeoutMinute: source.timeout_minute,
    imageRef: source.image_ref,
    imageDigest: source.image_digest,
    giteaRepo: source.gitea_repo,
    gitRef: source.git_ref,
    gitCommit: source.git_commit,
    commandsJson: source.commands_json,
    envJson: source.env_json,
    assetsGroup: null,
    stageTimingsJson: "{}",
  }, context.now);

  if (created && isAdmin) {
    await (await auditStatement(context, "RESUBMIT_CLI_TASK", "cli_task", row.task_id, {
      summary: {source_task_id: source.task_id, version_id: source.version_id, user_id: userId, pool},
    })).run();
  }
  return {created, source_task_id: source.task_id, task: await formatSingleTask(db, row)};
}

export async function moveCliTaskUp(context: Context, taskId: string) {
  if (!context.principal) {
    throw new HttpError(403, "ADMIN_REQUIRED", "Admin authentication is required to reorder queued tasks");
  }
  const id = string(taskId, "task_id", 128, RUN_ID);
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
  const updates = predecessor.queue_priority < task.queue_priority
    ? [
        {task_id: task.task_id, expected: task.queue_priority, next: predecessor.queue_priority},
        {task_id: predecessor.task_id, expected: predecessor.queue_priority, next: task.queue_priority},
      ]
    : (() => {
        const reordered = [...queued];
        reordered[index - 1] = queued[index];
        reordered[index] = predecessor;
        const base = Math.min(...queued.map(item => item.queue_priority));
        return reordered.map((item, i) => ({task_id: item.task_id, expected: item.queue_priority, next: base + i}));
      })();
  const planJson = JSON.stringify(updates);
  const updateResult = await db.prepare(`
    UPDATE cli_tasks
    SET queue_priority = (
          SELECT json_extract(j.value, '$.next')
          FROM json_each(?) j
          WHERE json_extract(j.value, '$.task_id') = cli_tasks.task_id
        ),
        updated_at = ?
    WHERE status = 'queued'
      AND task_id IN (SELECT json_extract(value, '$.task_id') FROM json_each(?))
      AND (
        SELECT COUNT(*) FROM cli_tasks c
        JOIN json_each(?) j ON c.task_id = json_extract(j.value, '$.task_id')
        WHERE c.status = 'queued' AND c.queue_priority = json_extract(j.value, '$.expected')
      ) = ?
  `).bind(planJson, context.now, planJson, planJson, updates.length).run();
  if (updateResult.meta.changes !== updates.length) {
    throw new HttpError(409, "TASK_STATE_CONFLICT", "Queue order changed concurrently");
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
  const id = string(taskId, "task_id", 128, RUN_ID);
  const requestedStatus = input.status !== undefined && input.status !== null
    ? member(input.status, "status", WORKER_REPORT_STATUSES)
    : undefined;
  const allocatedNodesJson = input.allocated_nodes !== undefined
    ? JSON.stringify(parseAllocatedNodes(input.allocated_nodes))
    : null;
  const exitCodesJson = input.exit_codes !== undefined
    ? JSON.stringify(parseExitCodes(input.exit_codes))
    : null;
  const hasResultDir = input.result_dir !== undefined;
  const resultDir = hasResultDir
    ? nullableString(input.result_dir, "result_dir", 512, NO_CTRL)
    : undefined;
  const hasAssetsGroup = input.assets_group !== undefined;
  const incomingAssetsGroup = hasAssetsGroup ? parseAssetsGroup(input.assets_group) : undefined;
  const incomingTimings = input.stage_timings !== undefined ? parseStageTimings(input.stage_timings) : null;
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
      nextStatus = requestedStatus && TERMINAL_STATUSES.has(requestedStatus) ? requestedStatus : "cancelling";
    } else if (requestedStatus) {
      nextStatus = requestedStatus;
    }

    const enteringRunning = task.status === "queued" && RUNNING_STATUSES.has(nextStatus);
    const nextStartedAt = startedAtInput !== null
      ? (task.started_at ?? startedAtInput)
      : (RUNNING_STATUSES.has(nextStatus) && task.started_at === null ? context.now : task.started_at);
    const nextFinishedAt = TERMINAL_STATUSES.has(nextStatus)
      ? (finishedAtInput ?? task.finished_at ?? context.now)
      : (nextStatus === "queued" ? null : task.finished_at);
    const nextAllocatedNodesJson = allocatedNodesJson
      ?? (nextStatus === "queued" && task.status !== "queued" ? "[]" : task.allocated_nodes_json);
    const nextExitCodesJson = exitCodesJson ?? task.exit_codes_json;
    const nextResultDir = hasResultDir ? (resultDir ?? null) : task.result_dir;
    const nextAssetsGroup = hasAssetsGroup ? (incomingAssetsGroup ?? null) : task.assets_group;
    const mergedTimings = incomingTimings
      ? {...safeParseJson<Record<string, number>>(task.stage_timings_json, {}), ...incomingTimings}
      : safeParseJson<Record<string, number>>(task.stage_timings_json, {});

    const runningCapClause = enteringRunning
      ? " AND (SELECT COUNT(*) FROM cli_tasks WHERE user_id=? AND status IN ('staging', 'running', 'cancelling') AND task_id<>?) < ?"
      : "";
    const updateResult = await db.prepare(`
      UPDATE cli_tasks
      SET status=?, allocated_nodes_json=?, exit_codes_json=?, result_dir=?, assets_group=?, stage_timings_json=?,
          started_at=?, finished_at=?, updated_at=?
      WHERE task_id=? AND status=?${runningCapClause}
    `).bind(
      nextStatus,
      nextAllocatedNodesJson,
      nextExitCodesJson,
      nextResultDir,
      nextAssetsGroup,
      JSON.stringify(mergedTimings),
      nextStartedAt,
      nextFinishedAt,
      context.now,
      id,
      task.status,
      ...(enteringRunning ? [task.user_id, task.task_id, MAX_RUNNING_PER_USER] : []),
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
      throw new HttpError(
        409,
        "USER_RUNNING_LIMIT",
        `User ${task.user_id} reached the limit of ${MAX_RUNNING_PER_USER} running tasks`,
      );
    }
  }

  throw new HttpError(409, "TASK_STATE_CONFLICT", `Task ${id} changed concurrently`);
}

const round2 = (value: number) => Math.round(value * 100) / 100;

function percentile(sorted: number[], p: number): number {
  const index = (sorted.length - 1) * p;
  const lo = Math.floor(index);
  const hi = Math.ceil(index);
  return round2(lo === hi ? sorted[lo] : sorted[lo] + (sorted[hi] - sorted[lo]) * (index - lo));
}

function computeStageStats(spec: {key: StageTimingKey; label: string; sla_ms: number}, values: number[]): StageTimingStats {
  if (!values.length) {
    return {...spec, count: 0, min: null, p50: null, p95: null, mean: null, max: null, sla_pass: null};
  }
  const sorted = [...values].sort((a, b) => a - b);
  const sum = sorted.reduce((acc, value) => acc + value, 0);
  const p95 = percentile(sorted, 0.95);
  return {
    ...spec,
    count: sorted.length,
    min: round2(sorted[0]),
    p50: percentile(sorted, 0.5),
    p95,
    mean: round2(sum / sorted.length),
    max: round2(sorted[sorted.length - 1]),
    sla_pass: p95 <= spec.sla_ms,
  };
}

interface TimingSelectRow {
  task_id: string;
  task_name: string;
  user_id: string;
  status: CliTaskStatus;
  pool: string;
  assets_group: string | null;
  stage_timings_json: string;
  created_at: number;
  finished_at: number | null;
}

export async function getCliTaskTimings(context: Context): Promise<TaskTimingsSummary> {
  const params = context.url.searchParams;
  const poolParam = params.get("pool")?.trim() || null;
  const assetsGroupParam = params.get("assets_group")?.trim() || null;
  const limitRaw = params.get("limit");

  if (poolParam && !POOL.test(poolParam)) throw new HttpError(400, "INVALID_POOL");
  if (assetsGroupParam && !ASSETS_GROUP.test(assetsGroupParam)) throw new HttpError(400, "INVALID_ASSETS_GROUP");
  const limit = limitRaw == null || limitRaw === "" ? 50 : Number(limitRaw);
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > 500) throw new HttpError(400, "INVALID_LIMIT");

  const clauses: string[] = [];
  const binds: unknown[] = [];
  if (poolParam) {
    clauses.push("pool=?");
    binds.push(poolParam);
  }
  if (assetsGroupParam) {
    clauses.push("assets_group=?");
    binds.push(assetsGroupParam);
  }
  const whereSql = clauses.length ? `WHERE ${clauses.join(" AND ")}` : "";
  const db = context.env.DB;

  const [{results: rows}, {results: groupRows}] = await Promise.all([
    db.prepare(`
      SELECT task_id, task_name, user_id, status, pool, assets_group, stage_timings_json, created_at, finished_at
      FROM cli_tasks
      ${whereSql}
      ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, created_at DESC, task_id DESC
      LIMIT ?
    `).bind(...binds, limit).all<TimingSelectRow>(),
    poolParam
      ? db.prepare("SELECT DISTINCT assets_group FROM cli_tasks WHERE pool=? AND assets_group IS NOT NULL ORDER BY assets_group ASC")
        .bind(poolParam).all<{assets_group: string}>()
      : db.prepare("SELECT DISTINCT assets_group FROM cli_tasks WHERE assets_group IS NOT NULL ORDER BY assets_group ASC")
        .all<{assets_group: string}>(),
  ]);

  const stageValues: Record<StageTimingKey, number[]> = {
    submit_ms: [],
    stage_a_ms: [],
    stage_b_ms: [],
    stage_c_ms: [],
  };
  const groupStageB = new Map<string, {taskCount: number; values: number[]}>();
  const tasks: TaskTimingRow[] = rows.map(row => {
    const timings = safeParseJson<Record<string, number>>(row.stage_timings_json, {});
    for (const spec of STAGE_TIMING_SPECS) {
      const value = timings[spec.key];
      if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
        stageValues[spec.key].push(value);
      }
    }
    if (row.assets_group) {
      let bucket = groupStageB.get(row.assets_group);
      if (!bucket) {
        bucket = {taskCount: 0, values: []};
        groupStageB.set(row.assets_group, bucket);
      }
      bucket.taskCount += 1;
      const stageB = timings.stage_b_ms;
      if (typeof stageB === "number" && Number.isFinite(stageB) && stageB >= 0) {
        bucket.values.push(stageB);
      }
    }
    return {
      task_id: row.task_id,
      task_name: row.task_name,
      user_id: row.user_id,
      status: row.status,
      pool: row.pool,
      assets_group: row.assets_group ?? null,
      stage_timings: timings,
      created_at: row.created_at,
      finished_at: row.finished_at ?? null,
    };
  });

  const stages = Object.fromEntries(
    STAGE_TIMING_SPECS.map(spec => [spec.key, computeStageStats(spec, stageValues[spec.key])]),
  ) as Record<StageTimingKey, StageTimingStats>;

  const stageBByAssetsGroup: StageAssetsGroupSummary[] = [...groupStageB.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([assets_group, bucket]) => ({
      assets_group,
      task_count: bucket.taskCount,
      stage_b: computeStageStats(STAGE_B_SPEC, bucket.values),
    }));

  return {
    filters: {pool: poolParam, assets_group: assetsGroupParam, limit},
    sample_tasks: tasks.length,
    stages,
    stage_b_by_assets_group: stageBByAssetsGroup,
    available_assets_groups: groupRows.map(row => row.assets_group),
    tasks,
    now: context.now,
  };
}
