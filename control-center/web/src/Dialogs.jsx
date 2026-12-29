import { ArrowRight, ArrowSquareOut, ArrowUp, Check, Copy, Pause, ShieldCheck, StopCircle, Warning } from "@phosphor-icons/react";
import { useEffect, useRef, useState } from "react";
import { allocationEntries, clock, clusterNoteKey, dateFormatter, dateTimeSecondFormatter, displayNodeHost, flagFor, impactOf, plannedTime, runs, workflowKey } from "./formal-data.js";
import { Details, DialogActions, DialogClose, formatOccupantsTooltip, formatQrunOnlySummary, formatQrunPolicySummary, formatSchedulingMode, ResourceStatus, Status, Tag } from "./Views.jsx";
import { lastSeenDateTime, resourceHealth } from "./resource-health.js";
import { clusterPreview, getCliTaskDetail, getTaskDetail } from "./control-api.js";
import { commandStatusLabel, commandStatusTone } from "./command-status.js";
import {
  STAGE_TIMING_SPECS,
  cliCardHours,
  cliDurationMinutes,
  cliEnvCount,
  cliMaxCards,
  cliPoolDisplay,
  cliStatusLabel,
  cliTaskShape,
  formatAllocatedNodes,
  formatCliExitCodes,
  formatStageDuration,
  validStageTiming,
} from "./cli-tasks.js";
import { actionsUrl, computeElapsedMinutes } from "./workflows.js";

export async function copyToClipboard(value) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      return;
    } catch {
      // Fall through to the selection-based browser fallback.
    }
  }
  const input = document.createElement("textarea");
  input.value = value;
  input.setAttribute("readonly", "");
  input.style.position = "fixed";
  input.style.opacity = "0";
  document.body.appendChild(input);
  input.select();
  try {
    if (!document.execCommand("copy")) throw new Error("clipboard unavailable");
  } finally {
    input.remove();
  }
}

function CopyCommand({ value }) {
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState(false);
  return <div className="command-block">
    <div className="command-block-header"><span>在目标 Worker 主机执行</span><button className="button small" type="button" onClick={async () => {
      try {
        await copyToClipboard(value);
        setCopied(true);
        setError(false);
        window.setTimeout(() => setCopied(false), 1800);
      } catch {
        setCopied(false);
        setError(true);
      }
    }}><Copy size={15} />{copied ? "已复制" : "复制命令"}</button></div>
    <pre><code>{value}</code></pre>
    {error && <p role="status" className="subtle">浏览器未允许自动复制，请选中命令后手动复制。</p>}
  </div>;
}

