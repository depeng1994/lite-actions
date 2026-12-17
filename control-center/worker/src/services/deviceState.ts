import type {SqlStore} from "../storage/sqlStore";
import type {DeviceCardOccupant, DeviceCardState, DeviceGroup, DeviceHealth, OccupancyOccupant, QrunPolicy, SchedulingMode, TargetSchedulingMode, WorkerId, WorkerStatus} from "../types/api";

export const SCHEDULING_MODES: readonly SchedulingMode[] = [
  "qrun", "draining_to_la", "lite-actions", "draining_to_qrun", "manual", "draining_to_manual",
];
export const OBSERVE_ONLY_NODE_MODES: ReadonlySet<SchedulingMode> = new Set([
  "qrun", "draining_to_la", "manual", "draining_to_manual",
]);

const PAIRED_POOL_RE = /^(.+)-(private|share)-(.+)$/;

/** Find symmetric peer pool (-private- <-> -share-) with matching type & owner. */
export function peerPoolName(pools: Pools, poolName: string): string | null {
  const source = Object.hasOwn(pools, poolName) ? pools[poolName] : undefined;
  const match = source ? PAIRED_POOL_RE.exec(poolName) : null;
  if (!source || !match) return null;
  const candidateName = `${match[1]}-${match[2] === "private" ? "share" : "private"}-${match[3]}`;
  const candidate = Object.hasOwn(pools, candidateName) ? pools[candidateName] : undefined;
  return candidate && candidate.type === source.type && candidate.owner === source.owner ? candidateName : null;
}

/** Resolve paired pool when switching scheduling mode: -private- <-> -share- (manual never migrates). */
export function resolvePairedPoolName(
  pools: Pools,
  poolName: string,
  targetMode: TargetSchedulingMode,
): string | null {
  const peer = targetMode === "manual" ? null : peerPoolName(pools, poolName);
  return peer && Boolean(pools[peer].observe_only) === (targetMode === "qrun") ? peer : null;
}

export interface WorkerRow {
  worker_id: WorkerId;
  health_ok: number;
  last_heartbeat_at: number;
  last_idle_probe_at: number | null;
  last_visibility_probe_at?: number | null;
  applied_rev: number;
  code_sha?: string | null;
  active_count: number;
  queued_count: number;
}
export interface GroupRow {
  worker_id: WorkerId;
  pool_name: string;
  host_id: string;
  devices_json: string;
  occupancy_state: "idle" | "busy" | "probe_error" | null;
  probe_at: number | null;
  quarantined: number;
  visibility_state?: "pending" | "online" | "warn" | "offline";
  consecutive_failures?: number;
  last_online_at?: number | null;
  last_probe_round?: number;
  occupants_json?: string | null;
  cards_json?: string | null;
  updated_at: number;
}
export interface RawAllocation {
  host_id: string;
  devices: number[];
}
export interface PoolGroup {
  devices: number[];
  verified?: boolean;
  paused?: true;
}
export interface PoolNode {
  host_id: string;
  allocation_groups?: PoolGroup[];
  device_ids?: number[];
  paused?: true;
  machine_fingerprint?: string;
  qrun_policy?: QrunPolicy;
  qrun_only?: boolean;
  scheduling_mode?: SchedulingMode;
  assets_group?: string;
  [key: string]: unknown;
}
export interface AgentRuntimeConfig {
  user: string;
  default_image_ref?: string;
  build_args?: Record<string, string>;
}
export interface Pool {
  owner: WorkerId;
  type: string;
  enabled: boolean;
  paused?: true;
  observe_only?: boolean;
  visibility?: "public" | "authenticated";
  qrun_policy?: QrunPolicy;
  qrun_only?: boolean;
  scheduling_mode?: SchedulingMode;
  stage_root?: string;
  stage_min_free_gb?: number;
  stage_retention_days?: number;
  runtime_env?: Record<string, string>;
  agent_runtime?: AgentRuntimeConfig;
  assets_group?: string;
  nodes: PoolNode[];
  default_docker?: string;
  verified_multinode_allocations?: RawAllocation[][];
  [key: string]: unknown;
}
export type Pools = Record<string, Pool>;

export function resolveNodeSchedulingMode(pool: Pool, node: PoolNode): SchedulingMode {
  return node.scheduling_mode ?? pool.scheduling_mode ?? (pool.observe_only ? "qrun" : "lite-actions");
}

export function hostRuntimeEnabled(pool: Pool, node?: PoolNode): boolean {
  return Boolean(pool.observe_only || pool.scheduling_mode !== undefined || node?.scheduling_mode !== undefined);
}

export function isPoolVisible(pool: Pool, principal?: unknown): boolean {
  return Boolean(principal) || pool.visibility !== "authenticated";
}

