import { dateFormatter, poolId, workflowKey } from "./formal-data.js";
import { computeElapsedMinutes, groupActiveRuns, summarizeRun } from "./workflows.js";
import {
  ACTIVE_CLI_STATUSES,
  IN_FLIGHT_CLI_STATUSES,
  cliCardHours,
  cliDurationMinutes,
  cliMaxCards,
  cliStatusLabel,
} from "./cli-tasks.js";

const workerDisplay = (value) => (value ? value[0].toUpperCase() + value.slice(1) : "");

function normalizeText(value) {
  return String(value ?? "").toLowerCase().replace(/[\s#]/g, "");
}

export function buildQueueEntries({
  cases = [],
  nodes = [],
  workflowOrder = [],
  history = [],
  cliTasks = [],
  nowMs = Date.now(),
}) {
  const activeRuns = groupActiveRuns(cases, nodes, undefined, nowMs);
  const activeKeys = new Set(activeRuns.map(workflowKey));
  const rawWorkflows = [...activeRuns, ...history.filter((run) => !activeKeys.has(workflowKey(run)))]
    .map((run) => ({ run, summary: summarizeRun(run) }));

  const activeWorkflows = rawWorkflows
    .filter(({ summary }) => summary.active)
    .map(({ run, summary }) => {
      const seq = typeof run.sequence === "number" ? run.sequence : (workflowOrder.indexOf(workflowKey(run)) + 1);
      return toWorkflowEntry(run, summary, seq, nowMs);
    });

  const historyWorkflows = rawWorkflows
    .filter(({ summary }) => !summary.active)
    .sort((a, b) => {
      if (typeof a.run.sequence === "number" && typeof b.run.sequence === "number") return b.run.sequence - a.run.sequence;
      return (b.summary.end ?? 0) - (a.summary.end ?? 0) || workflowKey(a.run).localeCompare(workflowKey(b.run));
    })
    .map(({ run, summary }, index) => {
      const seq = typeof run.sequence === "number" ? run.sequence : -index - 1;
      return toWorkflowEntry(run, summary, seq, nowMs);
    });

  const activeCli = cliTasks
    .filter((task) => ACTIVE_CLI_STATUSES.has(task.status))
    .map((task) => {
      const inFlight = IN_FLIGHT_CLI_STATUSES.has(task.status);
      const seq = inFlight ? 0 : (task.queue_pos ?? 0);
      return toCliEntry(task, seq, nowMs);
    });

  const historyCli = cliTasks
    .filter((task) => !ACTIVE_CLI_STATUSES.has(task.status))
    .sort((a, b) => (b.finished_at ?? b.updated_at ?? b.created_at ?? 0) - (a.finished_at ?? a.updated_at ?? a.created_at ?? 0))
    .map((task, index) => toCliEntry(task, -index - 1, nowMs));

  const active = [...activeWorkflows, ...activeCli].sort(compareActiveEntries);
  const finished = [...historyWorkflows, ...historyCli].sort(
    (a, b) => (b.end ?? b.submitted ?? 0) - (a.end ?? a.submitted ?? 0) || a.key.localeCompare(b.key),
  );

  return { active, history: finished };
}

function compareActiveEntries(a, b) {
  if (a.inFlight !== b.inFlight) return Number(b.inFlight) - Number(a.inFlight);
  if (a.seq !== b.seq) return a.seq - b.seq;
  return (a.submitted ?? 0) - (b.submitted ?? 0) || a.key.localeCompare(b.key);
}

function resolveCliTimeoutInfo(task, nowMs) {
  const adminMin = Number.isInteger(task.admin_timeout_minute) && task.admin_timeout_minute > 0
    ? task.admin_timeout_minute
    : null;
  const requestedMin = Number.isInteger(task.requested_timeout_minute) && task.requested_timeout_minute > 0
    ? task.requested_timeout_minute
    : (Number.isInteger(task.timeout_minute) && task.timeout_minute > 0 ? task.timeout_minute : null);
  const poolLimitMin = Number.isInteger(task.pool_timeout_limit_minute) && task.pool_timeout_limit_minute > 0
    ? task.pool_timeout_limit_minute
    : null;
  const inFlight = IN_FLIGHT_CLI_STATUSES.has(task.status);
  const isQueued = task.status === "queued";

  let timeoutMinute = null;
  let timeoutSource = "user";
  if (adminMin != null) {
    timeoutMinute = adminMin;
    timeoutSource = "admin";
  } else if (isQueued) {
    if (requestedMin != null && poolLimitMin != null) {
      timeoutMinute = Math.min(requestedMin, poolLimitMin);
      timeoutSource = poolLimitMin < requestedMin ? "policy" : "user";
    } else {
      timeoutMinute = requestedMin;
      timeoutSource = "user";
    }
  } else {
    timeoutMinute = Number.isInteger(task.timeout_minute) && task.timeout_minute > 0 ? task.timeout_minute : requestedMin;
    timeoutSource = requestedMin != null && timeoutMinute != null && timeoutMinute < requestedMin ? "policy" : "user";
  }

  let remainingMinutes = null;
  if (inFlight && task.started_at != null && timeoutMinute != null) {
    const elapsedMin = Math.max(0, (nowMs - task.started_at * 1000) / 60000);
    remainingMinutes = Math.max(0, Math.ceil(timeoutMinute - elapsedMin));
  }

  return {
    timeoutMinute,
    timeoutSource,
    requestedMin,
    poolLimitMin,
    adminMin,
    adminBy: task.admin_timeout_by || null,
    remainingMinutes,
  };
}

function toWorkflowEntry(run, summary, seq, nowMs) {
  const wfKey = workflowKey(run);
  const elapsed = summary.start != null && (summary.end != null || summary.active)
    ? computeElapsedMinutes({ start: summary.start, end: summary.end }, nowMs)
    : null;
  const triggerSub = [run.trigger, run.pr && `#${run.pr}`, run.author && `@${run.author}`].filter(Boolean).join(" ");
  return {
    kind: "workflow",
    key: `wf:${wfKey}`,
    workflowKey: wfKey,
    active: summary.active,
    inFlight: summary.active && summary.result !== "排队中",
    seq,
    seqLabel: `Workflow#${seq}`,
    seqHint: !summary.active
      ? `Workflow 历史序号 ${seq}`
      : seq === 0 ? "Workflow 在途运行中（全局序号 0）" : `Workflow 全局排队顺位 #${seq}`,
    submitted: run.submitted ?? null,
    source: run.platform,
    model: run.model || "",
    repo: run.repo || "",
    repoSub: run.owner || "",
    pools: summary.pools,
    poolNames: summary.pools.map((value) => (value.includes("/") ? value.split("/").slice(1).join("/") : value)),
    maxCards: summary.maxCards,
    identityPrimary: `${run.action}${run.number == null ? "" : ` #${run.number}`} · 尝试 ${run.attempt}`,
    identitySecondary: run.title || run.action || "",
    status: summary.result,
    actor: `@${run.actor}`,
    triggerSub,
    timeoutMinute: null,
    timeoutInfo: null,
    start: summary.start,
    end: summary.end,
    elapsed,
    cardHours: summary.cardHours,
    cardHoursAsOfNow: Boolean(run.cardHoursAsOfNow ?? summary.active),
    cardHoursPartial: Boolean(summary.partialCardHours),
    run,
    summary,
  };
}

function toCliEntry(task, seq, nowMs) {
  const active = ACTIVE_CLI_STATUSES.has(task.status);
  const inFlight = IN_FLIGHT_CLI_STATUSES.has(task.status);
  const worker = workerDisplay(task.worker);
  const fullPool = task.pool ? (worker ? poolId(worker, task.pool) : task.pool) : "";
  const shortCommit = task.git_commit ? task.git_commit.slice(0, 8) : "";
  const timeoutInfo = resolveCliTimeoutInfo(task, nowMs);
  return {
    kind: "cli",
    key: `cli:${task.task_id}`,
    taskId: task.task_id,
    active,
    inFlight,
    seq,
    seqLabel: `CLI#${seq}`,
    seqHint: !active
      ? `CLI 历史记录 #${Math.abs(seq)}`
      : inFlight ? "CLI 任务执行中（已分配节点）" : `CLI 资源池 ${task.pool} 队内顺位 #${seq}`,
    submitted: task.created_at == null ? null : task.created_at * 1000,
    source: "CLI",
    model: "",
    repo: task.gitea_repo || "",
    repoSub: shortCommit ? `commit ${shortCommit}` : "",
    pools: fullPool ? [fullPool] : [],
    poolNames: task.pool ? [task.pool] : [],
    maxCards: cliMaxCards(task),
    identityPrimary: task.task_id,
    identitySecondary: task.task_name || "",
    status: cliStatusLabel(task.status),
    actor: task.user_id || "—",
    triggerSub: "lite-actions submit",
    timeoutMinute: timeoutInfo.timeoutMinute,
    timeoutInfo,
    start: task.started_at == null ? null : task.started_at * 1000,
    end: task.finished_at == null ? null : task.finished_at * 1000,
    elapsed: cliDurationMinutes(task, nowMs),
    cardHours: cliCardHours(task, nowMs),
    cardHoursAsOfNow: inFlight,
    cardHoursPartial: false,
    task,
  };
}

export const QUEUE_COLUMNS = [
  { key: "seq", label: "展开 / 顺位", numeric: true, value: (e) => e.seq, text: (e) => e.seqLabel },
  { key: "submitted", label: "提交时间", date: true, value: (e) => e.submitted },
  { key: "repo", label: "来源 / 仓库", value: (e) => `${e.source} ${e.repo} ${e.repoSub}` },
  { key: "pools", label: "资源池 / 最大卡数", value: (e) => `${e.pools.join(" · ")} 最大 ${e.maxCards} 卡` },
  { key: "identity", label: "任务 ID / Workflow", value: (e) => `${e.identityPrimary} ${e.identitySecondary} ${e.run?.id ?? ""}` },
  { key: "status", label: "状态", value: (e) => e.status },
  { key: "actor", label: "用户 / 触发", value: (e) => `${e.actor} ${e.triggerSub}` },
  {
    key: "timeout",
    label: "超时时间",
    numeric: true,
    value: (e) => e.timeoutMinute,
    text: (e) => (e.timeoutMinute == null
      ? "—"
      : `${e.timeoutMinute} 分钟 ${e.timeoutInfo?.timeoutSource === "admin" ? "管理员" : ""}`),
  },
  { key: "times", label: "开始 / 结束", date: true, value: (e) => e.start ?? e.end },
  { key: "hours", label: "耗时 / 卡时", numeric: true, value: (e) => (e.cardHours == null ? null : Number(e.cardHours.toFixed(2))) },
];

export function matchesColumnFilter(entry, column, raw) {
  const query = raw?.trim();
  if (!query) return true;
  const value = column.value(entry);
  if (value == null) return query === "—" || query === "-";
  if (column.numeric) {
    const match = query.match(/^(>=|<=|>|<|=)?\s*(-?\d+(?:\.\d+)?)$/);
    if (!match) {
      return column.text ? normalizeText(column.text(entry)).includes(normalizeText(query)) : false;
    }
    const bound = Number(match[2]);
    switch (match[1]) {
      case ">": return value > bound;
      case ">=": return value >= bound;
      case "<": return value < bound;
      case "<=": return value <= bound;
      default: return value === bound;
    }
  }
  const label = column.date ? dateFormatter.format(value) : value;
  return normalizeText(label).includes(normalizeText(query));
}

export function matchesQueueFilters(entry, filters = {}, columnFilters = {}) {
  if (filters.source && entry.source !== filters.source) return false;
  if (filters.model && entry.model !== filters.model) return false;
  if (filters.repo && entry.repo !== filters.repo) return false;
  if (filters.pool) {
    if (filters.pool.includes("/")) {
      const poolName = filters.pool.split("/").slice(1).join("/");
      const hasScopedPool = entry.pools.some((item) => item.includes("/"));
      const matched = hasScopedPool ? entry.pools.includes(filters.pool) : entry.poolNames.includes(poolName);
      if (!matched) return false;
    } else if (!entry.poolNames.includes(filters.pool)) {
      return false;
    }
  }
  if (filters.status === "active" && !entry.active) return false;
  if (filters.status === "history" && entry.active) return false;
  if (filters.status === "running" && !entry.inFlight) return false;
  if (filters.status === "queued" && !(entry.active && !entry.inFlight)) return false;
  if (filters.keyword?.trim()) {
    const kw = normalizeText(filters.keyword);
    const haystack = [
      entry.seqLabel, entry.source, entry.repo, entry.identityPrimary, entry.identitySecondary,
      entry.actor, entry.triggerSub, entry.run?.id, entry.task?.version_id,
    ].map(normalizeText).join(" ");
    if (!haystack.includes(kw)) return false;
  }
  return QUEUE_COLUMNS.every((column) => matchesColumnFilter(entry, column, columnFilters[column.key]));
}

export function sortQueueEntries(entries, sort) {
  if (!sort) return entries;
  const column = QUEUE_COLUMNS.find(({ key }) => key === sort.key);
  if (!column) return entries;
  return [...entries].sort((a, b) => {
    const left = column.value(a);
    const right = column.value(b);
    if (left == null || right == null) return Number(left == null) - Number(right == null);
    const diff = typeof left === "number" ? left - right : String(left).localeCompare(String(right), "zh-CN", { numeric: true });
    return sort.direction === "ascending" ? diff : -diff;
  });
}
