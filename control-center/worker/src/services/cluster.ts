import {type Context, HttpError} from "../router";
import type {SqlStatement, SqlStore} from "../storage/sqlStore";
import type {ClusterPreview, HostQrunRuntime, QrunPolicy, SchedulingMode, TargetSchedulingMode, WorkerId} from "../types/api";
import {auditStatement} from "./audit";
import {pepper} from "./auth";
import {
  aggregateHealth, type AgentRuntimeConfig, type GroupRow, groups, hostRuntimeEnabled, isPoolVisible, OBSERVE_ONLY_NODE_MODES,
  offline, overlaps, peerPoolName, type Pool, type PoolGroup, type PoolNode, type Pools, projectDevice, type RawAllocation,
  resolveNodeSchedulingMode, resolvePairedPoolName, SCHEDULING_MODES, type WorkerRow,
} from "./deviceState";
import {hmac, safeHashEqual, sha256} from "../utils/crypto";
import {nodeIdentity} from "../utils/mask";
import {
  array, ASSETS_GROUP, CLI_IMAGE_REF, CLI_USER_ID, devices, hostId, integer, invalid, member, object, POOL, string,
} from "../utils/validate";

const ZONES = ["blue", "yellow"] as const;
const ACTIVE = ["RESERVED", "STAGING", "RUNNING", "CLEANING"];
const ALIAS = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,100}$/;
const HEX = /^[a-f0-9]{64}$/;
const STAGE_ROOT = /^\/[A-Za-z0-9_./-]{1,200}$/;
const ENV_KEY = /^[A-Za-z_][A-Za-z0-9_]{0,127}$/;
const FORBIDDEN_BUILD_ARG_KEYS = new Set(["BASH_ENV", "ENV", "SHELLOPTS", "IFS"]);
const RESERVED_RUNTIME_ENV_KEYS = new Set([
  "ASCEND_RT_VISIBLE_DEVICES", "ASCEND_SET_ENV_PATH", "CKPT_SAVE_LOAD_PATH",
  "GLOO_SOCKET_IFNAME", "HCCL_IF_IP", "HCCL_SOCKET_IFNAME",
  "LITE_CI_JOB_ID", "NGPU", "NNODES", "NODE_IPS", "NODE_RANK",
]);
const MODE_TRANSITIONS: Record<SchedulingMode, Record<TargetSchedulingMode, SchedulingMode | "MODE_ALREADY_ACTIVE" | "MODE_TRANSITION_IN_PROGRESS">> = {
  qrun: {qrun: "MODE_ALREADY_ACTIVE", "lite-actions": "draining_to_la", manual: "draining_to_manual"},
  draining_to_la: {qrun: "qrun", "lite-actions": "MODE_TRANSITION_IN_PROGRESS", manual: "draining_to_manual"},
  "lite-actions": {qrun: "draining_to_qrun", "lite-actions": "MODE_ALREADY_ACTIVE", manual: "draining_to_manual"},
  draining_to_qrun: {qrun: "MODE_TRANSITION_IN_PROGRESS", "lite-actions": "lite-actions", manual: "draining_to_manual"},
  manual: {qrun: "qrun", "lite-actions": "lite-actions", manual: "MODE_ALREADY_ACTIVE"},
  draining_to_manual: {qrun: "draining_to_qrun", "lite-actions": "draining_to_la", manual: "MODE_TRANSITION_IN_PROGRESS"},
};
type Revision = {revision: number; config_json: string; sha256: string};
type ImpactGroup = ClusterPreview["affected_groups"][number] & {paused: boolean; scheduling_mode: SchedulingMode};
type Edit = Awaited<ReturnType<typeof plan>>;
const GROUP_KEY = ["pool_name","worker_id","host_id","devices"] as const;
const configTag = (pool: Pool, node: PoolNode, group: PoolGroup) =>
  Boolean(pool.enabled === false || pool.paused || node.paused || group.paused);

function groupKey(item: ImpactGroup) {
  return JSON.stringify(GROUP_KEY.map(key => item[key]));
}

function configGroups(pools: Pools): ImpactGroup[] {
  return Object.entries(pools).flatMap(([pool_name, pool]) => groups(pool).map(({node, group}) => ({
    worker_id: pool.owner, pool_name, host_id: node.host_id, devices: [...group.devices].sort((a,b) => a-b),
    paused: configTag(pool, node, group),
    scheduling_mode: resolveNodeSchedulingMode(pool, node),
  })));
}

type DrainTarget = {
  worker_id: WorkerId;
  scope: "pool" | "node" | "device_group";
  pool_name: string;
  host_id: string | null;
  devices: number[] | null;
  target_key: string;
};

function drainTarget(pools: Pools, input: Record<string, unknown>): DrainTarget {
  const pool_name = string(input.pool, "pool", 64, POOL);
  const pool = pools[pool_name];
  if (!pool) throw new HttpError(404, "POOL_NOT_FOUND");
  const op = member(input.op, "operation", ["DRAIN", "RESUME", "DELETE_POOL", "DELETE_NODE", "DELETE_DEVICE_GROUP"] as const);
  const scope = op === "DELETE_POOL" ? "pool" : op === "DELETE_NODE" ? "node" :
    op === "DELETE_DEVICE_GROUP" ? "device_group" : member(input.scope, "scope", ["pool", "node", "device_group"] as const);
  const host_id = scope === "pool" ? null : hostId(input.host_id);
  const devicesValue = scope === "device_group" ? devices(input.devices) : null;
  const target_key = JSON.stringify([pool.owner, scope, pool_name, host_id, devicesValue]);
  return {worker_id: pool.owner, scope, pool_name, host_id, devices: devicesValue, target_key};
}

function paused(value: Record<string, unknown>) {
  if ("paused" in value && value.paused !== true) invalid("paused must be true when present");
}

function validateEnvMap(
  raw: unknown,
  context: string,
  opts: {
    field: string;
    maxEntries: number;
    maxValLen: number;
    forbiddenKeys: ReadonlySet<string>;
    rejectShellSub?: boolean;
  },
) {
  const env = object(raw, opts.field);
  const entries = Object.entries(env);
  if (entries.length > opts.maxEntries) invalid(`${context} ${opts.field}`);
  for (const [key, val] of entries) {
    const badCtrl = opts.rejectShellSub
      ? /[\x00-\x1f\x7f]/.test(String(val)) || String(val).includes("$(") || String(val).includes("`")
      : /[\0\n\r]/.test(String(val));
    if (
      !ENV_KEY.test(key)
      || (opts.rejectShellSub && key.startsWith("BASH_FUNC_"))
      || opts.forbiddenKeys.has(key)
      || typeof val !== "string"
      || val.length > opts.maxValLen
      || badCtrl
    ) {
      invalid(`${context} ${opts.field} entry: ${key}`);
    }
  }
}

function validateRuntimeEnv(raw: unknown, context: string) {
  validateEnvMap(raw, context, {
    field: "runtime_env",
    maxEntries: 64,
    maxValLen: 1024,
    forbiddenKeys: RESERVED_RUNTIME_ENV_KEYS,
  });
}

export function validateQrunPolicy(raw: unknown): QrunPolicy {
  const policy = object(raw, "qrun_policy");
  if (Object.keys(policy).some(key => !["day_timeout_min", "night_timeout_min", "night_start_hour", "night_end_hour"].includes(key))) {
    invalid("qrun_policy fields");
  }
  return {
    day_timeout_min: integer(policy.day_timeout_min, "day_timeout_min", 1, 1440),
    night_timeout_min: integer(policy.night_timeout_min, "night_timeout_min", 1, 1440),
    night_start_hour: integer(policy.night_start_hour, "night_start_hour", 0, 23),
    night_end_hour: integer(policy.night_end_hour, "night_end_hour", 0, 23),
  };
}

function validateCommonFields(target: Record<string, unknown>, context: string, observeOnly = false, isPool = false) {
  if (target.qrun_policy !== undefined) target.qrun_policy = validateQrunPolicy(target.qrun_policy);
  if (target.qrun_only !== undefined && typeof target.qrun_only !== "boolean") invalid(`${context} qrun_only`);
  if (target.scheduling_mode !== undefined) {
    const mode = member(target.scheduling_mode, "scheduling_mode", SCHEDULING_MODES);
    if (observeOnly) {
      if (isPool && mode !== "qrun") invalid("observe_only pool cannot leave qrun scheduling_mode");
      if (!isPool && !OBSERVE_ONLY_NODE_MODES.has(mode)) invalid("observe_only node cannot enter lite-actions scheduling_mode");
    }
    target.scheduling_mode = mode;
  }
  if (target.assets_group !== undefined) string(target.assets_group, `${context} assets_group`, 64, ASSETS_GROUP);
}

