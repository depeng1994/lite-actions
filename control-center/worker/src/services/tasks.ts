import {type Context, HttpError} from "../router";
import type {SqlStore} from "../storage/sqlStore";
import type {
  CliTaskStatus,
  CliTaskView,
  CliTimeoutChange,
  QrunPolicy,
  Role,
  StageTimingKey,
  StageTimingStats,
  TaskTimingsSummary,
  WorkerId,
} from "../types/api";
import {auditStatement} from "./audit";
import {loadLatestPools, type Pools} from "./deviceState";
import {
  array, ASSETS_GROUP, CLI_CONTRACT, CLI_GIT_REF, CLI_IMAGE_REF, CLI_POOL, CLI_TASK_STATUSES, CLI_USER_ID,
  CLI_VERSION_ID, CMD_CTRL_CHAR, CTRL_CHAR, ENV_KEY, IMAGE_DIGEST, integer, invalid, member, nullableInt,
  object, POOL, RANK_KEY, REPO, RUN_ID, SHA40, string,
} from "../utils/validate";

export const MAX_RUNNING_PER_USER = 2;
export const MAX_UNFINISHED_PER_USER = 4;

const MAX_NNODES = CLI_CONTRACT.max_nnodes;
const MAX_NGPUS_PER_NODE = CLI_CONTRACT.max_ngpus_per_node;
const DEFAULT_TIMEOUT_MINUTE = 15;
const DEFAULT_TIMEOUT_LIMIT_MINUTE = 30;
const MAX_TIMEOUT_MINUTE = CLI_CONTRACT.max_timeout_minute;
const REPORT_CAS_ATTEMPTS = 3;

export function resolveEffectiveTimeoutLimitMin(
  policy: QrunPolicy | null | undefined,
  nowSec: number,
): number {
  if (!policy) return DEFAULT_TIMEOUT_LIMIT_MINUTE;
  const {day_timeout_min: dayMin, night_timeout_min: nightMin, night_start_hour: startH, night_end_hour: endH} = policy;
  if (
    !Number.isInteger(dayMin) || dayMin < 1 || dayMin > MAX_TIMEOUT_MINUTE
    || !Number.isInteger(nightMin) || nightMin < 1 || nightMin > MAX_TIMEOUT_MINUTE
    || !Number.isInteger(startH) || startH < 0 || startH > 23
    || !Number.isInteger(endH) || endH < 0 || endH > 23
  ) {
    return DEFAULT_TIMEOUT_LIMIT_MINUTE;
  }
  if (startH === endH) return dayMin;
  // Asia/Shanghai (UTC+8, no DST): idle = daily [startH, endH) and all day Sunday.
  const bjDate = new Date((nowSec + 8 * 3600) * 1000);
  if (bjDate.getUTCDay() === 0) return nightMin;
  const bjHour = bjDate.getUTCHours();
  const isIdle = startH < endH ? (bjHour >= startH && bjHour < endH) : (bjHour >= startH || bjHour < endH);
  return isIdle ? nightMin : dayMin;
}

async function clampTaskTimeoutMinute(
  db: SqlStore,
  pool: string,
  requestedMin: number,
  nowSec: number,
): Promise<number> {
  const pools = await loadLatestPools(db);
  const poolCfg = Object.hasOwn(pools, pool) ? pools[pool] : undefined;
  return Math.min(requestedMin, resolveEffectiveTimeoutLimitMin(poolCfg?.qrun_policy, nowSec));
}

const RUNNING_STATUSES = new Set<CliTaskStatus>(["staging", "running", "cancelling"]);
const TERMINAL_STATUSES = new Set<CliTaskStatus>(["passed", "failed", "timed_out", "cancelled"]);
const WORKER_REPORT_STATUSES = [
  "queued", "staging", "running", "passed", "failed", "timed_out", "cancelled",
] as const;

const MAX_TASK_NAME_BYTES = CLI_CONTRACT.max_task_name_bytes;
const MAX_CMD_BYTES = CLI_CONTRACT.max_cmd_bytes;
const MAX_ENV_KEYS = CLI_CONTRACT.max_env_keys;
const MAX_ENV_VAL_BYTES = CLI_CONTRACT.max_env_val_bytes;
const MAX_ENV_JSON_BYTES = CLI_CONTRACT.max_env_json_bytes;
const MAX_IMAGE_REF_BYTES = CLI_CONTRACT.max_image_ref_bytes;
const MAX_SUBMIT_MS = CLI_CONTRACT.max_submit_ms;
const MAX_LIST_LIMIT = CLI_CONTRACT.max_list_limit;
const FORBIDDEN_ENV_KEYS = new Set<string>(CLI_CONTRACT.forbidden_env_keys);
const FORBIDDEN_ENV_KEY_PREFIXES: readonly string[] = CLI_CONTRACT.forbidden_env_key_prefixes;
const FORBIDDEN_ENV_VAL_SUBSTRINGS: readonly string[] = CLI_CONTRACT.forbidden_env_val_substrings;

