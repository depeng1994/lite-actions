import { displayNodeHost } from "./formal-data.js";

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

export const ACTIVE_CLI_STATUSES = new Set(["queued", "staging", "running", "cancelling"]);
export const CANCELLABLE_CLI_STATUSES = new Set(["queued", "staging", "running"]);

export function cliStatusLabel(status) {
  return CLI_STATUS_LABEL[status] || status || "排队中";
}

export function cliTaskShape(task) {
  if (task?.shape) return task.shape;
  return `${task?.nnodes ?? 1}x${task?.ngpus_per_node ?? 8}`;
}

export function formatAllocatedNodes(nodes) {
  if (!Array.isArray(nodes) || !nodes.length) return "—";
  return nodes.map((entry) => {
    const host = displayNodeHost(entry) || (entry && typeof entry === "object" ? entry.node || entry.name : null);
    if (host && Array.isArray(entry?.devices) && entry.devices.length) return `${host}(${entry.devices.join(",")})`;
    return host || (typeof entry === "object" ? JSON.stringify(entry) : String(entry));
  }).join(", ");
}

export function canCancelCliTask(task) {
  return Boolean(task && CANCELLABLE_CLI_STATUSES.has(task.status));
}

export function canMoveUpCliTask(task) {
  if (!task || task.status !== "queued") return false;
  if (typeof task.can_move_up === "boolean") return task.can_move_up;
  return (task.queue_pos ?? 0) > 1;
}

export function filterCliTasks(tasks = [], filters = {}) {
  const poolFilter = (filters.pool || "").trim();
  const userFilter = (filters.user || "").trim().toLowerCase();
  const statusFilter = (filters.status || "").trim();
  const assetsGroupFilter = (filters.assetsGroup || "").trim();
  return tasks.filter((task) => {
    if (poolFilter && task.pool !== poolFilter) return false;
    if (userFilter && !String(task.user_id || "").toLowerCase().includes(userFilter)) return false;
    if (assetsGroupFilter && task.assets_group !== assetsGroupFilter) return false;
    if (statusFilter === "active") return ACTIVE_CLI_STATUSES.has(task.status);
    if (statusFilter === "finished") return !ACTIVE_CLI_STATUSES.has(task.status);
    if (statusFilter === "running") return task.status === "running" || task.status === "staging" || task.status === "cancelling";
    if (statusFilter && task.status !== statusFilter) return false;
    return true;
  });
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