function validateAgentRuntime(raw: unknown, context: string): AgentRuntimeConfig {
  const cfg = object(raw, "agent_runtime");
  const allowed = ["user", "default_image_ref", "build_args"];
  if (Object.keys(cfg).some(key => !allowed.includes(key))) invalid(`${context} agent_runtime fields`);
  string(cfg.user, `${context} agent_runtime user`, 64, CLI_USER_ID);
  if (cfg.default_image_ref !== undefined) {
    string(cfg.default_image_ref, `${context} agent_runtime default_image_ref`, 512, CLI_IMAGE_REF);
  }
  if (cfg.build_args !== undefined) {
    validateEnvMap(cfg.build_args, context, {
      field: "agent_runtime build_args",
      maxEntries: 128,
      maxValLen: 4096,
      forbiddenKeys: FORBIDDEN_BUILD_ARG_KEYS,
      rejectShellSub: true,
    });
  }
  return cfg as unknown as AgentRuntimeConfig;
}

function validatePoolExtras(pool: Record<string, unknown>) {
  validateCommonFields(pool, "pool", Boolean(pool.observe_only), true);
  if (pool.stage_root !== undefined) {
    const raw = typeof pool.stage_root === "string" ? pool.stage_root : "";
    const normalized = raw.replace(/\/+$/, "");
    if (!raw || raw.includes("//") || !normalized || !STAGE_ROOT.test(normalized)
      || normalized.split("/").slice(1).some(part => !part || part === "." || part === "..")) {
      invalid("pool stage_root");
    }
  }
  if (pool.stage_min_free_gb !== undefined) integer(pool.stage_min_free_gb, "pool stage_min_free_gb", 0, 1000000);
  if (pool.stage_retention_days !== undefined) integer(pool.stage_retention_days, "pool stage_retention_days", 1, 3650);
  if (pool.runtime_env !== undefined) validateRuntimeEnv(pool.runtime_env, "pool");
  if (pool.agent_runtime !== undefined) {
    if (pool.observe_only) invalid("observe_only pool cannot enable agent_runtime");
    validateAgentRuntime(pool.agent_runtime, "pool");
  }
}

function validateGroup(raw: unknown, inventory: number[]): PoolGroup {
  const group = object(raw, "allocation_group");
  paused(group);
  const ids = devices(group.devices);
  if (ids.some(id => !inventory.includes(id))) invalid("device group outside inventory");
  if (typeof group.verified !== "boolean") invalid("group verified");
  if (Object.keys(group).some(key => !["devices", "verified", "paused"].includes(key))) invalid("group fields");
  return {...group, devices: ids, verified: group.verified} as PoolGroup;
}
function validateNode(raw: unknown, requireFingerprint: boolean, observeOnly = false) {
  const node = object(raw, "node");
  const allowed = ["host_id","ssh","host_ssh","broadcast_ssh","node_ip","network_interface","device_ids","allocation_groups",
    "capabilities","machine_fingerprint","environments","paused","occupancy_policy","priority","pythonpath","qrun_policy","qrun_only",
    "scheduling_mode","assets_group"];
  if (Object.keys(node).some(key => !allowed.includes(key))) invalid("node fields");
  paused(node);
  validateCommonFields(node, "node", observeOnly);
  hostId(node.host_id);
  string(node.ssh, "ssh", 101, ALIAS);
  if (node.host_ssh != null) string(node.host_ssh, "host_ssh", 101, ALIAS);
  if (node.broadcast_ssh != null) for (const alias of array(node.broadcast_ssh, "broadcast_ssh", 32)) string(alias, "broadcast SSH", 101, ALIAS);
  if (node.node_ip != null || requireFingerprint) {
    const ip = string(node.node_ip, "node_ip", 15, /^\d{1,3}(?:\.\d{1,3}){3}$/);
    hostId(ip + ":22");
  }
  if (node.network_interface != null || requireFingerprint) string(node.network_interface, "network_interface", 32, /^[a-zA-Z0-9_.-]+$/);
  const inventory = devices(node.device_ids);
  const allocation = array(node.allocation_groups, "allocation_groups", 64);
  const seen = new Set<string>();
  for (const raw of allocation) {
    const key = JSON.stringify(validateGroup(raw, inventory).devices);
    if (seen.has(key)) invalid("duplicate allocation group");
    seen.add(key);
  }
  if (requireFingerprint || node.machine_fingerprint !== undefined) string(node.machine_fingerprint, "machine fingerprint", 64, HEX);
  if (node.occupancy_policy !== undefined) member(node.occupancy_policy, "occupancy_policy", ["wait","preempt"] as const);
  if (node.pythonpath != null) string(node.pythonpath, "pythonpath", 512, /^\/[^:\r\n\0]+$/);
  if (node.priority != null) integer(node.priority, "priority", -10000, 10000);
  if (node.capabilities != null) {
    const entries = array(node.capabilities, "capabilities", 3);
    if (new Set(entries).size !== entries.length) invalid("duplicate capabilities");
    entries.forEach(kind => member(kind, "capability", ["train","npu_smoke","cli"] as const));
  }
  for (const [name, unknown] of Object.entries(object(node.environments ?? {}, "environments"))) {
    string(name, "environment name", 128, /^[A-Za-z0-9_.:-]+$/);
    const env = object(unknown, "environment");
    if (Object.keys(env).some(key => !["container_id","image_id","image_ref"].includes(key))) invalid("environment fields");
    string(env.container_id, "container id", 64, HEX);
    string(env.image_id, "image id", 71, /^sha256:[a-f0-9]{64}$/);
    string(env.image_ref, "image ref", 256, /^[A-Za-z0-9._:/@-]+$/);
  }
  return node as unknown as PoolNode;
}

function validatePools(pools: Pools) {
  if (Object.keys(pools).length > 32) invalid("too many pools");
  const hosts = new Set<string>();
  const fingerprints = new Set<string>();
  for (const [name, pool] of Object.entries(pools)) {
    string(name, "pool", 64, /^[a-zA-Z0-9_.-]+$/);
    paused(pool);
    member(pool.owner, "worker", ZONES);
    const type = member(pool.type, "pool type", ["ascend-a3", "ascend-a5"] as const);
    if (pool.process_indexing !== (type === "ascend-a3" ? "card-die" : "card")) invalid("process_indexing");
    if (typeof pool.enabled !== "boolean" || (pool.force_reclaim !== undefined && typeof pool.force_reclaim !== "boolean")
      || (pool.observe_only !== undefined && typeof pool.observe_only !== "boolean")) {
      invalid("pool flags");
    }
    if (pool.observe_only === true && pool.enabled !== false) invalid("observe_only pool must have enabled=false");
    if (pool.visibility !== undefined) member(pool.visibility, "visibility", ["public", "authenticated"] as const);
    validatePoolExtras(pool);
    const allowed = ["type","owner","enabled","paused","observe_only","visibility","qrun_policy","qrun_only","scheduling_mode",
      "stage_root","stage_min_free_gb","stage_retention_days","runtime_env","agent_runtime","assets_group","force_reclaim",
      "process_indexing","nodes","max_jobs_per_host","notes","verified_multinode_allocations","default_docker"];
    if (Object.keys(pool).some(key => !allowed.includes(key))) invalid("pool fields");
    if (pool.max_jobs_per_host != null) integer(pool.max_jobs_per_host, "max_jobs_per_host", 1, 64);
    if (pool.default_docker !== undefined) string(pool.default_docker, "default_docker", 128, /^[A-Za-z0-9_.:-]+$/);
    if (pool.notes != null) string(pool.notes, "notes", 2048);
    const groupsByNode = new Map<string, Set<string>>();
    for (const raw of array(pool.nodes, "nodes", 64)) {
      const node = validateNode(raw, false, Boolean(pool.observe_only));
      if (hosts.has(node.host_id) || (node.machine_fingerprint && fingerprints.has(node.machine_fingerprint))) {
        throw new HttpError(409, "DUPLICATE_NODE");
      }
      hosts.add(node.host_id);
      if (node.machine_fingerprint) fingerprints.add(node.machine_fingerprint);
      groupsByNode.set(node.host_id, new Set(node.allocation_groups?.filter(group => group.verified)
        .map(group => JSON.stringify(group.devices)) ?? []));
    }
    for (const raw of array(pool.verified_multinode_allocations ?? [], "multi-node allocations", 96)) {
      const bundle = array(raw, "bundle", 16);
      if (bundle.length < 2) invalid("multi-node bundle");
      const used = new Set<string>();
      for (const row of bundle) {
        const entry = object(row, "bundle group");
        const host = hostId(entry.host_id);
        devices(entry.devices);
        if (used.has(host) || !groupsByNode.get(host)?.has(JSON.stringify(entry.devices))) invalid("multi-node unverified group");
        used.add(host);
      }
    }
  }
}

type ClusterOp = "PAUSE" | "RESUME" | "DRAIN" | "ADD_POOL" | "ADD_NODE" | "ADD_DEVICE_GROUP" |
  "DELETE_POOL" | "DELETE_NODE" | "DELETE_DEVICE_GROUP" | "SET_OCCUPANCY_POLICY" | "SET_QRUN_POLICY" | "SET_QRUN_ONLY" |
  "SET_SCHEDULING_MODE" | "SET_AGENT_RUNTIME";

function resolveQrunOnlyFlag(input: Record<string, unknown>): boolean {
  const raw = input.qrun_only !== undefined
    ? input.qrun_only
    : (input.value && typeof input.value === "object" && !Array.isArray(input.value)
      ? (input.value as Record<string, unknown>).qrun_only
      : input.value);
  if (typeof raw !== "boolean") invalid("qrun_only");
  return raw;
}

