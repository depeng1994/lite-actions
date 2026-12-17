import { computeElapsedMinutes } from "./workflows.js";

export const CLI_STATUS_LABEL = {
  queued: "排队中",
  staging: "准备中",
  running: "运行中",
  cancelling: "取消中",
  passed: "成功",
  failed: "失败",
  timed_out: "超时",
  cancelled: "已取消",
};

const LA_CONTAINER_TASK_RE = /^la-([A-Za-z0-9_-]{1,128})-n\d+$/;

export function extractCliTaskIdFromContainer(containerName) {
  if (typeof containerName !== "string") return null;
  const match = LA_CONTAINER_TASK_RE.exec(containerName.trim());
  return match ? match[1] : null;
}

export function extractCliTaskIdFromOccupants(occupants) {
  if (!Array.isArray(occupants)) return null;
  for (const occ of occupants) {
    const taskId = extractCliTaskIdFromContainer(occ?.container_name);
    if (taskId) return taskId;
  }
  return null;
}

export const ACTIVE_CLI_STATUSES = new Set(["queued", "staging", "running", "cancelling"]);
export const IN_FLIGHT_CLI_STATUSES = new Set(["staging", "running", "cancelling"]);

export const STAGE_TIMING_SPECS = [
  { key: "submit_ms", short: "0", label: "提交", slaMs: 15_000 },
  { key: "stage_a_ms", short: "A", label: "拉取/检出", slaMs: 30_000 },
  { key: "stage_b_ms", short: "B", label: "权重加载", slaMs: 60_000 },
  { key: "stage_c_ms", short: "C", label: "结果回传", slaMs: 30_000 },
];

export function cliStatusLabel(status) {
  return CLI_STATUS_LABEL[status] || status || "排队中";
}

export function cliTaskShape(task) {
  return `${task?.nnodes ?? 1}x${task?.ngpus_per_node ?? 8}`;
}

export function cliMaxCards(task) {
  return Math.max(0, Number(task?.nnodes ?? 1) * Number(task?.ngpus_per_node ?? 8));
}

export function cliDurationMinutes(task, nowMs = Date.now()) {
  if (!task || task.started_at == null) return null;
  const start = task.started_at * 1000;
  const end = task.finished_at != null ? task.finished_at * 1000 : null;
  if (end == null && !IN_FLIGHT_CLI_STATUSES.has(task.status)) return null;
  return computeElapsedMinutes({ start, end }, nowMs);
}

export function cliCardHours(task, nowMs = Date.now()) {
  const elapsed = cliDurationMinutes(task, nowMs);
  const cards = cliMaxCards(task);
  if (elapsed == null || !cards) return null;
  return Number(((elapsed * cards) / 60).toFixed(2));
}

export function formatAllocatedNodes(nodes) {
  if (!Array.isArray(nodes) || !nodes.length) return "—";
  return nodes.join(", ");
}

export function formatCliExitCodes(exitCodes) {
  const entries = Object.entries(exitCodes || {});
  return entries.length ? entries.map(([rank, code]) => `rank ${rank}: ${code}`).join(" · ") : "—";
}

export function cliEnvCount(env) {
  return Object.keys(env?.global || {}).length
    + Object.values(env?.nodes || {}).reduce((sum, map) => sum + Object.keys(map || {}).length, 0);
}

export function cliPoolDisplay(task) {
  const worker = task?.worker ? task.worker[0].toUpperCase() + task.worker.slice(1) : "";
  return task?.pool ? (worker ? `${worker} / ${task.pool}` : task.pool) : "—";
}

export function canCancelCliTask(task) {
  return Boolean(task && ACTIVE_CLI_STATUSES.has(task.status) && task.status !== "cancelling");
}

export function canMoveUpCliTask(task) {
  return Boolean(task?.status === "queued" && task.can_move_up);
}