export const STAGE_TIMING_SPECS: readonly {key: StageTimingKey; label: string; sla_ms: number}[] = [
  {key: "submit_ms", label: "提交", sla_ms: 15_000},
  {key: "stage_a_ms", label: "阶段 A（拉取/检出）", sla_ms: 30_000},
  {key: "stage_b_ms", label: "阶段 B（权重加载）", sla_ms: 60_000},
  {key: "stage_c_ms", label: "阶段 C（结果回传）", sla_ms: 30_000},
];
const STAGE_TIMING_KEYS = new Set<string>(STAGE_TIMING_SPECS.map(spec => spec.key));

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
  requested_timeout_minute?: number | null;
  admin_timeout_minute?: number | null;
  admin_timeout_by?: string | null;
  admin_timeout_at?: number | null;
  timeout_change_count?: number | null;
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

/** Authoritative user identity strictly from X-Lite-User-Id header (never falls back to body). */
function requireHeaderUserId(context: Context, input?: Record<string, unknown>): string {
  const headerUser = context.taskUserId;
  if (!headerUser) invalid("X-Lite-User-Id");
  if (input && input.user_id !== undefined && input.user_id !== null) {
    const bodyUser = string(String(input.user_id).trim(), "user_id", 64, CLI_USER_ID);
    if (bodyUser !== headerUser) {
      throw new HttpError(403, "USER_MISMATCH", "Header X-Lite-User-Id does not match user_id");
    }
  }
  return headerUser;
}

function parseTaskName(raw: unknown): string {
  if (typeof raw !== "string" || CTRL_CHAR.test(raw)) invalid("task_name");
  const trimmed = string(raw.trim(), "task_name", MAX_TASK_NAME_BYTES);
  if (!trimmed) invalid("task_name");
  return trimmed;
}

function parseCommands(raw: unknown, nnodes: number): string {
  const map = object(raw, "commands");
  if (Object.keys(map).length !== nnodes) invalid("commands");
  const normalized: Record<string, string> = {};
  for (let rank = 0; rank < nnodes; rank += 1) {
    const key = String(rank);
    if (!Object.hasOwn(map, key)) invalid("commands");
    const cmd = string(map[key], "command", MAX_CMD_BYTES);
    if (!cmd.trim() || CMD_CTRL_CHAR.test(cmd)) invalid("command");
    normalized[key] = cmd;
  }
  return JSON.stringify(normalized);
}

function parseEnvMap(raw: unknown, field: string): Record<string, string> {
  const obj = object(raw, field);
  const entries = Object.entries(obj);
  if (entries.length > MAX_ENV_KEYS) invalid(field);
  const out: Record<string, string> = {};
  for (const [key, val] of entries) {
    string(key, `${field} key`, 128, ENV_KEY);
    if (FORBIDDEN_ENV_KEY_PREFIXES.some(p => key.startsWith(p)) || FORBIDDEN_ENV_KEYS.has(key)) {
      invalid(`${field} key`);
    }
    const cleanVal = string(val, `${field} value`, MAX_ENV_VAL_BYTES);
    if (CTRL_CHAR.test(cleanVal) || FORBIDDEN_ENV_VAL_SUBSTRINGS.some(tok => cleanVal.includes(tok))) {
      invalid(`${field} value`);
    }
    out[key] = cleanVal;
  }
  return out;
}

