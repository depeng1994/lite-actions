import { CalendarBlank, CaretDown, CaretRight, Pause, Play, Plus, Ruler, Trash, X } from "@phosphor-icons/react";
import { memo, useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from "react";
import { clusterNoteKey, dateFormatter, displayNodeHost, flagFor, plannedTime, poolId, runs, statusTone, targetFor, timelineClock, timelineLabel, timelineRuns, workers, workflowKey } from "./formal-data.js";
import { commandStatusLabel, commandStatusTone } from "./command-status.js";
import { lastSeenDateTime, resourceHealth } from "./resource-health.js";
import { measuredRange, rangeDuration, timelineSecondAt, timelineTicks } from "./timeline-viewport.js";
import { cliMaxCards, extractCliTaskIdFromOccupants } from "./cli-tasks.js";
import { computeElapsedMinutes } from "./workflows.js";

export function Tag({ children, tone = "gray" }) {
  return <span className={`tag tag-${tone}`}>{children}</span>;
}

export function Status({ value }) {
  return <Tag tone={statusTone[value]}>{value}</Tag>;
}

export function WorkflowTime({ value }) {
  if (value == null) return <span className="subtle">—</span>;
  const [date, time] = dateFormatter.format(value).split(" ");
  return <time className="workflow-time mono" dateTime={new Date(value).toISOString()}>{date}<small>{time}</small></time>;
}

export function Details({ entries }) {
  return <dl className="details">
    {entries.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value ?? "—"}</dd></div>)}
  </dl>;
}

export function RunIdentity({ run }) {
  return <span>{run.isTest && <><Tag tone="amber">TEST</Tag> </>}{run.pr ? `@${run.author} #${run.pr}` : `${run.trigger}触发`} <span className="middot">·</span> {run.action} #{run.id}</span>;
}

const rowHeight = { worker: 39, pool: 39, group: 54 };
const sidebarMinWidth = 180;
const timelineMinWidth = 200;
const baseChartWidth = 3000;
const maxChartWidth = 12_288_000;
const plotInset = 64;
const timelineShortcuts = [
  ["w", "放大"], ["s", "缩小"], ["a", "左移"], ["d", "右移"],
];
const occupancyLabels = {
  unknown: "当前占用状态未知", external: "外部占用尚未确认结束", leased: "当前实际租约", idle: "当前已确认空闲",
};
const externalOccupancyLabel = "探测到外部占用";

const isOpenOccupancy = (block) => block.ended_at == null && block.close_reason == null;

function formatOccupantEntry(occ, withCards = false) {
  const base = [occ?.username, occ?.container_name].filter(Boolean).join(" · ");
  if (!base) return "";
  if (!occ?.cards?.length) return base;
  return withCards ? `${base}(${occ.cards.length}卡: ${occ.cards.join(",")})` : `${base} (${occ.cards.length}卡)`;
}

export function formatOccupantSummary(occupants) {
  if (!occupants?.length) return "";
  const primary = formatOccupantEntry(occupants[0], false);
  if (!primary) return "";
  return occupants.length > 1 ? `${primary} +${occupants.length - 1}` : primary;
}

export function formatOccupantsTooltip(occupants) {
  if (!occupants?.length) return "";
  return occupants.map((occ) => formatOccupantEntry(occ, true)).filter(Boolean).join("、");
}

function groupOccupancy(node, group) {
  if (node.leased?.includes(group)) return "leased";
  if (node.confirmedIdle?.includes(group)) return "idle";
  if (node.unknown?.includes(group)) {
    return node.occupancyBlocks?.[group]?.some(isOpenOccupancy) ? "external" : "unknown";
  }
  return null;
}

function groupCardCount(node, group) {
  if (node.groupCards?.[group] != null) return node.groupCards[group];
  const bounds = String(group || "").match(/\d+/g)?.map(Number);
  if (bounds?.length === 2 && bounds[1] >= bounds[0]) return bounds[1] - bounds[0] + 1;
  return node.cards || 0;
}

function resourceRows(nodes, folded) {
  const rows = [];
  for (const worker of workers) {
    const onWorker = nodes.filter((node) => node.worker === worker);
    rows.push({ key: worker, worker, level: "worker", label: worker });
    if (folded[worker]) continue;
    for (const pool of [...new Set(onWorker.map((node) => node.pool))]) {
      const key = poolId(worker, pool);
      rows.push({ key, worker, pool, level: "pool", label: pool });
      if (folded[key]) continue;
      for (const node of onWorker.filter((item) => item.pool === pool)) {
        const hostLabel = displayNodeHost(node);
        for (const group of node.groups) {
          const occupancy = groupOccupancy(node, group);
          rows.push({ key: targetFor(node, group).id, worker, pool, node, group, occupancy, level: "group", label: `${hostLabel} 设备组 ${group}` });
        }
      }
    }
  }
  let top = 0;
  return rows.map((row) => {
    const height = rowHeight[row.level];
    const entry = { ...row, top, height };
    top += height;
    return entry;
  });
}

function ResourceLabel({ row, folded, changeFold, config, selectScope, showResource }) {
  const { key, label, level, node, group, occupancy, worker, pool, height } = row;
  const GroupMark = folded[key] ? CaretRight : CaretDown;
  const flag = level === "group" ? flagFor(config, node, group) : config.flags[key];
  const observeOnly = level === "pool" && config.observeOnlyPools?.[key];
  const groupTarget = level === "group" ? targetFor(node, group) : null;
  const note = level === "group"
    ? (config.notes?.[clusterNoteKey(groupTarget)] || config.notes?.[clusterNoteKey(targetFor(node))] || "")
    : "";
  return <div className={`resource resource-${level} ${worker.toLowerCase()}`} style={{ height }}>
    {level === "group"
      ? <button className="tree-leaf" onClick={() => showResource(groupTarget)}>
          <span className="resource-group-name" title={label}><span className="mono">{displayNodeHost(node)}</span> 设备组 {group}</span>
          {note && <span className="resource-note" title={note}>· {note}</span>}
          <span className="resource-group-size subtle">（{groupCardCount(node, group)}P）</span>
          {occupancy && <span className={`resource-occupancy occupancy-${occupancy}`} title={occupancyLabels[occupancy]}>
            <span className="sr-only">{occupancyLabels[occupancy]}</span>
          </span>}
        </button>
      : <button className="tree-item" onClick={() => {
          changeFold(key);
          if (pool) selectScope(poolId(worker, pool));
        }} aria-expanded={!folded[key]}>
          <GroupMark size={16} weight="bold" />
          <strong className={level === "node" ? "mono" : undefined}>{label}</strong>
          {level === "worker" && <span>（Worker）</span>}
          {level === "pool" && <span>（Pool）</span>}
        </button>}
    {flag && <span className="resource-flag" title={flag}> {flag === "暂停" ? "暂停调度" : flag}</span>}
    {!flag && observeOnly && <span className="resource-flag resource-flag-observe" title="仅观测，不接受 Lite Actions 调度">仅观测</span>}
  </div>;
}

function OccupancyHistory({ row, clockState, cliTaskById, cliLeaseIds, selectedCliTaskId, onSelectCliTask, showResource }) {
  const { now, timelineStart, timelineEnd } = clockState;
  const width = timelineEnd - timelineStart;
  return (row.node?.occupancyBlocks?.[row.group] || []).map((block) => {
    const open = isOpenOccupancy(block);
    const start = Math.max(timelineStart, block.started_at / 60);
    const end = Math.min(timelineEnd, open ? now : (block.ended_at ?? block.last_busy_at) / 60);
    if (start > end || (open && start === end)) return null;
    const summary = formatOccupantSummary(block.occupants);
    const detailText = formatOccupantsTooltip(block.occupants);
    const cliTaskId = extractCliTaskIdFromOccupants(block.occupants);
    if (block.occupants?.length === 1 && cliTaskId && cliLeaseIds?.has(cliTaskId)) return null;
    const cliTask = cliTaskId ? cliTaskById?.get(cliTaskId) : null;
    const selected = Boolean(cliTaskId && selectedCliTaskId === cliTaskId);
    const lastBusy = timelineLabel(block.last_busy_at / 60, true);
    const ending = block.ended_at == null
      ? `最后确认占用 ${lastBusy}，释放时间未知`
      : `最后确认占用 ${lastBusy}，首次确认空闲 ${timelineLabel(block.ended_at / 60, true)}`;
    const taskLead = cliTask
      ? `${cliTask.task_name || cliTask.task_id} (${cliTask.task_id}) · 最大 ${cliMaxCards(cliTask)} 卡 · `
      : "";
    const title = `${taskLead}${row.label} · ${detailText ? `${detailText} · ` : `${externalOccupancyLabel} · `}首次发现 ${timelineLabel(block.started_at / 60, true)} · ${ending}`;
    return <button key={block.started_at} type="button"
      className={`occupancy-history occupancy-external${open ? " occupancy-history-open" : ""}${summary ? " occupancy-attributed" : ""}${selected ? " occupancy-selected" : ""}`}
      style={{ left: `${(start - timelineStart) / width * 100}%`, width: `${(end - start) / width * 100}%`,
        top: row.top + row.height / 2 - 4 }}
      title={title} aria-label={title}
      aria-pressed={selected || undefined}
      aria-controls={selected ? "timeline-detail" : undefined}
      onClick={() => {
        const target = targetFor(row.node, row.group);
        if (cliTaskId && onSelectCliTask) {
          onSelectCliTask(cliTaskId, target, block.started_at);
        } else {
          showResource(target, block.started_at);
        }
      }}>
      {summary && <span className="occupancy-bar-label">{summary}</span>}
    </button>;
  });
}

