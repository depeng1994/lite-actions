import { ArrowDown, ArrowRight, ArrowSquareOut, ArrowUp, CaretUpDown, FunnelSimple, LockSimple, Minus, PencilSimple, Plus } from "@phosphor-icons/react";
import { Fragment, useEffect, useLayoutEffect, useRef, useState } from "react";
import { allocationEntries, clock, dateFormatter, plannedTime, poolId, repositories, workflowKey } from "./formal-data.js";
import { actionsUrl, computeElapsedMinutes, initialWorkflowHistorySize, queuedChildren, terminalStatuses, workflowHistoryPageSize } from "./workflows.js";
import {
  STAGE_TIMING_SPECS,
  canCancelCliTask,
  canMoveUpCliTask,
  cliMaxCards,
  cliStatusLabel,
  formatAllocatedNodes,
  formatCliExitCodes,
  formatStageDuration,
  validStageTiming,
} from "./cli-tasks.js";
import { buildQueueEntries, matchesQueueFilters, QUEUE_COLUMNS, sortQueueEntries } from "./queue-model.js";
import { getCliTaskDetail } from "./control-api.js";
import { CliCommandsPreview, CopyCode } from "./Dialogs.jsx";
import { StageProportionTrack } from "./EfficiencyView.jsx";
import { Details, Status, Tag, WorkflowTime } from "./Views.jsx";

const cardHoursFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const columnCount = QUEUE_COLUMNS.length + 1;
const SOURCE_TONE = { CLI: "blue", GitHub: "gray", GitCode: "amber" };

function CasePhase({ item, config, nodes }) {
  const queued = item.status === "排队中";
  const planned = queued ? plannedTime(item, config, nodes) : null;
  const planText = item.projectionStatus === "WAITING_EXTERNAL"
    ? "等待外部释放"
    : planned == null ? "暂无估算" : `预计 ${clock(planned)}`;
  return <>
    <Status value={item.status} />
    {queued && <small>{planText} · 顺位 {item.position}</small>}
  </>;
}

function CaseDuration({ item }) {
  const elapsed = item.elapsed == null ? null : computeElapsedMinutes({ elapsed: item.elapsed });
  if (elapsed == null) return "—";
  if (terminalStatuses.has(item.status)) return `${elapsed} 分钟`;
  return <>已用 {elapsed} 分钟
    <small>{item.estimate ? `预计 ${item.estimate} 分钟 · ${item.samples} 个样本` : "暂无估算"}</small>
  </>;
}

function CasesTable({ run, config, nodes, open }) {
  return <table className="data-table cases-table" aria-label={`Workflow #${run.id} 的子用例`}>
    <thead>
      <tr>
        <th scope="col">用例</th>
        <th scope="col">阶段</th>
        <th scope="col">申请资源</th>
        <th scope="col">实际分配／设备 ID</th>
        <th scope="col">开始／结束</th>
        <th scope="col">耗时</th>
      </tr>
    </thead>
    <tbody>{run.cases.map((item) => {
      const allocations = allocationEntries(item, null, nodes);
      return <tr key={item.historyId ?? item.id}>
        <td>
          <button className="text-button case-detail" onClick={() => open(item.historyId
            ? { type: "history", runKey: workflowKey(run), historyId: item.historyId }
            : { type: "case", caseId: item.id })}>{item.name}</button>
          {item.isTest && <small>TEST · {item.reporterId}</small>}
          {item.archived && <small>归档</small>}
        </td>
        <td><CasePhase item={item} config={config} nodes={nodes} /></td>
        <td>{item.worker} / {item.pool} · {item.nodes} 节点 · {item.cards} 卡</td>
        <td>{allocations.length
          ? <div className="case-allocations">
              {allocations.map((entry, idx) => <div className="case-allocation" key={`${entry.host}-${entry.group ?? idx}`}>
                <code>{entry.host}</code>
                {entry.group && <> <small>{entry.group}</small></>}
                {idx < allocations.length - 1 && <span className="sr-only">、</span>}
              </div>)}
            </div>
          : <span className="subtle">—</span>}</td>
        <td className="case-times"><WorkflowTime value={item.start} /><span className="subtle"> / </span><WorkflowTime value={item.end} /></td>
        <td><CaseDuration item={item} /></td>
      </tr>;
    })}</tbody>
  </table>;
}

function formatElapsedSeconds(sec) {
  if (sec == null) return "—";
  if (sec < 60) return `${sec} 秒`;
  const mins = Math.round(sec / 60);
  return `${mins} 分钟`;
}