type PoolNodeMigration = {fromPool: string; toPool: string; hostId: string};

/** Reuse DELETE_NODE + ADD_NODE to move one node cleanly between paired pools. */
function migrateNodeBetweenPools(
  pools: Pools,
  fromPool: string,
  toPool: string,
  targetHostId: string,
  nextMode: SchedulingMode,
): Pools {
  const sourcePool = Object.hasOwn(pools, fromPool) ? pools[fromPool] : undefined;
  const destPool = Object.hasOwn(pools, toPool) ? pools[toPool] : undefined;
  if (!sourcePool || !destPool) throw new HttpError(404, "POOL_NOT_FOUND");
  const existing = sourcePool.nodes.find(item => item.host_id === targetHostId);
  if (!existing) throw new HttpError(404, "NODE_NOT_FOUND");
  if (destPool.nodes.some(item => item.host_id === targetHostId)) {
    throw new HttpError(409, "NODE_EXISTS");
  }
  const migratedNode = structuredClone(existing);
  migratedNode.scheduling_mode = nextMode;
  if (destPool.observe_only) {
    migratedNode.qrun_only = true;
  } else {
    delete migratedNode.qrun_only;
  }
  const afterDelete = operate(pools, {op: "DELETE_NODE", pool: fromPool, host_id: targetHostId}).pools;
  return operate(afterDelete, {op: "ADD_NODE", pool: toPool, value: migratedNode}).pools;
}

function nodeMigrationStatements(db: SqlStore, migrations: readonly PoolNodeMigration[]): SqlStatement[] {
  return migrations.flatMap(m => [
    db.prepare("DELETE FROM host_runtime_states WHERE pool_name=? AND host_id=?").bind(m.fromPool, m.hostId),
    db.prepare("DELETE FROM device_group_states WHERE pool_name=? AND host_id=?").bind(m.fromPool, m.hostId),
  ]);
}

function operate(
  old: Pools,
  input: Record<string, unknown>,
  drainingNextMode?: SchedulingMode,
): {
  pools: Pools;
  operationSummary: Record<string, unknown>;
  migration?: PoolNodeMigration | null;
  missingFingerprint?: boolean;
} {
  const pools = structuredClone(old);
  const op = member(input.op, "operation", ["PAUSE","RESUME","DRAIN","ADD_POOL","ADD_NODE","ADD_DEVICE_GROUP",
    "DELETE_POOL","DELETE_NODE","DELETE_DEVICE_GROUP","SET_OCCUPANCY_POLICY","SET_QRUN_POLICY","SET_QRUN_ONLY",
    "SET_SCHEDULING_MODE","SET_AGENT_RUNTIME"] as const) as ClusterOp;
  const name = string(input.pool, "pool", 64, POOL);
  if (!name || ["__proto__","constructor","prototype"].includes(name)) invalid("pool");
  const pool = Object.hasOwn(pools, name) ? pools[name] : undefined;
  if (op === "ADD_POOL") {
    if (pool) throw new HttpError(409, "POOL_EXISTS");
    const value = object(input.value, "pool value");
    for (const node of array(value.nodes, "nodes", 64)) validateNode(node, !value.observe_only, Boolean(value.observe_only));
    pools[name] = value as unknown as Pool;
    return {pools, operationSummary: {op, pool: name}};
  }
  if (!pool) throw new HttpError(404, "POOL_NOT_FOUND");
  if (op === "ADD_NODE") {
    const node = validateNode(input.value, !pool.observe_only, Boolean(pool.observe_only));
    if (pool.nodes.some(item => item.host_id === node.host_id)) throw new HttpError(409, "NODE_EXISTS");
    pool.nodes.push(node);
    return {pools, operationSummary: {op, pool: name, host_id: node.host_id}};
  }
  if (op === "DELETE_POOL") {
    delete pools[name];
    return {pools, operationSummary: {op, pool: name}};
  }
  if (op === "SET_AGENT_RUNTIME") {
    const raw = input.agent_runtime !== undefined ? input.agent_runtime : input.value;
    if (raw === null) {
      delete pool.agent_runtime;
      return {pools, operationSummary: {op, pool: name, agent_runtime: null}};
    }
    if (pool.observe_only) throw new HttpError(409, "OBSERVE_ONLY_POOL");
    const validated = validateAgentRuntime(raw, "pool");
    pool.agent_runtime = validated;
    return {pools, operationSummary: {op, pool: name, agent_runtime: validated}};
  }
  if (op === "SET_SCHEDULING_MODE") {
    if (input.scope !== undefined && input.scope !== "node") invalid("scope");
    const targetHost = hostId(input.host_id);
    const node = pool.nodes.find(item => item.host_id === targetHost);
    if (!node) throw new HttpError(404, "NODE_NOT_FOUND");
    const targetMode = member(input.mode, "mode", ["qrun", "lite-actions", "manual"] as const);
    const targetPool = resolvePairedPoolName(pools, name, targetMode);
    if (pool.observe_only && targetMode === "lite-actions" && !targetPool) {
      throw new HttpError(409, "OBSERVE_ONLY_POOL");
    }
    const current = resolveNodeSchedulingMode(pool, node);
    const nextMode = drainingNextMode ?? MODE_TRANSITIONS[current][targetMode];
    if (nextMode === "MODE_ALREADY_ACTIVE" || nextMode === "MODE_TRANSITION_IN_PROGRESS") {
      throw new HttpError(409, nextMode);
    }
    if (targetPool && pools[targetPool].nodes.some(item => item.host_id === targetHost)) {
      throw new HttpError(409, "NODE_EXISTS");
    }
    const missingFingerprint = targetMode === "lite-actions" && !node.machine_fingerprint;
    const migration = targetPool ? {fromPool: name, toPool: targetPool, hostId: targetHost} : null;
    const summaryBase = {
      op, pool: name, scope: "node", host_id: targetHost, mode: targetMode, from_mode: current, next_mode: nextMode,
      ...(migration ? {migrate_from_pool: migration.fromPool, migrate_to_pool: migration.toPool} : {}),
    };
    if (migration && nextMode === targetMode && !missingFingerprint) {
      const migrated = migrateNodeBetweenPools(pools, migration.fromPool, migration.toPool, targetHost, nextMode);
      return {pools: migrated, operationSummary: summaryBase, migration};
    }
    node.scheduling_mode = missingFingerprint ? current : nextMode;
    return {pools, operationSummary: summaryBase, migration, missingFingerprint};
  }
  if (op === "SET_QRUN_POLICY" || op === "SET_QRUN_ONLY") {
    if (op === "SET_QRUN_ONLY" && !pool.observe_only) throw new HttpError(403, "OBSERVE_ONLY_REQUIRED");
    const policyScope = member(input.scope, "scope", ["pool", "node"] as const);
    const isOnly = op === "SET_QRUN_ONLY";
    const field = isOnly ? "qrun_only" : "qrun_policy";
    const value = isOnly ? resolveQrunOnlyFlag(input) : validateQrunPolicy(input.qrun_policy ?? input.value);
    const clearOverrides = isOnly ? input.clear_node_overrides !== false : input.clear_node_overrides === true;
    let targetHost: string | undefined;
    if (policyScope === "pool") {
      pool[field] = value as never;
      if (clearOverrides) for (const item of pool.nodes) delete item[field];
    } else {
      targetHost = hostId(input.host_id);
      const node = pool.nodes.find(item => item.host_id === targetHost);
      if (!node) throw new HttpError(404, "NODE_NOT_FOUND");
      node[field] = value as never;
    }
    return {
      pools,
      operationSummary: {op, pool: name, scope: policyScope, ...(targetHost ? {host_id: targetHost} : {}), [field]: value},
    };
  }

  const scope = op === "PAUSE" || op === "RESUME" || op === "DRAIN"
    ? member(input.scope, "scope", ["pool","node","device_group"] as const)
    : op === "DELETE_NODE" || op === "SET_OCCUPANCY_POLICY" ? "node" : "device_group";
  let target: Pool | PoolNode | PoolGroup = pool;
  let targetHost: string | undefined;
  if (scope !== "pool") {
    const host = hostId(input.host_id);
    targetHost = host;
    const node = pool.nodes.find(item => item.host_id === host);
    if (!node) throw new HttpError(404, "NODE_NOT_FOUND");
    target = node;
    if (op === "ADD_DEVICE_GROUP") {
      (node.allocation_groups ??= []).push(validateGroup(input.value, node.device_ids ?? []));
      return {pools, operationSummary: {op, pool: name, scope, host_id: host}};
    }
    if (op === "SET_OCCUPANCY_POLICY") {
      const policy = member(
        input.occupancy_policy ?? object(input.value, "occupancy_policy").occupancy_policy,
        "occupancy_policy",
        ["wait", "preempt"] as const,
      );
      node.occupancy_policy = policy;
      return {pools, operationSummary: {op, pool: name, scope, host_id: host, occupancy_policy: policy}};
    }
    if (op === "DELETE_NODE") {
      pool.nodes = pool.nodes.filter(item => item !== node);
      pool.verified_multinode_allocations = pool.verified_multinode_allocations?.filter(bundle => !bundle.some(part => part.host_id === host));
      return {pools, operationSummary: {op, pool: name, scope, host_id: host}};
    }
    if (scope === "device_group") {
      const wanted = JSON.stringify(devices(input.devices));
      const group = node.allocation_groups?.find(item => JSON.stringify([...item.devices].sort((a,b) => a-b)) === wanted);
      if (!group) throw new HttpError(404, "GROUP_NOT_FOUND");
      target = group;
      if (op === "DELETE_DEVICE_GROUP") {
        node.allocation_groups = node.allocation_groups!.filter(item => item !== group);
        pool.verified_multinode_allocations = pool.verified_multinode_allocations?.filter(bundle =>
          !bundle.some(part => part.host_id === host && JSON.stringify([...part.devices].sort((a,b) => a-b)) === wanted));
        return {pools, operationSummary: {op, pool: name, scope, host_id: host}};
      }
    }
  }
  if (op === "PAUSE" || op === "DRAIN") {
    if (scope === "pool") {
      pool.enabled = false;
      delete pool.paused;
    } else {
      target.paused = true;
    }
  } else if (op === "RESUME") {
    if (scope === "pool") {
      if (pool.observe_only) throw new HttpError(409, "OBSERVE_ONLY_POOL");
      pool.enabled = true;
      delete pool.paused;
    } else {
      delete target.paused;
    }
  }
  return {pools, operationSummary: {op, pool: name, scope, ...(targetHost ? {host_id: targetHost} : {})}};
}