function cleanOccupantField(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

export function occupantOwnerKey(entry: Pick<OccupancyOccupant, "username" | "container_name">): string {
  return `${entry.username ?? ""}\0${entry.container_name ?? ""}`;
}

export function normalizeOccupants(entries: readonly OccupancyOccupant[]): OccupancyOccupant[] {
  const byKey = new Map<string, {username: string | null; container_name: string | null; cards: Set<number>}>();
  for (const item of entries) {
    const username = cleanOccupantField(item.username);
    const container_name = cleanOccupantField(item.container_name);
    if (!username && !container_name) continue;
    const key = occupantOwnerKey({username, container_name});
    let merged = byKey.get(key);
    if (!merged) {
      merged = {username, container_name, cards: new Set<number>()};
      byKey.set(key, merged);
    }
    for (const id of item.cards ?? []) {
      if (typeof id === "number" && Number.isSafeInteger(id) && id >= 0 && id <= 255) merged.cards.add(id);
    }
  }
  return [...byKey.values()]
    .map(entry => {
      const cards = [...entry.cards].sort((a, b) => a - b);
      return {username: entry.username, container_name: entry.container_name, ...(cards.length ? {cards} : {})};
    })
    .sort((left, right) =>
      (right.cards?.length ?? 0) - (left.cards?.length ?? 0)
      || (left.username ?? "").localeCompare(right.username ?? "")
      || (left.container_name ?? "").localeCompare(right.container_name ?? ""));
}

export function parseOccupants(raw?: string | null): OccupancyOccupant[] {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const items: OccupancyOccupant[] = [];
    for (const item of parsed) {
      if (!item || typeof item !== "object") continue;
      const entry = item as Record<string, unknown>;
      items.push({
        username: cleanOccupantField(entry.username),
        container_name: cleanOccupantField(entry.container_name),
        ...(Array.isArray(entry.cards) ? {cards: entry.cards as number[]} : {}),
      });
    }
    return normalizeOccupants(items);
  } catch {
    return [];
  }
}

export function parseCards(raw?: string | null): DeviceCardState[] {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const items: DeviceCardState[] = [];
    for (const item of parsed) {
      if (!item || typeof item !== "object") continue;
      const entry = item as Record<string, unknown>;
      if (typeof entry.device_id !== "number" || !Number.isSafeInteger(entry.device_id)) continue;
      const state = entry.state === "busy" ? "busy" : "idle";
      const occupants: DeviceCardOccupant[] = [];
      if (Array.isArray(entry.occupants)) {
        for (const rawOcc of entry.occupants) {
          if (!rawOcc || typeof rawOcc !== "object") continue;
          const occ = rawOcc as Record<string, unknown>;
          const username = typeof occ.username === "string" && occ.username ? occ.username : null;
          const container_name = typeof occ.container_name === "string" && occ.container_name ? occ.container_name : null;
          const process_name = typeof occ.process_name === "string" && occ.process_name ? occ.process_name : null;
          const memory_mb = typeof occ.memory_mb === "number" && Number.isSafeInteger(occ.memory_mb) ? occ.memory_mb : null;
          if (username || container_name || process_name) {
            occupants.push({
              username, container_name,
              ...(process_name ? {process_name} : {}),
              ...(memory_mb != null ? {memory_mb} : {}),
            });
          }
        }
      }
      items.push({device_id: entry.device_id, state, occupants});
    }
    return items.sort((a, b) => a.device_id - b.device_id);
  } catch {
    return [];
  }
}

export function offline(now: number, worker?: WorkerRow): boolean {
  return !worker || now - worker.last_heartbeat_at > 90;
}

export function workerStatus(now: number, workerId: WorkerId, latest: number, worker?: WorkerRow): WorkerStatus {
  return {
    worker_id: workerId, offline: offline(now, worker),
    healthy: worker?.health_ok === 1 && !offline(now, worker),
    last_heartbeat_at: worker?.last_heartbeat_at ?? null, applied_rev: worker?.applied_rev ?? 0,
    latest_revision: latest, active_count: worker?.active_count ?? 0, queued_count: worker?.queued_count ?? 0,
    code_sha: worker?.code_sha || null,
  };
}

export function overlaps(host: string, ids: number[], allocation: RawAllocation[]): boolean {
  return allocation.some(node => node.host_id === host && node.devices.some(id => ids.includes(id)));
}
export function groups(pool: Pool) {
  return pool.nodes.flatMap(node => (node.allocation_groups ?? []).map(group => ({node, group})));
}