function CliTimeoutHistoryCard({ task, access, live, detailRevision }) {
  const changeCount = Number(task.timeout_change_count ?? 0);
  const inlineChanges = Array.isArray(task.timeout_changes) ? task.timeout_changes : null;
  const fetchKey = live && changeCount > 0 ? `${access}:${task.task_id}:${changeCount}:${detailRevision}` : null;
  const [state, setState] = useState({ key: null, changes: null, error: "" });

  useEffect(() => {
    if (!fetchKey) return undefined;
    let cancelled = false;
    getCliTaskDetail(access, task.task_id)
      .then((detail) => {
        if (!cancelled) {
          setState({
            key: fetchKey,
            changes: Array.isArray(detail?.timeout_changes) ? detail.timeout_changes : [],
            error: "",
          });
        }
      })
      .catch((error) => {
        if (!cancelled) setState({ key: fetchKey, changes: [], error: error?.message || "加载超时修改记录失败" });
      });
    return () => { cancelled = true; };
  }, [access, task.task_id, fetchKey]);

  const loading = Boolean(fetchKey && state.key !== fetchKey);
  const changes = fetchKey ? (state.key === fetchKey ? state.changes : []) : (inlineChanges ?? []);
  const requestedMin = task.requested_timeout_minute ?? task.timeout_minute;
  const poolLimit = task.pool_timeout_limit_minute;

  return <section className="cli-meta-card cli-timeout-history" aria-label="超时设置记录">
    <div className="cli-timeout-history-head">
      <h3>超时设置记录</h3>
      {changeCount > 0 && <Tag tone="amber">{changeCount} 次修改</Tag>}
    </div>
    {changeCount === 0 && !changes.length ? (
      <p className="subtle">
        暂无管理员修改记录 · 当前按用户请求 {requestedMin ?? "—"} 分钟
        {poolLimit != null ? `与池当前上限 ${poolLimit} 分钟取小生效` : "生效"}。
      </p>
    ) : loading ? (
      <p className="subtle">正在加载超时修改记录…</p>
    ) : state.error ? (
      <p className="form-error" role="alert">{state.error}</p>
    ) : !changes.length ? (
      <p className="subtle">暂无管理员修改记录。</p>
    ) : (
      <div className="table-scroll">
        <table className="data-table timeout-history-table">
          <thead>
            <tr>
              <th scope="col">时间</th>
              <th scope="col">管理员</th>
              <th scope="col">当时状态</th>
              <th scope="col">最终超时</th>
              <th scope="col">已运行</th>
            </tr>
          </thead>
          <tbody>
            {changes.map((item) => {
              const immediate = item.elapsed_sec != null && item.to_effective_minute * 60 <= item.elapsed_sec;
              const cleared = item.to_admin_minute == null;
              return <tr key={item.change_id} className={immediate ? "timeout-change-immediate" : undefined}>
                <td className="mono">{dateFormatter.format(item.created_at * 1000)}</td>
                <td>
                  <span className="mono">{item.actor_username}</span>{" "}
                  <small className="subtle">({item.actor_role})</small>
                </td>
                <td>{cliStatusLabel(item.task_status)}</td>
                <td className="mono">
                  {item.from_effective_minute} → <strong>{item.to_effective_minute}</strong> 分钟
                  {cleared && <span className="subtle">（清除管理员设置）</span>}
                  {immediate && <> <Tag tone="red">触发立即超时</Tag></>}
                </td>
                <td className="mono">{formatElapsedSeconds(item.elapsed_sec)}</td>
              </tr>;
            })}
          </tbody>
        </table>
      </div>
    )}
  </section>;
}

function CliTimeoutCell({ entry, canManage, open }) {
  const info = entry.timeoutInfo;
  if (!info || info.timeoutMinute == null) return <span className="subtle">—</span>;
  const isAdmin = info.timeoutSource === "admin";
  const adminTip = [
    `管理员锁定${info.adminBy ? ` · by ${info.adminBy}` : ""}`,
    info.requestedMin != null ? `用户请求 ${info.requestedMin} 分钟` : null,
    info.poolLimitMin != null ? `池当前上限 ${info.poolLimitMin} 分钟` : null,
  ].filter(Boolean).join(" · ");
  const subParts = [];
  if (entry.inFlight && info.remainingMinutes != null) {
    subParts.push(info.remainingMinutes === 0 ? "即将超时" : `剩余 ${info.remainingMinutes} 分钟`);
  } else if (entry.active && !entry.inFlight) {
    if (info.requestedMin != null) subParts.push(`用户 ${info.requestedMin}m`);
    if (info.poolLimitMin != null) subParts.push(`池上限 ${info.poolLimitMin}m`);
  } else if (isAdmin) {
    subParts.push(`管理员锁定${info.adminBy ? ` · ${info.adminBy}` : ""}`);
  }
  return <div className="queue-timeout-cell">
    <div className="queue-timeout-main">
      <span className="mono">{info.timeoutMinute} 分钟</span>
      {isAdmin && <Tag tone="amber" title={adminTip}><LockSimple size={11} weight="bold" /> 管理员</Tag>}
      {canManage && entry.active && (
        <button
          type="button"
          className="icon-button timeout-edit-btn"
          aria-label={`设置任务 ${entry.taskId} 超时时间`}
          title="设置最终超时时间（管理员）"
          onClick={() => open({ type: "cli-timeout", taskId: entry.taskId })}
        >
          <PencilSimple size={13} />
        </button>
      )}
    </div>
    {subParts.length > 0 && (
      <small className={entry.inFlight && info.remainingMinutes === 0 ? "timeout-soon" : undefined}>
        {subParts.join(" / ")}
      </small>
    )}
  </div>;
}