function assertMigration(effective: Pools, next: Pools) {
  const owners = new Map<string, WorkerId>();
  for (const pool of Object.values(effective)) for (const node of pool.nodes) {
    owners.set("host:" + node.host_id, pool.owner);
    if (node.machine_fingerprint) owners.set("fp:" + node.machine_fingerprint, pool.owner);
  }
  for (const pool of Object.values(next)) for (const node of pool.nodes) {
    const before = [owners.get("host:" + node.host_id), owners.get("fp:" + node.machine_fingerprint)];
    if (before.some(owner => owner && owner !== pool.owner)) throw new HttpError(409, "SOURCE_WORKER_NOT_DRAINED");
  }
}

async function plan(context: Context, input: Record<string, unknown>, rollback = false) {
  const db = context.env.DB;
  const base_revision = integer(input.base_revision, "base_revision", 1);
  const base = await db.prepare("SELECT revision,config_json FROM pools_configs ORDER BY revision DESC LIMIT 1").first<Revision>();
  if (!base || base_revision !== base.revision) throw new HttpError(409, "REVISION_CONFLICT");
  const old = JSON.parse(base.config_json) as Pools;
  let rollbackFrom: number | null = null;
  let next: Pools;
  let operationSummary: Record<string, unknown> | null = null;
  let migration: PoolNodeMigration | null = null;
  let missingFingerprint = false;
  const operation = rollback ? null : object(input.operation, "operation");
  const operationName = operation ? String(operation.op) : null;
  const target = operation && ["DRAIN", "RESUME", "DELETE_POOL", "DELETE_NODE", "DELETE_DEVICE_GROUP"].includes(operationName ?? "")
    ? drainTarget(old, operation) : null;
  if (rollback) {
    rollbackFrom = integer(input.target_revision, "target_revision", 1);
    const restored = await db.prepare("SELECT config_json FROM pools_configs WHERE revision=?").bind(rollbackFrom).first<string>("config_json");
    if (!restored) throw new HttpError(404, "CONFIG_NOT_FOUND");
    next = JSON.parse(restored);
  } else {
    const drainingNextMode = await resolveDrainingToManualNextMode(db, old, base.revision, operation!);
    ({pools: next, operationSummary, migration = null, missingFingerprint = false} = operate(old, operation!, drainingNextMode));
  }
  const immediateMigration = migration && !missingFingerprint && operationSummary?.next_mode === operationSummary?.mode ? migration : null;
  validatePools(next);
  assertMigration(old, next);
  const effective = await db.prepare(`
    WITH zones(id) AS (VALUES ('blue'),('yellow'))
    SELECT zones.id AS worker_id,p.config_json FROM zones LEFT JOIN workers w ON w.worker_id=zones.id
    JOIN pools_configs p ON p.revision=COALESCE(NULLIF(w.applied_rev,0),1)
  `).all<{worker_id: WorkerId; config_json: string}>();
  for (const {worker_id, config_json} of effective.results) {
    const owned = Object.fromEntries(Object.entries(JSON.parse(config_json) as Pools).filter(([,pool]) => pool.owner === worker_id));
    assertMigration(owned, next);
  }

  const before = configGroups(old);
  const after = configGroups(next);
  const prior = new Map(before.map(group => [groupKey(group), group]));
  const following = new Map(after.map(group => [groupKey(group), group]));
  const removed = before.filter(group => !following.has(groupKey(group)));
  const isDrain = operationName === "DRAIN";
  const matchesTarget = (group: ImpactGroup) => {
    if (!target || group.worker_id !== target.worker_id || group.pool_name !== target.pool_name) return false;
    if (target.scope === "pool") return true;
    if (target.scope === "node") return group.host_id === target.host_id;
    return group.host_id === target.host_id && JSON.stringify(group.devices) === JSON.stringify(target.devices);
  };
  const affected = [
    ...before.filter(group => {
      const nextGroup = following.get(groupKey(group));
      return !nextGroup || nextGroup.paused !== group.paused || nextGroup.scheduling_mode !== group.scheduling_mode
        || (isDrain && matchesTarget(group));
    }),
    ...after.filter(group => !prior.has(groupKey(group))),
  ];
  const affected_groups = affected.map(({paused: _, scheduling_mode: __, ...group}) => group);
  const affected_combinations = Object.entries(old).flatMap(([pool_name, pool]) =>
    (pool.verified_multinode_allocations ?? []).filter(bundle => affected.some(group =>
      group.pool_name === pool_name && overlaps(group.host_id, group.devices, bundle)))
      .map(bundle => ({pool_name, allocation: bundle})));
  const active_leases: string[] = [];
  const drain_cancel_tasks: string[] = [];
  const drain = new Map<WorkerId, string[]>();
  const blocking_reasons: string[] = [];
  if (affected.length) {
    const flags = await db.prepare("SELECT worker_id,pool_name,host_id,devices_json FROM device_group_states WHERE quarantined=1").all<{
      worker_id: WorkerId; pool_name: string; host_id: string; devices_json: string;
    }>();
    if (removed.some(group => flags.results.some(row => row.worker_id === group.worker_id &&
      row.pool_name === group.pool_name && row.host_id === group.host_id &&
      (JSON.parse(row.devices_json) as number[]).some(device => group.devices.includes(device))))) {
      blocking_reasons.push("NODE_QUARANTINED");
    }
    const info = await db.prepare(`
      SELECT a.task_uid,a.task_key,a.phase,a.worker_id,a.reporter_id,a.is_test,a.target_pool,a.allocation_json,q.candidate_group_idxs_json
      FROM tasks_active a LEFT JOIN queue_orders q ON q.task_uid=a.task_uid AND q.worker_id=a.worker_id
        AND q.pool_name=a.target_pool AND q.kind=a.kind ORDER BY a.task_uid
    `).all<{task_uid: string; task_key: string; phase: string; worker_id: WorkerId; reporter_id: string | null; is_test: number; target_pool: string;
      allocation_json: string; candidate_group_idxs_json: string | null}>();
    for (const row of info.results) {
      const relevant = affected.filter(group => group.worker_id === row.worker_id && group.pool_name === row.target_pool);
      if (!relevant.length) continue;
      if (ACTIVE.includes(row.phase) && relevant.some(group => overlaps(group.host_id, group.devices,
        JSON.parse(row.allocation_json) as RawAllocation[]))) {
        active_leases.push(row.task_uid);
      }
      if (row.phase !== "QUEUED") continue;
      const candidates = JSON.parse(row.candidate_group_idxs_json ?? "{}").options as number[][] | undefined;
      const oldPoolGroups = before.filter(group => group.pool_name === row.target_pool);
      const groupUnavailable = (member: ImpactGroup) => {
        const afterGroup = following.get(groupKey(member));
        return !afterGroup || (isDrain && afterGroup.paused);
      };
      const lostAll = candidates?.length
        ? candidates.every(bundle => bundle.some(index => {
            const member = oldPoolGroups[index];
            return member && groupUnavailable(member);
          }))
        : (isDrain && oldPoolGroups.length > 0 && oldPoolGroups.every(groupUnavailable));
      const drainedWholePool = isDrain && target?.scope === "pool" && target.pool_name === row.target_pool;
      if (!Object.hasOwn(next, row.target_pool) || drainedWholePool || lostAll) {
        drain_cancel_tasks.push(row.task_uid);
        if ((row.reporter_id ?? row.worker_id) === row.worker_id && row.is_test !== 1) {
          const keys = drain.get(row.worker_id) ?? [];
          keys.push(row.task_key);
          drain.set(row.worker_id, keys);
        }
      }
    }
    const cliActive = await db.prepare(`
      SELECT task_id, pool, allocated_nodes_json
      FROM cli_tasks
      WHERE status IN ('staging', 'running', 'cancelling')
      ORDER BY task_id
    `).all<{task_id: string; pool: string; allocated_nodes_json: string}>();
    for (const row of cliActive.results) {
      const relevant = affected.filter(group => group.pool_name === row.pool);
      if (!relevant.length) continue;
      let hosts: string[] = [];
      try { hosts = JSON.parse(row.allocated_nodes_json || "[]") as string[]; } catch { hosts = []; }
      if (hosts.some(host => relevant.some(group => group.host_id === host))) {
        active_leases.push(`cli:${row.task_id}`);
      }
    }
  }
  if (target && operationName?.startsWith("DELETE")) {
    const drainRow = await db.prepare(`SELECT revision FROM cluster_drain_targets WHERE target_key=?`)
      .bind(target.target_key).first<{revision: number}>();
    const applied = await db.prepare("SELECT applied_rev FROM workers WHERE worker_id=?")
      .bind(target.worker_id).first<number>("applied_rev");
    if (!drainRow || (applied ?? 0) < drainRow.revision) blocking_reasons.push("RESOURCE_NOT_DRAINED");
    if (active_leases.length) blocking_reasons.push("ACTIVE_LEASES_REMAINING");
    const targetGroups = configGroups(old).filter(group => group.pool_name === target.pool_name);
    const targetIndexes = target.scope === "pool" ? null : targetGroups.flatMap((group, index) => {
      if (target.scope === "node" && group.host_id === target.host_id) return [index];
      if (target.scope === "device_group" && group.host_id === target.host_id &&
          JSON.stringify(group.devices) === JSON.stringify(target.devices)) return [index];
      return [];
    });
    const queuedRows = await db.prepare(`SELECT q.candidate_group_idxs_json FROM tasks_active a
      LEFT JOIN queue_orders q ON q.task_uid=a.task_uid AND q.worker_id=a.worker_id
        AND q.pool_name=a.target_pool AND q.kind=a.kind
      WHERE a.worker_id=? AND a.target_pool=? AND a.phase='QUEUED'`)
      .bind(target.worker_id, target.pool_name).all<{candidate_group_idxs_json: string | null}>();
    const queued = queuedRows.results.filter(row => {
      if (targetIndexes === null) return true;
      if (!row.candidate_group_idxs_json) return true;
      try {
        const options = JSON.parse(row.candidate_group_idxs_json).options as number[][];
        return !options.length || options.some(bundle => bundle.some(index => targetIndexes.includes(index)));
      } catch {
        return true;
      }
    }).length;
    const cliQueued = await db.prepare(
      "SELECT COUNT(*) AS n FROM cli_tasks WHERE pool=? AND status='queued'",
    ).bind(target.pool_name).first<number>("n");
    if (queued > 0 || (cliQueued ?? 0) > 0) blocking_reasons.push("QUEUED_TASKS_REMAINING");
    if (!blocking_reasons.includes("NODE_QUARANTINED")) {
      const quarantine = target.scope === "pool"
        ? db.prepare(`SELECT COUNT(*) AS n FROM device_group_states
          WHERE worker_id=? AND pool_name=? AND quarantined=1`).bind(target.worker_id, target.pool_name)
        : target.scope === "node"
          ? db.prepare(`SELECT COUNT(*) AS n FROM device_group_states
            WHERE worker_id=? AND pool_name=? AND host_id=? AND quarantined=1`)
            .bind(target.worker_id, target.pool_name, target.host_id)
          : db.prepare(`SELECT COUNT(*) AS n FROM device_group_states
            WHERE worker_id=? AND pool_name=? AND host_id=? AND devices_json=? AND quarantined=1`)
            .bind(target.worker_id, target.pool_name, target.host_id, JSON.stringify(target.devices));
      const quarantined = await quarantine.first<number>("n");
      if ((quarantined ?? 0) > 0) blocking_reasons.push("NODE_QUARANTINED");
    }
  }
  if (missingFingerprint) {
    blocking_reasons.push("MACHINE_FINGERPRINT_REQUIRED");
  }
  if (immediateMigration && active_leases.length) {
    blocking_reasons.push("ACTIVE_LEASES_REMAINING");
  }
  const config_json = JSON.stringify(next);
  if (new TextEncoder().encode(config_json).length > 120000) invalid("configuration too large");
  const sha = await sha256(config_json);
  const edit = {
    base_revision, affected_groups, affected_combinations, active_leases, drain_cancel_tasks,
    ...(migration ? {migrate_from_pool: migration.fromPool, migrate_to_pool: migration.toPool} : {}),
  };
  const preview_hash = await hmac(pepper(context), JSON.stringify([sha, edit]));
  const zones = ZONES.filter(zone => {
    if (isDrain && target?.worker_id === zone) return true;
    const owned = (pools: Pools) => Object.entries(pools).filter(([, pool]) => pool.owner === zone && !pool.observe_only);
    return JSON.stringify(owned(old)) !== JSON.stringify(owned(next));
  });
  return {
    preview: {...edit, blocking_reasons, preview_hash}, config_json, sha, zones, drain, rollbackFrom,
    operationSummary, immediateMigration,
    drainTarget: target, drainAction: operationName === "DRAIN" ? "DRAIN" :
      operationName === "RESUME" ? "RESUME" : operationName?.startsWith("DELETE") ? "DELETE" : null,
  };
}

