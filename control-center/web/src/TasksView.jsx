import { useEffect, useState } from "react";
import { getCliTaskTimings } from "./control-api.js";
import {
  ACTIVE_CLI_STATUSES,
  canCancelCliTask,
  canMoveUpCliTask,
  cliStatusLabel,
  cliTaskShape,
  filterCliTasks,
  formatAllocatedNodes,
  formatStageDuration,
} from "./cli-tasks.js";
import { Status, Tag, WorkflowTime } from "./Views.jsx";

const STAGE_SHORT_LABELS = [
  ["submit_ms", "0"],
  ["stage_a_ms", "A"],
  ["stage_b_ms", "B"],
  ["stage_c_ms", "C"],
];

function slaTag(stats) {
  if (!stats?.count || stats.sla_pass == null) return <Tag tone="gray">无数据</Tag>;
  return stats.sla_pass ? <Tag tone="teal">达标</Tag> : <Tag tone="amber">超阈值</Tag>;
}

function StageTimingsPanel({ timings, loading, error, poolFilter, assetsGroup, onAssetsGroupChange, limit, onLimitChange }) {
  const stageList = timings?.stages ? Object.values(timings.stages) : [];
  const assetsGroups = timings?.available_assets_groups || [];
  const groupOptions = assetsGroup && !assetsGroups.includes(assetsGroup)
    ? [assetsGroup, ...assetsGroups]
    : assetsGroups;
  const groupComparisons = timings?.stage_b_by_assets_group || [];
  const sampleTasks = timings?.sample_tasks ?? 0;

  return <section className="stage-timings-panel" aria-label="四段耗时看板">
    <div className="stage-timings-header">
      <div className="stage-timings-title">
        <h2>四段耗时看板</h2>
        <span className="subtle">
          {poolFilter ? `资源池 ${poolFilter}` : "全部资源池"}
          {assetsGroup ? ` · 资产组 ${assetsGroup}` : ""}
          {timings ? ` · 样本 ${sampleTasks} 条` : ""}
          {loading ? " · 加载中…" : ""}
        </span>
      </div>
      <div className="stage-timings-controls">
        {groupOptions.length > 0 && (
          <label>资产组
            <select value={assetsGroup} onChange={(event) => onAssetsGroupChange(event.target.value)}>
              <option value="">全部资产组</option>
              {groupOptions.map((group) => <option key={group} value={group}>{group}</option>)}
            </select>
          </label>
        )}
        <label>窗口
          <select value={String(limit)} onChange={(event) => onLimitChange(Number(event.target.value))}>
            <option value="50">最近 50</option>
            <option value="100">最近 100</option>
            <option value="200">最近 200</option>
          </select>
        </label>
      </div>
    </div>

    {error && <p className="stage-timings-status form-error" role="alert">四段耗时加载失败：{error}</p>}
    {!error && !stageList.length && (
      <p className="stage-timings-status subtle">{loading ? "正在加载当前筛选条件下的四段耗时统计…" : "暂无四段耗时统计数据"}</p>
    )}

    {stageList.length > 0 && (
      <div className="stage-cards-grid">
        {stageList.map((card) => {
          const warn = card.count > 0 && card.sla_pass === false;
          return <article key={card.key} className={`stage-card ${warn ? "stage-card-warn" : ""}`}>
            <div className="stage-card-top">
              <h3>{card.label}</h3>
              {slaTag(card)}
            </div>
            <div className="stage-card-metrics">
              <div>
                <span className="stage-metric-label">P50</span>
                <strong className="mono">{formatStageDuration(card.p50)}</strong>
              </div>
              <div>
                <span className="stage-metric-label">P95</span>
                <strong className={`mono ${warn ? "stage-metric-warn" : ""}`}>{formatStageDuration(card.p95)}</strong>
              </div>
            </div>
            <div className="stage-card-foot subtle mono">
              <span>SLA &lt;= {Math.round(card.sla_ms / 1000)}s</span>
              <span>均值 {formatStageDuration(card.mean)}</span>
              <span>{card.count > 0 ? `${formatStageDuration(card.min)}–${formatStageDuration(card.max)}` : "—"}</span>
              <span>n={card.count}</span>
            </div>
          </article>;
        })}
      </div>
    )}

    {groupComparisons.length > 0 && (
      <div className="stage-subpanel">
        <div className="stage-subpanel-header">
          <h3>阶段 B（权重加载）资产组对比</h3>
          <span className="subtle">按 assets_group 分组统计</span>
        </div>
        <div className="table-scroll">
          <table className="data-table stage-compact-table" aria-label="阶段 B 资产组对比">
            <thead>
              <tr>
                <th scope="col">资产组</th>
                <th scope="col">任务数</th>
                <th scope="col">样本</th>
                <th scope="col">P50</th>
                <th scope="col">P95</th>
                <th scope="col">均值</th>
                <th scope="col">最小 / 最大</th>
                <th scope="col">SLA</th>
              </tr>
            </thead>
            <tbody>
              {groupComparisons.map((entry) => (
                <tr key={entry.assets_group}>
                  <td className="mono"><strong>{entry.assets_group}</strong></td>
                  <td className="mono">{entry.task_count}</td>
                  <td className="mono">{entry.stage_b.count}</td>
                  <td className="mono">{formatStageDuration(entry.stage_b.p50)}</td>
                  <td className="mono">{formatStageDuration(entry.stage_b.p95)}</td>
                  <td className="mono">{formatStageDuration(entry.stage_b.mean)}</td>
                  <td className="mono">
                    {entry.stage_b.count > 0
                      ? `${formatStageDuration(entry.stage_b.min)} / ${formatStageDuration(entry.stage_b.max)}`
                      : "—"}
                  </td>
                  <td>{slaTag(entry.stage_b)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    )}
  </section>;
}

function TaskStageTimingsCell({ task, stageMeta }) {
  const timings = task.stage_timings || {};
  const entries = STAGE_SHORT_LABELS
    .map(([key, tag]) => [key, tag, timings[key]])
    .filter(([, , val]) => typeof val === "number" && Number.isFinite(val) && val >= 0);

  if (!entries.length && !task.assets_group) return <span className="subtle">—</span>;
  return <div className="stage-inline-cell">
    {entries.length > 0 ? (
      <div className="stage-inline-timings mono">
        {entries.map(([key, tag, value]) => {
          const slaMs = stageMeta?.[key]?.sla_ms;
          const warn = typeof slaMs === "number" && value > slaMs;
          return <span key={key} className={`stage-chip ${warn ? "is-warn" : ""}`} title={`${stageMeta?.[key]?.label || key}: ${Math.round(value)} ms`}>
            {tag} {formatStageDuration(value)}
          </span>;
        })}
      </div>
    ) : <span className="subtle">—</span>}
    {task.assets_group && <small className="mono">{task.assets_group}</small>}
  </div>;
}

export function TasksView({ cliTasks = [], clusterPools = [], access = "public", live = false, canManage, open, onMoveUp, busyTaskId }) {
  const [filters, setFilters] = useState({ pool: "", user: "", status: "", assetsGroup: "" });
  const [timingsLimit, setTimingsLimit] = useState(50);
  const [timingsState, setTimingsState] = useState({ key: "", data: null, loading: false, error: "" });

  const timingsQueryKey = JSON.stringify([access, filters.pool, filters.assetsGroup, timingsLimit]);

  useEffect(() => {
    if (!live) {
      setTimingsState({ key: "", data: null, loading: false, error: "" });
      return undefined;
    }
    const controller = new AbortController();
    setTimingsState((previous) => ({
      key: timingsQueryKey,
      data: previous.key === timingsQueryKey ? previous.data : null,
      loading: true,
      error: "",
    }));
    getCliTaskTimings(access, {
      pool: filters.pool,
      assetsGroup: filters.assetsGroup,
      limit: timingsLimit,
      signal: controller.signal,
    })
      .then((payload) => {
        if (!controller.signal.aborted) {
          setTimingsState({ key: timingsQueryKey, data: payload, loading: false, error: "" });
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted) {
          setTimingsState({ key: timingsQueryKey, data: null, loading: false, error: error?.message || "请求失败" });
        }
      });
    return () => controller.abort();
  }, [access, cliTasks, filters.assetsGroup, filters.pool, live, timingsLimit, timingsQueryKey]);

  const activeTimings = timingsState.key === timingsQueryKey ? timingsState.data : null;
  const timingsLoading = timingsState.key === timingsQueryKey ? timingsState.loading : live;
  const timingsError = timingsState.key === timingsQueryKey ? timingsState.error : "";

  const visible = filterCliTasks(cliTasks, filters);
  const activeCount = visible.filter((task) => ACTIVE_CLI_STATUSES.has(task.status)).length;
  const queuedCount = visible.filter((task) => task.status === "queued").length;

  const pools = [...new Set([
    ...clusterPools.map(({ pool }) => pool).filter(Boolean),
    ...cliTasks.map((task) => task.pool).filter(Boolean),
  ])].sort();

  const updateFilter = (key, value) => setFilters((previous) => ({
    ...previous,
    [key]: value,
    ...(key === "pool" ? { assetsGroup: "" } : {}),
  }));

  return <main className="standard-view">
    <div className="page-heading">
      <div>
        <h1>CLI 任务队列</h1>
        <p>与 <code>lite-actions list</code> 共用同一队列，展示任务规格、版本 ID、产物目录、四段耗时，支持管理员插队与取消。</p>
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
      {(filters.pool || filters.user || filters.status || filters.assetsGroup) && (
        <button className="text-button" onClick={() => setFilters({ pool: "", user: "", status: "", assetsGroup: "" })}>清除筛选</button>
      )}
    </div>

    <StageTimingsPanel
      timings={activeTimings}
      loading={timingsLoading}
      error={timingsError}
      poolFilter={filters.pool}
      assetsGroup={filters.assetsGroup}
      onAssetsGroupChange={(value) => updateFilter("assetsGroup", value)}
      limit={timingsLimit}
      onLimitChange={setTimingsLimit}
    />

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
            <th scope="col">四段耗时</th>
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
              <td><Status value={cliStatusLabel(task.status)} /></td>
              <td className="mono">{formatAllocatedNodes(task.allocated_nodes)}</td>
              <td><code className="cli-version-id">{task.version_id}</code></td>
              <td>
                {task.result_dir
                  ? <code className="cli-result-dir" title={task.result_dir}>{task.result_dir}</code>
                  : <span className="subtle">—</span>}
              </td>
              <td><TaskStageTimingsCell task={task} stageMeta={activeTimings?.stages} /></td>
              <td className="case-times">
                <WorkflowTime value={task.created_at == null ? null : task.created_at * 1000} />
                <span className="subtle"> / </span>
                <WorkflowTime value={task.finished_at == null ? null : task.finished_at * 1000} />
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
            <tr><td colSpan={12} className="empty">当前没有 CLI 任务</td></tr>
          )}
        </tbody>
      </table>
    </div>
  </main>;
}
