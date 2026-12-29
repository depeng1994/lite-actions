export type WorkerId = "blue" | "yellow";
export type Provider = "github" | "gitcode";
export type Role = "admin" | "super";
export type Phase = "QUEUED" | "RESERVED" | "STAGING" | "RUNNING" | "CLEANING";
export type CaseKind = "train" | "npu_smoke" | "worker_probe" | "test_worker_deploy" | "test_worker_cleanup";
export type Occupancy = "LEASED" | "UNKNOWN_BUSY" | "CONFIRMED_IDLE";
export type CommandStatus = "PENDING" | "ACKED" | "APPLIED" | "PARTIAL_APPLIED" | "NOOP" | "CONFLICT" | "FAILED" | "EXPIRED";

export interface ApiError {
  code: string;
  message: string;
}
export type Session = {authenticated: false} | {authenticated: true; username: string; role: Role};
export interface User {
  user_id: string;
  username: string;
  created_at: number;
  updated_at: number;
}
export interface IssuedKey {
  user_id: string;
  username: string;
  secret_once: string;
}
export interface RunIdentity {
  provider: Provider;
  repo: string;
  run_id: string;
  attempt: number;
}
export interface NodeIdentity {
  node_ref: string;
  display_host_id: string;
  host_id?: string;
}
export interface Allocation extends NodeIdentity {
  devices: number[];
}
export type Projection = {
  task_uid: string;
  projection_status: "SCHEDULED";
  est_start: number;
  est_end: number;
  uncertain_release: boolean;
} | {
  task_uid: string;
  projection_status: "NO_ESTIMATE" | "WAITING_EXTERNAL";
};
export interface SolidBlock {
  task_uid: string;
  start_at: number;
  group_count: number;
  is_primary_row: boolean;
  total_cards: number;
}
export interface OccupancyOccupant {
  username: string | null;
  container_name: string | null;
  cards?: number[];
}
export interface DeviceCardOccupant {
  username: string | null;
  container_name: string | null;
  process_name?: string | null;
  memory_mb?: number | null;
}
export interface DeviceCardState {
  device_id: number;
  state: "idle" | "busy";
  occupants: DeviceCardOccupant[];
}
export type TargetSchedulingMode = "qrun" | "lite-actions" | "manual";
export type SchedulingMode = TargetSchedulingMode | "draining_to_la" | "draining_to_qrun" | "draining_to_manual";
export interface QrunPolicy {
  day_timeout_min: number;
  night_timeout_min: number;
  night_start_hour: number;
  night_end_hour: number;
}
export interface HostQrunRuntime {
  effective_timeout_sec: number | null;
  applied_policy: QrunPolicy | null;
  qrun_only?: boolean | null;
  mode?: SchedulingMode | null;
  active_qrun_jobs?: number | null;
  reported_at: number | null;
}
export interface OccupancyBlock {
  started_at: number;
  last_busy_at: number;
  ended_at: number | null;
  close_reason: "idle" | "unobserved" | null;
  occupants?: OccupancyOccupant[];
}
export interface DeviceGroup {
  devices: number[];
  state: Occupancy;
  offline: boolean;
  quarantined: boolean;
  paused: boolean;
  draining: boolean;
  paused_scopes: ("pool" | "node" | "device_group")[];
  updated_at: number | null;
  health: {status: DeviceHealthStatus; missed_count: number; last_online_at: number | null};
  solid_blocks: SolidBlock[];
  dashed_blocks: Projection[];
  occupancy_blocks?: OccupancyBlock[];
  occupants?: OccupancyOccupant[];
  cards?: DeviceCardState[];
}
export interface WorkerStatus {
  worker_id: WorkerId;
  offline: boolean;
  healthy: boolean;
  last_heartbeat_at: number | null;
  applied_rev: number;
  latest_revision: number;
  active_count: number;
  queued_count: number;
  code_sha: string | null;
}
export interface Overview {
  workers: WorkerStatus[];
  active_count: number;
  queued_count: number;
  page_refresh_sec: 30;
}
export interface TimelineCliTask {
  task_id: string;
  task_name: string;
  user_id: string;
  gitea_repo: string;
  worker_id: WorkerId;
  pool: string;
  status: CliTaskStatus;
  nnodes: number;
  ngpus_per_node: number;
  timeout_minute: number;
  started_at: number | null;
  finished_at: number | null;
  allocation: Allocation[];
}
export interface Timeline {
  workers: (WorkerStatus & {
    pools: {
      pool_name: string;
      type: string;
      enabled: boolean;
      paused: boolean;
      draining: boolean;
      observe_only?: boolean;
      visibility?: "public" | "authenticated";
      health: DeviceHealth;
      nodes: (NodeIdentity & {draining: boolean; health: DeviceHealth; device_groups: DeviceGroup[]})[];
    }[];
  })[];
  zero_card_tasks: TaskSummary[];
  projections: Projection[];
  tasks_by_uid: Record<string, TaskSummary>;
  queued_by_pool: Record<string, TaskSummary[]>;
  cli_tasks?: TimelineCliTask[];
  history_tasks?: TaskSummary[];
  history_task_uids?: string[];
  now: number;
}
export interface ModelsResponse {
  default_model: string;
  models: ModelTab[];
}
export interface ModelRepo {
  provider: Provider;
  repo: string;
  cancel_supported: boolean;
  repo_scope?: "组织仓" | "个人仓";
}
export interface ModelTab {
  slug: string;
  display_name: string;
  default: boolean;
  active_count: number;
  repos: ModelRepo[];
}
export interface TaskSummary extends RunIdentity {
  task_uid: string;
  worker_id: WorkerId;
  reporter_id?: string | null;
  is_test?: boolean;
  logical_model: string;
  dispatch_id: string | null;
  run_number: number | null;
  display_title: string | null;
  case_id: string;
  test_id: string;
  label: string;
  kind: CaseKind;
  target_pool: string;
  req_nodes: number;
  req_devices: number;
  pr_number: number | null;
  pr_author: string | null;
  trigger_actor: string | null;
  event_type: string | null;
  workflow_file: string | null;
  phase: Phase | null;
  status: string | null;
  queued_at: number | null;
  finished_at: number | null;
  allocation: Allocation[];
  estimated_sec: number | null;
  sample_count: number;
  estimate_status: "ESTIMATED" | "NO_ESTIMATE" | "EXCEEDED";
  cancel_supported: boolean;
  can_move_up: boolean;
  queue_pos: number | null;
  duration_sec?: number | null;
  submitted_at: number | null;
  workflow_name: string | null;
  started_at: number | null;
  allocated_cards: number;
  storage_tier?: "hot" | "cold" | null;
  run_url: string;
}
export interface TaskDetail extends TaskSummary {
  reserved_at: number | null;
  staging_at: number | null;
  running_at: number | null;
  cleaning_at: number | null;
  duration_sec: number | null;
  timing_reliable: boolean;
  exit_code: number | null;
  cleanup_verified: boolean | null;
}
export type ClusterScope = "pool" | "node" | "device_group";
export type ClusterOperation =
  | { op: "PAUSE" | "RESUME" | "DRAIN"; scope: ClusterScope; pool: string; host_id?: string; devices?: number[] }
  | { op: "ADD_POOL" | "ADD_NODE" | "ADD_DEVICE_GROUP"; pool: string; host_id?: string; value: unknown }
  | { op: "DELETE_POOL" | "DELETE_NODE" | "DELETE_DEVICE_GROUP"; pool: string; host_id?: string; devices?: number[] }
  | { op: "SET_OCCUPANCY_POLICY"; pool: string; host_id: string; occupancy_policy?: "wait" | "preempt"; value?: unknown }
  | { op: "SET_QRUN_POLICY"; scope: "pool" | "node"; pool: string; host_id?: string; qrun_policy?: QrunPolicy; value?: unknown }
  | { op: "SET_QRUN_ONLY"; scope: "pool" | "node"; pool: string; host_id?: string; qrun_only?: boolean; clear_node_overrides?: boolean; value?: unknown }
  | { op: "SET_SCHEDULING_MODE"; scope?: "node"; pool: string; host_id: string; mode: TargetSchedulingMode }
  | { op: "SET_AGENT_RUNTIME"; pool: string; agent_runtime?: {user: string; default_image_ref?: string; build_args?: Record<string, string>} | null; value?: {user: string; default_image_ref?: string; build_args?: Record<string, string>} | null };