async function commitPoolsRevision(context: Context, input: {
  revision: number;
  sha: string;
  configJson: string;
  diffSummary: Record<string, unknown>;
  actor: string;
  rollbackFrom: number | null;
  zones: readonly WorkerId[];
  commandPayload: (zone: WorkerId) => Record<string, unknown>;
  extraStatements?: readonly SqlStatement[];
  auditAction: string;
  auditSummary: Record<string, unknown>;
}) {
  const db = context.env.DB;
  const command_ids = input.zones.map(() => "cmd_" + crypto.randomUUID());
  const status = await db.batch([
    db.prepare(`INSERT INTO pools_configs(revision,sha256,config_json,diff_summary_json,created_by,created_at,rollback_from_rev)
      VALUES (?,?,?,?,?,?,?)`).bind(input.revision, input.sha, input.configJson, JSON.stringify(input.diffSummary),
      input.actor, context.now, input.rollbackFrom),
    ...input.zones.map((zone, i) => db.prepare(`
      INSERT INTO commands(cmd_id,worker_id,cmd_type,payload_json,status,created_by,created_at)
      VALUES (?,?,'SYNC_CONFIG',?,'PENDING',?,?)`).bind(command_ids[i], zone,
      JSON.stringify(input.commandPayload(zone)), input.actor, context.now)),
    ...(input.extraStatements ?? []),
    await auditStatement(context, input.auditAction, "configuration", String(input.revision), {summary: input.auditSummary}),
  ]).catch(error => {
    if (String(error).includes("UNIQUE constraint failed: pools_configs.revision")) throw new HttpError(409, "REVISION_CONFLICT");
    throw error;
  });
  if (status[0].meta.changes !== 1) throw new HttpError(409, "REVISION_CONFLICT");
  return {revision: input.revision, sha256: input.sha, command_ids};
}

async function publish(context: Context, edit: Edit) {
  const db = context.env.DB;
  const revision = edit.preview.base_revision + 1;
  const actor = context.principal!.username;
  const target = edit.drainTarget;
  const drainMutation = target && edit.drainAction === "DRAIN"
    ? db.prepare(`INSERT INTO cluster_drain_targets(target_key,worker_id,scope,pool_name,host_id,devices_json,revision,requested_by,created_at)
      VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(target_key) DO UPDATE SET revision=excluded.revision,
      requested_by=excluded.requested_by,created_at=excluded.created_at`)
      .bind(target.target_key, target.worker_id, target.scope, target.pool_name, target.host_id,
        target.devices ? JSON.stringify(target.devices) : null, revision, actor, context.now)
    : target && (edit.drainAction === "RESUME" || edit.drainAction === "DELETE")
      ? db.prepare("DELETE FROM cluster_drain_targets WHERE target_key=?").bind(target.target_key)
      : null;
  return commitPoolsRevision(context, {
    revision,
    sha: edit.sha,
    configJson: edit.config_json,
    diffSummary: {...edit.preview, ...(edit.operationSummary ? {operation: edit.operationSummary} : {})},
    actor,
    rollbackFrom: edit.rollbackFrom,
    zones: edit.zones,
    commandPayload: zone => ({
      revision, sha256: edit.sha, drain_action: edit.drainAction,
      drain_target: target?.target_key ?? null, drain_cancel_keys: edit.drain.get(zone) ?? [],
    }),
    extraStatements: [
      ...(drainMutation ? [drainMutation] : []),
      ...(edit.immediateMigration ? nodeMigrationStatements(db, [edit.immediateMigration]) : []),
    ],
    auditAction: edit.rollbackFrom ? "ROLLBACK_CLUSTER" : "PUBLISH_CLUSTER",
    auditSummary: {
      sha256: edit.sha,
      affected_workers: edit.zones,
      ...(edit.operationSummary ? {operation: edit.operationSummary} : {}),
      ...(edit.rollbackFrom ? {rollback_from_rev: edit.rollbackFrom} : {}),
    },
  });
}

