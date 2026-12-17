import { ArrowRight } from "@phosphor-icons/react";
import { useEffect, useState } from "react";
import { getCliTaskTimings } from "./control-api.js";
import {
  STAGE_TIMING_SPECS,
  cliStatusLabel,
  formatAllocatedNodes,
  formatStageDuration,
  rankTimingTasks,
  summarizePoolTimings,
  summarizeStageTimings,
  validStageTiming,
} from "./cli-tasks.js";
import { Status, Tag, WorkflowTime } from "./Views.jsx";

function slaTag(card) {
  if (!card.count || card.slaPass == null) return <Tag tone="gray">无数据</Tag>;
  return card.slaPass ? <Tag tone="teal">达标</Tag> : <Tag tone="amber">P95 超阈值</Tag>;
}

export function StageProportionTrack({ segments, total, ariaLabel, showPct = false }) {
  if (!total) return null;
  return <div className="proportion-track" role={ariaLabel ? "img" : undefined} aria-label={ariaLabel} aria-hidden={ariaLabel ? undefined : true}>
    {segments.map(({ key, short, label, value }) => {
      if (value == null || value <= 0) return null;
      const pct = (value / total) * 100;
      return <span key={key} className={`proportion-seg stage-tone-${short.toLowerCase()}`}
        style={{ width: `${pct}%` }}
        title={`${label}: ${formatStageDuration(value)} (${pct.toFixed(1)}%)`}>
        {showPct && pct >= 14 ? `${short} ${pct.toFixed(0)}%` : ""}
      </span>;
    })}
  </div>;
}

function ProportionRow({ label, stages, field }) {
  const total = stages.reduce((sum, stage) => sum + (stage[field] || 0), 0);
  if (!total) return <p className="subtle small-text">{label}：暂无有效样本</p>;
  const segments = stages.map((stage) => ({ key: stage.key, short: stage.short, label: stage.label, value: stage[field] || 0 }));
  return <div className="proportion-row">
    <div className="proportion-row-head">
      <strong>{label}</strong>
      <span className="subtle mono">合计 <strong>{formatStageDuration(total)}</strong></span>
    </div>
    <StageProportionTrack segments={segments} total={total} ariaLabel={`${label} 合计 ${formatStageDuration(total)}`} showPct />
  </div>;
}