export function formatStageDuration(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const tenths = Math.round(ms / 100);
  if (tenths < 600) return `${(tenths / 10).toFixed(1)}s`;
  const minutes = Math.floor(tenths / 600);
  const seconds = ((tenths % 600) / 10).toFixed(1);
  return `${minutes}m ${seconds}s`;
}

export function validStageTiming(task, key) {
  const value = task?.stage_timings?.[key];
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

export function percentile(values, p) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const index = (sorted.length - 1) * p;
  const lo = Math.floor(index);
  const hi = Math.ceil(index);
  const value = lo === hi ? sorted[lo] : sorted[lo] + (sorted[hi] - sorted[lo]) * (index - lo);
  return Math.round(value * 100) / 100;
}

export function summarizeStageTimings(tasks = [], serverStages = null) {
  return STAGE_TIMING_SPECS.map((spec) => {
    const server = serverStages?.[spec.key];
    const slaMs = typeof server?.sla_ms === "number" ? server.sla_ms : spec.slaMs;
    const values = tasks.map((task) => validStageTiming(task, spec.key)).filter((val) => val != null);
    const passCount = values.filter((val) => val <= slaMs).length;
    const count = server?.count ?? values.length;
    const p50 = server ? server.p50 : percentile(values, 0.5);
    const p95 = server ? server.p95 : percentile(values, 0.95);
    const slaPass = server ? server.sla_pass : (p95 == null ? null : p95 <= slaMs);
    const passRate = count > 0 && values.length > 0 && (!server || values.length === count)
      ? Math.round((passCount / values.length) * 100)
      : null;
    return {
      ...spec,
      label: server?.label || `${spec.short} · ${spec.label}`,
      slaMs,
      count,
      p50,
      p95,
      slaPass,
      passRate,
    };
  });
}

export function taskTimingSummary(task, stageKey = "") {
  let totalMs = 0;
  let measuredCount = 0;
  let focusMs = -1;
  let overCount = 0;
  let worstRatio = 0;
  for (const spec of STAGE_TIMING_SPECS) {
    const value = validStageTiming(task, spec.key);
    if (value == null) continue;
    totalMs += value;
    measuredCount += 1;
    if (stageKey && spec.key === stageKey) focusMs = value;
    if ((!stageKey || spec.key === stageKey) && value > spec.slaMs) {
      overCount += 1;
      worstRatio = Math.max(worstRatio, value / spec.slaMs);
    }
  }
  return { totalMs, measuredCount, focusMs, overCount, worstRatio };
}

export function summarizePoolTimings(tasks = []) {
  const byPool = new Map();
  for (const task of tasks) {
    if (!task?.pool) continue;
    const list = byPool.get(task.pool) ?? [];
    list.push(task);
    byPool.set(task.pool, list);
  }
  return [...byPool.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([pool, items]) => {
      const stages = summarizeStageTimings(items);
      let measured = 0;
      let slowCount = 0;
      for (const item of items) {
        const meta = taskTimingSummary(item);
        if (meta.measuredCount > 0) {
          measured += 1;
          if (meta.overCount > 0) slowCount += 1;
        }
      }
      return {
        pool,
        count: items.length,
        stages,
        slowCount,
        allPassRate: measured ? Math.round(((measured - slowCount) / measured) * 100) : null,
      };
    });
}

export function rankTimingTasks(tasks = [], { pool = "", stage = "", onlySlow = false } = {}) {
  return tasks
    .filter((task) => (!pool || task.pool === pool) && (!stage || validStageTiming(task, stage) != null))
    .map((task) => ({ task, meta: taskTimingSummary(task, stage) }))
    .filter(({ meta }) => !onlySlow || meta.overCount > 0)
    .sort((a, b) =>
      b.meta.worstRatio - a.meta.worstRatio
      || (stage ? b.meta.focusMs - a.meta.focusMs : 0)
      || b.meta.totalMs - a.meta.totalMs
      || (b.task.created_at ?? 0) - (a.task.created_at ?? 0));
}