export async function clusterEdit(context: Context, input: Record<string, unknown>, mode: "preview" | "publish" | "rollback") {
  const edit = await plan(context, input, mode === "rollback");
  if (mode === "preview") return edit.preview;
  if (edit.preview.blocking_reasons?.length) {
    throw new HttpError(409, edit.preview.blocking_reasons[0]);
  }
  if (mode === "publish" && !safeHashEqual(edit.preview.preview_hash, typeof input.preview_hash === "string" ? input.preview_hash : undefined)) {
    throw new HttpError(409, "PREVIEW_CHANGED");
  }
  return publish(context, edit);
}

export async function cluster(context: Context) {
  const db = context.env.DB;
  const results = await db.batch([
    db.prepare("SELECT revision,config_json,sha256 FROM pools_configs ORDER BY revision DESC LIMIT 1"),
    db.prepare("SELECT * FROM workers"),
    db.prepare(`SELECT c.worker_id,c.status,c.result_json,c.error_msg,c.payload_json FROM commands c
      WHERE c.cmd_type='SYNC_CONFIG' AND c.ordinal=(SELECT MAX(ordinal) FROM commands
        WHERE worker_id=c.worker_id AND cmd_type='SYNC_CONFIG')`),
    db.prepare("SELECT target_key,worker_id,scope,pool_name,host_id,devices_json,revision FROM cluster_drain_targets"),
    db.prepare("SELECT * FROM device_group_states"),
    db.prepare(`SELECT worker_id,target_pool,allocation_json FROM tasks_active
      WHERE phase IN ('RESERVED','STAGING','RUNNING','CLEANING')`),
    db.prepare("SELECT pool_name,host_id,qrun_effective_timeout_sec,qrun_policy_json,qrun_only,scheduling_mode,active_qrun_jobs,reported_at FROM host_runtime_states"),
    db.prepare("SELECT pool,allocated_nodes_json FROM cli_tasks WHERE status IN ('staging','running','cancelling')"),
    ...(context.principal ? [db.prepare(`SELECT revision,sha256,created_at,created_by,rollback_from_rev,diff_summary_json
      FROM pools_configs ORDER BY revision DESC LIMIT 50`),
      db.prepare("SELECT target_key,note FROM cluster_resource_notes")] : []),
  ]);
  const notes = Object.fromEntries(((results[9]?.results ?? []) as {target_key: string; note: string}[]).map(row => [row.target_key, row.note]));
  const revision = results[0].results?.[0] as Revision | undefined;
  const allPools = JSON.parse(revision?.config_json ?? "{}") as Pools;
  const poolAuthenticated = Boolean(context.principal || context.hostAuthorized);
  const pools = Object.fromEntries(Object.entries(allPools).filter(([, pool]) => isPoolVisible(pool, poolAuthenticated)));
  const workerRows = (results[1].results ?? []) as unknown as WorkerRow[];
  const commands = (results[2].results ?? []) as {worker_id: WorkerId; status: string; result_json: string; error_msg: string; payload_json: string}[];
  const drains = (results[3].results ?? []) as {target_key: string; worker_id: WorkerId; scope: string; pool_name: string;
    host_id: string | null; devices_json: string | null; revision: number}[];
  const observations = (results[4].results ?? []) as unknown as GroupRow[];
  const activeLeases = ((results[5].results ?? []) as Array<{worker_id: WorkerId; target_pool: string; allocation_json: string}>)
    .map(row => ({worker_id: row.worker_id, target_pool: row.target_pool, allocation: JSON.parse(row.allocation_json || "[]") as RawAllocation[]}));
  const activeCliByNode = new Map<string, number>();
  for (const row of (results[7].results ?? []) as Array<{pool: string; allocated_nodes_json: string}>) {
    let hosts: string[] = [];
    try { hosts = JSON.parse(row.allocated_nodes_json || "[]") as string[]; } catch { hosts = []; }
    for (const host of hosts) {
      const key = `${row.pool}\0${host}`;
      activeCliByNode.set(key, (activeCliByNode.get(key) ?? 0) + 1);
    }
  }
  const runtimeRows = (results[6].results ?? []) as Array<{
    pool_name: string; host_id: string; qrun_effective_timeout_sec: number | null;
    qrun_policy_json: string | null; qrun_only: number | null;
    scheduling_mode: SchedulingMode | null; active_qrun_jobs: number | null; reported_at: number;
  }>;
  const runtimeMap = new Map<string, HostQrunRuntime>(runtimeRows.map(row => {
    let applied_policy: QrunPolicy | null = null;
    if (row.qrun_policy_json) {
      try { applied_policy = JSON.parse(row.qrun_policy_json) as QrunPolicy; } catch { applied_policy = null; }
    }
    return [JSON.stringify([row.pool_name, row.host_id]), {
      effective_timeout_sec: row.qrun_effective_timeout_sec ?? null,
      applied_policy,
      qrun_only: row.qrun_only == null ? null : Boolean(row.qrun_only),
      mode: row.scheduling_mode ?? null,
      active_qrun_jobs: row.active_qrun_jobs ?? null,
      reported_at: row.reported_at ?? null,
    }];
  }));
  const probeMap = new Map(observations.map(row => [JSON.stringify([row.worker_id, row.pool_name, row.host_id, row.devices_json]), row]));

  const isPoolDraining = (poolName: string) =>
    drains.some(row => row.scope === "pool" && row.pool_name === poolName);
  const isNodeDraining = (poolName: string, host: string) =>
    isPoolDraining(poolName) || drains.some(row => row.scope === "node" && row.pool_name === poolName && row.host_id === host);
  const isGroupDraining = (poolName: string, host: string, ids: number[]) => {
    const key = JSON.stringify([...ids].sort((a, b) => a - b));
    return isNodeDraining(poolName, host) || drains.some(row =>
      row.scope === "device_group" && row.pool_name === poolName && row.host_id === host && row.devices_json === key);
  };
  const projectGroupMeta = (poolName: string, pool: Pool, node: PoolNode, group: PoolGroup) => {
    const ids = [...group.devices].sort((a, b) => a - b);
    const worker = workerRows.find(row => row.worker_id === pool.owner);
    const observation = probeMap.get(JSON.stringify([pool.owner, poolName, node.host_id, JSON.stringify(ids)]));
    const singleGroupCliLeased = (node.allocation_groups?.length ?? 0) <= 1
      && (activeCliByNode.get(`${poolName}\0${node.host_id}`) ?? 0) > 0;
    const leased = singleGroupCliLeased || activeLeases.some(lease => lease.worker_id === pool.owner
      && lease.target_pool === poolName && overlaps(node.host_id, ids, lease.allocation));
    const draining = isGroupDraining(poolName, node.host_id, ids);
    const projected = projectDevice(context.now, {worker, observation, pool, node, group, leased, draining});
    return {
      draining,
      paused: projected.paused,
      paused_scopes: projected.paused_scopes,
      occupancy_state: projected.state,
      quarantined: projected.quarantined,
      health: projected.health,
      last_online_at: projected.health.last_online_at,
      updated_at: projected.updated_at,
      ...(projected.occupants?.length ? {occupants: projected.occupants} : {}),
      ...(projected.cards?.length ? {cards: projected.cards} : {}),
    };
  };

  const config = context.principal
    ? Object.fromEntries(Object.entries(pools).map(([poolName, value]) => {
        const nodes = value.nodes.map(node => {
          const allocation_groups = (node.allocation_groups ?? []).map(group => ({
            ...group,
            ...projectGroupMeta(poolName, value, node, group),
          }));
          const nodeHealth = aggregateHealth(allocation_groups.map(group => group.health));
          const qrunRuntime = runtimeMap.get(JSON.stringify([poolName, node.host_id])) ?? null;
          const schedulingMode = resolveNodeSchedulingMode(value, node);
          const activeLaLeases = activeLeases.filter(lease =>
            lease.worker_id === value.owner && lease.target_pool === poolName
            && lease.allocation.some(alloc => alloc.host_id === node.host_id)).length
            + (activeCliByNode.get(`${poolName}\0${node.host_id}`) ?? 0);
          const modeSwitchSupported = !value.observe_only
            ? hostRuntimeEnabled(value, node)
            : value.scheduling_mode !== undefined || node.scheduling_mode !== undefined;
          return {
            ...node,
            draining: isNodeDraining(poolName, node.host_id),
            quarantined: allocation_groups.some(group => group.quarantined),
            health: nodeHealth,
            last_online_at: nodeHealth.last_online_at,
            qrun_policy: node.qrun_policy ?? null,
            qrun_only: node.qrun_only ?? null,
            scheduling_mode: schedulingMode,
            mode_switch_supported: modeSwitchSupported,
            active_la_leases: activeLaLeases,
            ...(qrunRuntime ? {qrun_runtime: qrunRuntime} : {}),
            allocation_groups,
          };
        });
        const poolHealth = aggregateHealth(nodes.map(node => node.health));
        return [poolName, {
          ...value,
          observe_only: Boolean(value.observe_only),
          visibility: value.visibility ?? "public",
          qrun_policy: value.qrun_policy ?? null,
          qrun_only: value.qrun_only ?? true,
          paused: !value.observe_only && value.enabled === false || Boolean(value.paused),
          draining: isPoolDraining(poolName),
          health: poolHealth,
          last_online_at: poolHealth.last_online_at,
          nodes,
        }];
      }))
    : Object.fromEntries(await Promise.all(Object.entries(pools).map(async ([poolName, value]) => {
        const nodes = await Promise.all(value.nodes.map(async node => {
          const allocation_groups = (node.allocation_groups ?? []).map(group => {
            const meta = projectGroupMeta(poolName, value, node, group);
            return {
              devices: group.devices,
              verified: group.verified,
              paused: meta.paused,
              paused_scopes: meta.paused_scopes,
              draining: meta.draining,
              occupancy_state: meta.occupancy_state,
              quarantined: meta.quarantined,
              health: meta.health,
              last_online_at: meta.last_online_at,
              updated_at: meta.updated_at,
              ...(meta.occupants?.length ? {occupants: meta.occupants} : {}),
              ...(meta.cards?.length ? {cards: meta.cards} : {}),
            };
          });
          const nodeHealth = aggregateHealth(allocation_groups.map(group => group.health));
          return {
            ...await nodeIdentity(pepper(context), node.host_id, false),
            paused: Boolean(node.paused),
            draining: isNodeDraining(poolName, node.host_id),
            scheduling_mode: resolveNodeSchedulingMode(value, node),
            quarantined: allocation_groups.some(group => group.quarantined),
            health: nodeHealth,
            last_online_at: nodeHealth.last_online_at,
            environments: Object.keys(object(node.environments ?? {}, "environments")),
            capabilities: node.capabilities ?? ["train","npu_smoke","cli"],
            allocation_groups,
          };
        }));
        const poolHealth = aggregateHealth(nodes.map(node => node.health));
        return [poolName, {
          owner: value.owner, type: value.type, enabled: value.enabled,
          observe_only: Boolean(value.observe_only),
          visibility: value.visibility ?? "public",
          ...(value.qrun_policy ? {qrun_policy: value.qrun_policy} : {}),
          paused: !value.observe_only && value.enabled === false || Boolean(value.paused),
          draining: isPoolDraining(poolName),
          health: poolHealth,
          last_online_at: poolHealth.last_online_at,
          nodes,
        }];
      })));
  const history = context.principal
    ? ((results[8]?.results ?? []) as Array<{
        revision: number; sha256: string; created_at: number; created_by: string;
        rollback_from_rev: number | null; diff_summary_json?: string | null;
      }>).map(({diff_summary_json, ...row}) => {
        let operation: unknown = null;
        if (diff_summary_json) {
          try {
            operation = (JSON.parse(diff_summary_json) as {operation?: unknown}).operation ?? null;
          } catch {
            operation = null;
          }
        }
        return {...row, operation};
      })
    : undefined;
  return {revision: revision?.revision ?? 0, sha256: revision?.sha256 ?? null, config,
    workers: ZONES.map(worker_id => {
      const worker = workerRows.find(row => row.worker_id === worker_id);
      const command = commands.find(row => row.worker_id === worker_id);
      return {worker_id, applied_rev: worker?.applied_rev ?? 0,
        desired_rev: command ? JSON.parse(command.payload_json).revision : revision?.revision ?? 0,
        code_sha: worker?.code_sha || null,
        last_heartbeat_at: worker?.last_heartbeat_at ?? null,
        offline: !worker || context.now - worker.last_heartbeat_at > 90, status: command?.status ?? null,
        ...(context.principal ? {error_msg: command?.error_msg ?? null} : {}),
      };
    }), ...(history ? {history} : {}),
    ...(context.principal ? {notes} : {}),
  };
}