const LeaseBar = memo(function LeaseBar({ item, run, rows, config, nodes, clockState, plotWidth, selected, onSelect }) {
  const { now: timelineNow, timelineStart, timelineEnd } = clockState;
  const liveNow = Math.max(timelineNow, (clockState.nowMs ?? timelineNow * 60000) / 60000);
  const marker = (minute) => `${(minute - timelineStart) / Math.max(1, timelineEnd - timelineStart) * 100}%`;
  const queued = item.status === "排队中";
  const actual = item.node && ["准备中", "运行中", "清理中", "取消中"].includes(item.status);
  const ended = item.node && item.timelineFinished != null && ["成功", "失败", "超时", "已取消"].includes(item.status);
  const poolRows = rows.filter((row) => row.node && row.worker === item.worker && row.pool === item.pool);
  const resourceRowsList = queued
    ? poolRows.filter((row) => row.node.id === item.plannedNode && item.plannedGroups?.includes(row.group))
    : poolRows.filter((row) => item.allocations?.some((allocation) => row.node.id === allocation.node_ref
        && row.node.groupDeviceIds[row.group].some((id) => allocation.devices.includes(id))));
  if (!resourceRowsList.length || (!queued && !actual && !ended)) return null;
  const start = queued
    ? (plannedTime(item, config, nodes) == null ? null : item.timelinePlanned)
    : item.timelineStarted;
  if (start == null) return null;
  const projectedEnd = queued
    ? item.timelinePlannedEnd ?? (item.estimate ? start + item.estimate : null)
    : actual && item.estimate && item.timelineStarted != null && item.timelineStarted + item.estimate > liveNow
      ? item.timelineStarted + item.estimate
      : null;
  const clampedActualEnd = actual && start <= liveNow + 1 ? Math.max(liveNow, start) : liveNow;
  const finish = ended ? item.timelineFinished : projectedEnd ?? clampedActualEnd;
  const visibleStart = Math.max(start, timelineStart);
  let total = Math.min(finish, timelineEnd) - visibleStart;
  if (total <= 0) {
    if (actual && start <= liveNow + 1 && visibleStart < timelineEnd) {
      total = Math.min(timelineEnd - visibleStart, 1 / 60);
    } else {
      return null;
    }
  }
  const compact = total / (timelineEnd - timelineStart) * plotWidth < 84;
  const solid = queued ? 0 : (!projectedEnd ? 100 : Math.max(0, Math.min(100, (liveNow - visibleStart) / total * 100)));
  const elapsed = actual
    ? computeElapsedMinutes(
        item.start != null || item.started != null || item.elapsed != null
          ? item
          : { ...item, start: item.timelineStarted != null ? item.timelineStarted * 60000 : null },
        clockState.nowMs ?? Date.now(),
      )
    : null;
  const startLabel = timelineLabel(start);
  const finishLabel = timelineLabel(finish);
  const style = {
    "--actual": `${solid}%`,
    left: marker(visibleStart),
    width: marker(timelineStart + total),
  };
  const rowsText = resourceRowsList.map((row) => `${displayNodeHost(row.node)} 设备组 ${row.group}`).join("、");
  const ariaLabel = item.isCli
    ? `CLI · ${item.name} (${item.cliTaskId}) · ${item.status} · ${rowsText}`
    : `${run.repo} #${run.pr ?? run.id} · ${item.name} · ${item.status} · ${rowsText}`;
  return resourceRowsList.map((row) => <button key={row.key} className={`lease ${item.worker.toLowerCase()} ${item.isCli ? "lease-cli" : ""} ${selected ? "lease-selected" : ""} ${ended ? "lease-ended" : ""} ${compact ? "lease-compact" : ""}`}
    aria-label={ariaLabel} title={`${ariaLabel}\n${startLabel} → ${finishLabel}`}
    data-midpoint={visibleStart + total / 2}
    aria-pressed={selected} aria-controls={selected ? "timeline-detail" : undefined}
    onClick={() => onSelect(item.isCli ? item.cliTaskId : item.id, targetFor(row.node, row.group))} style={{ ...style, top: row.top + 6, height: row.height - 12 }}>
    {!queued && <span className="lease-actual" />}
    {projectedEnd && <span className="lease-planned" />}
    {!compact && (item.isCli
      ? <span className="lease-label">
          <strong><span className="lease-cli-badge">CLI</span> {item.name} · {item.cards}P</strong>
          <small>{item.repo} <span className="lease-author">· @{item.user}</span> / {item.cliTaskId}</small>
          {actual && <small className="lease-meta">{item.status} · 已用 {elapsed ?? 0} 分钟{item.timeoutMinute ? ` · 上限 ${item.timeoutMinute} 分钟` : ""}</small>}
        </span>
      : <span className="lease-label">
          <strong>{item.name} · {item.cards}P</strong>
          <small>{run.repo} <span className="lease-author">· @{run.author ?? run.actor} #{run.pr ?? run.id}</span> / {run.action} #{run.id}</small>
          {actual && <small className="lease-meta">{item.status} · 已用 {elapsed ?? 0} 分钟 · {item.estimate ? `预计 ${item.estimate} 分钟（${item.samples} 样本）` : "暂无估算"}</small>}
        </span>)}
    {!compact && start > timelineStart && <span className="lease-time lease-start">{startLabel}</span>}
    {actual && projectedEnd && <span className="lease-time lease-end">{finishLabel}</span>}
  </button>);
});

function InlineDetailSlot({ selected, children }) {
  const panel = useRef(null);
  useLayoutEffect(() => {
    const heading = panel.current?.querySelector("header");
    const bounds = heading?.getBoundingClientRect();
    if (bounds && (bounds.top < 0 || bounds.bottom > window.innerHeight)) {
      heading.scrollIntoView({block: "nearest"});
    }
  }, [selected]);
  return <div className="inline-detail-slot" ref={panel}>{children}</div>;
}

function PaneSplitter({ name, controls, value, min, max, change }) {
  const drag = useRef(null);

  function resize(share) {
    change(Math.min(max, Math.max(min, Math.round(share * 10) / 10)));
  }

  function startDrag(event) {
    if (!event.isPrimary || event.button !== 0) return;
    const handle = event.currentTarget;
    const height = handle.parentElement.clientHeight - handle.offsetHeight;
    drag.current = { id: event.pointerId, y: event.clientY, share: value, height };
    event.preventDefault();
    handle.focus({preventScroll: true});
    handle.setPointerCapture(event.pointerId);
  }

  function moveDrag(event) {
    const start = drag.current;
    if (start?.id === event.pointerId) {
      resize(start.share + (start.y - event.clientY) * 100 / start.height);
    }
  }

  function endDrag(event) {
    if (drag.current?.id === event.pointerId) drag.current = null;
  }

  function resizeWithKey(event) {
    const sizes = {ArrowUp: value + 4, ArrowDown: value - 4, Home: min, End: max};
    if (!Object.hasOwn(sizes, event.key)) return;
    event.preventDefault();
    resize(sizes[event.key]);
  }

  return <div className="pools-splitter" role="separator" tabIndex={0}
    aria-label={name} aria-orientation="horizontal" aria-controls={controls}
    aria-valuemin={min} aria-valuemax={max} aria-valuenow={value} aria-valuetext={`${value}%`}
    onPointerDown={startDrag} onPointerMove={moveDrag} onPointerUp={endDrag}
    onPointerCancel={endDrag} onLostPointerCapture={endDrag} onKeyDown={resizeWithKey} />;
}

