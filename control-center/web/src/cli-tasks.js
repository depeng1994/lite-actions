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

export function cliStatusLabel(status) {
  return CLI_STATUS_LABEL[status] || status || "排队中";
}

export function cliTaskShape(task) {
  return `${task?.nnodes ?? 1}x${task?.ngpus_per_node ?? 8}`;
}

export function formatAllocatedNodes(nodes) {
  if (!Array.isArray(nodes) || !nodes.length) return "—";
  return nodes.join(", ");
}

export function canCancelCliTask(task) {
  return Boolean(task && ACTIVE_CLI_STATUSES.has(task.status) && task.status !== "cancelling");
}

export function canMoveUpCliTask(task) {
  return Boolean(task?.status === "queued" && task.can_move_up);
}

export function filterCliTasks(tasks = [], filters = {}) {
  const poolFilter = (filters.pool || "").trim();
  const userFilter = (filters.user || "").trim().toLowerCase();
  const statusFilter = (filters.status || "").trim();
  return tasks.filter((task) => {
    if (poolFilter && task.pool !== poolFilter) return false;
    if (userFilter && !String(task.user_id || "").toLowerCase().includes(userFilter)) return false;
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