/** Admin-only: set (or clear with an empty note) the remark of one pool / node / device group. */
export async function setClusterNote(context: Context, input: Record<string, unknown>) {
  const optional = (value: unknown, field: string, max: number) => value ? string(value, field, max) : "";
  const pool = string(input.pool, "pool", 64, POOL);
  const host = optional(input.host_id, "host_id", 21);
  const group = optional(input.group, "group", 32);
  const note = optional(input.note, "note", 600).trim();
  if (!pool || (group && !host)) invalid("target");
  const config = JSON.parse(await context.env.DB.prepare("SELECT config_json FROM pools_configs ORDER BY revision DESC LIMIT 1")
    .first<string>("config_json") ?? "{}") as Pools;
  const target = Object.hasOwn(config, pool) ? config[pool] : undefined;
  if (!target || !isPoolVisible(target, context.principal) || (host && !target.nodes.some(node => node.host_id === host))) {
    throw new HttpError(404, "TARGET_NOT_FOUND");
  }
  const key = JSON.stringify([pool, host, group]);
  const db = context.env.DB;
  await db.batch([
    note ? db.prepare("REPLACE INTO cluster_resource_notes(target_key,note) VALUES (?,?)").bind(key, note)
      : db.prepare("DELETE FROM cluster_resource_notes WHERE target_key=?").bind(key),
    await auditStatement(context, "CLUSTER_NOTE_SET", "configuration", key, {summary: {note}}),
  ]);
  return {note};
}

export interface NodeModeTransition {
  poolName: string;
  hostId: string;
  from: "draining_to_la" | "draining_to_qrun" | "draining_to_manual";
  to: TargetSchedulingMode;
}

/** Atomically complete draining scheduling-mode transitions (including paired-pool migration). */
export async function completeNodeModeTransitions(
  context: Context,
  transitions: readonly NodeModeTransition[],
): Promise<{transitioned: Array<{poolName: string; hostId: string; mode: SchedulingMode; fromPool?: string}>; revision: number | null}> {
  const empty = {transitioned: [], revision: null};
  if (!transitions.length) return empty;
  const db = context.env.DB;
  const base = await db.prepare("SELECT revision,config_json,sha256 FROM pools_configs ORDER BY revision DESC LIMIT 1")
    .first<Revision>();
  if (!base) return empty;
  let next = JSON.parse(base.config_json) as Pools;
  const applied: Array<{pool: string; host_id: string; from: string; to: SchedulingMode; migrate_from_pool?: string; migrate_to_pool?: string}> = [];
  const migrations: PoolNodeMigration[] = [];
  const affectedZones = new Set<WorkerId>();
  for (const item of transitions) {
    const pool = Object.hasOwn(next, item.poolName) ? next[item.poolName] : undefined;
    if (!pool) continue;
    const node = pool.nodes.find(candidate => candidate.host_id === item.hostId);
    if (!node || resolveNodeSchedulingMode(pool, node) !== item.from) continue;
    if (item.to === "lite-actions" && !node.machine_fingerprint) continue;
    const targetPool = resolvePairedPoolName(next, item.poolName, item.to);
    if (targetPool) {
      if (next[targetPool].nodes.some(candidate => candidate.host_id === item.hostId)) continue;
      next = migrateNodeBetweenPools(next, item.poolName, targetPool, item.hostId, item.to);
      migrations.push({fromPool: item.poolName, toPool: targetPool, hostId: item.hostId});
      applied.push({
        pool: targetPool, host_id: item.hostId, from: item.from, to: item.to,
        migrate_from_pool: item.poolName, migrate_to_pool: targetPool,
      });
      affectedZones.add(next[targetPool].owner);
    } else {
      if (pool.observe_only && item.to === "lite-actions") continue;
      node.scheduling_mode = item.to;
      applied.push({pool: item.poolName, host_id: item.hostId, from: item.from, to: item.to});
      if (!pool.observe_only) affectedZones.add(pool.owner);
    }
  }
  if (!applied.length) return empty;
  validatePools(next);
  const config_json = JSON.stringify(next);
  const sha = await sha256(config_json);
  const revision = base.revision + 1;
  const zones = [...affectedZones];
  const diffSummary = {
    base_revision: base.revision,
    operation: {op: "COMPLETE_SCHEDULING_MODE", transitions: applied},
  };
  try {
    await commitPoolsRevision(context, {
      revision,
      sha,
      configJson: config_json,
      diffSummary,
      actor: "system",
      rollbackFrom: null,
      zones,
      commandPayload: () => ({revision, sha256: sha, drain_action: null, drain_target: null, drain_cancel_keys: []}),
      extraStatements: nodeMigrationStatements(db, migrations),
      auditAction: "AUTO_SCHEDULING_MODE",
      auditSummary: {sha256: sha, affected_workers: zones, operation: diffSummary.operation},
    });
    return {
      transitioned: applied.map(entry => ({
        poolName: entry.pool,
        hostId: entry.host_id,
        mode: entry.to,
        ...(entry.migrate_from_pool ? {fromPool: entry.migrate_from_pool} : {}),
      })),
      revision,
    };
  } catch (error) {
    if (error instanceof HttpError && error.code === "REVISION_CONFLICT") return empty;
    throw error;
  }
}