/** Canonical CLI env schema: {} or {global?: Record<string, string>, nodes?: Record<rank, Record<string, string>>}. */
function parseEnv(raw: unknown, nnodes: number): string {
  if (raw === undefined || raw === null) return "{}";
  const obj = object(raw, "env");
  if (Object.keys(obj).some(key => key !== "global" && key !== "nodes")) invalid("env");
  const normalized: {global?: Record<string, string>; nodes?: Record<string, Record<string, string>>} = {};
  if (obj.global !== undefined) normalized.global = parseEnvMap(obj.global, "env.global");
  if (obj.nodes !== undefined) {
    const nodes = object(obj.nodes, "env.nodes");
    const expectedRanks = new Set(Array.from({length: nnodes}, (_, i) => String(i)));
    normalized.nodes = {};
    for (const [rank, values] of Object.entries(nodes)) {
      if (!expectedRanks.has(rank)) invalid("env.nodes rank");
      normalized.nodes[rank] = parseEnvMap(values, `env.nodes.${rank}`);
    }
  }
  const serialized = JSON.stringify(normalized);
  if (new TextEncoder().encode(serialized).length > MAX_ENV_JSON_BYTES) invalid("env");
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
  const result: Record<string, number> = {};
  for (const [key, value] of Object.entries(obj)) {
    if (!STAGE_TIMING_KEYS.has(key)) continue;
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) invalid("stage_timings");
    if (key === "submit_ms" && value > MAX_SUBMIT_MS) invalid("stage_timings");
    result[key] = Number(value.toFixed(4));
  }
  return result;
}

function nonEmptyNoCtrl(raw: unknown, field: string, max: number): string {
  const val = string(raw, field, max);
  if (!val || CTRL_CHAR.test(val)) invalid(field);
  return val;
}

function parseAllocatedNodes(raw: unknown): string[] {
  return array(raw, "allocated_nodes", 256).map(item => nonEmptyNoCtrl(item, "allocated_node", 128));
}