export function EfficiencyView({
  initialPool = "", cliTasks = [], cliTasksError = "", clusterPools = [], live = false, onLocateTask,
}) {
  const [pool, setPool] = useState(initialPool);
  const [limit, setLimit] = useState(50);
  const [stage, setStage] = useState("");
  const [onlySlow, setOnlySlow] = useState(false);
  const [timingsState, setTimingsState] = useState({ data: null, loading: false, error: "" });

  useEffect(() => {
    setPool(initialPool);
  }, [initialPool]);

  useEffect(() => {
    if (!live) {
      setTimingsState({ data: null, loading: false, error: "" });
      return undefined;
    }
    const controller = new AbortController();
    setTimingsState({ data: null, loading: true, error: "" });
    getCliTaskTimings({ pool, limit, signal: controller.signal })
      .then((payload) => {
        if (!controller.signal.aborted) setTimingsState({ data: payload, loading: false, error: "" });
      })
      .catch((error) => {
        if (!controller.signal.aborted) {
          setTimingsState({ data: null, loading: false, error: error?.message || "请求失败" });
        }
      });
    return () => controller.abort();
  }, [pool, limit, live]);

  const pools = [...new Set([
    ...clusterPools.map((item) => item.pool).filter(Boolean),
    ...cliTasks.map((task) => task.pool).filter(Boolean),
  ])].sort();

  const recentTasks = [...cliTasks]
    .sort((a, b) => (b.finished_at ?? b.updated_at ?? b.created_at ?? 0) - (a.finished_at ?? a.updated_at ?? a.created_at ?? 0));
  const poolTasks = (pool ? recentTasks.filter((task) => task.pool === pool) : recentTasks).slice(0, limit);
  const stageCards = summarizeStageTimings(poolTasks, timingsState.data?.stages);
  const poolBreakdown = summarizePoolTimings(recentTasks.slice(0, limit));
  const rankedTasks = rankTimingTasks(poolTasks, { pool, stage, onlySlow });
  const slowTaskCount = rankedTasks.filter(({ meta }) => meta.overCount > 0).length;
  const sampleTasks = timingsState.data?.sample_tasks ?? poolTasks.length;

  return <main className="standard-view">
    <div className="page-heading">
      <div>
        <h1>任务效率分析</h1>
        <p>聚焦 CLI 任务四阶段非计算开销统计（提交 / 拉取检出 / 权重加载 / 结果回传），支持按资源池拆解与超阈值慢任务定位。</p>
      </div>
    </div>

    <div className="workflow-filters" aria-label="效率分析筛选">
      <label>资源池
        <select value={pool} onChange={(event) => setPool(event.target.value)}>
          <option value="">全部资源池</option>
          {pools.map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
      </label>
      <label>样本窗口
        <select value={String(limit)} onChange={(event) => setLimit(Number(event.target.value))}>
          <option value="50">最近 50 条</option>
          <option value="100">最近 100 条</option>
          <option value="200">最近 200 条</option>
        </select>
      </label>
      <label>聚焦阶段
        <select value={stage} onChange={(event) => setStage(event.target.value)}>
          <option value="">全部四阶段</option>
          {STAGE_TIMING_SPECS.map((spec) => (
            <option key={spec.key} value={spec.key}>
              {spec.short} · {spec.label} (SLA &lt;= {Math.round(spec.slaMs / 1000)}s)
            </option>
          ))}
        </select>
      </label>
      <label className="efficiency-check">
        <input type="checkbox" checked={onlySlow} onChange={(event) => setOnlySlow(event.target.checked)} />
        <span>仅看超阈值任务</span>
      </label>
      {(pool || stage || onlySlow) && (
        <button className="text-button" onClick={() => { setPool(""); setStage(""); setOnlySlow(false); }}>清除筛选</button>
      )}
      <span className="subtle mono efficiency-sample-meta">
        {pool ? `资源池 ${pool}` : "全部资源池"} · 样本 {sampleTasks} 条{timingsState.loading ? " · 加载中…" : ""}
      </span>
    </div>

    {timingsState.error && <p className="stage-timings-status form-error" role="alert">四阶段耗时加载失败：{timingsState.error}</p>}
    {cliTasksError && <p className="stage-timings-status form-error" role="alert">CLI 任务加载失败：{cliTasksError}</p>}

    <section className="stage-timings-panel" aria-label="四阶段 SLA 概览">
      <div className="stage-cards-grid">
        {stageCards.map((card) => {
          const warn = card.count > 0 && card.slaPass === false;
          const focused = stage === card.key;
          const fill = card.p95 != null ? Math.min(100, Math.max(4, Math.round((card.p95 / card.slaMs) * 100))) : 0;
          return <button key={card.key} type="button"
            className={`stage-card stage-card-button ${warn ? "stage-card-warn" : ""} ${focused ? "is-focused" : ""}`}
            aria-pressed={focused}
            onClick={() => setStage((current) => (current === card.key ? "" : card.key))}>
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
              <div>
                <span className="stage-metric-label">达标率</span>
                <strong className="mono">{card.passRate != null ? `${card.passRate}%` : "—"}</strong>
              </div>
            </div>
            <div className="stage-bar-track" aria-hidden="true">
              <span className={`stage-bar-fill stage-tone-${card.short.toLowerCase()} ${warn ? "is-warn" : ""}`} style={{ width: `${fill}%` }} />
            </div>
            <div className="stage-card-foot subtle mono">
              <span>SLA &lt;= {Math.round(card.slaMs / 1000)}s</span>
              <span>n={card.count}</span>
            </div>
          </button>;
        })}
      </div>

      <div className="efficiency-proportion">
        <div className="efficiency-proportion-head">
          <h2>四阶段开销结构占比</h2>
          <div className="efficiency-legend">
            {STAGE_TIMING_SPECS.map((spec) => (
              <span key={spec.key}><i className={`stage-tone-${spec.short.toLowerCase()}`} />{spec.short} {spec.label}</span>
            ))}
          </div>
        </div>
        <ProportionRow label="P50 中位总开销构成" stages={stageCards} field="p50" />
        <ProportionRow label="P95 长尾总开销构成" stages={stageCards} field="p95" />
      </div>
    </section>

    <section className="efficiency-section" aria-label="按资源池拆解对比">
      <div className="section-heading">
        <div>
          <h2>按资源池拆解对比</h2>
          <p>点击任意资源池行可下钻筛选该池的四阶段指标与慢任务。</p>
        </div>
        {pool && <button className="text-button" onClick={() => setPool("")}>返回全部资源池</button>}
      </div>
      <div className="table-scroll">
        <table className="data-table pool-breakdown-table">
          <thead>
            <tr>
              <th scope="col">资源池</th>
              <th scope="col">样本数</th>
              {STAGE_TIMING_SPECS.map((spec) => (
                <th scope="col" key={spec.key}>{spec.short} {spec.label} (P50 / P95)</th>
              ))}
              <th scope="col">全段达标率</th>
              <th scope="col">超阈值任务</th>
            </tr>
          </thead>
          <tbody>
            {poolBreakdown.map((row) => {
              const selected = pool === row.pool;
              const togglePool = () => setPool((current) => (current === row.pool ? "" : row.pool));
              return <tr key={row.pool} className={`pool-drill-row ${selected ? "is-selected" : ""}`}
                onClick={(event) => { if (!event.target.closest("button")) togglePool(); }}>
                <td className="mono">
                  <button type="button" className="text-button mono" aria-pressed={selected} onClick={togglePool}>
                    {row.pool}
                  </button>
                  {selected && <small>已选中</small>}
                </td>
                <td className="mono">{row.count}</td>
                {row.stages.map((st) => {
                  const warn = st.count > 0 && st.slaPass === false;
                  return <td key={st.key} className="mono nowrap">
                    {formatStageDuration(st.p50)}<span className="subtle"> / </span>
                    <span className={warn ? "stage-metric-warn" : undefined}>{formatStageDuration(st.p95)}</span>
                  </td>;
                })}
                <td className="mono">{row.allPassRate != null ? `${row.allPassRate}%` : "—"}</td>
                <td className="mono">
                  {row.slowCount > 0 ? <span className="stage-metric-warn">{row.slowCount} 条</span> : <span className="subtle">0</span>}
                </td>
              </tr>;
            })}
            {!poolBreakdown.length && <tr><td colSpan={8} className="empty">暂无资源池样本数据</td></tr>}
          </tbody>
        </table>
      </div>
    </section>

    <section className="efficiency-section" aria-label="超阈值慢任务定位">
      <div className="section-heading">
        <div>
          <h2>任务四阶段耗时明细与超阈值定位</h2>
          <p>按最严重超标倍数与阶段总开销倒序排列；点击「定位任务」跳转至任务队列并自动展开。</p>
        </div>
        <span className="subtle mono">共 {rankedTasks.length} 条任务 · {slowTaskCount} 条存在超阈值阶段</span>
      </div>
      <div className="table-scroll">
        <table className="data-table cli-tasks-grid">
          <thead>
            <tr>
              <th scope="col">任务 ID / 任务名</th>
              <th scope="col">用户</th>
              <th scope="col">资源池</th>
              <th scope="col">分配节点 / 资源组</th>
              <th scope="col">状态</th>
              <th scope="col">四阶段耗时（超 SLA 标橙）</th>
              <th scope="col">阶段总开销</th>
              <th scope="col">提交时间</th>
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            {rankedTasks.map(({ task, meta }) => {
              const chips = STAGE_TIMING_SPECS
                .map((spec) => ({ spec, val: validStageTiming(task, spec.key) }))
                .filter(({ val }) => val != null);
              return <tr key={task.task_id}>
                <td>
                  <code>{task.task_id}</code>
                  <small>{task.task_name}</small>
                </td>
                <td className="mono">{task.user_id}</td>
                <td className="mono">{task.pool}</td>
                <td>
                  <span className="mono">{formatAllocatedNodes(task.allocated_nodes)}</span>
                  {task.assets_group && <small className="mono">{task.assets_group}</small>}
                </td>
                <td><Status value={cliStatusLabel(task.status)} /></td>
                <td>
                  {chips.length > 0
                    ? <div className="stage-inline-timings mono">
                        {chips.map(({ spec, val }) => {
                          const warn = val > spec.slaMs;
                          return <span key={spec.key}
                            className={`stage-chip efficiency-chip ${warn ? "is-warn" : ""} ${stage === spec.key ? "is-focused" : ""}`}>
                            {spec.short} {formatStageDuration(val)}{warn ? ` (+${formatStageDuration(val - spec.slaMs)})` : ""}
                          </span>;
                        })}
                      </div>
                    : <span className="subtle">—</span>}
                </td>
                <td className="mono">{meta.measuredCount > 0 ? formatStageDuration(meta.totalMs) : "—"}</td>
                <td><WorkflowTime value={task.created_at == null ? null : task.created_at * 1000} /></td>
                <td>
                  <button className="text-button small-text" onClick={() => onLocateTask(task.task_id)}>
                    定位任务 <ArrowRight size={13} />
                  </button>
                </td>
              </tr>;
            })}
            {!rankedTasks.length && <tr><td colSpan={9} className="empty">当前筛选条件下无匹配样本</td></tr>}
          </tbody>
        </table>
      </div>
    </section>
  </main>;
}