async function activeLaLeasedNodes(db: SqlStore, workerId: WorkerId): Promise<Set<string>> {
  const [activeRows, activeCliRows] = await Promise.all([
    db.prepare(`
      SELECT target_pool,allocation_json FROM tasks_active
      WHERE worker_id=? AND phase IN ('RESERVED','STAGING','RUNNING','CLEANING')
    `).bind(workerId).all<{target_pool: string; allocation_json: string}>(),
    db.prepare(`
      SELECT pool,allocated_nodes_json FROM cli_tasks
      WHERE status IN ('staging','running','cancelling')
    `).all<{pool: string; allocated_nodes_json: string}>(),
  ]);
  const leasedNodes = new Set<string>();
  for (const row of activeRows.results) {
    let allocs: RawAllocation[] = [];
    try { allocs = JSON.parse(row.allocation_json || "[]") as RawAllocation[]; } catch { allocs = []; }
    for (const entry of allocs) leasedNodes.add(`${row.target_pool}\0${entry.host_id}`);
  }
  for (const row of activeCliRows.results) {
    let hosts: string[] = [];
    try { hosts = JSON.parse(row.allocated_nodes_json || "[]") as string[]; } catch { hosts = []; }
    for (const host of hosts) leasedNodes.add(`${row.pool}\0${host}`);
  }
  return leasedNodes;
}

async function workerAppliedLiteActions(
  db: SqlStore,
  workerId: WorkerId,
  latestRev: number,
  poolName: string,
  nodeHostId: string,
): Promise<boolean> {
  const worker = await db.prepare("SELECT applied_rev FROM workers WHERE worker_id=?")
    .bind(workerId).first<{applied_rev: number}>();
  const appliedRev = worker?.applied_rev ?? 0;
  if (appliedRev >= latestRev || appliedRev <= 0) return false;
  const appliedCfg = await db.prepare("SELECT config_json FROM pools_configs WHERE revision=?")
    .bind(appliedRev).first<string>("config_json");
  if (!appliedCfg) return false;
  const appliedPools = JSON.parse(appliedCfg) as Pools;
  const appliedPool = Object.hasOwn(appliedPools, poolName) ? appliedPools[poolName] : undefined;
  const appliedNode = appliedPool?.nodes.find(candidate => candidate.host_id === nodeHostId);
  return Boolean(appliedPool && appliedNode && resolveNodeSchedulingMode(appliedPool, appliedNode) === "lite-actions");
}

/** Dynamically choose safe next mode when redirecting draining_to_manual so running qrun or LA jobs are never killed. */
async function resolveDrainingToManualNextMode(
  db: SqlStore,
  pools: Pools,
  baseRevision: number,
  operation: Record<string, unknown>,
): Promise<SchedulingMode | undefined> {
  if (operation.op !== "SET_SCHEDULING_MODE") return undefined;
  const poolName = typeof operation.pool === "string" && Object.hasOwn(pools, operation.pool) ? operation.pool : null;
  const pool = poolName ? pools[poolName] : undefined;
  const targetHost = typeof operation.host_id === "string" ? operation.host_id : null;
  const node = pool && targetHost ? pool.nodes.find(item => item.host_id === targetHost) : undefined;
  if (!pool || !node || resolveNodeSchedulingMode(pool, node) !== "draining_to_manual") return undefined;
  const targetMode = operation.mode;
  if (targetMode !== "qrun" && targetMode !== "lite-actions") return undefined;
  if (pool.observe_only) return targetMode === "qrun" ? "qrun" : "draining_to_la";

  const [leasedNodes, appliedLa, rt] = await Promise.all([
    activeLaLeasedNodes(db, pool.owner),
    workerAppliedLiteActions(db, pool.owner, baseRevision, poolName!, targetHost!),
    db.prepare("SELECT scheduling_mode,active_qrun_jobs FROM host_runtime_states WHERE pool_name=? AND host_id=?")
      .bind(poolName, targetHost).first<{scheduling_mode: SchedulingMode | null; active_qrun_jobs: number | null}>(),
  ]);
  const laActive = leasedNodes.has(`${poolName}\0${targetHost}`) || appliedLa;
  const hasHostReport = Boolean(rt && (rt.active_qrun_jobs != null || rt.scheduling_mode != null));
  const noQrunJobs = hasHostReport
    ? (rt!.active_qrun_jobs === 0 && (rt!.scheduling_mode === "lite-actions" || rt!.scheduling_mode === "draining_to_qrun" || rt!.scheduling_mode === "draining_to_manual"))
    : Boolean(peerPoolName(pools, poolName!));
  if (targetMode === "qrun") {
    if (!laActive) return "qrun";
    if ((rt?.active_qrun_jobs ?? 0) === 0) return "draining_to_qrun";
    throw new HttpError(409, "MODE_TRANSITION_IN_PROGRESS");
  }
  if (noQrunJobs) return "lite-actions";
  if (!laActive) return "draining_to_la";
  throw new HttpError(409, "MODE_TRANSITION_IN_PROGRESS");
}

/** Complete draining_to_manual -> manual from host heartbeat once qrun jobs, LA leases, and worker sync are clear. */
export async function tryCompleteDrainingToManual(
  context: Context,
  poolName: string,
  nodeHostId: string,
): Promise<boolean> {
  const db = context.env.DB;
  const latest = await db.prepare("SELECT revision,config_json FROM pools_configs ORDER BY revision DESC LIMIT 1")
    .first<{revision: number; config_json: string}>();
  if (!latest) return false;
  const pools = JSON.parse(latest.config_json) as Pools;
  const pool = Object.hasOwn(pools, poolName) ? pools[poolName] : undefined;
  const node = pool?.nodes.find(candidate => candidate.host_id === nodeHostId);
  if (!pool || !node || resolveNodeSchedulingMode(pool, node) !== "draining_to_manual") {
    return false;
  }
  const leasedNodes = await activeLaLeasedNodes(db, pool.owner);
  if (leasedNodes.has(`${poolName}\0${nodeHostId}`)) return false;
  if (await workerAppliedLiteActions(db, pool.owner, latest.revision, poolName, nodeHostId)) return false;

  const {transitioned} = await completeNodeModeTransitions(context, [{
    poolName, hostId: nodeHostId, from: "draining_to_manual", to: "manual",
  }]);
  return transitioned.some(item => item.poolName === poolName && item.hostId === nodeHostId);
}

/** Complete draining_to_qrun -> qrun and draining_to_manual -> manual once worker applied latest revision and leases drained. */
export async function reconcileDrainingModes(
  context: Context,
  workerId: WorkerId,
): Promise<{transitioned: Array<{poolName: string; hostId: string; mode: SchedulingMode}>; revision: number | null}> {
  const empty = {transitioned: [], revision: null};
  const db = context.env.DB;
  const latest = await db.prepare("SELECT revision,config_json FROM pools_configs ORDER BY revision DESC LIMIT 1")
    .first<{revision: number; config_json: string}>();
  if (!latest) return empty;
  const pools = JSON.parse(latest.config_json) as Pools;
  const candidates: Array<{poolName: string; hostId: string; from: "draining_to_qrun" | "draining_to_manual"}> = [];
  for (const [poolName, pool] of Object.entries(pools)) {
    if (pool.owner !== workerId || pool.observe_only) continue;
    for (const node of pool.nodes) {
      const cur = resolveNodeSchedulingMode(pool, node);
      if (cur === "draining_to_qrun" || cur === "draining_to_manual") {
        candidates.push({poolName, hostId: node.host_id, from: cur});
      }
    }
  }
  if (!candidates.length) return empty;

  const worker = await db.prepare(`
    SELECT worker_id,health_ok,last_heartbeat_at,last_idle_probe_at,applied_rev,active_count,queued_count
    FROM workers WHERE worker_id=?
  `).bind(workerId).first<WorkerRow>();
  if (!worker || offline(context.now, worker) || worker.applied_rev < latest.revision) return empty;

  const leasedNodes = await activeLaLeasedNodes(db, workerId);
  const needsHostRuntime = candidates.some(item => item.from === "draining_to_manual");
  const hostRuntimeMap = new Map<string, {scheduling_mode: SchedulingMode | null; active_qrun_jobs: number | null}>();
  if (needsHostRuntime) {
    const rtRows = await db.prepare("SELECT pool_name,host_id,scheduling_mode,active_qrun_jobs FROM host_runtime_states")
      .all<{pool_name: string; host_id: string; scheduling_mode: SchedulingMode | null; active_qrun_jobs: number | null}>();
    for (const row of rtRows.results) {
      hostRuntimeMap.set(`${row.pool_name}\0${row.host_id}`, {
        scheduling_mode: row.scheduling_mode,
        active_qrun_jobs: row.active_qrun_jobs,
      });
    }
  }

  const ready: NodeModeTransition[] = [];
  for (const item of candidates) {
    const key = `${item.poolName}\0${item.hostId}`;
    if (leasedNodes.has(key)) continue;
    if (item.from === "draining_to_qrun") {
      ready.push({poolName: item.poolName, hostId: item.hostId, from: "draining_to_qrun", to: "qrun"});
    } else {
      const rt = hostRuntimeMap.get(key);
      if (rt && rt.active_qrun_jobs === 0
        && (rt.scheduling_mode === "draining_to_manual" || rt.scheduling_mode === "lite-actions")) {
        ready.push({poolName: item.poolName, hostId: item.hostId, from: "draining_to_manual", to: "manual"});
      }
    }
  }
  return ready.length ? completeNodeModeTransitions(context, ready) : empty;
}