export function aggregateHealth(items: readonly DeviceHealth[]): DeviceHealth {
  if (!items.length) return {status: "PENDING_PROBE", missed_count: 0, last_online_at: null};
  let lastOnline: number | null = null;
  let maxMissed = 0;
  let offlineCount = 0;
  let partialCount = 0;
  let warnCount = 0;
  let pendingCount = 0;
  for (const item of items) {
    if (item.last_online_at != null) lastOnline = lastOnline == null ? item.last_online_at : Math.max(lastOnline, item.last_online_at);
    if (item.missed_count > maxMissed) maxMissed = item.missed_count;
    if (item.status === "OFFLINE") offlineCount += 1;
    else if (item.status === "PARTIAL_OFFLINE") partialCount += 1;
    else if (item.status === "PROBE_WARN") warnCount += 1;
    else if (item.status === "PENDING_PROBE") pendingCount += 1;
  }
  const status: DeviceHealth["status"] = offlineCount === items.length
    ? "OFFLINE"
    : offlineCount > 0 || partialCount > 0
      ? "PARTIAL_OFFLINE"
      : warnCount > 0
        ? "PROBE_WARN"
        : pendingCount > 0
          ? "PENDING_PROBE"
          : "ONLINE";
  return {status, missed_count: maxMissed, last_online_at: lastOnline};
}

export function projectDevice(now: number, input: {
  worker?: WorkerRow;
  observation?: GroupRow;
  pool: Pool;
  node: PoolNode;
  group: PoolGroup;
  leased: boolean;
  draining?: boolean;
}): DeviceGroup {
  const {worker, observation, pool, node, group, leased, draining} = input;
  const occupants = parseOccupants(observation?.occupants_json);
  const cards = parseCards(observation?.cards_json);
  const scopes: DeviceGroup["paused_scopes"] = [];
  if (!pool.observe_only && pool.enabled === false) scopes.push("pool");
  else if (pool.paused) scopes.push("pool");
  if (node.paused) scopes.push("node");
  if (group.paused) scopes.push("device_group");

  const schedulingMode = resolveNodeSchedulingMode(pool, node);
  if (pool.observe_only || schedulingMode === "qrun" || schedulingMode === "draining_to_la"
    || schedulingMode === "manual" || schedulingMode === "draining_to_manual") {
    const lastOnline = observation?.last_online_at ?? null;
    const stale = lastOnline != null && now - lastOnline > 90;
    const freshProbe = (observation?.probe_at ?? 0) > 0 && now - (observation?.probe_at ?? 0) <= 180;
    const state = leased
      ? "LEASED"
      : (observation?.occupancy_state === "idle" && freshProbe ? "CONFIRMED_IDLE" : "UNKNOWN_BUSY");
    const healthStatus: DeviceHealth["status"] = lastOnline == null ? "PENDING_PROBE" : stale ? "OFFLINE" : "ONLINE";
    return {
      devices: group.devices.slice().sort((a, b) => a - b),
      state,
      offline: stale,
      quarantined: observation?.quarantined === 1,
      paused: scopes.length > 0,
      draining: Boolean(draining),
      paused_scopes: scopes,
      health: {status: healthStatus, missed_count: stale ? 1 : 0, last_online_at: lastOnline},
      updated_at: Math.max(observation?.probe_at ?? 0, observation?.updated_at ?? 0) || null,
      solid_blocks: [],
      dashed_blocks: [],
      ...(occupants.length ? {occupants} : {}),
      ...(cards.length ? {cards} : {}),
    };
  }

  const fresh = Math.max(observation?.probe_at ?? 0, observation?.occupancy_state === "idle" ? (worker?.last_idle_probe_at ?? 0) : 0);
  const state = leased ? "LEASED" :
    (observation?.occupancy_state === "idle" && fresh > 0 && now - fresh <= 1800 ? "CONFIRMED_IDLE" : "UNKNOWN_BUSY");
  const visibility = observation?.visibility_state ?? "pending";
  return {
    devices: group.devices.slice().sort((a, b) => a - b), state, offline: offline(now, worker),
    quarantined: observation?.quarantined === 1, paused: scopes.length > 0, draining: Boolean(draining),
    paused_scopes: scopes,
    health: {
      status: visibility === "online" ? "ONLINE" : visibility === "warn" ? "PROBE_WARN" : visibility === "offline" ? "OFFLINE" : "PENDING_PROBE",
      missed_count: observation?.consecutive_failures ?? 0,
      last_online_at: observation?.last_online_at ?? null,
    },
    updated_at: Math.max(fresh, observation?.updated_at ?? 0, worker?.last_heartbeat_at ?? 0) || null,
    solid_blocks: [], dashed_blocks: [],
    ...(occupants.length ? {occupants} : {}),
    ...(cards.length ? {cards} : {}),
  };
}

export async function loadLatestPools(db: SqlStore): Promise<Pools> {
  const row = await db.prepare("SELECT config_json FROM pools_configs ORDER BY revision DESC LIMIT 1")
    .first<{config_json: string}>();
  if (!row?.config_json) return {};
  try {
    return JSON.parse(row.config_json) as Pools;
  } catch {
    return {};
  }
}