export function Dialog({ title, subtitle, close, drawer = false, children }) {
  const element = useRef(null);
  useEffect(() => {
    const dialog = element.current;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return <dialog ref={element} className={`dialog ${drawer ? "drawer" : ""}`} aria-label={title}
    onCancel={(event) => { event.preventDefault(); close(); }}
    onClick={(event) => { if (event.target === event.currentTarget && !drawer) close(); }}>
    <div className="dialog-inner">
      <header className="dialog-header"><div><h2>{title}</h2>{subtitle && <p>{subtitle}</p>}</div><DialogClose close={close} /></header>
      {children}
    </div>
  </dialog>;
}

export function LoginForm({ close, login }) {
  const [name, setName] = useState("");
  const [key, setKey] = useState("");
  const [error, setError] = useState("");
  return <Dialog title="登录" subtitle="使用用户名和网站登录密钥执行管理操作。" close={close}>
    <form onSubmit={async (event) => {
      event.preventDefault();
      const result = await login(name.trim(), key);
      if (result?.ok !== true && result !== true) setError(result?.message || "用户名或登录密钥有误。");
    }}>
      <div className="form-fields">
        <label>用户名<input required autoComplete="username" value={name} onChange={(event) => setName(event.target.value)} placeholder="输入用户名" /></label>
        <label>网站登录密钥<input required autoComplete="current-password" value={key} onChange={(event) => setKey(event.target.value)} type="password" placeholder="输入登录密钥" /></label>
        {error && <p role="alert" className="form-error">{error}</p>}
      </div>
      <DialogActions close={close}><button className="button primary" type="submit">登录</button></DialogActions>
    </form>
  </Dialog>;
}

function RunDetails({ run, runUrl, submittedAt }) {
  const link = runUrl || actionsUrl(run);
  const submitted = submittedAt ?? (run.submitted == null ? null : run.submitted / 1000);
  return <Details entries={[
    ["平台", run.platform], ["仓库", `${run.repo} · ${run.owner}`], ["PR", run.pr ? `#${run.pr}` : "—"],
    ["PR 作者", run.author ? `@${run.author}` : "—"], ["触发来源", run.trigger], ["触发者", `@${run.actor}`],
    ["提交时间", formatUnixTime(submitted)],
    ["Workflow", <a key="url" className="text-button" href={link} target="_blank" rel="noreferrer">{run.action} #{run.id} · 尝试 {run.attempt} <ArrowSquareOut size={13} /></a>],
  ]} />;
}

function formatUnixTime(seconds) {
  return seconds == null ? "—" : dateTimeSecondFormatter.format(seconds * 1000);
}

function taskOccupancy(item, detail) {
  const allocated = item.status !== "排队中" && (detail?.allocation?.length || item.allocations?.length);
  const start = detail?.reserved_at ?? detail?.staging_at ?? detail?.started_at ?? (item.start == null ? null : item.start / 1000);
  const end = detail?.finished_at ?? (item.end == null ? null : item.end / 1000);
  return [
    ["占用开始时间", formatUnixTime(allocated ? start : null)],
    ["占用结束时间", formatUnixTime(allocated ? end : null)],
  ];
}

function useTaskDetail(access, taskUid, live) {
  const [detail, setDetail] = useState(null);
  useEffect(() => {
    if (!live || !taskUid) return undefined;
    let cancelled = false;
    getTaskDetail(access, taskUid).then((data) => { if (!cancelled) setDetail(data); }).catch(() => undefined);
    return () => { cancelled = true; };
  }, [access, taskUid, live]);
  return detail;
}

function InlineDetail({ id, title, subtitle, status, close, action, footer, children }) {
  return <section className="inline-detail" id={id} aria-labelledby={`${id}-title`}>
    <header className="inline-detail-header">
      <div className="inline-detail-heading">
        <h2 id={`${id}-title`}>{title}</h2>
        {status}
        <p>{subtitle}</p>
      </div>
      <div className="inline-detail-actions">{action}<DialogClose close={close} /></div>
    </header>
    <div className="inline-detail-columns">{children}</div>
    {footer && <div className="inline-detail-footer">{footer}</div>}
  </section>;
}

function TaskDetailFrame({ title, subtitle, status, close, inline, action, children }) {
  if (inline) return <InlineDetail id="timeline-detail" title={title} subtitle={subtitle}
    status={<Status value={status} />} close={close} action={action}>{children}</InlineDetail>;
  return <Dialog drawer title={title} subtitle={subtitle} close={close}>
    <div className="drawer-body"><Status value={status} />{children}</div>
    {action && <div className="dialog-actions">{action}</div>}
  </Dialog>;
}

function TaskDetailColumn({ title, children }) {
  return <div className="task-detail-column"><h3>{title}</h3>{children}</div>;
}

export function CaseDialog({ item, run: suppliedRun, nodes, config, access = "public", live = false, inline = false, close, go }) {
  const run = suppliedRun || runs.find((candidate) => workflowKey(candidate) === item.run);
  const node = nodes.find(({ id }) => id === item.node);
  const detail = useTaskDetail(access, item.taskUid, live);
  const isQueued = item.status === "排队中";
  const elapsed = detail?.duration_sec != null
    ? computeElapsedMinutes({ elapsed: detail.duration_sec / 60 })
    : computeElapsedMinutes(detail?.started_at != null
      ? { ...item, elapsed: null, start: detail.started_at * 1000, end: detail.finished_at != null ? detail.finished_at * 1000 : item.end }
      : item);
  const planned = plannedTime(item, config, nodes);
  const allocEntries = allocationEntries(item, detail, nodes);
  const allocSummary = allocEntries.length ? `${item.worker} / ${item.pool} · ${allocEntries.map((entry) => entry.host).join("、")}` : "等待分配";
  const deviceSummary = allocEntries.length > 1
    ? allocEntries.map((entry) => `${entry.host}: ${entry.devicesText || entry.group || "—"}`).join(" / ")
    : allocEntries[0]?.devicesText || allocEntries[0]?.group || "—";
  const action = <button className="button" onClick={() => { close(); go("queue", run.model); }}>查看任务队列 <ArrowRight size={16} /></button>;
  return <TaskDetailFrame title={item.name} subtitle={`${run.action} #${run.id} · ${run.repo}`} status={item.status}
    close={close} inline={inline} action={action}>
    <TaskDetailColumn title="Workflow"><RunDetails run={run} runUrl={detail?.run_url || item.runUrl} submittedAt={detail?.submitted_at} /></TaskDetailColumn>
    <TaskDetailColumn title="资源与排期">
      <Details entries={[
        ["申请资源", `${item.worker} / ${item.pool} · ${item.nodes} 节点 · ${item.cards} 卡`],
        ["实际分配", allocSummary],
        ["设备 ID", deviceSummary],
        [isQueued ? "预计开始" : "开始时间", isQueued ? (item.projectionStatus === "WAITING_EXTERNAL" ? "等待外部释放" : clock(planned)) : (detail?.started_at ? formatUnixTime(detail.started_at) : clock(item.started))],
        ...taskOccupancy(item, detail),
        ["已用时长", elapsed == null ? "—" : `${elapsed} 分钟`],
        ["预计总时长", item.estimate ? `${item.estimate} 分钟 · ${item.samples} 个成功样本` : "暂无估算 · 0 个样本"],
        ...(item.estimate && elapsed != null && elapsed > item.estimate ? [["预计状态", "已超过预计"]] : []),
        ...(isQueued ? [["队列顺位", `第 ${item.position} 位`]] : []),
      ]} />
    </TaskDetailColumn>
    {detail && <TaskDetailColumn title="各阶段时间（北京时间）">
        <Details entries={[
          ["入队", formatUnixTime(detail.queued_at)],
          ["租约", formatUnixTime(detail.reserved_at)],
          ["准备", formatUnixTime(detail.staging_at)],
          ["运行", formatUnixTime(detail.running_at)],
          ["清理", formatUnixTime(detail.cleaning_at)],
          ["数据层级", detail.storage_tier === "cold" ? "冷归档" : "热库"],
        ]} />
    </TaskDetailColumn>}
  </TaskDetailFrame>;
}

export function HistoryDialog({ run, item, nodes = [], access = "public", live = false, inline = false, close }) {
  const detail = useTaskDetail(access, item.taskUid || item.historyId, live);
  const elapsedMinutes = detail?.duration_sec != null
    ? computeElapsedMinutes({ elapsed: detail.duration_sec / 60 })
    : item.elapsed == null ? null : computeElapsedMinutes({ elapsed: item.elapsed });
  const elapsed = elapsedMinutes == null ? "—" : `${elapsedMinutes} 分钟`;
  const start = detail?.started_at ? detail.started_at * 1000 : item.start;
  const end = detail?.finished_at ? detail.finished_at * 1000 : item.end;
  const allocEntries = allocationEntries(item, detail, nodes);
  const allocSummary = allocEntries.length ? `${item.worker} / ${item.pool} · ${allocEntries.map((entry) => entry.host).join("、")}` : "—";
  const deviceSummary = allocEntries.length > 1
    ? allocEntries.map((entry) => `${entry.host}: ${entry.devicesText || entry.group || "—"}`).join(" / ")
    : allocEntries[0]?.devicesText || allocEntries[0]?.group || "—";
  const storageTier = detail?.storage_tier ?? item.storageTier;
  return <TaskDetailFrame title={item.name} subtitle={`历史用例 · Workflow #${run.id}`} status={item.status} close={close} inline={inline}>
    <TaskDetailColumn title="Workflow"><RunDetails run={run} runUrl={detail?.run_url || item.runUrl} submittedAt={detail?.submitted_at} /></TaskDetailColumn>
    <TaskDetailColumn title="执行明细">
      <Details entries={[
        ["开始时间", start ? dateFormatter.format(start) : "—"], ["结束时间", end ? dateFormatter.format(end) : "—"],
        ...taskOccupancy(item, detail),
        ["耗时", elapsed],
        ["退出码", detail?.exit_code != null ? String(detail.exit_code) : "—"],
        ["清理校验", detail?.cleanup_verified == null ? "—" : (detail.cleanup_verified ? "已确认释放" : "未确认（隔离）")],
        ["数据层级", storageTier === "cold" ? "控制面冷归档" : "控制面热库"],
        ["实际分配", allocSummary],
        ["设备 ID", deviceSummary],
      ]} />
    </TaskDetailColumn>
    {detail && <TaskDetailColumn title="各阶段时间（北京时间）">
        <Details entries={[
          ["入队", formatUnixTime(detail.queued_at)],
          ["租约", formatUnixTime(detail.reserved_at)],
          ["准备", formatUnixTime(detail.staging_at)],
          ["运行", formatUnixTime(detail.running_at)],
          ["清理", formatUnixTime(detail.cleaning_at)],
          ["结束", formatUnixTime(detail.finished_at)],
        ]} />
    </TaskDetailColumn>}
  </TaskDetailFrame>;
}

export function CancelDialog({ run, cases, close, confirm }) {
  const active = cases.filter((item) => item.run === workflowKey(run) && ["运行中", "准备中", "排队中", "清理中"].includes(item.status));
  return <Dialog title={`取消 ${run.platform} Workflow`} subtitle={`${run.repo} · ${run.action} #${run.id} · 尝试 ${run.attempt}`} close={close}>
    <div className="dialog-body">
      <div className="callout warning"><Warning size={20} /><div><strong>取消整次运行</strong><p>影响 {run.platform} Actions 作业及这次运行在各 Worker 上的用例。运行中的用例会先清理，再释放设备。</p></div></div>
      <h3>影响范围</h3>
      <ul className="impact-list"><li><span>{run.platform} Actions</span><strong>整次运行</strong></li>
        {active.map((item) => <li key={item.id}><span>{item.worker} / {item.pool} · {item.name} · {item.cards}P</span><Status value={item.status} /></li>)}
      </ul>
    </div>
    <DialogActions close={close}><button className="button danger" onClick={confirm}><StopCircle size={17} />确认取消</button></DialogActions>
  </Dialog>;
}

export function CliTaskCancelDialog({ task, close, confirm }) {
  const isRunning = task.status === "running" || task.status === "staging";
  return <Dialog title="取消 CLI 任务" subtitle={`${task.task_id} · ${task.task_name}`} close={close}>
    <div className="dialog-body">
      <div className="callout warning"><Warning size={20} /><div>
        <strong>{isRunning ? "停止运行中的 CLI 任务" : "移除排队中的 CLI 任务"}</strong>
        <p>{isRunning ? "取消后 Worker 会通知各节点停止任务容器并释放卡资源。" : "取消后任务将立即退出排队队列。"}</p>
      </div></div>
      <Details entries={[
        ["任务 ID", <code key="id">{task.task_id}</code>],
        ["用户", task.user_id],
        ["任务名", task.task_name],
        ["资源池 / 规格", `${task.pool} · ${cliTaskShape(task)}`],
        ["版本 ID", <code key="ver">{task.version_id}</code>],
        ["当前状态", <Status key="st" value={cliStatusLabel(task.status)} />],
      ]} />
    </div>
    <DialogActions close={close}><button className="button danger" onClick={confirm}><StopCircle size={17} />确认取消</button></DialogActions>
  </Dialog>;
}

export function CancellationReceipt({ run, receipt, close }) {
  return <Dialog title="Workflow 取消进度" subtitle={`${run.repo} · ${run.action} #${run.id} · 尝试 ${run.attempt}`} close={close}>
    <div className="dialog-body" aria-live="polite">
      <div className="callout"><ShieldCheck size={20} /><strong>{receipt.done ? "取消已完成" : "取消单已提交"}</strong></div>
      <ul className="impact-list">
        <li><span>{run.platform} Actions 结论</span><Tag tone={receipt.done ? "teal" : "amber"}>{receipt.platform}</Tag></li>
        {Object.entries(receipt.workers).map(([worker, status]) => <li key={worker}><span>{worker} 停止进度</span><Tag tone={status === "已停止" ? "teal" : "amber"}>{status}</Tag></li>)}
        <li><span>设备释放</span><Tag tone={receipt.done ? "teal" : "amber"}>{receipt.release}</Tag></li>
      </ul>
    </div>
    <DialogActions close={close} />
  </Dialog>;
}

function PriorityCases({ cases }) {
  return <ul className="impact-list">{cases.map((item) => <li key={item.id}>
    <span>{item.worker} / {item.pool} · {item.name} · {item.cards}P</span>
    <strong>当前顺位 {item.position}</strong>
  </li>)}</ul>;
}

function priorityTitle(run) {
  return `${run.platform} · ${run.repo} · #${run.id} · 尝试 ${run.attempt}`;
}

export function ExpediteDialog({ run, cases, position, close, confirm }) {
  return <Dialog title="Workflow 插队" subtitle={priorityTitle(run)} close={close}>
    <div className="dialog-body">
      <div className="callout"><ArrowUp size={20} /><p>与前一位 Workflow 交换顺序。共享资源队列按新顺序更新，同一 Workflow 的子用例顺序保持不变，已拿到租约的用例继续执行。</p></div>
      <h3>Workflow 序号 {position} → {position - 1}</h3>
      <p className="subtle">{cases.length} 个排队子用例</p>
      <PriorityCases cases={cases} />
    </div>
    <DialogActions close={close}><button disabled={!cases.length || position < 2} className="button primary" onClick={confirm}>确认插队</button></DialogActions>
  </Dialog>;
}

export function PriorityReceipt({ run, receipt, close }) {
  const commands = receipt.commands || [];
  return <Dialog title="Workflow 插队回执" subtitle={priorityTitle(run)} close={close}>
    <div className="dialog-body" aria-live="polite">
      <div className="callout"><Check size={20} /><div>
        <strong>Workflow 序号 {receipt.from} → {receipt.to}</strong>
        <p className="subtle">操作 ID：<code>{receipt.opId}</code> · 整体状态：<Tag tone={commandStatusTone(receipt.status)}>{commandStatusLabel(receipt.status)}</Tag></p>
      </div></div>
      <h3>各端回执</h3>
      <ul className="impact-list">
        {commands.map((cmd) => <li key={cmd.cmd_id}>
          <span>{cmd.worker_id === "blue" ? "Blue" : "Yellow"} Worker{cmd.result?.pools?.length ? `（${cmd.result.pools.map((p) => `${p.p}/${p.k}: ${commandStatusLabel(p.st)}`).join("，")}）` : ""}</span>
          <Tag tone={commandStatusTone(cmd.status)}>{commandStatusLabel(cmd.status)}</Tag>
        </li>)}
        {!commands.length && <li><span>跨池队列顺位已更新</span><Tag tone={commandStatusTone(receipt.status)}>{commandStatusLabel(receipt.status)}</Tag></li>}
      </ul>
    </div>
    <DialogActions close={close} />
  </Dialog>;
}

function Impact({ impact, target }) {
  const groupCards = target.group
    ? impact.affectedNodes.reduce((sum, node) => sum + (node.groupCards?.[target.group] ?? 0), 0)
    : impact.affectedNodes.reduce((count, node) => count + node.cards, 0);
  return <ul className="impact-list">
    <li><span>影响设备</span><strong>{impact.affectedNodes.length} 节点 · {groupCards} 卡</strong></li>
    {impact.affectedNodes.map((node) => <li key={node.id}><span>{displayNodeHost(node)}</span><code>{target.group ? node.groupCards?.[target.group] ?? 0 : node.cards} 卡</code></li>)}
    <li><span>排队用例</span><strong>{impact.queue.length} 个</strong></li>
    <li><span>活动租约</span><strong>{impact.leases.length} 个</strong></li>
  </ul>;
}

const blockingReasonLabel = (code) => ({
  RESOURCE_NOT_DRAINED: "目标尚未排空生效，请先执行排空并等待 Worker 回执",
  ACTIVE_LEASES_REMAINING: "仍有活动租约正在执行",
  QUEUED_TASKS_REMAINING: "仍有排队用例引用该资源",
  NODE_QUARANTINED: "存在未解除隔离的设备组，请先上主机运行 reconcile.py 处理",
  NODE_EXISTS: "目标资源池已存在该节点，请先排查重复配置",
  MACHINE_FINGERPRINT_REQUIRED: "该节点缺少 machine_fingerprint，无法切入 Lite Actions，请先补齐节点指纹",
}[code] || code);

export function buildScopedOperation(op, target, extra = {}) {
  return {
    op,
    scope: target.node ? "node" : "pool",
    pool: target.pool,
    ...(target.node ? { host_id: target.node } : {}),
    ...extra,
  };
}

export function buildClusterOperation(target, action) {
  const [lo, hi = lo] = target.group?.match(/\d+/g)?.map(Number) ?? [];
  const devices = lo == null ? undefined : Array.from({length: hi - lo + 1}, (_, i) => lo + i);
  const scope = target.group ? "device_group" : target.node ? "node" : "pool";
  if (action === "暂停" || action === "恢复") {
    return {op: action === "暂停" ? "PAUSE" : "RESUME", scope, pool: target.pool, ...(target.node ? {host_id: target.node} : {}), ...(devices ? {devices} : {})};
  }
  if (action === "排空") {
    return {op: "DRAIN", scope, pool: target.pool, ...(target.node ? {host_id: target.node} : {}), ...(devices ? {devices} : {})};
  }
  return {op: target.group ? "DELETE_DEVICE_GROUP" : target.node ? "DELETE_NODE" : "DELETE_POOL", pool: target.pool, ...(target.node ? {host_id: target.node} : {}), ...(devices ? {devices} : {})};
}

export function ConfigDialog({ target, action, operation, cases, nodes, config, live = false, close, confirm }) {
  const impact = impactOf(target, cases, nodes);
  const [serverPreview, setServerPreview] = useState(null);
  const [previewError, setPreviewError] = useState("");
  const [loadingPreview, setLoadingPreview] = useState(Boolean(live));
  const op = operation || buildClusterOperation(target, action);
  const opKey = JSON.stringify(op);

  useEffect(() => {
    if (!live || !config.desired) {
      setLoadingPreview(false);
      return undefined;
    }
    let cancelled = false;
    setLoadingPreview(true);
    setPreviewError("");
    clusterPreview(config.desired, op)
      .then((data) => { if (!cancelled) { setServerPreview(data); setLoadingPreview(false); } })
      .catch((error) => { if (!cancelled) { setPreviewError(error.message); setLoadingPreview(false); } });
    return () => { cancelled = true; };
  }, [live, config.desired, opKey]);

  const blockingReasons = serverPreview?.blocking_reasons || [];
  const blocked = loadingPreview || Boolean(previewError) || blockingReasons.length > 0;
  const ref = impact.affectedNodes.find((node) => node.id === target.nodeId || node.id === target.node);
  const sibling = target.group && ref?.groups.find((group) => group !== target.group);
  return <Dialog title={operation ? `确认${action}` : `${action}${target.type}`} subtitle={`${target.worker} / ${target.pool} · ${target.label}`} close={close}>
    <div className="dialog-body">
      {action === "暂停" && <div className="callout warning"><Pause size={20} /><div>
        <strong>Worker 确认应用后暂停新租约</strong>
        <p>{target.group && ref && ref.cards > (ref.groupCards?.[target.group] ?? 0) ? `设备组 ${target.group} 和相交组合（含整机多组组合）暂停发放新租约。设备组 ${sibling} 的候选资格沿用当前状态。` : "该资源暂停发放新租约。"} 已运行的用例继续执行。</p>
      </div></div>}
      {action === "恢复" && <div className="callout"><Check size={20} /><p>Worker 应用新版本后恢复资源候选资格。现有隔离状态继续生效。</p></div>}
      {action === "排空" && <div className="callout warning"><Warning size={20} /><p>先停止发放新租约，唯一依赖该目标的排队用例将被取消并回报平台，等待现有租约自然结束后再执行删除。</p></div>}
      {serverPreview?.migrate_to_pool && <div className="callout warning"><Warning size={20} /><div>
        <strong>所属资源池变更：{serverPreview.migrate_from_pool} → {serverPreview.migrate_to_pool}</strong>
        <p>在跑任务自然排空后，将自动从 <code>{serverPreview.migrate_from_pool}</code> 迁移至 <code>{serverPreview.migrate_to_pool}</code>，不强杀在跑任务。</p>
      </div></div>}
      {loadingPreview && <p className="subtle">正在向控制面拉取影响预览…</p>}
      {previewError && <div className="callout warning"><Warning size={20} /><p>预览失败：{previewError}</p></div>}
      {blockingReasons.length > 0 && <div className="callout warning"><Warning size={20} /><div>
        <strong>当前无法{action}</strong>
        <p>{blockingReasons.map(blockingReasonLabel).join("；")}</p>
      </div></div>}
      <h3>影响预览</h3>
      {serverPreview ? <ul className="impact-list">
        {serverPreview.migrate_to_pool && <li><span>所属资源池</span><strong>{serverPreview.migrate_from_pool} → {serverPreview.migrate_to_pool}</strong></li>}
        <li><span>受影响设备组</span><strong>{serverPreview.affected_groups?.length ?? 0} 组</strong></li>
        <li><span>受影响跨机组合</span><strong>{serverPreview.affected_combinations?.length ?? 0} 个</strong></li>
        <li><span>待取消唯一依赖排队用例</span><strong>{serverPreview.drain_cancel_tasks?.length ?? 0} 个</strong></li>
        <li><span>活动租约</span><strong>{serverPreview.active_leases?.length ?? 0} 个</strong></li>
      </ul> : <Impact impact={impact} target={target} />}
      <p className="subtle">发布版本 r{config.desired + 1} · 等待 Worker 回执</p>
    </div>
    <DialogActions close={close}><button disabled={blocked} className={`button ${action === "删除" ? "danger" : "primary"}`} onClick={() => confirm(serverPreview?.preview_hash)}>确认{action}</button></DialogActions>
  </Dialog>;
}

export function CopyCode({ value, className = "", title }) {
  const [copied, setCopied] = useState(false);
  if (!value) return "—";
  return <span className="cli-copy-inline">
    <code className={className || undefined} title={title}>{value}</code>
    <button type="button" className="button small" onClick={async () => {
      try {
        await copyToClipboard(value);
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1600);
      } catch {
        // Clipboard unavailable; user can select manually.
      }
    }}><Copy size={13} />{copied ? "已复制" : "复制"}</button>
  </span>;
}

export function CliCommandsPreview({ task, className = "" }) {
  const entries = Object.entries(task?.commands || {});
  if (!entries.length) return null;
  return <div className={`cli-commands-preview ${className}`.trim()} aria-label="执行命令">
    <div className="subtle">执行命令（环境变量 {cliEnvCount(task.env)} 项）</div>
    {entries.map(([rank, cmd]) => <pre key={rank} className="cli-command-line"><code>rank {rank}: {cmd}</code></pre>)}
  </div>;
}

export function CliTaskTimelineDetail({
  id = "timeline-detail",
  taskId,
  task: initialTask = null,
  target,
  block = null,
  blockStart,
  cases = [],
  nodes = [],
  config,
  access = "public",
  live = false,
  close,
  go,
  locateCliTask,
}) {
  const fetchKey = taskId ? `${access}:${taskId}` : null;
  const [remote, setRemote] = useState({ key: null, data: null, done: false });

  useEffect(() => {
    if (!live || !fetchKey) return undefined;
    let cancelled = false;
    getCliTaskDetail(access, taskId)
      .then((data) => { if (!cancelled) setRemote({ key: fetchKey, data, done: true }); })
      .catch(() => { if (!cancelled) setRemote({ key: fetchKey, data: null, done: true }); });
    return () => { cancelled = true; };
  }, [access, taskId, fetchKey, live]);

  const task = (remote.key === fetchKey && remote.data) ? remote.data : initialTask;
  if (!task) {
    if (target && (!live || (remote.key === fetchKey && remote.done))) {
      return <ResourceDetail id={id} target={target} blockStart={blockStart ?? block?.started_at}
        cases={cases} nodes={nodes} config={config} close={close} go={go} />;
    }
    return <InlineDetail id={id} title={taskId || "CLI 任务"} subtitle={target ? `${target.worker} / ${target.pool} · ${target.label}` : "正在加载任务详情…"}
      status={<Tag tone="blue">CLI</Tag>} close={close}
      action={locateCliTask && taskId ? <button className="button" onClick={() => { close(); locateCliTask(taskId); }}>查看任务队列 <ArrowRight size={16} /></button> : null}>
      <TaskDetailColumn title="任务信息">
        <Details entries={[
          ["任务 ID", <code key="tid">{taskId || "—"}</code>],
          ...(block ? [["当前探测占用", <span key="occ" className="mono">{formatOccupantsTooltip(block.occupants) || "—"}</span>]] : []),
        ]} />
      </TaskDetailColumn>
    </InlineDetail>;
  }

  const poolDisplay = cliPoolDisplay(task);
  const maxCards = cliMaxCards(task);
  const elapsed = cliDurationMinutes(task);
  const cardHours = cliCardHours(task);
  const durationParts = [
    elapsed != null ? `${elapsed} 分钟` : null,
    cardHours != null ? `${cardHours} 卡·时` : null,
  ].filter(Boolean);
  const stageRows = STAGE_TIMING_SPECS.map((spec) => {
    const value = validStageTiming(task, spec.key);
    return { ...spec, value, warn: value != null && value > spec.slaMs };
  });
  const totalOverhead = stageRows.reduce((sum, item) => sum + (item.value ?? 0), 0);
  const action = <button className="button" onClick={() => { close(); locateCliTask ? locateCliTask(task.task_id) : go("queue"); }}>
    {locateCliTask ? "在任务队列中查看" : "查看任务队列"} <ArrowRight size={16} />
  </button>;

  const hasCommands = Object.keys(task.commands || {}).length > 0;
  return <InlineDetail id={id} title={task.task_name || task.task_id}
    subtitle={`CLI 任务 · ${task.task_id} · ${poolDisplay}`}
    status={<><Tag tone="blue">CLI</Tag><Status value={cliStatusLabel(task.status)} /></>} close={close} action={action}
    footer={hasCommands ? <CliCommandsPreview task={task} /> : null}>
    <TaskDetailColumn title="任务信息">
      <Details entries={[
        ["任务名", task.task_name || "—"],
        ["任务 ID", <CopyCode key="tid" value={task.task_id} />],
        ["提交用户", <span key="user" className="mono">{task.user_id || "—"}</span>],
        ["版本 ID", <code key="ver">{task.version_id || "—"}</code>],
        ["代码仓", <span key="repo" className="mono">{task.gitea_repo || "—"}</span>],
        ["Git Ref", <span key="ref" className="mono">{task.git_ref || "—"}</span>],
        ["Commit", <code key="sha" title={task.git_commit || undefined}>{task.git_commit ? task.git_commit.slice(0, 12) : "—"}</code>],
        ["容器镜像", <code key="img" title={task.image_ref || undefined}>{task.image_ref || "—"}</code>],
        ["镜像摘要", <code key="dig" title={task.image_digest || undefined}>{task.image_digest ? task.image_digest.slice(0, 24) : "—"}</code>],
      ]} />
    </TaskDetailColumn>
    <TaskDetailColumn title="资源与执行">
      <Details entries={[
        ["资源池", poolDisplay],
        ["最大占用卡数", <span key="cards" className="mono">{maxCards} 卡（{task.nnodes ?? 1} 节点 × {task.ngpus_per_node ?? 8} 卡/节点）</span>],
        ["分配节点", <span key="nodes" className="mono">{formatAllocatedNodes(task.allocated_nodes)}</span>],
        ...(block ? [["当前探测占用", <span key="occ" className="mono">{formatOccupantsTooltip(block.occupants) || target?.label || "—"}</span>]] : []),
        ["超时上限", <span key="to" className="mono">{task.admin_timeout_minute != null ? `${task.admin_timeout_minute} 分钟（管理员锁定）` : (task.timeout_minute != null ? `${task.timeout_minute} 分钟` : "—")}</span>],
        ["资源组", <span key="ag" className="mono">{task.assets_group || "—"}</span>],
        ["退出码", <span key="ec" className="mono">{formatCliExitCodes(task.exit_codes)}</span>],
        ["产物目录", <CopyCode key="dir" value={task.result_dir} title={task.result_dir || undefined} />],
      ]} />
    </TaskDetailColumn>
    <TaskDetailColumn title="时间与阶段耗时（北京时间）">
      <Details entries={[
        ["提交时间", formatUnixTime(task.created_at)],
        ["开始时间", formatUnixTime(task.started_at)],
        ["结束时间", formatUnixTime(task.finished_at)],
        ...(block ? [["探测占用区间", <span key="span" className="mono">{formatUnixTime(block.started_at)} → {block.ended_at ? formatUnixTime(block.ended_at) : (block.close_reason == null ? "进行中" : `${formatUnixTime(block.last_busy_at)}（释放未知）`)}</span>]] : []),
        ["耗时 / 卡·时", <span key="dur" className="mono">{durationParts.length ? durationParts.join(" · ") : "—"}</span>],
        ...stageRows.map((spec) => [
          `阶段 ${spec.short}（${spec.label}）`,
          spec.value != null
            ? <span key={spec.key} className={`mono ${spec.warn ? "stage-metric-warn" : ""}`}>
                {formatStageDuration(spec.value)}{spec.warn ? "（超 SLA）" : ""}
              </span>
            : "—",
        ]),
        ...(totalOverhead > 0 ? [["四阶段累计开销", <span key="ov" className="mono">{formatStageDuration(totalOverhead)}</span>]] : []),
      ]} />
    </TaskDetailColumn>
  </InlineDetail>;
}

export function ResourceDetail({ id, target, blockStart, cases, nodes, config, close, go }) {
  const impact = impactOf(target, cases, nodes);
  const node = impact.affectedNodes.find((item) => item.id === target.nodeId || item.id === target.node);
  const state = node ? flagFor(config, node, target.group) : config.flags[target.id];
  const observeOnly = Boolean(node?.observeOnly || config.observeOnlyPools?.[`${target.worker}/${target.pool}`]);
  const modeInfo = node?.modeSwitchSupported
    ? formatSchedulingMode(node.schedulingMode, node.qrunRuntime, node.activeLaLeases)
    : null;
  const health = resourceHealth(impact.affectedNodes, target.group);
  const quarantined = Boolean(target.group ? node?.quarantinedGroups?.includes(target.group) : node?.quarantinedGroups?.length);
  const intervals = impact.affectedNodes.flatMap((member) =>
    (target.group ? [target.group] : member.groups).flatMap((group) =>
      (member.occupancyBlocks?.[group] || [])
        .filter((block) => blockStart == null || block.started_at === blockStart)
        .map((block) => ({ member, group, block }))))
    .sort((left, right) => right.block.started_at - left.block.started_at);
  const cardRows = impact.affectedNodes.flatMap((member) =>
    (target.group ? [target.group] : member.groups).flatMap((group) =>
      (member.cardDetails?.[group] || []).map((card) => ({ member, group, card }))))
    .sort((left, right) => left.member.displayHost.localeCompare(right.member.displayHost) || left.card.device_id - right.card.device_id);
  const showHostCol = impact.affectedNodes.length > 1;
  const status = <ResourceStatus health={health} configStatus={state} quarantined={quarantined} node={node} group={target.group} observeOnly={observeOnly} />;
  const action = id === "timeline-detail"
    ? <button className="button" onClick={() => go("cluster")}>查看集群管理 <ArrowRight size={16} /></button>
    : null;
  return <InlineDetail id={id} title={target.label} subtitle={`${target.worker} / ${target.pool}`}
    status={status} close={close} action={action}
    footer={cardRows.length > 0 ? <section className="inline-occupancy" aria-labelledby={`${id}-cards`}>
      <h3 id={`${id}-cards`}>实时各卡占用</h3>
      <div className="table-scroll"><table className="data-table">
        <thead><tr>{showHostCol && <th scope="col">节点</th>}<th scope="col">卡号</th><th scope="col">状态</th>
          <th scope="col">占用用户</th><th scope="col">容器</th><th scope="col">进程 / 显存</th></tr></thead>
        <tbody>
          {cardRows.map(({ member, card }) => {
            const users = [...new Set(card.occupants.map((occ) => occ.username).filter(Boolean))];
            const containers = [...new Set(card.occupants.map((occ) => occ.container_name).filter(Boolean))];
            const procs = card.occupants
              .map((occ) => occ.process_name ? `${occ.process_name}${occ.memory_mb != null ? ` (${occ.memory_mb} MB)` : ""}` : null)
              .filter(Boolean);
            return <tr key={`${member.id}/card/${card.device_id}`}>
              {showHostCol && <td className="mono">{displayNodeHost(member)}</td>}
              <th scope="row" className="mono">NPU {card.device_id}</th>
              <td><Tag tone={card.state === "busy" ? "amber" : "teal"}>{card.state === "busy" ? "占用中" : "空闲"}</Tag></td>
              <td className="mono">{users.length ? users.join("、") : "—"}</td>
              <td className="mono">{containers.length ? containers.join("、") : "—"}</td>
              <td className="mono">{procs.length ? procs.join("、") : "—"}</td>
            </tr>;
          })}
        </tbody>
      </table></div>
    </section> : null}>
    <TaskDetailColumn title="配置">
      <Details entries={[
        ...(config.notes?.[clusterNoteKey(target)] ? [["备注", config.notes[clusterNoteKey(target)]]] : []),
        ...(observeOnly ? [["调度模式", "仅观测（不接受 Lite Actions 调度）"]] : []),
        ...(modeInfo ? [["调度模式", `${modeInfo.label}${modeInfo.summary ? `（${modeInfo.summary}）` : ""}`]] : []),
        ...(node?.observeOnly && (node.qrunRuntime || node.qrunPolicy)
          ? [["qrun-next 超时", formatQrunPolicySummary(node.qrunPolicy, node.qrunRuntime)]]
          : []),
        ...(node?.observeOnly
          ? [["qrun only", formatQrunOnlySummary(node.qrunOnly, node.qrunRuntime)]]
          : []),
        ["容器绑定", node?.binding], ["当前 / 期望版本", `r${config.applied[target.worker] ?? "—"} / r${config.desired}`],
        ["最近在线时间", lastSeenDateTime(health.lastSeen)],
      ]} />
    </TaskDetailColumn>
    <TaskDetailColumn title="资源使用"><Impact impact={impact} target={target} /></TaskDetailColumn>
    <section className="inline-occupancy" aria-labelledby={`${id}-occupancy`}>
      <h3 id={`${id}-occupancy`}>外部占用（北京时间）</h3>
      <div className="table-scroll"><table className="data-table">
        <thead><tr>{!target.group && <th scope="col">设备组</th>}<th scope="col">开始时间</th>
          <th scope="col">结束时间</th><th scope="col">最后确认占用</th><th scope="col">占用用户 / 容器</th></tr></thead>
        <tbody>
          {intervals.map(({ member, group, block }) => <tr key={`${member.id}/${group}/${block.started_at}`}>
            {!target.group && <th scope="row">{displayNodeHost(member)} · {group}</th>}
            <td className="mono">{formatUnixTime(block.started_at)}</td>
            <td className="mono">{block.ended_at ? formatUnixTime(block.ended_at) : "—"}</td>
            <td className="mono">{formatUnixTime(block.last_busy_at)}</td>
            <td className="mono">{formatOccupantsTooltip(block.occupants) || "—"}</td>
          </tr>)}
          {!intervals.length && <tr><td className="empty" colSpan={target.group ? 4 : 5}>暂无外部占用记录</td></tr>}
        </tbody>
      </table></div>
    </section>
  </InlineDetail>;
}

export function AddNodeDialog({ worker, nodes, close, save }) {
  const [selectedWorker, setSelectedWorker] = useState(worker);
  const [raw, setRaw] = useState("");
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState("");
  const workerId = selectedWorker.toLowerCase();
  // Resolve the deployed checkout from systemd so host layouts remain portable.
  const serviceName = `lite-actions-${workerId}.service`;
  const preflightCommand = `service="${serviceName}"
workdir="$(systemctl show "$service" -p WorkingDirectory --value)"
if [ -z "$workdir" ] || [ "$workdir" = "/" ] || [ "$workdir" = "-" ]; then
  router_path="$(systemctl show "$service" -p ExecStart --value | grep -oE '/[^ ;"]+/unified_router\\.py' | tail -n1)"
  workdir="$(dirname "$router_path")"
fi
if [ -z "$workdir" ]; then
  echo "无法从 $service 获取 Lite Actions 部署目录" >&2
  exit 1
fi
cd "$workdir"
python3 scripts/preflight.py --worker-id ${workerId} --export-node-snippet \\\n  --host-id "HOST_IP:PORT" \\\n  --ssh "SSH_TARGET" \\\n  --host-ssh "HOST_SSH_TARGET" \\\n  --node-ip "NODE_IP" \\\n  --nic "NETWORK_INTERFACE" \\\n  --devices "0-15" \\\n  --groups "0-7;8-15" \\\n  --container "CONTAINER_NAME_OR_ID"`;
  return <Dialog title="新增集群资产" subtitle="登记节点、设备拓扑和容器绑定。" close={close}>
    <form onSubmit={(event) => {
      event.preventDefault();
      const form = Object.fromEntries(new FormData(event.currentTarget));
      const pool = form.pool.trim();
      if (!/^[A-Za-z][A-Za-z0-9_\.-]*$/.test(pool)) {
        setError("请输入有效的 Pool 名称。");
        return;
      }
      if (!preview) {
        setError("请先解析 preflight.py --export-node-snippet JSON 片段。");
        return;
      }
      const id = preview.host_id;
      if (nodes.some((node) => node.hostId === id || node.displayHost === id || node.id === id)) {
        setError("该节点已存在。");
        return;
      }
      save({worker: form.worker, pool, value: preview, label: id});
    }}>
      <div className="form-fields form-grid">
        <label>Worker<select name="worker" value={selectedWorker} onChange={(event) => setSelectedWorker(event.target.value)}><option>Blue</option><option>Yellow</option></select></label>
        <label>Pool<input name="pool" required defaultValue={nodes.find((node) => node.worker === worker)?.pool || ""} /></label>
        <div className="span-two asset-instructions">
          <h3>操作说明</h3>
          <p>请先 SSH 登录目标 {selectedWorker} Worker 主机，再执行下方命令。命令通过 systemctl 获取 Lite Actions 实际部署目录，先将大写占位符替换为实际值。命令只读探查节点指纹、设备和容器绑定，不在网站或控制面 Worker 中执行。</p>
          <CopyCommand value={preflightCommand} />
          <p>执行完成后，将标准输出的完整 JSON 粘贴到下方文本框，点击「解析片段」核对节点摘要，再发布配置。</p>
        </div>
        <label className="span-two">preflight.py 导出片段<textarea name="snippet" required rows="9" value={raw} onChange={(event) => {
          setRaw(event.target.value); setPreview(null); setError("");
        }} placeholder="粘贴 --export-node-snippet 输出的 JSON" /></label>
        <div className="span-two form-inline-actions"><button className="button" type="button" onClick={() => {
          try {
            const parsed = JSON.parse(raw);
            const value = parsed.node || parsed;
            if (!value || typeof value !== "object" || !value.host_id || !value.ssh || !value.device_ids || !value.allocation_groups) throw new Error();
            setPreview(value); setError("");
          } catch { setPreview(null); setError("JSON 无法解析，或缺少 host_id、ssh、device_ids、allocation_groups 字段。"); }
        }}>解析片段</button>{preview && <span className="subtle">已解析 {preview.host_id} · {preview.device_ids.length} 卡</span>}</div>
        {error && <p role="alert" className="form-error span-two">{error}</p>}
      </div>
      <DialogActions close={close}><button className="button primary" type="submit" disabled={!preview}>发布配置</button></DialogActions>
    </form>
  </Dialog>;
}

export function NewUserDialog({ close, accounts, create }) {
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  return <Dialog title="新增管理员" subtitle="系统为新账号生成网站登录密钥。" close={close}>
    <form onSubmit={(event) => {
      event.preventDefault();
      const username = name.trim();
      if (!/^[a-zA-Z][\w-]{1,29}$/.test(username)) return setError("请输入 2–30 位字母、数字、下划线或连字符，首位为字母。");
      if (accounts.some((account) => account.name === username)) return setError("该用户名已存在。");
      create(username);
    }}>
      <div className="form-fields">
        <label>用户名<input required value={name} onChange={(event) => setName(event.target.value)} placeholder="例如 ops-admin" /></label>
        {error && <p role="alert" className="form-error">{error}</p>}
      </div>
      <DialogActions close={close}><button className="button primary" type="submit">创建管理员</button></DialogActions>
    </form>
  </Dialog>;
}

export function UserKeyDialog({ account, close }) {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  return <Dialog title="一次性管理员登录密钥" subtitle={`${account.name} · 普通管理员`} close={close}>
    <div className="dialog-body">
      <div className="key-box"><code>{account.key}</code><button className="button small" onClick={async () => {
        try { await copyToClipboard(account.key); setCopied(true); } catch { setCopyError(true); }
      }}><Copy size={16} />{copied ? "已复制" : "复制"}</button></div>
      {copyError && <p role="status" className="subtle">可选中密钥后手动复制。</p>}
    </div>
    <DialogActions close={close} />
  </Dialog>;
}

export function ResetUserKeyDialog({ account, close, confirm }) {
  return <Dialog title="重置管理员密钥" subtitle={account.name} close={close}>
    <div className="dialog-body"><div className="callout warning"><Warning size={20} /><p>旧密钥和旧会话会立即失效。新密钥只在确认后显示一次。</p></div></div>
    <DialogActions close={close}><button className="button danger" onClick={confirm}>确认重置</button></DialogActions>
  </Dialog>;
}

export function QrunPolicyDialog({ target, currentPolicy, close, save }) {
  const [dayTimeoutMin, setDayTimeoutMin] = useState(String(currentPolicy?.day_timeout_min ?? 30));
  const [nightTimeoutMin, setNightTimeoutMin] = useState(String(currentPolicy?.night_timeout_min ?? 120));
  const [nightStartHour, setNightStartHour] = useState(String(currentPolicy?.night_start_hour ?? 22));
  const [nightEndHour, setNightEndHour] = useState(String(currentPolicy?.night_end_hour ?? 9));
  const [error, setError] = useState("");

  const parseIntField = (raw, label, min, max) => {
    const text = String(raw).trim();
    if (!/^-?\d+$/.test(text)) return { error: `${label} 必须为 ${min}–${max} 的整数。` };
    const value = Number(text);
    if (!Number.isInteger(value) || value < min || value > max) {
      return { error: `${label} 必须在 ${min}–${max} 之间。` };
    }
    return { value };
  };

  return <Dialog title="配置超时策略" subtitle={`${target.worker} / ${target.pool}${target.node ? ` · ${target.label}` : "（Pool 默认策略）"}`} close={close}>
    <form onSubmit={(event) => {
      event.preventDefault();
      const day = parseIntField(dayTimeoutMin, "忙时超时（分钟）", 1, 1440);
      if (day.error) return setError(day.error);
      const night = parseIntField(nightTimeoutMin, "闲时超时（分钟）", 1, 1440);
      if (night.error) return setError(night.error);
      const start = parseIntField(nightStartHour, "闲时开始整点", 0, 23);
      if (start.error) return setError(start.error);
      const end = parseIntField(nightEndHour, "闲时结束整点", 0, 23);
      if (end.error) return setError(end.error);
      save(target, {
        day_timeout_min: day.value,
        night_timeout_min: night.value,
        night_start_hour: start.value,
        night_end_hour: end.value,
      });
    }}>
      <div className="form-fields form-grid">
        <label>忙时超时（分钟）
          <input type="number" min={1} max={1440} step={1} required value={dayTimeoutMin}
            onChange={(event) => { setDayTimeoutMin(event.target.value); setError(""); }} />
        </label>
        <label>闲时超时（分钟）
          <input type="number" min={1} max={1440} step={1} required value={nightTimeoutMin}
            onChange={(event) => { setNightTimeoutMin(event.target.value); setError(""); }} />
        </label>
        <label>闲时开始整点（0–23）
          <input type="number" min={0} max={23} step={1} required value={nightStartHour}
            onChange={(event) => { setNightStartHour(event.target.value); setError(""); }} />
        </label>
        <label>闲时结束整点（0–23）
          <input type="number" min={0} max={23} step={1} required value={nightEndHour}
            onChange={(event) => { setNightEndHour(event.target.value); setError(""); }} />
        </label>
        <p className="subtle span-two">按北京时间（Asia/Shanghai）自动切换：每日闲时时段（默认 22:00–次日 9:00）及每周日全天为闲时，其余时间（周一至周六 9:00–22:00）为忙时；若起止整点相同，则全周使用忙时超时。单任务默认 15 分钟，按调度执行时的生效上限截断。</p>
        {error && <p role="alert" className="form-error span-two">{error}</p>}
      </div>
      <DialogActions close={close}><button className="button primary" type="submit">保存策略</button></DialogActions>
    </form>
  </Dialog>;
}

const TIMEOUT_PRESETS = [30, 60, 120, 240, 480, 1440];

export function CliTimeoutDialog({ task, close, save }) {
  const [rawMinutes, setRawMinutes] = useState(String(task.admin_timeout_minute ?? task.timeout_minute ?? 30));
  const [confirmClear, setConfirmClear] = useState(false);
  const [error, setError] = useState("");
  const isRunning = task.status === "running";
  const elapsedMin = isRunning && task.started_at != null ? Math.max(0, Math.floor((Date.now() - task.started_at * 1000) / 60000)) : null;
  const parsed = /^\d+$/.test(rawMinutes.trim()) ? Number(rawMinutes.trim()) : null;
  const validMinutes = parsed != null && parsed >= 1 && parsed <= 1440 ? parsed : null;
  const requestedMin = task.requested_timeout_minute ?? task.timeout_minute;
  const fallbackMin = requestedMin != null && task.pool_timeout_limit_minute != null
    ? Math.min(requestedMin, task.pool_timeout_limit_minute) : (requestedMin ?? task.pool_timeout_limit_minute ?? null);
  const willExpire = isRunning && elapsedMin != null && validMinutes != null && validMinutes <= elapsedMin;
  const clearWillExpire = isRunning && elapsedMin != null && fallbackMin != null && fallbackMin <= elapsedMin;
  const setVal = (v) => { setRawMinutes(v); setConfirmClear(false); setError(""); };
  const expireMsg = confirmClear
    ? `清除管理员设置后将回退为 ${fallbackMin} 分钟，不大于已运行时长（${elapsedMin} 分钟），任务将立即被判超时并终止。`
    : willExpire ? `该值（${validMinutes} 分钟）不大于任务已运行时长（${elapsedMin} 分钟），保存后任务将立即被判超时并终止。` : "";

  return <Dialog title="设置任务最终超时" subtitle={`${task.task_id} · ${task.task_name || ""}`.trim()} close={close}>
    <form onSubmit={(event) => {
      event.preventDefault();
      if (validMinutes == null) return setError("最终超时必须为 1–1440 的整数（分钟）。");
      save(validMinutes);
    }}>
      <div className="form-fields">
        <Details entries={[
          ["任务状态", <Status key="st" value={cliStatusLabel(task.status)} />],
          ["用户提交", <span key="req" className="mono">{requestedMin != null ? `${requestedMin} 分钟` : "—"}</span>],
          ["池当前上限", <span key="pool" className="mono">{task.pool_timeout_limit_minute != null ? `${task.pool_timeout_limit_minute} 分钟` : "—"}</span>],
          ["当前管理员锁定", <span key="adm" className="mono">{task.admin_timeout_minute != null ? `${task.admin_timeout_minute} 分钟${task.admin_timeout_by ? ` (by ${task.admin_timeout_by})` : ""}` : "未设置"}</span>],
          ...(elapsedMin != null ? [["已运行时长", <span key="el" className="mono">{elapsedMin} 分钟</span>]] : []),
        ]} />
        <label>最终超时时间（1–1440 分钟）
          <input type="number" min={1} max={1440} step={1} required value={rawMinutes} onChange={(event) => setVal(event.target.value)} />
        </label>
        <div className="timeout-presets" role="group" aria-label="常用超时档位">
          {TIMEOUT_PRESETS.map((minutes) => (
            <button key={minutes} type="button" className={`button small ${validMinutes === minutes ? "primary" : ""}`}
              onClick={() => setVal(String(minutes))}>
              {minutes >= 60 && minutes % 60 === 0 ? `${minutes / 60}h (${minutes}m)` : `${minutes}m`}
            </button>
          ))}
        </div>
        <p className="subtle">管理员设置的最终超时优先级最高，将完全覆盖用户提交的超时和设备池忙闲时上限；清除后恢复原有计算规则。</p>
        {expireMsg && <div className="callout warning" role="alert"><Warning size={20} /><p>{expireMsg}</p></div>}
        {error && <p role="alert" className="form-error">{error}</p>}
      </div>
      <DialogActions close={close}>
        {task.admin_timeout_minute != null && (
          <button type="button" className={`button ${confirmClear ? "danger" : ""}`}
            onClick={() => (clearWillExpire && !confirmClear ? setConfirmClear(true) : save(null))}>
            {confirmClear ? "确认清除并立即超时终止" : "清除管理员设置"}
          </button>
        )}
        <button className={`button ${willExpire ? "danger" : "primary"}`} type="submit">
          {willExpire ? "保存并立即超时终止" : "保存最终超时"}
        </button>
      </DialogActions>
    </form>
  </Dialog>;
}

export function DeleteUserDialog({ name, close, confirm }) {
  return <Dialog title="删除管理员" subtitle={name} close={close}>
    <div className="dialog-body"><div className="callout warning"><Warning size={20} /><p>删除后账号及其会话立即撤销。操作审计会保留。</p></div></div>
    <DialogActions close={close}><button className="button danger" onClick={confirm}>确认删除</button></DialogActions>
  </Dialog>;
}
