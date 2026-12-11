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

export const CLI_STATUS_TONE = {
  queued: "amber",
  staging: "blue",
  running: "teal",
  cancelling: "amber",
  passed: "teal",
  failed: "red",
  timed_out: "red",
  cancelled: "gray",
};

export const ACTIVE_CLI_STATUSES = new Set(["queued", "staging", "running", "cancelling"]);
export const CANCELLABLE_CLI_STATUSES = new Set(["queued", "staging", "running"]);

export function cliStatusLabel(status) {
  return CLI_STATUS_LABEL[status] || status || "排队中";
}

export function cliStatusTone(status) {
  return CLI_STATUS_TONE[status] || "gray";
}

export function cliTaskShape(task) {
  if (task?.shape) return task.shape;
  return `${task?.nnodes ?? 1}x${task?.ngpus_per_node ?? 8}`;
}

export function formatAllocatedNodes(nodes) {
  if (!Array.isArray(nodes) || !nodes.length) return "—";
  return nodes.map((entry) => {
    if (typeof entry === "string") return entry;
    if (entry && typeof entry === "object") {
      const host = entry.host_id || entry.display_host_id || entry.node || entry.name;
      if (host && Array.isArray(entry.devices) && entry.devices.length) {
        return `${host}(${entry.devices.join(",")})`;
      }
      return host || JSON.stringify(entry);
    }
    return String(entry);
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

function statusRank(status) {
  if (status === "running" || status === "staging" || status === "cancelling") return 0;
  if (status === "queued") return 1;
  return 2;
}

export function sortCliTasks(tasks = []) {
  return [...tasks].sort((left, right) => {
    const rankDiff = statusRank(left.status) - statusRank(right.status);
    if (rankDiff !== 0) return rankDiff;
    if (statusRank(left.status) === 0) {
      return (left.started_at ?? left.created_at ?? 0) - (right.started_at ?? right.created_at ?? 0)
        || String(left.task_id).localeCompare(String(right.task_id));
    }
    if (left.status === "queued") {
      return (left.queue_priority ?? Number.MAX_SAFE_INTEGER) - (right.queue_priority ?? Number.MAX_SAFE_INTEGER)
        || (left.created_at ?? 0) - (right.created_at ?? 0)
        || String(left.task_id).localeCompare(String(right.task_id));
    }
    return (right.finished_at ?? right.updated_at ?? 0) - (left.finished_at ?? left.updated_at ?? 0)
      || (right.created_at ?? 0) - (left.created_at ?? 0)
      || String(left.task_id).localeCompare(String(right.task_id));
  });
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