export interface ClusterPreview {
  base_revision: number;
  preview_hash: string;
  affected_groups: {worker_id: WorkerId; pool_name: string; host_id: string; devices: number[]}[];
  drain_cancel_tasks: string[];
  active_leases: string[];
  blocking_reasons?: string[];
  migrate_from_pool?: string | null;
  migrate_to_pool?: string | null;
}
export interface ClusterSync {
  revision: number;
  sha256: string;
  command_ids: string[];
}
export type CancellationStatus =
  "SUBMITTED" | "FORCE_CANCEL_PENDING" | "PLATFORM_DONE" | "COMPLETED" | "COMPLETED_WITH_QUARANTINE" | "FAILED";
export interface Cancellation extends RunIdentity {
  cancel_id: string;
  status: CancellationStatus;
  created_at: number;
  submitted_at: number | null;
  force_cancel_sent_at: number | null;
  platform_conclusion: string | null;
  platform_error: string | null;
}

export type DeviceHealthStatus = "PENDING_PROBE" | "ONLINE" | "PROBE_WARN" | "OFFLINE" | "PARTIAL_OFFLINE";
export interface DeviceHealth {
  status: DeviceHealthStatus;
  missed_count: number;
  last_online_at: number | null;
}

export type WorkflowResult = "QUEUED" | "RUNNING" | "PASS" | "FAIL";
export interface WorkflowRow extends RunIdentity {
  is_test?: boolean;
  reporter_ids?: string[];
  sequence: number;
  submitted_at: number | null;
  run_number: number | null;
  display_title: string | null;
  repo_scope?: "组织仓" | "个人仓";
  logical_model: string;
  workflow_name: string | null;
  workflow_file: string | null;
  pools: string[];
  max_cards: number;
  result: WorkflowResult;
  trigger_actor: string | null;
  event_type: string | null;
  pr_number: number | null;
  pr_author: string | null;
  started_at: number | null;
  finished_at: number | null;
  card_hours: number | null;
  card_hours_as_of_now: boolean;
  card_hours_partial: boolean;
  cancel_supported: boolean;
  can_move_up: boolean;
  active_cancel_id?: string;
  cases: TaskSummary[];
}
export interface WorkflowList {
  queue_version: number;
  active: WorkflowRow[];
  history: WorkflowRow[];
  history_total: number;
  next_cursor: string | null;
  has_more: boolean;
  truncated_by_capacity: boolean;
  purged_notice: string | null;
}
export interface WorkflowMoveUpRequest {
  provider: Provider;
  repo: string;
  run_id: string;
  attempt: number;
  queue_version: number;
  idempotency_key?: string;
}
export interface WorkflowPriorityOp {
  op_id: string;
  queue_version: number;
  status: "PENDING" | "NOOP" | "APPLIED" | "CONFLICT" | "FAILED";
}