function parseExitCodes(raw: unknown): Record<string, number> {
  const obj = object(raw, "exit_codes");
  const entries = Object.entries(obj);
  if (entries.length > MAX_NNODES) invalid("exit_codes");
  const result: Record<string, number> = {};
  for (const [key, value] of entries) {
    string(key, "exit_codes key", 4, RANK_KEY);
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
  if ((CLI_TASK_STATUSES as readonly string[]).includes(trimmed)) return [trimmed as CliTaskStatus];
  throw new HttpError(400, "INVALID_STATUS");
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

function poolOwnersFrom(pools: Pools): Map<string, WorkerId> {
  const owners = new Map<string, WorkerId>();
  for (const [poolName, pool] of Object.entries(pools)) {
    if (pool && (pool.owner === "blue" || pool.owner === "yellow")) {
      owners.set(poolName, pool.owner);
    }
  }
  return owners;
}

async function loadPoolOwners(db: SqlStore): Promise<Map<string, WorkerId>> {
  return poolOwnersFrom(await loadLatestPools(db));
}

function assertWorkerPoolOwnership(context: Context, pool: string, poolOwners: Map<string, WorkerId>): void {
  if (context.workerId && poolOwners.get(pool) !== context.workerId) {
    throw new HttpError(403, "FORBIDDEN_POOL_OWNER", `Worker ${context.workerId} does not own pool ${pool}`);
  }
}

const MAX_TIMEOUT_CHANGES = 50;

async function loadTimeoutChanges(db: SqlStore, taskId: string): Promise<CliTimeoutChange[]> {
  const {results} = await db.prepare(`
    SELECT change_id, task_id, actor_username, actor_role, task_status,
           from_admin_minute, to_admin_minute, from_effective_minute, to_effective_minute,
           elapsed_sec, created_at
    FROM cli_task_timeout_changes
    WHERE task_id=?
    ORDER BY change_id ASC
    LIMIT ?
  `).bind(taskId, MAX_TIMEOUT_CHANGES).all<CliTimeoutChange>();
  return results.map(row => ({
    change_id: Number(row.change_id),
    task_id: row.task_id,
    actor_username: row.actor_username,
    actor_role: row.actor_role as Role,
    task_status: row.task_status as CliTaskStatus,
    from_admin_minute: row.from_admin_minute ?? null,
    to_admin_minute: row.to_admin_minute ?? null,
    from_effective_minute: Number(row.from_effective_minute),
    to_effective_minute: Number(row.to_effective_minute),
    elapsed_sec: row.elapsed_sec == null ? null : Number(row.elapsed_sec),
    created_at: Number(row.created_at),
  }));
}

function formatTaskRow(
  row: CliTaskRow,
  queuePositions: Map<string, number>,
  userRunningCounts: Map<string, number>,
  poolOwners: Map<string, WorkerId>,
  context: Context,
  pools?: Pools,
): CliTaskView {
  const queuePos = row.status === "queued" ? (queuePositions.get(row.task_id) ?? null) : null;
  const userRunning = userRunningCounts.get(row.user_id) ?? 0;
  const poolCfg = pools && Object.hasOwn(pools, row.pool) ? pools[row.pool] : undefined;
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
    timeout_minute: row.timeout_minute,
    requested_timeout_minute: row.requested_timeout_minute ?? row.timeout_minute,
    pool_timeout_limit_minute: resolveEffectiveTimeoutLimitMin(poolCfg?.qrun_policy, context.now),
    admin_timeout_minute: row.admin_timeout_minute ?? null,
    admin_timeout_by: row.admin_timeout_by ?? null,
    admin_timeout_at: row.admin_timeout_at ?? null,
    timeout_change_count: Number(row.timeout_change_count ?? 0),
    image_ref: row.image_ref,
    image_digest: row.image_digest,
    gitea_repo: row.gitea_repo,
    git_ref: row.git_ref,
    git_commit: row.git_commit,
    commands: safeParseJson<Record<string, string>>(row.commands_json, {}),
    env: safeParseJson<Record<string, unknown>>(row.env_json, {}),
    allocated_nodes: safeParseJson<string[]>(row.allocated_nodes_json, []),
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
  return view;
}

async function formatSingleTask(
  db: SqlStore,
  row: CliTaskRow,
  context: Context,
  options: {includeTimeoutChanges?: boolean} = {},
  preloadedOwners?: Map<string, WorkerId>,
  preloadedPools?: Pools,
): Promise<CliTaskView> {
  const changeCount = Number(row.timeout_change_count ?? 0);
  const [queuePositions, userRunningCounts, pools, timeoutChanges] = await Promise.all([
    loadQueuePositions(db, row.pool),
    loadUserRunningCounts(db),
    preloadedPools ? Promise.resolve(preloadedPools) : loadLatestPools(db),
    options.includeTimeoutChanges && changeCount > 0 ? loadTimeoutChanges(db, row.task_id) : Promise.resolve(null),
  ]);
  const poolOwners = preloadedOwners ?? poolOwnersFrom(pools);
  const view = formatTaskRow(row, queuePositions, userRunningCounts, poolOwners, context, pools);
  if (options.includeTimeoutChanges) {
    view.timeout_changes = timeoutChanges ?? [];
  }
  return view;
}

async function insertQueuedCliTask(
  db: SqlStore,
  spec: QueuedTaskSpec,
  now: number,
): Promise<{created: boolean; row: CliTaskRow}> {
  const taskId = spec.explicitTaskId ?? `${beijingTimestamp(now)}-${spec.userId}-${crypto.randomUUID().slice(0, 6)}`;
  const insertResult = await db.prepare(`
    INSERT INTO cli_tasks(
      task_id, version_id, user_id, task_name, pool, status,
      nnodes, ngpus_per_node, timeout_minute, requested_timeout_minute,
      image_ref, image_digest, gitea_repo, git_ref, git_commit,
      commands_json, env_json, allocated_nodes_json, exit_codes_json,
      result_dir, assets_group, stage_timings_json, queue_priority,
      created_at, updated_at, started_at, finished_at
    )
    SELECT
      ?, ?, ?, ?, ?, 'queued',
      ?, ?, ?, ?,
      ?, ?, ?, ?, ?,
      ?, ?, '[]', '{}',
      NULL, ?, ?, COALESCE((SELECT MAX(queue_priority) FROM cli_tasks), 0) + 1,
      ?, ?, NULL, NULL
    WHERE (
      SELECT COUNT(*) FROM cli_tasks
      WHERE user_id=? AND status IN ('queued', 'staging', 'running', 'cancelling')
    ) < ?
    ON CONFLICT(task_id) DO NOTHING
  `).bind(
    taskId, spec.versionId, spec.userId, spec.taskName, spec.pool,
    spec.nnodes, spec.ngpusPerNode, spec.timeoutMinute, spec.timeoutMinute,
    spec.imageRef, spec.imageDigest, spec.giteaRepo, spec.gitRef, spec.gitCommit,
    spec.commandsJson, spec.envJson, spec.assetsGroup, spec.stageTimingsJson,
    now, now,
    spec.userId, MAX_UNFINISHED_PER_USER,
  ).run();

  const row = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(taskId).first<CliTaskRow>();
  if (insertResult.meta.changes === 1) {
    if (!row) throw new HttpError(500, "TASK_CREATE_FAILED");
    return {created: true, row};
  }
  if (row) {
    if (row.user_id !== spec.userId) {
      throw new HttpError(409, "TASK_ID_CONFLICT", "task_id already exists for another user");
    }
    return {created: false, row};
  }
  throw new HttpError(
    429,
    "USER_CONCURRENCY_LIMIT",
    `User ${spec.userId} reached the limit of ${MAX_UNFINISHED_PER_USER} unfinished tasks`,
  );
}

export async function submitCliTask(context: Context, input: Record<string, unknown>) {
  if (!context.hostAuthorized) {
    throw new HttpError(403, "AGENT_AUTH_REQUIRED", "Node bearer credential is required to submit tasks");
  }
  const userId = requireHeaderUserId(context, input);
  const versionId = string(input.version_id, "version_id", 64, CLI_VERSION_ID);
  const taskName = parseTaskName(input.task_name);
  const pool = string(input.pool, "pool", 64, CLI_POOL);
  const nnodes = integer(input.nnodes ?? 1, "nnodes", 1, MAX_NNODES);
  const ngpusPerNode = integer(input.ngpus_per_node ?? 8, "ngpus_per_node", 1, MAX_NGPUS_PER_NODE);
  const requestedTimeout = integer(input.timeout_minute ?? DEFAULT_TIMEOUT_MINUTE, "timeout_minute", 1, MAX_TIMEOUT_MINUTE);
  const imageRef = string(input.image_ref, "image_ref", MAX_IMAGE_REF_BYTES, CLI_IMAGE_REF);
  const imageDigest = string(input.image_digest, "image_digest", 128, IMAGE_DIGEST);
  if (!imageRef.endsWith(`@${imageDigest}`)) invalid("image_digest");
  const giteaRepo = string(input.gitea_repo, "gitea_repo", 256, REPO);
  if (giteaRepo.includes("..")) invalid("gitea_repo");
  const gitRef = string(input.git_ref, "git_ref", 256, CLI_GIT_REF);
  const gitCommit = string(input.git_commit, "git_commit", 64, SHA40);
  const commandsJson = parseCommands(input.commands, nnodes);
  const envJson = parseEnv(input.env, nnodes);
  const assetsGroup = parseAssetsGroup(input.assets_group);
  const stageTimingsJson = JSON.stringify(parseStageTimings(input.stage_timings));
  const explicitTaskId = input.task_id !== undefined && input.task_id !== null
    ? string(input.task_id, "task_id", 128, RUN_ID)
    : null;

  const db = context.env.DB;
  const {created, row} = await insertQueuedCliTask(db, {
    explicitTaskId, versionId, userId, taskName, pool,
    nnodes, ngpusPerNode, timeoutMinute: requestedTimeout,
    imageRef, imageDigest, giteaRepo, gitRef, gitCommit,
    commandsJson, envJson, assetsGroup, stageTimingsJson,
  }, context.now);
  return {created, task: await formatSingleTask(db, row, context)};
}

export async function listCliTasks(context: Context, options: {publicView?: boolean; defaultStatus?: string | null} = {}) {
  const params = context.url.searchParams;
  const userParam = params.get("user_id");
  const poolParam = params.get("pool");
  const statusRaw = params.get("status") ?? options.defaultStatus ?? null;
  const limitRaw = params.get("limit");

  if (userParam && !CLI_USER_ID.test(userParam)) throw new HttpError(400, "INVALID_USER");
  if (poolParam && !POOL.test(poolParam)) throw new HttpError(400, "INVALID_POOL");
  const statuses = parseStatusFilter(statusRaw);

  const limit = limitRaw == null ? 200 : Number(limitRaw);
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > MAX_LIST_LIMIT) {
    throw new HttpError(400, "INVALID_LIMIT");
  }

  const db = context.env.DB;
  const pools = await loadLatestPools(db);
  const poolOwners = poolOwnersFrom(pools);

  const clauses: string[] = [];
  const binds: unknown[] = [];
  if (context.workerId) {
    const ownedPools = [...poolOwners.entries()]
      .filter(([, owner]) => owner === context.workerId)
      .map(([name]) => name);
    if (!ownedPools.length || (poolParam && !ownedPools.includes(poolParam))) {
      return {tasks: [], now: context.now};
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

  const tasks = rows.map(row => formatTaskRow(row, queuePositions, userRunningCounts, poolOwners, context, pools));
  return {tasks, now: context.now};
}

export async function getCliTask(context: Context, taskId: string, _options: {publicView?: boolean} = {}) {
  const id = string(taskId, "task_id", 128, RUN_ID);
  const db = context.env.DB;
  const [row, pools] = await Promise.all([
    db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>(),
    loadLatestPools(db),
  ]);
  if (!row) throw new HttpError(404, "TASK_NOT_FOUND");
  const poolOwners = poolOwnersFrom(pools);
  assertWorkerPoolOwnership(context, row.pool, poolOwners);
  return formatSingleTask(db, row, context, {includeTimeoutChanges: true}, poolOwners, pools);
}

export async function cancelCliTask(context: Context, taskId: string) {
  const id = string(taskId, "task_id", 128, RUN_ID);
  const db = context.env.DB;
  const task = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
  if (!task) throw new HttpError(404, "TASK_NOT_FOUND");

  const isAdmin = Boolean(context.principal);
  if (!isAdmin) {
    const actorUser = requireHeaderUserId(context);
    if (task.user_id !== actorUser) {
      throw new HttpError(403, "FORBIDDEN", "Only the task owner or an admin can cancel this task");
    }
  }

  if (task.status === "cancelled" || task.status === "cancelling") {
    return {ok: true, task_id: id, status: task.status};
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
  return {ok: true, task_id: id, status: nextStatus};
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
  const userId = isAdmin && !context.hostAuthorized ? source.user_id : requireHeaderUserId(context, input);
  if (!isAdmin && source.user_id !== userId) {
    throw new HttpError(403, "FORBIDDEN", "Only the task owner or an admin can resubmit this task");
  }

  const explicitTaskId = input.task_id !== undefined && input.task_id !== null
    ? string(input.task_id, "task_id", 128, RUN_ID)
    : null;
  if (explicitTaskId === source.task_id) {
    throw new HttpError(409, "TASK_ID_CONFLICT", "Resubmit requires a fresh task_id");
  }

  const taskName = parseTaskName(input.task_name !== undefined && input.task_name !== null ? input.task_name : source.task_name);
  const pool = string(input.pool !== undefined && input.pool !== null ? input.pool : source.pool, "pool", 64, CLI_POOL);
  const commandsJson = parseCommands(safeParseJson<unknown>(source.commands_json, null), source.nnodes);
  const envJson = parseEnv(safeParseJson<unknown>(source.env_json, null), source.nnodes);

  const {created, row} = await insertQueuedCliTask(db, {
    explicitTaskId,
    versionId: source.version_id,
    userId,
    taskName,
    pool,
    nnodes: source.nnodes,
    ngpusPerNode: source.ngpus_per_node,
    timeoutMinute: source.requested_timeout_minute ?? source.timeout_minute,
    imageRef: source.image_ref,
    imageDigest: source.image_digest,
    giteaRepo: source.gitea_repo,
    gitRef: source.git_ref,
    gitCommit: source.git_commit,
    commandsJson,
    envJson,
    assetsGroup: null,
    stageTimingsJson: "{}",
  }, context.now);

  if (created && isAdmin) {
    await (await auditStatement(context, "RESUBMIT_CLI_TASK", "cli_task", row.task_id, {
      summary: {source_task_id: source.task_id, version_id: source.version_id, user_id: userId, pool},
    })).run();
  }
  return {created, source_task_id: source.task_id, task: await formatSingleTask(db, row, context)};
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
    return {ok: true, status: "NOOP" as const, reason: "ALREADY_AT_HEAD", from_pos: 1, to_pos: 1, swapped_task_id: null};
  }

  const predecessor = queued[index - 1];
  const matchPair = "status = 'queued' AND ((task_id = ? AND queue_priority = ?) OR (task_id = ? AND queue_priority = ?))";
  const updateResult = await db.prepare(`
    UPDATE cli_tasks
    SET queue_priority = CASE task_id WHEN ? THEN ? WHEN ? THEN ? END, updated_at = ?
    WHERE ${matchPair}
      AND (SELECT COUNT(*) FROM cli_tasks WHERE ${matchPair}) = 2
  `).bind(
    task.task_id, predecessor.queue_priority,
    predecessor.task_id, task.queue_priority,
    context.now,
    task.task_id, task.queue_priority,
    predecessor.task_id, predecessor.queue_priority,
    task.task_id, task.queue_priority,
    predecessor.task_id, predecessor.queue_priority,
  ).run();
  if (updateResult.meta.changes !== 2) {
    throw new HttpError(409, "TASK_STATE_CONFLICT", "Queue order changed concurrently");
  }

  await (await auditStatement(context, "MOVE_UP_CLI_TASK", "cli_task", id, {
    summary: {pool: task.pool, from_pos: index + 1, to_pos: index, swapped_task_id: predecessor.task_id},
  })).run();
  return {
    ok: true,
    status: "APPLIED" as const,
    from_pos: index + 1,
    to_pos: index,
    swapped_task_id: predecessor.task_id,
  };
}

export async function setCliTaskTimeout(context: Context, taskId: string, input: Record<string, unknown>) {
  const actor = context.principal;
  if (!actor) {
    throw new HttpError(403, "ADMIN_REQUIRED", "Admin authentication is required to override task timeout");
  }
  const id = string(taskId, "task_id", 128, RUN_ID);
  const targetAdmin = input.timeout_minute === null
    ? null
    : integer(input.timeout_minute, "timeout_minute", 1, MAX_TIMEOUT_MINUTE);

  const db = context.env.DB;
  const pools = await loadLatestPools(db);
  const poolOwners = poolOwnersFrom(pools);

  for (let attempt = 0; attempt < REPORT_CAS_ATTEMPTS; attempt += 1) {
    const task = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
    if (!task) throw new HttpError(404, "TASK_NOT_FOUND");
    if (TERMINAL_STATUSES.has(task.status)) {
      throw new HttpError(409, "TASK_STATE_CONFLICT", `Task ${id} is already in terminal state ${task.status}`);
    }

    const prevAdmin = task.admin_timeout_minute ?? null;
    if (prevAdmin === targetAdmin) {
      return {
        ok: true,
        status: "NOOP" as const,
        task: await formatSingleTask(db, task, context, {includeTimeoutChanges: true}, poolOwners, pools),
      };
    }

    const requestedMin = task.requested_timeout_minute ?? task.timeout_minute;
    const poolCfg = Object.hasOwn(pools, task.pool) ? pools[task.pool] : undefined;
    const inFlight = RUNNING_STATUSES.has(task.status);
    let fromEffective: number;
    let toEffective: number;
    let nextTimeoutMinute: number;
    let elapsedSec: number | null;
    if (inFlight) {
      fromEffective = prevAdmin ?? task.timeout_minute;
      const fallbackMin = Math.min(requestedMin, resolveEffectiveTimeoutLimitMin(poolCfg?.qrun_policy, task.started_at ?? context.now));
      toEffective = targetAdmin ?? fallbackMin;
      nextTimeoutMinute = toEffective;
      elapsedSec = task.started_at != null ? Math.max(0, context.now - task.started_at) : null;
    } else {
      const policyLimit = resolveEffectiveTimeoutLimitMin(poolCfg?.qrun_policy, context.now);
      fromEffective = prevAdmin ?? Math.min(requestedMin, policyLimit);
      toEffective = targetAdmin ?? Math.min(requestedMin, policyLimit);
      nextTimeoutMinute = task.timeout_minute;
      elapsedSec = null;
    }

    const prevCount = Number(task.timeout_change_count ?? 0);
    const nextAdminBy = targetAdmin === null ? null : actor.username;
    const nextAdminAt = targetAdmin === null ? null : context.now;

    const batchResults = await db.batch([
      db.prepare(`
        UPDATE cli_tasks
        SET admin_timeout_minute=?, admin_timeout_by=?, admin_timeout_at=?,
            timeout_minute=?, timeout_change_count=?, updated_at=?
        WHERE task_id=? AND status=? AND updated_at=? AND timeout_change_count=?
      `).bind(
        targetAdmin, nextAdminBy, nextAdminAt,
        nextTimeoutMinute, prevCount + 1, context.now,
        id, task.status, task.updated_at, prevCount,
      ),
      db.prepare(`
        INSERT INTO cli_task_timeout_changes(
          task_id, actor_username, actor_role, task_status,
          from_admin_minute, to_admin_minute, from_effective_minute, to_effective_minute,
          elapsed_sec, created_at
        )
        SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        WHERE changes() = 1
      `).bind(
        id, actor.username, actor.role, task.status,
        prevAdmin, targetAdmin, fromEffective, toEffective,
        elapsedSec, context.now,
      ),
    ]);

    if (batchResults[0].meta.changes === 1) {
      await (await auditStatement(context, "SET_TASK_TIMEOUT", "cli_task", id, {
        summary: {
          pool: task.pool,
          task_status: task.status,
          from_admin_minute: prevAdmin,
          to_admin_minute: targetAdmin,
          from_effective_minute: fromEffective,
          to_effective_minute: toEffective,
          elapsed_sec: elapsedSec,
        },
      })).run();
      const updated = await db.prepare("SELECT * FROM cli_tasks WHERE task_id=?").bind(id).first<CliTaskRow>();
      return {
        ok: true,
        status: "APPLIED" as const,
        task: await formatSingleTask(db, updated ?? task, context, {includeTimeoutChanges: true}, poolOwners, pools),
      };
    }
  }

  throw new HttpError(409, "TASK_STATE_CONFLICT", `Task ${id} changed concurrently`);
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
    ? (input.result_dir == null ? null : nonEmptyNoCtrl(input.result_dir, "result_dir", 512))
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
    const requestedMin = task.requested_timeout_minute ?? task.timeout_minute;
    const adminMin = task.admin_timeout_minute ?? null;
    const nextTimeoutMinute = enteringRunning
      ? (adminMin ?? await clampTaskTimeoutMinute(db, task.pool, requestedMin, context.now))
      : (nextStatus === "queued" ? requestedMin : (adminMin ?? task.timeout_minute));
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
    const prevChangeCount = Number(task.timeout_change_count ?? 0);

    const runningCapClause = enteringRunning
      ? " AND (SELECT COUNT(*) FROM cli_tasks WHERE user_id=? AND status IN ('staging', 'running', 'cancelling') AND task_id<>?) < ?"
      : "";
    const updateResult = await db.prepare(`
      UPDATE cli_tasks
      SET status=?, timeout_minute=?, allocated_nodes_json=?, exit_codes_json=?, result_dir=?, assets_group=?, stage_timings_json=?,
          started_at=?, finished_at=?, updated_at=?
      WHERE task_id=? AND status=? AND timeout_change_count=?${runningCapClause}
    `).bind(
      nextStatus,
      nextTimeoutMinute,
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
      prevChangeCount,
      ...(enteringRunning ? [task.user_id, task.task_id, MAX_RUNNING_PER_USER] : []),
    ).run();

    if (updateResult.meta.changes === 1) {
      return {
        ok: true,
        status: nextStatus,
        cancel_requested: nextStatus === "cancelling",
        timeout_minute: nextTimeoutMinute,
        admin_timeout_minute: adminMin,
      };
    }

    const latest = await db.prepare("SELECT status, timeout_change_count FROM cli_tasks WHERE task_id=?")
      .bind(id).first<{status: CliTaskStatus; timeout_change_count: number}>();
    if (!latest) throw new HttpError(404, "TASK_NOT_FOUND");
    if (enteringRunning && latest.status === task.status && Number(latest.timeout_change_count ?? 0) === prevChangeCount) {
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
    return {...spec, count: 0, p50: null, p95: null, sla_pass: null};
  }
  const sorted = [...values].sort((a, b) => a - b);
  const p95 = percentile(sorted, 0.95);
  return {...spec, count: sorted.length, p50: percentile(sorted, 0.5), p95, sla_pass: p95 <= spec.sla_ms};
}

export async function getCliTaskTimings(context: Context): Promise<TaskTimingsSummary> {
  const params = context.url.searchParams;
  const poolParam = params.get("pool")?.trim() || null;
  const limitRaw = params.get("limit");

  if (poolParam && !POOL.test(poolParam)) throw new HttpError(400, "INVALID_POOL");
  const limit = limitRaw == null || limitRaw === "" ? 50 : Number(limitRaw);
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > MAX_LIST_LIMIT) throw new HttpError(400, "INVALID_LIMIT");

  const whereSql = poolParam ? "WHERE pool=?" : "";
  const binds = poolParam ? [poolParam, limit] : [limit];
  const {results: rows} = await context.env.DB.prepare(`
    SELECT stage_timings_json
    FROM cli_tasks
    ${whereSql}
    ORDER BY COALESCE(finished_at, updated_at, created_at) DESC, created_at DESC, task_id DESC
    LIMIT ?
  `).bind(...binds).all<{stage_timings_json: string}>();

  const stageValues: Record<StageTimingKey, number[]> = {
    submit_ms: [],
    stage_a_ms: [],
    stage_b_ms: [],
    stage_c_ms: [],
  };
  for (const row of rows) {
    const timings = safeParseJson<Record<string, number>>(row.stage_timings_json, {});
    for (const spec of STAGE_TIMING_SPECS) {
      const value = timings[spec.key];
      if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
        stageValues[spec.key].push(value);
      }
    }
  }

  const stages = Object.fromEntries(
    STAGE_TIMING_SPECS.map(spec => [spec.key, computeStageStats(spec, stageValues[spec.key])]),
  ) as Record<StageTimingKey, StageTimingStats>;

  return {sample_tasks: rows.length, stages, now: context.now};
}