function CliTaskExpandedPanel({ task, access, live, detailRevision, go }) {
  const maxCards = cliMaxCards(task);
  const segments = STAGE_TIMING_SPECS.map((spec) => ({
    ...spec,
    value: validStageTiming(task, spec.key),
  }));
  const totalOverhead = segments.reduce((sum, item) => sum + (item.value ?? 0), 0);
  const timeoutLabel = task.admin_timeout_minute != null
    ? `${task.admin_timeout_minute} 分钟（管理员锁定${task.admin_timeout_by ? `，by ${task.admin_timeout_by}` : ""}）`
    : (task.timeout_minute != null ? `${task.timeout_minute} 分钟` : "—");

  return <div className="cli-expanded-panel" aria-label={`CLI 任务 ${task.task_id} 详情`}>
    <section className="cli-expanded-stages">
      <div className="cli-expanded-head">
        <div>
          <h3>四阶段耗时明细</h3>
          <span className="subtle">提交 / 拉取检出 / 权重加载 / 结果回传</span>
        </div>
        <button className="text-button small-text" onClick={() => go("efficiency", task.pool || "")}>
          在「任务效率分析」查看{task.pool ? ` ${task.pool} ` : "全部"}统计 <ArrowRight size={14} />
        </button>
      </div>
      <div className="stage-cards-grid">
        {segments.map((spec) => {
          const hasVal = spec.value != null;
          const warn = hasVal && spec.value > spec.slaMs;
          const fill = hasVal ? Math.min(100, Math.max(4, Math.round((spec.value / spec.slaMs) * 100))) : 0;
          return <article key={spec.key} className={`stage-card ${warn ? "stage-card-warn" : ""}`}>
            <div className="stage-card-top">
              <h4>{spec.short} · {spec.label}</h4>
              {hasVal
                ? <Tag tone={warn ? "amber" : "teal"}>{warn ? `超阈值 +${formatStageDuration(spec.value - spec.slaMs)}` : "达标"}</Tag>
                : <Tag tone="gray">待上报</Tag>}
            </div>
            <div className="cli-stage-value">
              <strong className={`mono ${warn ? "stage-metric-warn" : ""}`}>{hasVal ? formatStageDuration(spec.value) : "—"}</strong>
              <span className="subtle mono">SLA &lt;= {Math.round(spec.slaMs / 1000)}s</span>
            </div>
            <div className="stage-bar-track" aria-hidden="true">
              <span className={`stage-bar-fill stage-tone-${spec.short.toLowerCase()} ${warn ? "is-warn" : ""}`} style={{ width: `${fill}%` }} />
            </div>
          </article>;
        })}
      </div>
      {totalOverhead > 0 && <div className="cli-overhead-bar">
        <div className="cli-overhead-meta subtle">
          <span>四阶段累计非计算开销</span>
          <strong className="mono">{formatStageDuration(totalOverhead)}</strong>
        </div>
        <StageProportionTrack segments={segments} total={totalOverhead} />
      </div>}
    </section>

    <div className="cli-expanded-meta-grid">
      <section className="cli-meta-card">
        <h3>执行资源与产物</h3>
        <Details entries={[
          ["申请规格", <span key="shape" className="mono">{task.nnodes ?? 1} 节点 × {task.ngpus_per_node ?? 8} 卡/节点（最大 {maxCards} 卡）</span>],
          ["分配节点", <span key="nodes" className="mono">{formatAllocatedNodes(task.allocated_nodes)}</span>],
          ["版本 ID", <code key="ver">{task.version_id || "—"}</code>],
          ["产物目录", <CopyCode key="dir" value={task.result_dir} title={task.result_dir || undefined} />],
          ["资源组", <span key="ag" className="mono">{task.assets_group || "—"}</span>],
          ["超时上限", <span key="to" className="mono">{timeoutLabel}</span>],
          ["退出码", <span key="ec" className="mono">{formatCliExitCodes(task.exit_codes)}</span>],
        ]} />
      </section>

      <section className="cli-meta-card">
        <h3>镜像与代码版本</h3>
        <Details entries={[
          ["容器镜像", <code key="img">{task.image_ref || "—"}</code>],
          ["镜像摘要", <code key="dig">{task.image_digest || "—"}</code>],
          ["代码仓", <span key="repo" className="mono">{task.gitea_repo || "—"}</span>],
          ["Git Ref", <span key="ref" className="mono">{task.git_ref || "—"}</span>],
          ["Commit", <code key="sha">{task.git_commit ? task.git_commit.slice(0, 12) : "—"}</code>],
        ]} />
        <CliCommandsPreview task={task} showNote />
      </section>
    </div>

    <CliTimeoutHistoryCard task={task} access={access} live={live} detailRevision={detailRevision} />
  </div>;
}

