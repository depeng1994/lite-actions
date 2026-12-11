import { useState } from "react";
import { dateFormatter } from "./formal-data.js";
import {
  ACTIVE_CLI_STATUSES,
  canCancelCliTask,
  canMoveUpCliTask,
  cliStatusLabel,
  cliStatusTone,
  cliTaskShape,
  filterCliTasks,
  formatAllocatedNodes,
  sortCliTasks,
} from "./cli-tasks.js";
import { Tag } from "./Views.jsx";

function TaskTime({ value }) {
  if (value == null) return <span className="subtle">—</span>;
  const [date, time] = dateFormatter.format(value * 1000).split(" ");
  return <time className="workflow-time mono" dateTime={new Date(value * 1000).toISOString()}>{date}<small>{time}</small></time>;
}

export function TasksView({ cliTasks = [], clusterPools = [], canManage, open, onMoveUp, busyTaskId }) {
  const [filters, setFilters] = useState({ pool: "", user: "", status: "" });
  const sorted = sortCliTasks(cliTasks);
  const visible = filterCliTasks(sorted, filters);
  const activeCount = visible.filter((task) => ACTIVE_CLI_STATUSES.has(task.status)).length;
  const queuedCount = visible.filter((task) => task.status === "queued").length;

  const pools = [...new Set([
    ...clusterPools.map(({ pool }) => pool).filter(Boolean),
    ...cliTasks.map((task) => task.pool).filter(Boolean),
  ])].sort();

  const updateFilter = (key, value) => setFilters((previous) => ({ ...previous, [key]: value }));

  return <main className="standard-view">
    <div className="page-heading">
      <div>
        <h1>CLI 任务队列</h1>
        <p>与 <code>lite-actions list</code> 共用同一队列，展示任务规格、版本 ID、产物目录，支持管理员插队与取消。</p>
      </div>
    </div>
    <div className="workflow-filters" aria-label="CLI 任务筛选">
      <label>资源池
        <select value={filters.pool} onChange={(event) => updateFilter("pool", event.target.value)}>
          <option value="">全部资源池</option>
          {pools.map((pool) => <option key={pool} value={pool}>{pool}</option>)}
        </select>
      </label>
      <label>用户
        <input
          type="text"
          className="cli-user-filter"
          placeholder="工号 / 用户名"
          value={filters.user}
          onChange={(event) => updateFilter("user", event.target.value)}
        />
      </label>
      <label>状态
        <select value={filters.status} onChange={(event) => updateFilter("status", event.target.value)}>
          <option value="">全部状态</option>
          <option value="active">仅活动</option>
          <option value="queued">排队中</option>
          <option value="running">运行中</option>
          <option value="finished">已完成</option>
        </select>
      </label>
      {(filters.pool || filters.user || filters.status) && (
        <button className="text-button" onClick={() => setFilters({ pool: "", user: "", status: "" })}>清除筛选</button>
      )}
    </div>
    <div className="workflow-count subtle">
      <div className="workflow-count-main">
        <span role="status">共 {visible.length} 个任务 · {activeCount} 个活动 · {queuedCount} 个排队中</span>
      </div>
      <div className="workflow-count-main"><span>北京时间 (UTC+8)</span></div>
    </div>
    <div className="table-scroll workflow-table-scroll">
      <table className="data-table cli-tasks-grid" aria-label="CLI 任务队列">
        <thead>
          <tr>
            <th scope="col">顺位</th>
            <th scope="col">任务 ID</th>
            <th scope="col">用户</th>
            <th scope="col">任务名</th>
            <th scope="col">资源池 / 规格</th>
            <th scope="col">状态</th>
            <th scope="col">分配节点</th>
            <th scope="col">版本 ID</th>
            <th scope="col">产物目录</th>
            <th scope="col">提交 / 结束</th>
            <th scope="col">操作</th>
          </tr>
        </thead>
        <tbody>
          {visible.map((task) => {
            const busy = busyTaskId === task.task_id;
            const movable = canMoveUpCliTask(task);
            const cancellable = canCancelCliTask(task);
            const isQueued = task.status === "queued";
            const shortCommit = task.git_commit ? task.git_commit.slice(0, 8) : "";
            return <tr key={task.task_id} data-cli-task-id={task.task_id}>
              <td className="mono">{isQueued && task.queue_pos != null ? task.queue_pos : <span className="subtle">—</span>}</td>
              <td><code className="cli-task-id">{task.task_id}</code></td>
              <td className="mono">{task.user_id}</td>
              <td>
                <strong>{task.task_name}</strong>
                <small>{task.gitea_repo}{shortCommit ? ` · ${shortCommit}` : ""}</small>
              </td>
              <td>
                <span className="mono">{task.pool}</span>
                <small className="mono">{cliTaskShape(task)} · {task.timeout_minute}m</small>
              </td>
              <td><Tag tone={cliStatusTone(task.status)}>{cliStatusLabel(task.status)}</Tag></td>
              <td className="mono">{formatAllocatedNodes(task.allocated_nodes)}</td>
              <td><code className="cli-version-id">{task.version_id}</code></td>
              <td>
                {task.result_dir
                  ? <code className="cli-result-dir" title={task.result_dir}>{task.result_dir}</code>
                  : <span className="subtle">—</span>}
              </td>
              <td className="case-times">
                <TaskTime value={task.created_at} />
                <span className="subtle"> / </span>
                <TaskTime value={task.finished_at} />
              </td>
              <td>
                <div className="workflow-actions">
                  {isQueued && (
                    <button
                      className="button small"
                      disabled={busy || !movable}
                      title={!movable ? "已在队首" : "与同池前一位任务交换顺序"}
                      onClick={() => (canManage ? onMoveUp(task) : open({ type: "login" }))}
                    >
                      {!movable ? "已在队首" : canManage ? "插队" : "登录后插队"}
                    </button>
                  )}
                  {cancellable && (
                    <button
                      className="button small danger-subtle"
                      disabled={busy}
                      onClick={() => open(canManage ? { type: "cli-cancel", taskId: task.task_id } : { type: "login" })}
                    >
                      {canManage ? "取消" : "登录后取消"}
                    </button>
                  )}
                </div>
              </td>
            </tr>;
          })}
          {!visible.length && (
            <tr><td colSpan={11} className="empty">当前没有 CLI 任务</td></tr>
          )}
        </tbody>
      </table>
    </div>
  </main>;
}