export type CliTaskStatus =
  | "queued"
  | "staging"
  | "running"
  | "cancelling"
  | "passed"
  | "failed"
  | "timed_out"
  | "cancelled";

export interface CliTimeoutChange {
  change_id: number;
  task_id: string;
  actor_username: string;
  actor_role: Role;
  task_status: CliTaskStatus;
  from_admin_minute: number | null;
  to_admin_minute: number | null;
  from_effective_minute: number;
  to_effective_minute: number;
  elapsed_sec: number | null;
  created_at: number;
}

export interface CliTaskView {
  task_id: string;
  version_id: string;
  user_id: string;
  task_name: string;
  pool: string;
  worker: WorkerId | null;
  status: CliTaskStatus;
  nnodes: number;
  ngpus_per_node: number;
  timeout_minute: number;
  requested_timeout_minute?: number | null;
  pool_timeout_limit_minute?: number | null;
  admin_timeout_minute?: number | null;
  admin_timeout_by?: string | null;
  admin_timeout_at?: number | null;
  timeout_change_count?: number;
  timeout_changes?: CliTimeoutChange[];
  image_ref: string;
  image_digest: string;
  gitea_repo: string;
  git_ref: string;
  git_commit: string;
  commands?: Record<string, string>;
  env?: Record<string, unknown>;
  allocated_nodes: string[];
  exit_codes: Record<string, number>;
  result_dir: string | null;
  assets_group: string | null;
  stage_timings: Record<string, number>;
  queue_priority: number;
  queue_pos: number | null;
  can_move_up: boolean;
  cancel_requested: boolean;
  can_start?: boolean;
  created_at: number;
  updated_at: number;
  started_at: number | null;
  finished_at: number | null;
}

export type StageTimingKey = "submit_ms" | "stage_a_ms" | "stage_b_ms" | "stage_c_ms";

export interface StageTimingStats {
  key: StageTimingKey;
  label: string;
  sla_ms: number;
  count: number;
  p50: number | null;
  p95: number | null;
  sla_pass: boolean | null;
}

export interface TaskTimingsSummary {
  sample_tasks: number;
  stages: Record<StageTimingKey, StageTimingStats>;
  now: number;
}