function WorkflowActions({ run, summary, sequence, canManage, open, cancellation, priority }) {
  const prompt = (type) => open(canManage ? { type, runKey: workflowKey(run) } : { type: "login" });
  const queued = queuedChildren(run.cases, run);
  const canMoveUp = !run.isTest && (run.canMoveUp ?? (sequence >= 2 && queued.length > 0));
  return <div className="workflow-actions">
    {!run.isTest && sequence > 0 && queued.length > 0 && !cancellation && (
      <button className="button small" disabled={!canMoveUp || sequence === 1} onClick={() => prompt("expedite")}
        title={sequence === 1 ? "已在队首" : "与前一位 Workflow 交换顺序"}>
        {sequence === 1 ? "已在队首" : canManage ? "插队" : "登录后插队"}
      </button>
    )}
    {priority && <button className="text-button small-text" onClick={() => open({ type: "priority-receipt", runKey: workflowKey(run) })}>插队回执</button>}
    {cancellation
      ? <button className="button small" onClick={() => open({ type: "cancel-receipt", runKey: workflowKey(run) })}>取消进度</button>
      : summary.active && run.cancelSupported && (
        <button className="button small danger-subtle" onClick={() => prompt("cancel")}>{canManage ? "取消" : "登录后取消"}</button>
      )}
  </div>;
}

function CliActions({ task, busy, canManage, open, onMoveUp }) {
  const isQueued = task.status === "queued";
  const movable = canMoveUpCliTask(task);
  const cancellable = canCancelCliTask(task);
  return <div className="workflow-actions">
    {isQueued && (
      <button className="button small" disabled={busy || !movable}
        title={!movable ? "已在当前资源池队首" : "与同池前一位 CLI 任务交换顺序"}
        onClick={() => (canManage ? onMoveUp(task) : open({ type: "login" }))}>
        {!movable ? "已在队首" : canManage ? "插队" : "登录后插队"}
      </button>
    )}
    {cancellable && (
      <button className="button small danger-subtle" disabled={busy}
        onClick={() => open(canManage ? { type: "cli-cancel", taskId: task.task_id } : { type: "login" })}>
        {canManage ? "取消" : "登录后取消"}
      </button>
    )}
  </div>;
}

function SortHeader({ column, sort, change }) {
  const direction = sort?.key === column.key ? sort.direction : null;
  const Icon = direction === "ascending" ? ArrowUp : direction === "descending" ? ArrowDown : CaretUpDown;
  return <th scope="col" aria-sort={direction ?? undefined}>
    <button className="column-sort" onClick={() => change(column.key)} aria-label={`按${column.label}排序`} title="点击切换升序、降序和队列默认顺序">
      {column.label}<Icon size={12} weight={direction ? "bold" : "regular"} />
    </button>
  </th>;
}

function computeVerticalScrollDelta(blockTop, blockBottom, viewTop, viewBottom, margin = 20) {
  const pad = Math.min(margin, Math.max(0, (viewBottom - viewTop) / 4));
  const safeTop = viewTop + pad;
  const safeBottom = viewBottom - pad;
  if (blockTop < safeTop) return blockTop - safeTop;
  if (blockBottom > safeBottom) return Math.min(blockBottom - safeBottom, blockTop - safeTop);
  return 0;
}