function PoolsSplit({ selected, detail, queue, children }) {
  const [detailShare, setDetailShare] = useState(36);
  const [queueShare, setQueueShare] = useState(26);
  const [queueMinimum, setQueueMinimum] = useState(0);
  const workspace = useRef(null);
  const timelinePane = useRef(null);
  const open = Boolean(detail);
  const visibleQueueShare = Math.max(queueMinimum, queueShare);

  useLayoutEffect(() => {
    const frame = workspace.current;
    const pane = frame.querySelector("#pools-queue");
    const heading = pane.querySelector(".queue-heading");
    const handle = frame.querySelector('[aria-controls="pools-queue"]');
    const measure = () => {
      const available = frame.clientHeight - handle.offsetHeight;
      const minimumHeight = heading.getBoundingClientRect().height + pane.offsetHeight - pane.clientHeight;
      setQueueMinimum(Math.ceil(minimumHeight * 1000 / available) / 10);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(frame);
    observer.observe(heading);
    return () => observer.disconnect();
  }, []);

  useLayoutEffect(() => {
    const pane = timelinePane.current;
    const source = document.activeElement;
    if (!open || !pane.contains(source)) return;
    const frame = pane.getBoundingClientRect();
    const item = source.getBoundingClientRect();
    if (item.bottom > frame.bottom) pane.scrollTop += item.bottom - frame.bottom;
    if (item.top < frame.top) pane.scrollTop += item.top - frame.top;
  }, [open]);

  return <div className="pools-workspace" ref={workspace}
    style={{"--upper-share": `${100 - visibleQueueShare}fr`, "--queue-share": `${visibleQueueShare}fr`}}>
    <div className={open ? "pools-upper-pane pools-detail-split" : "pools-upper-pane"}
      style={open ? {"--detail-share": `${detailShare}fr`, "--timeline-share": `${100 - detailShare}fr`} : undefined}>
      <div className="pools-timeline-pane" ref={timelinePane}>{children}</div>
      {open && <>
        <PaneSplitter name="调整详情面板高度" controls="timeline-detail"
          value={detailShare} min={25} max={75} change={setDetailShare} />
        <InlineDetailSlot selected={selected}>{detail}</InlineDetailSlot>
      </>}
    </div>
    <PaneSplitter name="调整排队用例面板高度" controls="pools-queue"
      value={visibleQueueShare} min={queueMinimum} max={55}
      change={(share) => setQueueShare(share === queueMinimum ? 0 : share)} />
    {queue}
  </div>;
}

export function PoolsView({ nodes, cases, timelineCases, cliTasks = [], config, go, live, renderTimelineDetail, renderCliTaskDetail, renderResourceDetail }) {
  const [folded, setFolded] = useState({});
  const [queueScope, selectScope] = useState("");
  const [selected, setSelected] = useState(null);
  const [clockState, setClockState] = useState(() => timelineClock());
  const [zoom, setZoom] = useState(0);
  const [viewport, setViewport] = useState({ left: 0, width: 0 });
  const [measured, setMeasured] = useState(null);
  const [measuring, setMeasuring] = useState(null);
  const [sidebarWidth, setSidebarWidth] = useState(null);
  const boardRef = useRef(null);
  const sidebarRef = useRef(null);
  const sidebarDrag = useRef(null);
  const timelineScrollRef = useRef(null);
  const gesture = useRef(null);
  const suppressClick = useRef(false);
  const previousStart = useRef(null);
  const pointer = useRef(null);
  const zoomAnchor = useRef(null);
  useEffect(() => {
    const timer = setInterval(() => setClockState(timelineClock()), 30_000);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => {
    setClockState(timelineClock());
  }, [cases, timelineCases]);
  const { dateLabel, now: timelineNow, timelineStart, timelineEnd } = clockState;
  const chartWidthAt = (level) => {
    const preferred = Math.max(baseChartWidth, viewport.width) * 2 ** level;
    return Math.min(maxChartWidth, Math.max(preferred, viewport.width, 2 * plotInset + 1));
  };
  const chartWidth = chartWidthAt(zoom);
  const plotWidth = chartWidth - 2 * plotInset;
  const pixelsPerMinute = plotWidth / (timelineEnd - timelineStart);
  const marker = (minute) => `${(minute - timelineStart) / (timelineEnd - timelineStart) * 100}%`;
  const {ticks, withSeconds} = timelineTicks(timelineStart, timelineEnd, plotWidth, viewport.left - plotInset, viewport.width);
  const range = measuring ?? measured;
  const rangeStart = range && Math.max(timelineStart * 60, range.start);
  const rangeEnd = range && Math.min(timelineEnd * 60, range.end);
  const duration = range && rangeDuration(range.end - range.start);
  const visibleLeft = viewport.left - plotInset;
  const visibleRight = visibleLeft + viewport.width;
  const bandLeft = Math.max(visibleLeft, (rangeStart / 60 - timelineStart) * pixelsPerMinute);
  const bandRight = Math.min(visibleRight, (rangeEnd / 60 - timelineStart) * pixelsPerMinute);
  const captionInset = Math.min(95, viewport.width / 2);
  const captionLeft = Math.max(visibleLeft + captionInset, Math.min(visibleRight - captionInset, (bandLeft + bandRight) / 2));
  const chartCases = timelineCases || cases;
  const runByKey = useMemo(() => new Map([...timelineRuns].reverse().map((run) => [workflowKey(run), run])), [chartCases]);
  const cliTaskById = useMemo(() => new Map((cliTasks || []).map((task) => [task.task_id, task])), [cliTasks]);
  const cliLeaseIds = useMemo(
    () => new Set(chartCases.filter((item) => item.isCli && item.cliTaskId).map((item) => item.cliTaskId)),
    [chartCases],
  );
  const selectedItem = selected?.caseId && chartCases.find((item) => item.id === selected.caseId);
  const selectedRun = selectedItem && runByKey.get(selectedItem.run);
  const selectedNode = selected?.target
    ? nodes.find((node) => node.id === selected.target.nodeId || node.id === selected.target.node) || null
    : null;
  const selectedOccupancyBlock = selected?.cliTaskId && selectedNode
    ? (selectedNode.occupancyBlocks?.[selected.target.group] || []).find((block) => block.started_at === selected.blockStart) || null
    : null;
  const closeDetail = () => setSelected(null);
  const selectCase = useCallback((caseId) => setSelected({ caseId }), []);
  const selectCliTask = useCallback((cliTaskId, target, blockStart = null) => setSelected({ cliTaskId, target, blockStart }), []);
  const showResource = (target, blockStart) => setSelected({ target, blockStart });
  const detail = selectedRun ? renderTimelineDetail(selectedItem, selectedRun, closeDetail)
    : selected?.cliTaskId && selectedNode && renderCliTaskDetail
      ? renderCliTaskDetail({
          id: "timeline-detail",
          taskId: selected.cliTaskId,
          task: cliTaskById.get(selected.cliTaskId) || null,
          target: selected.target,
          block: selectedOccupancyBlock,
          blockStart: selected.blockStart,
          nodes,
          close: closeDetail,
        })
      : selected?.target && selectedNode
        ? renderResourceDetail({ id: "timeline-detail", target: selected.target, blockStart: selected.blockStart, nodes, close: closeDetail })
        : null;
  const measureViewport = (scroll) => {
    const {scrollLeft, clientWidth} = scroll;
    setViewport((current) => current.left === scrollLeft && current.width === clientWidth
      ? current : {left: scrollLeft, width: clientWidth});
  };
  useLayoutEffect(() => {
    const scroll = timelineScrollRef.current;
    const observer = new ResizeObserver(() => measureViewport(scroll));
    observer.observe(scroll);
    return () => observer.disconnect();
  }, []);
  useLayoutEffect(() => {
    const scroll = timelineScrollRef.current;
    const anchor = zoomAnchor.current;
    const atRightEdge = scroll.scrollWidth - scroll.clientWidth - scroll.scrollLeft <= 2;
    if (anchor) {
      scroll.scrollLeft = plotInset + (anchor.minute - timelineStart) * pixelsPerMinute - anchor.offset;
      zoomAnchor.current = null;
    } else if (previousStart.current == null || (zoom <= 0 && atRightEdge)) {
      scroll.scrollLeft = scroll.scrollWidth;
    } else if (previousStart.current !== timelineStart) {
      scroll.scrollLeft += (previousStart.current - timelineStart) * pixelsPerMinute;
    }
    previousStart.current = timelineStart;
    measureViewport(scroll);
  }, [chartWidth, pixelsPerMinute, timelineStart, zoom]);

  const handleTimelineKey = useEffectEvent((event) => {
    if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey
      || document.querySelector("dialog[open]") || event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    const key = event.key.toLowerCase();
    if (key === "escape" && (gesture.current || measured || selected)) {
      if (gesture.current) {
        gesture.current = null;
        suppressClick.current = true;
        setMeasuring(null);
      } else if (measured) {
        setMeasured(null);
      } else {
        setSelected(null);
      }
      event.preventDefault();
      return;
    }
    if (!timelineShortcuts.some(([shortcut]) => shortcut === key)) return;
    event.preventDefault();
    moveTimeline(key, true);
  });
  useEffect(() => {
    const handleKey = (event) => handleTimelineKey(event);
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, []);

  function moveTimeline(key, usePointer = false) {
    if (gesture.current) return;
    const scroll = timelineScrollRef.current;
    if (key === "a" || key === "d") {
      scroll.scrollLeft += scroll.clientWidth * (key === "a" ? -0.3 : 0.3);
      return;
    }
    const next = zoom + (key === "w" ? 1 : -1);
    if (chartWidthAt(next) === chartWidth) return;
    const position = usePointer ? pointer.current : null;
    const bounds = scroll.getBoundingClientRect();
    const offset = position ? position.x - bounds.left : scroll.clientWidth / 2;
    const lease = position && document.elementFromPoint(position.x, position.y)?.closest(".lease");
    // The minimum hit area of a very short lease can be wider than its actual time span.
    const minute = lease && lease.offsetWidth < 16 ? Number(lease.dataset.midpoint)
      : timelineStart + (scroll.scrollLeft + offset - plotInset) / pixelsPerMinute;
    zoomAnchor.current = { offset, minute };
    setZoom(next);
  }

  function secondAt(clientX) {
    const scroll = timelineScrollRef.current;
    const offset = Math.max(0, Math.min(scroll.clientWidth, clientX - scroll.getBoundingClientRect().left));
    return timelineSecondAt(scroll.scrollLeft + offset - plotInset, plotWidth, timelineStart, timelineEnd);
  }

  function startMeasurement(event) {
    if (event.button !== 0 || !event.isPrimary || event.pointerType === "touch") return;
    suppressClick.current = false;
    gesture.current = {id: event.pointerId, x: event.clientX, start: secondAt(event.clientX), active: false};
    const owner = event.target.closest("button") || event.currentTarget;
    owner.setPointerCapture(event.pointerId);
  }

  function updateMeasurement(event) {
    const drag = gesture.current;
    if (drag?.id !== event.pointerId || (!drag.active && Math.abs(event.clientX - drag.x) < 4)) return;
    drag.active = true;
    setMeasuring(measuredRange(drag.start, secondAt(event.clientX)));
  }

  function finishMeasurement(event) {
    const drag = gesture.current;
    if (drag?.id !== event.pointerId) return;
    gesture.current = null;
    if (drag.active || Math.abs(event.clientX - drag.x) >= 4) {
      suppressClick.current = true;
      setMeasured(measuredRange(drag.start, secondAt(event.clientX)));
      setMeasuring(null);
    }
  }

  function cancelMeasurement(event) {
    if (gesture.current?.id !== event.pointerId) return;
    gesture.current = null;
    setMeasuring(null);
  }

  function clampSidebarWidth(width) {
    const maxWidth = Math.max(sidebarMinWidth, (boardRef.current?.clientWidth || 0) - timelineMinWidth);
    return Math.round(Math.min(maxWidth, Math.max(sidebarMinWidth, width)));
  }

  function startSidebarDrag(event) {
    if (!event.isPrimary || event.button !== 0) return;
    const handle = event.currentTarget;
    sidebarDrag.current = { id: event.pointerId, x: event.clientX, width: sidebarRef.current.getBoundingClientRect().width };
    event.preventDefault();
    handle.focus({ preventScroll: true });
    handle.setPointerCapture(event.pointerId);
  }

  function moveSidebarDrag(event) {
    const drag = sidebarDrag.current;
    if (drag?.id === event.pointerId) {
      setSidebarWidth(clampSidebarWidth(drag.width + (event.clientX - drag.x)));
    }
  }

  function endSidebarDrag(event) {
    if (sidebarDrag.current?.id === event.pointerId) sidebarDrag.current = null;
  }

  function resizeSidebarWithKey(event) {
    const current = sidebarRef.current?.getBoundingClientRect().width ?? sidebarMinWidth;
    if (event.key === "ArrowLeft") setSidebarWidth(clampSidebarWidth(current - 24));
    else if (event.key === "ArrowRight") setSidebarWidth(clampSidebarWidth(current + 24));
    else if (event.key === "Home") setSidebarWidth(sidebarMinWidth);
    else if (event.key === "End") setSidebarWidth(null);
    else return;
    event.preventDefault();
  }

  const rows = useMemo(() => resourceRows(nodes, folded), [nodes, folded]);
  const scopes = [...new Set([...nodes, ...cases].filter((item) => item.worker && item.pool).map((item) => poolId(item.worker, item.pool)))];
  useEffect(() => {
    if (!scopes.includes(queueScope)) selectScope(scopes[0] || "");
  }, [queueScope, scopes.join("|")]);
  const queue = cases.filter((item) => item.status === "排队中" && queueScope === poolId(item.worker, item.pool))
    .sort((a, b) => a.position - b.position);
  const queuePanel = <section className="queue-section" id="pools-queue" aria-labelledby="queue-title">
      <div className="queue-heading">
        <div className="queue-heading-main"><h2 id="queue-title">排队用例</h2>
          <label className="scope-select"><span className="sr-only">排队资源范围</span>
            <select value={queueScope} onChange={(event) => selectScope(event.target.value)}>
              {scopes.map((scope) => <option value={scope} key={scope}>{scope.replace("/", " / ")}</option>)}
            </select><CaretDown size={12} weight="bold" />
          </label>
        </div>
        <div className="workflow-count-main">
          <button className="text-button" onClick={() => go("queue")}>查看任务队列 <CaretRight size={16} weight="bold" /></button>
        </div>
      </div>
      <div className="table-scroll">
        <table className="data-table queue-table">
          <thead><tr><th>用例 / 仓库</th><th>PR / Workflow</th><th>申请资源</th><th>预计开始</th></tr></thead>
          <tbody>
            {queue.map((item) => {
              const run = runs.find((candidate) => workflowKey(candidate) === item.run);
              if (!run) return null;
              const estimate = plannedTime(item, config, nodes) == null ? null : item.timelinePlanned;
              return <tr className={item.id === selected?.caseId ? "is-selected" : ""} key={item.id}>
                <td><button className="cell-title" onClick={() => selectCase(item.id)}>{item.name}</button><small>{run.repo} · {run.owner}</small></td>
                <td><RunIdentity run={run} /></td>
                <td>{item.worker} / {item.pool} · {item.cards}P</td>
                <td>{item.projectionStatus === "WAITING_EXTERNAL"
                  ? "等待外部释放"
                  : estimate == null ? "暂无估算" : <><span>约 {timelineLabel(estimate)}</span><small>排期预估</small></>}
                  <small>队列顺位 {item.position}</small>
                </td>
              </tr>;
            })}
            {!queue.length && <tr><td colSpan={4} className="empty">当前资源范围内没有排队用例</td></tr>}
          </tbody>
        </table>
      </div>
  </section>;
  return <main className="pools-view">
    <section aria-labelledby="pools-title">
      <div className="pools-header">
        <div className="pools-heading">
          <h1 id="pools-title">Pools任务看板</h1>
          <div className="timeline-tools">
            <span className="timeline-measure-hint"><Ruler size={16} aria-hidden="true" />拖选时间轴测量耗时</span>
            <div className="timeline-shortcuts" role="group" aria-label="时间轴快捷键">
              {timelineShortcuts.map(([key, label]) => <button key={key} type="button" aria-keyshortcuts={key.toUpperCase()}
                title={key === "w" ? "将鼠标指向任务后按 W，可放大查看标签" : undefined}
                onClick={() => moveTimeline(key)}><kbd>{key.toUpperCase()}</kbd> {label}</button>)}
            </div>
          </div>
        </div>
        <div className="pools-meta">
          <div className="date-info">
            <span><CalendarBlank size={21} /> <time>{dateLabel}</time></span>
            <span>Asia/Shanghai (UTC+8)</span><span>近72小时</span><span>现在 {timelineLabel(timelineNow)}（{live ? "实时" : "等待连接"}）</span>
          </div>
          <ul className="legend" aria-label="时间轴图例">
            <li><i className="legend-actual" />实际租约</li>
            <li><i className="legend-planned" />预计使用</li>
            <li><i className="legend-occupancy legend-occupancy-history occupancy-external" />{externalOccupancyLabel}</li>
            <li><i className="legend-occupancy occupancy-unknown" />{occupancyLabels.unknown}</li>
            <li><i className="legend-occupancy occupancy-idle" />{occupancyLabels.idle}</li>
          </ul>
        </div>
      </div>
      <PoolsSplit selected={selected} detail={detail} queue={queuePanel}>
      <div className="timeline-board" ref={boardRef} aria-label="Blue 与 Yellow 资源时间轴">
        <div className="timeline-fixed" id="timeline-resources" ref={sidebarRef}
          style={sidebarWidth != null ? { width: `${sidebarWidth}px` } : undefined}>
          <div className="axis-label">资源 <span>（Worker / Pool / 节点 / 设备组）</span></div>
          <div className="resources">
            {rows.map((row) => <ResourceLabel key={row.key} row={row} config={config} folded={folded}
              selectScope={selectScope} showResource={showResource}
              changeFold={(key) => setFolded((previous) => ({ ...previous, [key]: !previous[key] }))} />)}
          </div>
        </div>
        <div className="timeline-splitter" role="separator" tabIndex={0}
          aria-label="调整资源侧边栏宽度" aria-orientation="vertical" aria-controls="timeline-resources"
          title="拖拽调整侧边栏宽度，双击恢复默认"
          onPointerDown={startSidebarDrag} onPointerMove={moveSidebarDrag}
          onPointerUp={endSidebarDrag} onPointerCancel={endSidebarDrag}
          onLostPointerCapture={endSidebarDrag} onKeyDown={resizeSidebarWithKey}
          onDoubleClick={() => setSidebarWidth(null)} />
        <div className="timeline-scroll" ref={timelineScrollRef} onScroll={(event) => measureViewport(event.currentTarget)}
          onPointerMove={(event) => { pointer.current = { x: event.clientX, y: event.clientY }; }}
          onPointerLeave={() => { pointer.current = null; }}>
          <div className={`timeline${measuring ? " timeline-measuring" : ""}`} style={{ width: chartWidth, "--plot-inset": `${plotInset}px` }}
            onPointerDown={startMeasurement} onPointerMove={updateMeasurement} onPointerUp={finishMeasurement}
            onPointerCancel={cancelMeasurement} onLostPointerCapture={cancelMeasurement}
            onClickCapture={(event) => {
              if (!suppressClick.current || event.detail === 0) return;
              suppressClick.current = false;
              event.preventDefault();
              event.stopPropagation();
            }}>
            <div className="axis">
              <div className="chart-coordinates">
                {ticks.map((minute) => <span key={minute} className="axis-tick mono" style={{ left: marker(minute) }}>{timelineLabel(minute, withSeconds)}</span>)}
                <span className="now-label mono" style={{ left: marker(timelineNow) }}>现在 {timelineLabel(timelineNow)}</span>
              </div>
            </div>
            <div className="lanes">
              {rows.map((row) => <div key={row.key} className={`lane lane-${row.level} ${row.worker.toLowerCase()}`} style={{ height: row.height }} />)}
              <div className="chart-coordinates">
                {ticks.map((minute) => <i key={minute} className="grid-line" style={{ left: marker(minute) }} />)}
                {rows.map((row) => <OccupancyHistory key={row.key} row={row} clockState={clockState}
                  cliTaskById={cliTaskById} cliLeaseIds={cliLeaseIds} selectedCliTaskId={selected?.cliTaskId}
                  onSelectCliTask={selectCliTask} showResource={showResource} />)}
                {rows.filter((row) => row.occupancy && row.occupancy !== "leased").map((row) => (
                  <button key={row.key} type="button" className={`occupancy-marker occupancy-${row.occupancy}`}
                    style={{ left: marker(timelineNow), top: row.top + row.height - 8 }}
                    aria-label={`${row.label} · ${occupancyLabels[row.occupancy]}`} title={occupancyLabels[row.occupancy]}
                    onClick={() => showResource(targetFor(row.node, row.group))} />
                ))}
                {chartCases.map((item) => {
                  if (item.isCli) {
                    return <LeaseBar key={item.id} item={item}
                      rows={rows} config={config} nodes={nodes} clockState={clockState} plotWidth={plotWidth}
                      selected={selected?.cliTaskId === item.cliTaskId}
                      onSelect={selectCliTask} />;
                  }
                  const run = runByKey.get(item.run);
                  return run ? <LeaseBar key={item.id} item={item} run={run}
                    rows={rows} config={config} nodes={nodes} clockState={clockState} plotWidth={plotWidth}
                    selected={selected?.caseId === item.id} onSelect={selectCase} /> : null;
                })}
                <i className="now-line" style={{ left: marker(timelineNow) }} />
              </div>
            </div>
            {range && rangeStart <= rangeEnd && <div className="chart-coordinates timeline-measure-layer" aria-hidden="true">
              <div className="timeline-measure-band" style={{left: marker(rangeStart / 60), width: marker(timelineStart + (rangeEnd - rangeStart) / 60)}} />
              {bandRight >= bandLeft && <span className="timeline-measure-caption mono" style={{left: captionLeft}}>{duration}</span>}
            </div>}
          </div>
        </div>
      </div>
      {range && <div className="timeline-measure-readout">
        <div className="timeline-measure-values" role={measuring ? undefined : "status"}>
          <span><Ruler size={18} aria-hidden="true" />选区耗时 <strong>{duration}</strong></span>
          <span className="mono timeline-measure-times">{timelineLabel(range.start / 60, true)} → {timelineLabel(range.end / 60, true)}</span>
        </div>
        <button className="button small" type="button" onClick={() => setMeasured(null)} disabled={Boolean(measuring)}>清除选区</button>
      </div>}
      </PoolsSplit>
    </section>
  </main>;
}

function ClusterControls({ target, state, config, open, withPause = true }) {
  const own = state;
  const pending = config.pending;
  const paused = own === "暂停" || own === "排空中";
  const action = paused ? "恢复" : "暂停";
  const label = paused ? "恢复调度" : "暂停";
  const Icon = action === "暂停" ? Pause : Play;
  return <div className="cluster-actions">
    {withPause && <button className="button small" disabled={Boolean(pending) || (!own && state != null)} onClick={() => open({ type: "config", target, action })}><Icon size={14} />{label}</button>}
    <button className={`button small ${own === "排空中" ? "danger-subtle" : ""}`} disabled={Boolean(pending) || (!own && state != null)} onClick={() => open({ type: "config", target, action: own === "排空中" ? "删除" : "排空" })}>
      <Trash size={14} />{own === "排空中" ? "删除" : "排空删除"}
    </button>
  </div>;
}

export function ResourceStatus({ health, configStatus, node, group, quarantined = false, observeOnly = false, children }) {
  const occupancy = node && group ? groupOccupancy(node, group) : null;
  return <div className="resource-status">
    <Tag tone={health.tone}>{health.status}</Tag>
    {observeOnly && <Tag tone="blue">仅观测</Tag>}
    {configStatus && <Tag tone="amber">{configStatus === "暂停" ? "暂停调度" : configStatus}</Tag>}
    {quarantined && <Tag tone="red">已隔离</Tag>}
    {occupancy === "external" && <Tag tone="amber">{occupancyLabels.external}</Tag>}
    {occupancy === "unknown" && <Tag tone="gray">{occupancyLabels.unknown}</Tag>}
    {children}
  </div>;
}

const QRUN_ONLY_TOOLTIP = "此场景下面会每10秒自动kill非Qrun拉起的进程，可以点击暂停和开始";

export function formatClusterOperationDetail(op) {
  if (!op?.op) return "";
  if (op.op === "COMPLETE_SCHEDULING_MODE" && Array.isArray(op.transitions)) {
    const items = op.transitions.map((entry) => (
      entry.migrate_from_pool && entry.migrate_to_pool
        ? `${entry.host_id}: ${entry.migrate_from_pool}→${entry.migrate_to_pool} (${entry.to})`
        : `${entry.pool}/${entry.host_id}→${entry.to}`
    )).join("、");
    return `调度模式自动切换完成（${items}）`;
  }
  if (!op.pool) return "";
  const target = `${op.pool}${op.host_id ? ` / ${op.host_id}` : " · 整池"}`;
  if (op.op === "SET_QRUN_ONLY") return `qrun only ${op.qrun_only ? "开始" : "暂停"}（${target}）`;
  if (op.op === "SET_QRUN_POLICY") return `超时策略（${target}）`;
  if (op.op === "SET_SCHEDULING_MODE") {
    const migration = op.migrate_from_pool && op.migrate_to_pool
      ? `，迁移 ${op.migrate_from_pool}→${op.migrate_to_pool}`
      : "";
    return `调度模式→${op.next_mode || op.mode}（${target}${migration}）`;
  }
  return `${op.op}（${op.pool}${op.host_id ? ` / ${op.host_id}` : ""}）`;
}

const SCHEDULING_MODE_META = {
  qrun: { label: "qrun-next", tone: "blue", draining: false },
  "lite-actions": { label: "Lite Actions", tone: "teal", draining: false },
  manual: { label: "手工调度", tone: "gray", draining: false },
  draining_to_la: { label: "排空→LA", tone: "amber", draining: true },
  draining_to_qrun: { label: "排空→qrun", tone: "amber", draining: true },
  draining_to_manual: { label: "排空→手工", tone: "amber", draining: true },
};

const SCHEDULING_MODE_TARGETS = [
  { value: "qrun", label: "qrun-next" },
  { value: "lite-actions", label: "Lite Actions" },
  { value: "manual", label: "手工调度" },
];

export function schedulingModeLabel(mode) {
  return SCHEDULING_MODE_META[mode]?.label || mode;
}

export function formatSchedulingMode(mode, runtime = null, activeLaLeases = 0) {
  const effectiveMode = SCHEDULING_MODE_META[mode] ? mode : "qrun";
  const meta = SCHEDULING_MODE_META[effectiveMode];
  const syncing = Boolean(runtime?.mode && mode && runtime.mode !== mode);
  let detail = "";
  if (effectiveMode === "draining_to_la") {
    detail = runtime?.active_qrun_jobs != null ? `剩余 ${runtime.active_qrun_jobs} 个 qrun 任务` : "等待 qrun 任务结束";
  } else if (effectiveMode === "draining_to_qrun") {
    detail = activeLaLeases > 0 ? `剩余 ${activeLaLeases} 个 LA 租约` : "等待 Worker 确认排空";
  } else if (effectiveMode === "draining_to_manual") {
    const parts = [];
    if (runtime?.active_qrun_jobs > 0) parts.push(`剩余 ${runtime.active_qrun_jobs} 个 qrun 任务`);
    if (activeLaLeases > 0) parts.push(`剩余 ${activeLaLeases} 个 LA 租约`);
    detail = parts.length ? parts.join(" · ") : "等待现有任务排空";
  }
  const summary = [detail, syncing ? "同步中…" : ""].filter(Boolean).join(" · ");
  const disabledTarget = effectiveMode === "draining_to_la"
    ? "lite-actions"
    : effectiveMode === "draining_to_qrun"
      ? "qrun"
      : effectiveMode === "draining_to_manual"
        ? "manual"
        : null;
  const options = SCHEDULING_MODE_TARGETS.filter((opt) => opt.value !== disabledTarget);
  return { ...meta, mode: effectiveMode, summary, options };
}

export function formatQrunOnlySummary(enabled, runtime) {
  const target = enabled !== false;
  const base = target ? "运行中" : "已暂停";
  const syncing = runtime?.qrun_only != null && runtime.qrun_only !== target;
  return syncing ? `${base} · 同步中…` : base;
}

function resolveQrunOnlyState(poolMeta, node, nodes) {
  if (node) {
    const checked = node.qrunOnly !== false;
    return {
      checked,
      mixed: false,
      stateLabel: checked ? "运行中" : "已暂停",
      summary: formatQrunOnlySummary(checked, node.qrunRuntime),
    };
  }
  const members = nodes || [];
  const enabledCount = members.filter((member) => member.qrunOnly !== false).length;
  const mixed = members.length > 0 && enabledCount > 0 && enabledCount < members.length;
  const checked = members.length > 0 ? enabledCount > 0 : poolMeta.qrunOnly !== false;
  const stateLabel = mixed ? "部分开启" : checked ? "运行中" : "已暂停";
  const syncing = members.some((member) =>
    member.qrunRuntime?.qrun_only != null && member.qrunRuntime.qrun_only !== (member.qrunOnly !== false));
  const detailLabel = mixed ? `部分开启 (${enabledCount}/${members.length})` : stateLabel;
  return { checked, mixed, stateLabel, summary: syncing ? `${detailLabel} · 同步中…` : detailLabel };
}

function QrunOnlySwitch({ checked, mixed = false, stateLabel, disabled = false, onToggle }) {
  return <button
    type="button"
    role="switch"
    aria-checked={checked}
    className={`qrun-switch ${checked ? "is-on" : "is-off"}${mixed ? " is-mixed" : ""}`}
    title={QRUN_ONLY_TOOLTIP}
    disabled={disabled}
    onClick={onToggle}
  >
    <span className="qrun-switch-track" aria-hidden="true"><span className="qrun-switch-thumb" /></span>
    <span className="qrun-switch-label">qrun only</span>
    <span className="qrun-switch-state">{stateLabel}</span>
  </button>;
}

function sameQrunPolicy(left, right) {
  if (!left || !right) return false;
  return left.day_timeout_min === right.day_timeout_min
    && left.night_timeout_min === right.night_timeout_min
    && left.night_start_hour === right.night_start_hour
    && left.night_end_hour === right.night_end_hour;
}

function effectiveTimeoutMinFromPolicy(policy, nowMs = Date.now()) {
  if (!policy) return 30;
  const { day_timeout_min: dayMin, night_timeout_min: nightMin, night_start_hour: startH, night_end_hour: endH } = policy;
  if (startH === endH) return dayMin;
  const bjDate = new Date(nowMs + 8 * 3_600_000);
  if (bjDate.getUTCDay() === 0) return nightMin;
  const bjHour = bjDate.getUTCHours();
  const isIdle = startH < endH ? (bjHour >= startH && bjHour < endH) : (bjHour >= startH || bjHour < endH);
  return isIdle ? nightMin : dayMin;
}

function formatPolicyRule(policy) {
  if (!policy) return "默认 30m";
  if (policy.night_start_hour === policy.night_end_hour) {
    return `忙 ${policy.day_timeout_min}m（全周）`;
  }
  return `忙 ${policy.day_timeout_min}m / 闲 ${policy.night_start_hour}:00-${policy.night_end_hour}:00及周日 ${policy.night_timeout_min}m`;
}

export function formatQrunPolicySummary(policy, runtime, options = {}) {
  const activePolicy = policy || runtime?.applied_policy || null;
  const effectiveMin = runtime?.effective_timeout_sec != null
    ? Math.round(runtime.effective_timeout_sec / 60)
    : (options.computeEffective ? effectiveTimeoutMinFromPolicy(activePolicy) : null);
  const effectiveText = effectiveMin != null ? `当前生效 ${effectiveMin}min` : "未上报实时超时";
  const ruleText = formatPolicyRule(activePolicy);
  const syncing = !options.computeEffective
    && Boolean(policy && (!runtime?.applied_policy || !sameQrunPolicy(policy, runtime.applied_policy)));
  return `${effectiveText}（${ruleText}）${syncing ? " · 同步中…" : ""}`;
}

function poolQrunDisplay(poolPolicy, members) {
  const reported = members.map((member) => member.qrunRuntime).filter(Boolean);
  const effectiveSecs = [...new Set(reported.map((item) => item.effective_timeout_sec).filter((value) => value != null))];
  const fallbackApplied = reported.find((item) => item.applied_policy)?.applied_policy ?? null;
  const allSynced = Boolean(poolPolicy && members.length > 0 && members.every((member) => {
    const expected = member.qrunPolicy || poolPolicy;
    return member.qrunRuntime?.applied_policy && sameQrunPolicy(expected, member.qrunRuntime.applied_policy);
  }));
  if (effectiveSecs.length <= 1) {
    const effective_timeout_sec = effectiveSecs[0] ?? null;
    const poolRuntime = effective_timeout_sec != null || fallbackApplied
      ? { effective_timeout_sec, applied_policy: allSynced ? poolPolicy : fallbackApplied }
      : null;
    return formatQrunPolicySummary(poolPolicy, poolRuntime);
  }
  const effectiveText = `当前生效 ${effectiveSecs.map((sec) => `${Math.round(sec / 60)}min`).join(" / ")}`;
  const activePolicy = poolPolicy || fallbackApplied;
  const ruleText = formatPolicyRule(activePolicy);
  return `${effectiveText}（${ruleText}）${poolPolicy && !allSynced ? " · 同步中…" : ""}`;
}

function NoteCell({ target, note = "", saveNote }) {
  const [draft, setDraft] = useState(null);
  const commit = async () => {
    const value = draft.trim();
    if (value === note || await saveNote(target, value)) setDraft(null);
  };
  return <td className="note-cell" title="双击编辑备注" onDoubleClick={() => setDraft(note)}>
    {draft === null ? note || <span className="subtle">—</span>
      : <input className="note-input" autoFocus maxLength={200} value={draft} aria-label="备注"
          onChange={(event) => setDraft(event.target.value)} onBlur={commit}
          onKeyDown={(event) => { if (event.key === "Escape") setDraft(note); if (event.key === "Enter" || event.key === "Escape") event.currentTarget.blur(); }} />}
  </td>;
}

function SchedulingModeSelect({ info, disabled, onSelect }) {
  if (!info) return null;
  return <label className="scope-select" title="切换节点调度模式（qrun-next / Lite Actions / 手工调度）；跨池切换将弹窗二次确认">
    <span className="sr-only">调度模式</span>
    <select
      aria-label="调度模式"
      value={info.mode}
      disabled={disabled}
      onChange={(event) => {
        const nextMode = event.target.value;
        if (nextMode && nextMode !== info.mode) onSelect(nextMode);
      }}
    >
      {info.draining && <option value={info.mode} disabled>{info.label}</option>}
      {info.options.map((opt) => (
        <option key={opt.value} value={opt.value}>{info.draining ? `改切 ${opt.label}` : opt.label}</option>
      ))}
    </select>
    <CaretDown size={12} weight="bold" />
  </label>;
}

function ClusterRow({ target, status, nodes, config, canManage, open, showResource, node, group, observeOnly = false, toggleQrunOnly, switchSchedulingMode, saveClusterNote }) {
  const health = resourceHealth(node ? [node] : nodes, group);
  const quarantined = Boolean(group ? node.quarantinedGroups?.includes(group) : node?.quarantinedGroups?.length);
  const poolKey = poolId(target.worker, target.pool);
  const poolMeta = config.poolMeta?.[poolKey] || {};
  const poolPolicy = poolMeta.qrunPolicy || null;
  const currentPolicy = node ? (node.qrunPolicy || poolPolicy) : poolPolicy;
  const showNodeQrun = !node || !group || node.groups[0] === group;
  const modeSwitchSupported = Boolean(node?.modeSwitchSupported);
  const schedulingModeInfo = modeSwitchSupported && showNodeQrun
    ? formatSchedulingMode(node.schedulingMode, node.qrunRuntime, node.activeLaLeases)
    : null;
  const sharePoolTimeout = !observeOnly && !node && (poolMeta.schedulingMode === "lite-actions" || Boolean(poolPolicy));
  const qrunSummary = observeOnly && showNodeQrun
    ? (node ? formatQrunPolicySummary(currentPolicy, node.qrunRuntime) : poolQrunDisplay(poolPolicy, nodes || []))
    : (sharePoolTimeout ? formatQrunPolicySummary(poolPolicy, null, { computeEffective: true }) : null);
  const qrunOnlyState = observeOnly && (showNodeQrun || canManage)
    ? resolveQrunOnlyState(poolMeta, node, nodes)
    : null;
  const policyTarget = node ? targetFor(node) : target;
  return <tr>
    <td><button className={`resource-link ${group ? "group-link" : node ? "node-link" : ""}`} onClick={() => showResource(target)}>
      {group ? <><span className="mono">{displayNodeHost(node)}</span> 设备组 {group}</> : node ? <span className="mono">{displayNodeHost(node)}</span> : `Pool ${target.pool}`} <CaretRight size={13} />
    </button></td>
    {canManage && <NoteCell target={target} note={config.notes?.[clusterNoteKey(target)]} saveNote={saveClusterNote} />}
    <td>{node ? <span className="mono">{displayNodeHost(node)}</span> : <span className="subtle">—</span>}</td>
    <td className="nowrap">{group ? `${groupCardCount(node, group)} 卡` : node ? `${node.cards} 卡 · ${node.groups.length} 组` : `${nodes.length} 节点 · ${nodes.reduce((sum, member) => sum + member.cards, 0)} 卡`}</td>
    <td>
      <ResourceStatus health={health} configStatus={status} quarantined={quarantined} node={node} group={group} observeOnly={observeOnly}>
        {schedulingModeInfo && <Tag tone={schedulingModeInfo.tone}>{schedulingModeInfo.label}</Tag>}
        {schedulingModeInfo?.summary && <small className="subtle">{schedulingModeInfo.summary}</small>}
        {qrunSummary && <small className="subtle">{observeOnly ? "qrun 超时" : "超时上限"}: {qrunSummary}</small>}
        {showNodeQrun && qrunOnlyState && <small className="subtle" title={QRUN_ONLY_TOOLTIP}>qrun only: {qrunOnlyState.summary}</small>}
      </ResourceStatus>
    </td>
    <td className="subtle mono" title={group ? "该设备组上一次查到全部配置卡的时间" : "成员中最近一次查到配置卡的时间"}>{lastSeenDateTime(health.lastSeen)}</td>
    {canManage && <td>
      <div className="cluster-actions">
        <SchedulingModeSelect
          info={schedulingModeInfo}
          disabled={Boolean(config.pending)}
          onSelect={(nextMode) => switchSchedulingMode?.(policyTarget, nextMode)}
        />
        {observeOnly && <QrunOnlySwitch
          checked={qrunOnlyState.checked}
          mixed={qrunOnlyState.mixed}
          stateLabel={qrunOnlyState.stateLabel}
          disabled={Boolean(config.pending)}
          onToggle={() => toggleQrunOnly?.(policyTarget, !qrunOnlyState.checked)}
        />}
        {(observeOnly || sharePoolTimeout) && <button className="button small" disabled={Boolean(config.pending)} onClick={() => open({ type: "qrun-policy", target: policyTarget, policy: currentPolicy })}>配置超时</button>}
        <ClusterControls target={target} state={status} config={config} open={open} withPause={!observeOnly} />
      </div>
    </td>}
  </tr>;
}

function syncStatusBadge(workerInfo, appliedRevision, desiredRevision) {
  if (workerInfo?.status === "PARTIAL_APPLIED") {
    return { tone: commandStatusTone("PARTIAL_APPLIED"), label: `${commandStatusLabel("PARTIAL_APPLIED")}（存在不可达节点）` };
  }
  if (workerInfo?.status === "FAILED") {
    return { tone: commandStatusTone("FAILED"), label: "应用失败" };
  }
  if (appliedRevision != null && appliedRevision === desiredRevision) return { tone: "teal", label: "已同步" };
  return { tone: "amber", label: "等待 Worker 应用" };
}

export function ClusterView({ config, nodes, clusterPools = [], clusterHistory = [], rollbackCluster, saveClusterNote, toggleQrunOnly, switchSchedulingMode, canManage, open, audit, renderResourceDetail }) {
  const [worker, setWorker] = useState("Blue");
  const [selected, setSelected] = useState(null);
  const scoped = nodes.filter((node) => node.worker === worker);
  const pools = [...new Set([...scoped.map((node) => node.pool), ...clusterPools.filter((entry) => entry.worker === worker).map((entry) => entry.pool)])];
  const appliedRevision = config.applied[worker];
  const workerInfo = config.workerStatus?.[worker];
  const desiredRevision = workerInfo?.desired ?? config.desired;
  const syncBadge = syncStatusBadge(workerInfo, appliedRevision, desiredRevision);
  return <main className="standard-view">
    <div className="page-heading">
      <div><h1>集群管理</h1><p>查看 Worker、Pool、节点与设备组的配置及生效状态。</p></div>
      <button className={`button ${canManage ? "primary" : ""}`} disabled={Boolean(config.pending)}
        onClick={() => open(canManage ? { type: "add-node", worker } : { type: "login" })}>{canManage ? <><Plus size={17} weight="bold" />新增资产</> : "登录后管理"}</button>
    </div>
    <nav className="subnav" aria-label="Worker 页签">
      {workers.map((name) => {
        const info = config.workerStatus?.[name];
        const commitSha = info?.codeSha || "";
        const shortSha = commitSha ? commitSha.slice(0, 7) : "—";
        const commitTitle = commitSha
          ? `当前运行 Commit: ${commitSha}${info?.offline ? "（离线）" : ""}`
          : "暂无上报 Commit ID";
        return <button key={name} aria-current={name === worker ? "page" : undefined} onClick={() => {
          if (name === worker) return;
          setSelected(null);
          setWorker(name);
        }}>
          <i className={`worker-dot ${name.toLowerCase()}`} />
          <span>{name}</span>
          <code className={`worker-commit${!commitSha || info?.offline ? " is-muted" : ""}`} title={commitTitle}>
            {shortSha}
          </code>
        </button>;
      })}
    </nav>
    <div className="revision-bar">
      <strong>{worker}</strong><Tag tone={workerInfo?.offline ? "red" : "teal"}>{workerInfo?.offline ? "离线" : "在线"}</Tag>
      <span>当前版本 <code>{appliedRevision == null ? "—" : `r${appliedRevision}`}</code></span>
      <span>期望版本 <code>{desiredRevision == null ? "—" : `r${desiredRevision}`}</code></span>
      <Tag tone={syncBadge.tone}>{syncBadge.label}</Tag>
      <span className="revision-updated">{workerInfo?.status ? commandStatusLabel(workerInfo.status) : "等待心跳"}</span>
      {canManage && workerInfo?.error && <span className="subtle" title={workerInfo.error}>原因：{workerInfo.error}</span>}
    </div>
    <div className="table-scroll">
      <table className="data-table cluster-table">
        <thead><tr><th>资源</th>{canManage && <th>备注</th>}<th>节点地址</th><th>容量</th><th>状态</th><th>最近在线时间</th>{canManage && <th>操作</th>}</tr></thead>
        <tbody>{pools.map((pool) => {
          const members = scoped.filter((node) => node.pool === pool);
          const target = { id: poolId(worker, pool), label: `${worker} / ${pool}`, worker, pool, type: "Pool" };
          return <ClusterPool key={pool} target={target} members={members} config={config} open={open} canManage={canManage} showResource={setSelected} toggleQrunOnly={toggleQrunOnly} switchSchedulingMode={switchSchedulingMode} saveClusterNote={saveClusterNote} />;
        })}
        {!pools.length && <tr><td className="empty" colSpan={canManage ? 7 : 5}>暂无已配置资源</td></tr>}
        </tbody>
      </table>
    </div>
    {selected && <InlineDetailSlot selected={selected}>
      {renderResourceDetail({ id: "cluster-detail", target: selected, nodes, close: () => setSelected(null) })}
    </InlineDetailSlot>}
    {canManage && <section className="audit-section" aria-label="历史配置版本">
      <h2>历史配置版本</h2>
      <div className="table-scroll"><table className="data-table">
        <thead><tr><th>版本</th><th>创建时间</th><th>操作账号</th><th>来源</th><th>操作</th></tr></thead>
        <tbody>{clusterHistory.map((revision) => {
          const detail = formatClusterOperationDetail(revision.operation);
          const sourceText = revision.rollback_from_rev
            ? `回滚自 r${revision.rollback_from_rev}`
            : detail ? `发布 · ${detail}` : "发布";
          return <tr key={revision.revision}>
            <td className="mono">r{revision.revision}</td>
            <td className="mono">{revision.created_at ? new Date(revision.created_at * 1000).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai"}) : "—"}</td>
            <td>{revision.created_by || "—"}</td><td>{sourceText}</td>
            <td><button className="button small" disabled={Boolean(config.pending) || revision.revision === config.desired} onClick={() => rollbackCluster?.(revision.revision)}>回滚</button></td>
          </tr>;
        })}
        {!clusterHistory.length && <tr><td className="empty" colSpan={5}>暂无历史配置版本</td></tr>}</tbody>
      </table></div>
    </section>}
    {canManage && <AuditList entries={audit.filter((entry) => entry.area === "cluster")} />}
  </main>;
}

function ClusterPool({ target, members, config, canManage, open, showResource, toggleQrunOnly, switchSchedulingMode, saveClusterNote }) {
  const observeOnly = Boolean(config.observeOnlyPools?.[target.id] || members.some((node) => node.observeOnly));
  const properties = { config, canManage, open, showResource, observeOnly, toggleQrunOnly, switchSchedulingMode, saveClusterNote };
  return <>
    <ClusterRow {...properties} target={target} nodes={members} status={config.flags[target.id]} />
    {members.flatMap((node) => (node.groups.length
      ? node.groups.map((group) => <ClusterRow key={`${node.id}/${group}`} {...properties} node={node} group={group}
          target={targetFor(node, group)} status={flagFor(config, node, group)} />)
      : [<ClusterRow key={node.id} {...properties} node={node} target={targetFor(node)} status={flagFor(config, node)} />]))}
  </>;
}

export function AuditList({ entries }) {
  return <section className="audit-section" aria-label="操作审计">
    <h2>操作审计</h2>
    <div className="table-scroll"><table className="data-table">
      <thead><tr><th>时间</th><th>操作账号</th><th>动作 / 对象</th><th>结果</th></tr></thead>
      <tbody>{entries.map((entry) => <tr key={entry.id}>
        <td className="mono">{entry.time}</td><td>{entry.actor}</td><td>{entry.action} · {entry.target}{entry.detail ? <span className="subtle"> · {entry.detail}</span> : null}</td><td>{entry.result}</td>
      </tr>)}
      {!entries.length && <tr><td className="empty" colSpan={4}>暂无操作记录</td></tr>}</tbody>
    </table></div>
  </section>;
}

export function UsersView({ accounts, open, audit }) {
  return <main className="standard-view">
    <div className="page-heading">
      <div><h1>用户管理</h1><p>创建普通管理员、查看登录密钥或撤销账号和会话。</p></div>
      <button className="button primary" onClick={() => open({ type: "new-user" })}><Plus size={17} weight="bold" />新增管理员</button>
    </div>
    <div className="section-heading"><h2>普通管理员</h2><Tag tone="teal">Super</Tag></div>
    <div className="table-scroll"><table className="data-table users-table">
      <thead><tr><th>用户名</th><th>角色</th><th>创建时间</th><th>登录密钥</th><th>操作</th></tr></thead>
      <tbody>{accounts.filter(({ role }) => role !== "Super").map((account) => <tr key={account.name}>
        <td className="mono"><strong>{account.name}</strong></td><td>管理员</td><td className="mono">{account.created}</td>
        <td><span className="subtle">仅创建或重置时显示一次</span></td>
        <td><div className="button-row"><button className="button small" onClick={() => open({ type: "reset-user", name: account.name })}>重置密钥</button>
          <button className="button small danger-subtle" onClick={() => open({ type: "delete-user", name: account.name })}><Trash size={15} />删除</button></div></td>
      </tr>)}
      {accounts.every(({ role }) => role === "Super") && <tr><td className="empty" colSpan={5}>暂无普通管理员</td></tr>}</tbody>
    </table></div>
    <AuditList entries={audit.filter((entry) => entry.area === "users")} />
  </main>;
}

export function DialogActions({ close, children }) {
  return <div className="dialog-actions"><button className="button" type="button" onClick={close}>返回</button>{children}</div>;
}

export function DialogClose({ close }) {
  return <button type="button" className="icon-button" onClick={close} aria-label="关闭"><X size={20} /></button>;
}