function revealExpandedRow(parentRow, expandedRow, scrollContainer) {
  if (scrollContainer && scrollContainer.scrollHeight > scrollContainer.clientHeight + 1) {
    const containerRect = scrollContainer.getBoundingClientRect();
    const theadHeight = scrollContainer.querySelector("thead")?.getBoundingClientRect().height ?? 0;
    const parentRect = parentRow.getBoundingClientRect();
    const expandedRect = expandedRow.getBoundingClientRect();
    const innerDelta = computeVerticalScrollDelta(parentRect.top, expandedRect.bottom, containerRect.top + theadHeight, containerRect.bottom, 12);
    if (innerDelta !== 0) scrollContainer.scrollTop += innerDelta;
  }
  const viewportHeight = Math.min(window.innerHeight, document.documentElement.clientHeight || window.innerHeight);
  const parentRect = parentRow.getBoundingClientRect();
  const expandedRect = expandedRow.getBoundingClientRect();
  const windowDelta = computeVerticalScrollDelta(parentRect.top, expandedRect.bottom, 0, viewportHeight, 20);
  if (windowDelta !== 0) window.scrollBy(0, windowDelta);
}

export function QueueView({
  model = "", initialSource = "", locateTaskId = null, onLocateHandled,
  cases, nodes, clusterPools = [], config, cancellations, priorities, queue,
  cliTasks = [], cliTasksError = "", busyCliTaskId = null, cliDetailRevision = 0, onMoveUpCliTask,
  history, historyHasMore, historyLoaded, historyLoading, historyTotal, truncatedByCapacity, purgedNotice,
  loadMoreHistory, onHistoryFiltersChange, canManage, access = "public", live = false, open, go,
}) {
  const [filters, setFilters] = useState({ source: initialSource, model, repo: "", pool: "", status: "", keyword: "" });
  const [columnFilters, setColumnFilters] = useState({});
  const [showColumns, setShowColumns] = useState(false);
  const [sort, setSort] = useState(null);
  const [limit, setLimit] = useState(initialWorkflowHistorySize);
  const [historyCollapsed, setHistoryCollapsed] = useState(false);
  const [expanded, setExpanded] = useState({});
  const [highlightedKey, setHighlightedKey] = useState(null);
  const tableScrollRef = useRef(null);
  const tableRef = useRef(null);
  const pendingRevealKey = useRef(null);

  const { active, history: finished } = buildQueueEntries({
    cases, nodes, workflowOrder: queue, history, cliTasks,
  });

  useEffect(() => setSort(null), [priorities]);

  useEffect(() => {
    if (!locateTaskId) return;
    const entryKey = `cli:${locateTaskId}`;
    const finishedIdx = finished.findIndex((entry) => entry.key === entryKey);
    const neededLimit = finishedIdx >= 0 ? finishedIdx + 1 : workflowHistoryPageSize;
    setFilters({ source: "", model: "", repo: "", pool: "", status: "", keyword: "" });
    setColumnFilters({});
    setSort(null);
    setHistoryCollapsed(false);
    setLimit((current) => Math.max(current, neededLimit));
    setExpanded((previous) => ({ ...previous, [entryKey]: true }));
    setHighlightedKey(entryKey);
    pendingRevealKey.current = entryKey;
    onHistoryFiltersChange?.({ model: "", repo: "", platform: "", pool: "" });
    onLocateHandled?.();
  }, [locateTaskId, finished.length, onHistoryFiltersChange, onLocateHandled]);

  useLayoutEffect(() => {
    const key = pendingRevealKey.current;
    if (!key) return;
    pendingRevealKey.current = null;
    const rows = tableRef.current?.tBodies?.[0]?.rows;
    const parentRow = rows ? Array.from(rows).find((row) => row.dataset.entryKey === key) : null;
    const expandedRow = parentRow?.nextElementSibling;
    if (!parentRow || !expandedRow?.classList.contains("expanded-cases")) return;
    revealExpandedRow(parentRow, expandedRow, tableScrollRef.current);
  }, [expanded, highlightedKey]);

  const updateFilter = (field, value) => {
    const next = { ...filters, [field]: value, ...(field === "model" ? { repo: "" } : {}) };
    setFilters(next);
    if (field === "model" || field === "repo" || field === "source" || field === "pool") {
      setLimit(initialWorkflowHistorySize);
      const platform = next.source === "GitHub" || next.source === "GitCode" ? next.source : "";
      onHistoryFiltersChange?.({ model: next.model, repo: next.repo, platform, pool: next.pool });
    }
    if (field === "status" && value === "history") setHistoryCollapsed(false);
  };

  const clearAllFilters = () => {
    setFilters({ source: "", model: "", repo: "", pool: "", status: "", keyword: "" });
    setColumnFilters({});
    setLimit(initialWorkflowHistorySize);
    onHistoryFiltersChange?.({ model: "", repo: "", platform: "", pool: "" });
  };

  const changeSort = (key) => setSort((previous) => {
    if (previous?.key !== key) return { key, direction: "ascending" };
    if (previous.direction === "ascending") return { key, direction: "descending" };
    return null;
  });

  const activeMatches = active.filter((entry) => matchesQueueFilters(entry, filters, columnFilters));
  const historicalMatches = finished.filter((entry) => matchesQueueFilters(entry, filters, columnFilters));
  const windowedHistory = sortQueueEntries(historicalMatches, sort).slice(0, limit);
  const shownHistory = historyCollapsed ? [] : windowedHistory;
  const visible = sort ? sortQueueEntries([...shownHistory, ...activeMatches], sort) : null;
  const visibleHistory = sort ? [] : shownHistory.slice().reverse();
  const visibleActive = sort ? [] : activeMatches;

  const historyExcluded = Boolean(filters.status && filters.status !== "history");
  const canLoadMoreHistory = !historyExcluded && !historyCollapsed
    && (limit < historicalMatches.length || (filters.source !== "CLI" && (!historyLoaded || historyHasMore)));

  const loadHistory = async () => {
    if (filters.source === "CLI") {
      setLimit((count) => count + workflowHistoryPageSize);
      return;
    }
    if (!historyLoaded) {
      await loadMoreHistory();
      return;
    }
    if (limit < historicalMatches.length || await loadMoreHistory()) {
      setLimit((count) => count + workflowHistoryPageSize);
    }
  };

  const allEntries = [...active, ...finished];
  const repos = [...new Set([
    ...repositories.filter(({ name }) => !filters.model || name === filters.model).flatMap(({ sources }) => sources),
    ...allEntries.filter((entry) => !filters.model || entry.model === filters.model).map((entry) => entry.repo).filter(Boolean),
  ])].sort();
  const pools = [...new Set([
    ...allEntries.flatMap((entry) => entry.pools),
    ...nodes.filter(({ worker, pool }) => worker && pool).map(({ worker, pool }) => poolId(worker, pool)),
    ...clusterPools.filter(({ worker, pool }) => worker && pool).map(({ worker, pool }) => poolId(worker, pool)),
  ])].sort();

  const activeColumnFilters = Object.values(columnFilters).filter((value) => value.trim()).length;
  const hasTopFilters = Boolean(filters.source || filters.model || filters.repo || filters.pool || filters.status || filters.keyword.trim());
  const clientOnlyFiltered = Boolean(historyExcluded || filters.source === "CLI" || filters.keyword.trim() || activeColumnFilters > 0);
  const cliFinishedMatches = historicalMatches.filter((entry) => entry.kind === "cli").length;
  const totalHistory = historyExcluded ? 0 : (clientOnlyFiltered ? historicalMatches.length : (historyTotal + cliFinishedMatches));

  const toggleExpand = (entryKey) => {
    const isOpen = Boolean(expanded[entryKey]);
    pendingRevealKey.current = isOpen ? null : entryKey;
    setHighlightedKey(null);
    setExpanded((previous) => ({ ...previous, [entryKey]: !isOpen }));
  };

  const renderEntry = (entry) => {
    const isOpen = Boolean(expanded[entry.key]);
    const Expand = isOpen ? Minus : Plus;
    const isWorkflow = entry.kind === "workflow";
    const rowAria = isWorkflow
      ? `Workflow #${entry.run.id} · 尝试 ${entry.run.attempt}`
      : `CLI 任务 ${entry.task.task_id}`;
    const expandAria = isWorkflow
      ? `${isOpen ? "收起" : "展开"} Workflow #${entry.run.id} 的子用例`
      : `${isOpen ? "收起" : "展开"} CLI 任务 ${entry.task.task_id} 详情`;

    return <Fragment key={entry.key}>
      <tr
        aria-label={rowAria}
        data-entry-key={entry.key}
        data-workflow-key={isWorkflow ? entry.workflowKey : undefined}
        data-cli-task-id={!isWorkflow ? entry.taskId : undefined}
        className={`queue-entry-row ${isOpen ? "run-expanded" : ""} ${highlightedKey === entry.key ? "row-located" : ""}`}
        onClick={(event) => {
          if (event.target.closest("a, button, input, select")) return;
          if (window.getSelection?.()?.toString()) return;
          toggleExpand(entry.key);
        }}
      >
        <td>
          <div className="workflow-sequence">
            <button className="expand-workflow" aria-label={expandAria} aria-expanded={isOpen}
              onClick={() => toggleExpand(entry.key)}>
              <Expand size={15} weight="bold" />
            </button>
            <span className={`mono ${!entry.active ? "subtle" : ""}`} title={entry.seqHint}>{entry.seqLabel}</span>
          </div>
        </td>
        <td><WorkflowTime value={entry.submitted} /></td>
        <td>
          <div className="queue-source-line">
            <Tag tone={SOURCE_TONE[entry.source] || "gray"}>{entry.source}</Tag>
            <strong>{entry.repo || "—"}</strong>
          </div>
          {entry.repoSub && <small className={!isWorkflow ? "mono" : undefined}>{entry.repoSub}</small>}
        </td>
        <td className="workflow-pools">
          {entry.pools.length
            ? entry.pools.map((pool) => <span key={pool}>{pool.replace("/", " / ")}</span>)
            : <span className="subtle">—</span>}
          <small className="mono">最大 {entry.maxCards} 卡</small>
        </td>
        <td className="workflow-action-id">
          {isWorkflow ? <>
            <div className="workflow-action-line">
              {entry.run.isTest && <Tag tone="amber">TEST</Tag>}
              <a className="text-button run-id" href={actionsUrl(entry.run)} target="_blank" rel="noreferrer" title={`平台 Actions 链接 · ${entry.run.id}`}>
                {entry.identityPrimary} <ArrowSquareOut size={13} />
              </a>
            </div>
            <small title={entry.identitySecondary}>{entry.identitySecondary}</small>
          </> : <>
            <code>{entry.identityPrimary}</code>
            <small title={entry.identitySecondary}>{entry.identitySecondary}</small>
          </>}
        </td>
        <td title={isWorkflow && entry.active ? "尚未产生最终结果，执行阶段见子用例" : undefined}>
          <Status value={entry.status} />
        </td>
        <td>
          <span className={!isWorkflow ? "mono" : undefined}>{entry.actor}</span>
          {entry.triggerSub && <small>{entry.triggerSub}</small>}
        </td>
        <td>
          {isWorkflow
            ? <span className="subtle">—</span>
            : <CliTimeoutCell entry={entry} canManage={canManage} open={open} />}
        </td>
        <td className="case-times">
          <WorkflowTime value={entry.start} />
          <span className="subtle"> / </span>
          <WorkflowTime value={entry.end} />
        </td>
        <td title={isWorkflow ? "Σ（各子用例实际分配卡数 × 实际执行分钟数）÷ 60，单位为卡·小时" : "按最大卡数与执行时长估算的卡·小时"}>
          {entry.elapsed != null
            ? <span className="mono">{entry.elapsed} 分钟</span>
            : entry.cardHours != null
              ? <span className="mono">{cardHoursFormat.format(entry.cardHours)} 卡·时</span>
              : <span className="subtle">—</span>}
          {entry.cardHours != null && entry.elapsed != null && (
            <small className="mono">
              {cardHoursFormat.format(entry.cardHours)} 卡·时
              {entry.cardHoursAsOfNow && " · 截至当前"}
              {entry.cardHoursPartial && " · 统计不完整"}
            </small>
          )}
          {entry.cardHours != null && entry.elapsed == null && <>
            {entry.cardHoursAsOfNow && <small>截至当前</small>}
            {entry.cardHoursPartial && <small>统计不完整</small>}
          </>}
        </td>
        <td>
          {isWorkflow
            ? <WorkflowActions run={entry.run} summary={entry.summary} sequence={entry.seq} canManage={canManage} open={open}
                cancellation={cancellations[entry.workflowKey]} priority={priorities[entry.workflowKey]} />
            : <CliActions task={entry.task} busy={busyCliTaskId === entry.taskId} canManage={canManage} open={open} onMoveUp={onMoveUpCliTask} />}
        </td>
      </tr>
      {isOpen && <tr className="expanded-cases">
        <td colSpan={columnCount}>
          {isWorkflow
            ? <CasesTable run={entry.run} nodes={nodes} config={config} open={open} />
            : <CliTaskExpandedPanel task={entry.task} access={access} live={live} detailRevision={cliDetailRevision} go={go} />}
        </td>
      </tr>}
    </Fragment>;
  };

  const renderedCount = visible ? visible.length : (visibleHistory.length + visibleActive.length);

  return <main className="standard-view">
    <div className="page-heading">
      <div>
        <h1>任务队列</h1>
        <p>统一查看 CLI 任务与代码仓 Workflow；历史记录位于上方可折叠，活动队列位于下方。点击行可展开四阶段耗时、产物目录或子用例明细。</p>
      </div>
      <button className="button small" onClick={() => go("efficiency")}>
        任务效率分析 <ArrowRight size={15} />
      </button>
    </div>

    <div className="workflow-filters" aria-label="任务队列筛选">
      <label>来源
        <select value={filters.source} onChange={(event) => updateFilter("source", event.target.value)}>
          <option value="">全部来源</option>
          <option value="CLI">CLI</option>
          <option value="GitHub">GitHub</option>
          <option value="GitCode">GitCode</option>
        </select>
      </label>
      <label>模型
        <select value={filters.model} onChange={(event) => updateFilter("model", event.target.value)}>
          <option value="">全部模型</option>
          {repositories.map(({ name }) => <option key={name}>{name}</option>)}
        </select>
      </label>
      <label>仓库
        <select value={filters.repo} onChange={(event) => updateFilter("repo", event.target.value)}>
          <option value="">全部仓库</option>
          {repos.map((repo) => <option key={repo}>{repo}</option>)}
        </select>
      </label>
      <label>资源池
        <select value={filters.pool} onChange={(event) => updateFilter("pool", event.target.value)}>
          <option value="">全部资源池</option>
          {pools.map((pool) => <option key={pool} value={pool}>{pool.replace("/", " / ")}</option>)}
        </select>
      </label>
      <label>状态
        <select value={filters.status} onChange={(event) => updateFilter("status", event.target.value)}>
          <option value="">活动与历史</option>
          <option value="active">仅活动</option>
          <option value="running">运行中</option>
          <option value="queued">排队中</option>
          <option value="history">仅历史</option>
        </select>
      </label>
      <label>搜索
        <input type="text" className="cli-user-filter" placeholder="用户 / 任务 ID / 标题" value={filters.keyword}
          onChange={(event) => updateFilter("keyword", event.target.value)} />
      </label>
      <button className="button small" aria-expanded={showColumns} onClick={() => setShowColumns((value) => !value)}>
        <FunnelSimple size={16} />列筛选{activeColumnFilters > 0 && `（${activeColumnFilters}）`}
      </button>
      {(hasTopFilters || activeColumnFilters > 0) && (
        <button className="text-button" onClick={clearAllFilters}>清除筛选</button>
      )}
    </div>

    {cliTasksError && <p className="stage-timings-status form-error" role="alert">CLI 任务加载失败：{cliTasksError}</p>}

    <div className="workflow-count subtle">
      <div className="workflow-count-main">
        <span role="status">
          {activeMatches.length} 个活动任务 · {historyLoading && !historyLoaded ? "正在加载历史记录" : `已显示 ${shownHistory.length} / ${totalHistory} 条历史记录`}
        </span>
        {windowedHistory.length > 0 && (
          <button className="button small" aria-expanded={!historyCollapsed} onClick={() => setHistoryCollapsed((value) => !value)}>
            {historyCollapsed ? "展开历史记录" : "折叠历史记录"}
          </button>
        )}
        {canLoadMoreHistory && (
          <button className="button small" onClick={loadHistory} disabled={historyLoading}>
            {historyLoading ? "加载中…" : (historyLoaded || filters.source === "CLI") ? `再加载 ${workflowHistoryPageSize} 条历史` : "加载最近 5 条历史"}
          </button>
        )}
      </div>
      <div className="workflow-count-main">
        {sort && <button className="text-button" onClick={() => setSort(null)}>恢复队列顺序</button>}
        <span>北京时间 (UTC+8)</span>
      </div>
    </div>

    <div className="table-scroll workflow-table-scroll" ref={tableScrollRef}>
      <table className="data-table workflow-grid" aria-label="任务队列" ref={tableRef}>
        <thead>
          <tr>
            {QUEUE_COLUMNS.map((column) => <SortHeader key={column.key} column={column} sort={sort} change={changeSort} />)}
            <th scope="col">操作</th>
          </tr>
          {showColumns && <tr className="workflow-column-filters">
            {QUEUE_COLUMNS.map(({ key, label, numeric }) => <th key={key}>
              <input type="text" aria-label={`筛选${label}`} placeholder={numeric ? "如 >=8" : "筛选"}
                title={numeric ? "支持等值及 >、>=、<、<=" : `筛选${label}`}
                value={columnFilters[key] ?? ""}
                onChange={(event) => setColumnFilters((previous) => ({ ...previous, [key]: event.target.value }))} />
            </th>)}
            <th />
          </tr>}
        </thead>
        <tbody>
          {visible
            ? visible.map(renderEntry)
            : <>
                {visibleHistory.map(renderEntry)}
                {visibleHistory.length > 0 && visibleActive.length > 0 && (
                  <tr className="queue-divider-row">
                    <td colSpan={columnCount}>▲ 以上为已结束历史记录（可折叠） · ▼ 以下为当前活动任务队列（运行中 → 排队中）</td>
                  </tr>
                )}
                {visibleActive.map(renderEntry)}
              </>}
          {historyLoaded && !historyCollapsed && !historyHasMore && truncatedByCapacity && purgedNotice && (
            <tr><td colSpan={columnCount} className="empty subtle">{purgedNotice}</td></tr>
          )}
          {!renderedCount && <tr><td className="empty" colSpan={columnCount}>
            {historyLoading ? "正在加载历史记录…" : historyCollapsed && windowedHistory.length ? "历史记录已折叠" : "当前筛选没有找到任务"}
          </td></tr>}
        </tbody>
      </table>
    </div>
  </main>;
}
