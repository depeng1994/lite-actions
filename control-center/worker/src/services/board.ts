import {installation, supportsCancel} from "./cancelPlatform";
import {isPublicRepo, modelMap} from "../modelMap";
import {type Context, HttpError} from "../router";
import type {SqlStatement} from "../storage/sqlStore";
import type {CaseKind, CliTaskStatus, DeviceGroup, ModelRepo, ModelTab, OccupancyBlock, OccupancyOccupant, Phase, Projection, Provider, TaskDetail, TaskSummary, Timeline, TimelineCliTask, WorkflowList, WorkflowResult, WorkflowRow, WorkerId} from "../types/api";
import {pepper} from "./auth";
import {aggregateHealth, type GroupRow, isPoolVisible, normalizeOccupants, occupantOwnerKey, offline, overlaps, parseOccupants, type Pool, type Pools, projectDevice, type RawAllocation, resolveNodeSchedulingMode, type WorkerRow, workerStatus} from "./deviceState";
import {refreshWorkflowRuns, type WorkflowIdentity as IngestWorkflowIdentity} from "./ingest";
import {backfillEstimateSec, durationKey, estimate, estimates, projectSchedule, type ProjectionRow, type QueueTask} from "./schedule";
import {resolveEffectiveTimeoutLimitMin} from "./tasks";
import {base64url} from "../utils/crypto";
import {blobBuffer, gunzip} from "../utils/gzip";
import {nodeIdentity} from "../utils/mask";
import {runUrl} from "../utils/taskIdentity";
import {POOL, REPO} from "../utils/validate";

type TaskRow = Pick<TaskSummary, "task_uid" | "worker_id" | "provider" | "repo" | "logical_model" | "run_id" |
  "attempt" | "dispatch_id" | "run_number" | "display_title" | "case_id" | "test_id" | "label" | "kind" | "target_pool" | "req_nodes" | "req_devices" |
  "pr_number" | "pr_author" | "trigger_actor" | "event_type" | "workflow_file"> & {
  reporter_id?: string | null; is_test?: number;
  phase?: Phase; status?: string; queued_at?: number; finished_at?: number;
  reserved_at?: number; staging_at?: number; running_at?: number; cleaning_at?: number; started_at?: number;
  exit_code?: number; cleanup_verified?: number; duration_sec?: number; timing_reliable: number;
  allocation_json?: string; actual_allocation_json?: string; storage_tier?: "hot" | "cold"; cold_chunk_id?: string;
  queue_pos?: number; submitted_at?: number; workflow_name?: string;
};
type QueueRow = {
  worker_id: WorkerId; pool_name: string; kind: CaseKind; task_uid: string; queue_pos: number;
  candidate_group_idxs_json: string;
};
type Revision = {revision: number; config_json: string};
const ZONES: WorkerId[] = ["blue", "yellow"];
const ACTIVE_SELECT = `SELECT a.*, (SELECT queue_pos FROM queue_orders q WHERE q.task_uid=a.task_uid
  AND q.worker_id=a.worker_id AND q.pool_name=a.target_pool AND q.kind=a.kind) AS queue_pos FROM tasks_active a`;

function allocation(row: TaskRow): RawAllocation[] {
  return JSON.parse(row.allocation_json ?? row.actual_allocation_json ?? "[]");
}
function canCancel(context: Context, provider: Provider, repo: string): boolean {
  return supportsCancel(context.env, provider, repo);
}
function repoVisible(context: Context, provider: string, repo: string): boolean {
  // The tasks and runs of a repository marked authenticated are shown to signed-in readers only.
  return Boolean(context.principal) || isPublicRepo(provider as Provider, repo);
}

async function summaries(context: Context, rows: TaskRow[], preloadedSamples?: Map<string, number[]>): Promise<TaskSummary[]> {
  const samples = preloadedSamples ?? await estimates(context.env.DB, rows);
  const nodes = new Map<string, ReturnType<typeof nodeIdentity>>();
  const node = (host: string) => {
    let result = nodes.get(host);
    if (!result) {
      result = nodeIdentity(pepper(context), host, Boolean(context.principal));
      nodes.set(host, result);
    }
    return result;
  };
  return Promise.all(rows.map(async row => {
    const {task_uid, worker_id, provider, repo, logical_model, run_id, attempt, dispatch_id, case_id, test_id, label,
      kind, target_pool, req_nodes, req_devices, pr_number, pr_author, trigger_actor, event_type, workflow_file} = row;
    const shape = {logical_model, test_id, target_pool, req_nodes, req_devices};
    const allocations = await Promise.all(allocation(row).map(async alloc => ({...await node(alloc.host_id), devices: alloc.devices})));
    return {
      task_uid, worker_id, reporter_id: row.reporter_id ?? worker_id, is_test: row.is_test === 1,
      provider, repo, run_id, attempt, dispatch_id, run_number: row.run_number ?? null,
      display_title: row.display_title ?? null, case_id, label, kind,
      pr_number, pr_author, trigger_actor, event_type, workflow_file, ...shape,
      phase: row.phase ?? null, status: row.status ?? null, queued_at: row.queued_at ?? null,
      finished_at: row.finished_at ?? null, queue_pos: row.queue_pos ?? null,
      duration_sec: row.duration_sec ?? null,
      submitted_at: row.submitted_at ?? row.queued_at ?? null,
      workflow_name: row.workflow_name ?? (workflow_file?.split("/").at(-1)?.replace(/\.ya?ml$/, "") ?? null),
      started_at: row.started_at ?? row.running_at ?? row.reserved_at ?? null,
      allocated_cards: allocations.reduce((sum, item) => sum + item.devices.length, 0),
      storage_tier: row.storage_tier ?? null,
      allocation: allocations,
      ...estimate(samples.get(durationKey(shape)) ?? [], context.now, row.running_at ?? row.reserved_at),
      can_move_up: row.phase === "QUEUED" && row.is_test !== 1 && kind !== "worker_probe"
        && kind !== "test_worker_deploy" && kind !== "test_worker_cleanup" && (row.queue_pos ?? 0) > 0,
      cancel_supported: Boolean(row.phase) && canCancel(context, provider, repo), run_url: runUrl(row),
    };
  }));
}

export async function overview(context: Context) {
  const results = await context.env.DB.batch([
    context.env.DB.prepare("SELECT * FROM workers"),
    context.env.DB.prepare("SELECT COALESCE(MAX(revision),0) AS revision FROM pools_configs"),
  ]);
  const latest = Number((results[1].results?.[0] as {revision: number} | undefined)?.revision ?? 0);
  const health = (results[0].results ?? []) as unknown as WorkerRow[];
  const workers = ZONES.map(zone => workerStatus(context.now, zone, latest, health.find(row => row.worker_id === zone)));
  return {
    workers, page_refresh_sec: 30 as const,
    active_count: workers.reduce((count, worker) => count + worker.active_count, 0),
    queued_count: workers.reduce((count, worker) => count + worker.queued_count, 0),
  };
}
export async function models(context: Context) {
  const {results} = await context.env.DB.prepare(`
    SELECT logical_model,provider,repo,count(*) AS active_count FROM tasks_active GROUP BY logical_model,provider,repo
    UNION ALL SELECT DISTINCT logical_model,provider,repo,0 FROM workflow_runs
  `).all<{logical_model: string; provider: Provider; repo: string; active_count: number}>();
  const visible = (provider: string, repo: string) => repoVisible(context, provider, repo);
  const tabs = new Map<string, ModelTab>(modelMap.models.map(model => [model.slug, {
    slug: model.slug, display_name: model.display_name,
    default: model.slug === modelMap.default_model, active_count: 0,
    repos: model.repos.filter(repo => visible(repo.provider, repo.repo)).map(repo => ({provider: repo.provider as Provider, repo: repo.repo,
      repo_scope: repo.repo_scope as ModelRepo["repo_scope"],
      cancel_supported: canCancel(context, repo.provider as Provider, repo.repo)})),
  }]));
  for (const row of results) {
    const {logical_model: slug, provider, repo, active_count} = row;
    if (!visible(provider, repo)) continue;
    if (!tabs.has(slug)) tabs.set(slug, {slug, display_name: slug, default: false, active_count: 0, repos: []});
    const tab = tabs.get(slug)!;
    tab.active_count += active_count;
    if (!tab.repos.some(item => item.provider === provider && item.repo === repo)) {
      tab.repos.push({provider, repo, cancel_supported: canCancel(context, provider, repo)});
    }
  }
  if (context.principal && context.env.GITHUB_APP_ID) {
    const repos = [...tabs.values()].flatMap(tab => tab.repos).filter(repo => repo.provider === "github");
    await Promise.allSettled(repos.slice(0, 25).map(row => installation(context.env, row.repo, context.now)));
    for (const row of repos) row.cancel_supported = canCancel(context, row.provider, row.repo);
  }
  return {default_model: modelMap.default_model, models: [...tabs.values()].filter(tab => tab.repos.length > 0)};
}

type WorkflowRunRecord = {
  provider: Provider; repo: string; run_id: string; attempt: number; is_test: number; reporter_ids_json?: string;
  logical_model: string; submitted_at: number | null; workflow_name: string | null;
  run_number: number | null; display_title: string | null; workflow_file: string | null;
  pr_number: number | null; pr_author: string | null; trigger_actor: string | null;
  event_type: string | null; is_active: number; has_in_flight: number;
  has_waiting_resource_case: number; active_case_count: number; total_case_count: number;
  queue_order_rank: number | null; first_started_at: number | null; finished_at: number | null;
  result_state: "QUEUED" | "PASS" | "FAIL"; pools_json: string; max_cards: number;
  card_seconds_finished: number; has_unmeasured_allocated: number;
};

function workflowIdentity(row: {provider: Provider; repo: string; run_id: string; attempt: number; is_test?: number | boolean}) {
  return JSON.stringify([row.provider, row.repo, row.run_id, row.attempt, row.is_test ? 1 : 0]);
}

function workflowScope(provider: Provider, repo: string): ModelRepo["repo_scope"] {
  for (const model of modelMap.models) {
    const found = model.repos.find(entry => entry.provider === provider && entry.repo.toLowerCase() === repo.toLowerCase());
    if (found?.repo_scope) return found.repo_scope as ModelRepo["repo_scope"];
  }
  return undefined;
}

function resolveWorkflowResult(run: WorkflowRunRecord, cases: TaskSummary[]): WorkflowResult {
  if (run.is_active === 0) return run.result_state;
  const hasNonQueuedCase = cases.some(item => item.phase !== "QUEUED");
  if (run.has_in_flight === 1 || run.total_case_count > run.active_case_count || hasNonQueuedCase) {
    return "RUNNING";
  }
  return "QUEUED";
}

function buildWorkflowRow(
  run: WorkflowRunRecord,
  cases: TaskSummary[],
  sequence: number,
  now: number,
  reliableMap: Map<string, boolean>,
): WorkflowRow {
  const history = run.is_active === 0;
  const inFlight = run.has_in_flight === 1;
  const allocated = cases.filter(item => item.allocated_cards > 0);
  const measured = allocated.filter(item =>
    item.duration_sec != null ||
    (item.started_at != null && (item.finished_at != null || (item.phase != null && item.phase !== "QUEUED")) && reliableMap.get(item.task_uid)),
  );
  const cardSeconds = measured.reduce((sum, item) => {
    const sec = item.duration_sec ?? Math.max(0, (item.finished_at ?? now) - (item.started_at ?? now));
    return sum + item.allocated_cards * Math.max(0, sec);
  }, 0);
  const pools = [...new Set(cases.map(item => item.target_pool).filter(Boolean))];
  const fallbackPools = (JSON.parse(run.pools_json || "[]") as string[]).filter(Boolean);
  const maxCards = cases.length
    ? Math.max(0, ...cases.map(item => item.allocated_cards || item.req_nodes * item.req_devices))
    : run.max_cards;
  const starts = cases.map(item => item.started_at).filter((v): v is number => v != null);
  const reporterIds = (JSON.parse(run.reporter_ids_json || "[]") as string[]).filter(Boolean);
  return {
    provider: run.provider, repo: run.repo, run_id: run.run_id, attempt: run.attempt,
    is_test: run.is_test === 1,
    reporter_ids: reporterIds,
    sequence,
    submitted_at: run.submitted_at,
    run_number: run.run_number ?? null,
    display_title: run.display_title ?? null,
    repo_scope: workflowScope(run.provider, run.repo),
    logical_model: run.logical_model,
    workflow_name: run.workflow_name ?? run.workflow_file?.split("/").at(-1)?.replace(/\.ya?ml$/, "") ?? null,
    workflow_file: run.workflow_file,
    pools: pools.length ? pools : fallbackPools,
    max_cards: maxCards,
    result: resolveWorkflowResult(run, cases),
    trigger_actor: run.trigger_actor,
    event_type: run.event_type,
    pr_number: run.pr_number,
    pr_author: run.pr_author,
    started_at: starts.length ? Math.min(...starts) : run.first_started_at,
    finished_at: history ? run.finished_at : null,
    card_hours: measured.length && cardSeconds > 0 ? Number((cardSeconds / 3600).toFixed(2)) : null,
    card_hours_as_of_now: !history && inFlight && measured.length > 0 && cardSeconds > 0,
    card_hours_partial: measured.length > 0 && measured.length < allocated.length,
    cancel_supported: !history && cases.some(item => item.cancel_supported),
    can_move_up: !history && run.is_test !== 1 && sequence >= 2,
    cases,
  };
}

function parseWorkflowCursor(cursor: string | null) {
  if (!cursor) return null;
  try {
    const decoded = JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(cursor.replaceAll("-", "+").replaceAll("_", "/")), c => c.charCodeAt(0))));
    if (!Array.isArray(decoded) || (decoded.length !== 5 && decoded.length !== 6)) throw new Error();
    const [finished, provider, repo, runId, attempt, rawIsTest = 0] = decoded as [number, string, string, string, number, number?];
    const isTest = rawIsTest ? 1 : 0;
    if (!Number.isSafeInteger(finished) || typeof provider !== "string" || typeof repo !== "string" ||
      typeof runId !== "string" || !Number.isSafeInteger(attempt)) throw new Error();
    return {finished, provider, repo, runId, attempt, isTest};
  } catch {
    throw new HttpError(400, "INVALID_CURSOR");
  }
}

export async function workflows(context: Context): Promise<WorkflowList> {
  const legacyLimit = context.url.searchParams.get("limit");
  const requestedHistory = context.url.searchParams.get("history_limit");
  const historyLimit = Number(requestedHistory ?? legacyLimit ?? 0);
  if (!Number.isSafeInteger(historyLimit) || historyLimit < 0 || historyLimit > 50) throw new HttpError(400, "INVALID_LIMIT");
  const model = context.url.searchParams.get("model");
  const repo = context.url.searchParams.get("repo");
  const platform = context.url.searchParams.get("platform");
  const pool = context.url.searchParams.get("pool");
  const status = context.url.searchParams.get("status");
  if (model && !/^[A-Za-z0-9_.-]{1,128}$/.test(model)) throw new HttpError(400, "INVALID_MODEL");
  if (repo && !REPO.test(repo)) throw new HttpError(400, "INVALID_REPO");
  if (platform && platform !== "github" && platform !== "gitcode") throw new HttpError(400, "INVALID_PLATFORM");
  if (pool && !POOL.test(pool)) throw new HttpError(400, "INVALID_POOL");
  if (status && !["active", "history"].includes(status)) throw new HttpError(400, "INVALID_STATUS");
  const cursor = parseWorkflowCursor(context.url.searchParams.get("cursor"));
  const {DB: db} = context.env;
  const showActive = !status || status === "active";
  const showHistory = (!status || status === "history") && historyLimit > 0;

  // Backfill only active tasks missing from workflow_runs (e.g. direct SQL test
  // inserts). Never scan task_index on this path.
  const missingActive = await db.prepare(`
    SELECT DISTINCT a.provider,a.repo,a.run_id,a.attempt,a.is_test FROM tasks_active a
    WHERE NOT EXISTS (
      SELECT 1 FROM workflow_runs w
      WHERE w.provider=a.provider AND w.repo=a.repo AND w.run_id=a.run_id AND w.attempt=a.attempt AND w.is_test=a.is_test
    )
  `).all<IngestWorkflowIdentity>();
  if (missingActive.results.length) {
    await db.batch(refreshWorkflowRuns(db, missingActive.results, context.now));
  }

  const filterClauses: string[] = [];
  const filterParams: unknown[] = [];
  if (model) { filterClauses.push("logical_model=?"); filterParams.push(model); }
  if (repo) { filterClauses.push("repo=?"); filterParams.push(repo); }
  if (platform) { filterClauses.push("provider=?"); filterParams.push(platform); }
  if (pool) { filterClauses.push("EXISTS (SELECT 1 FROM json_each(pools_json) WHERE value=?)"); filterParams.push(pool); }
  if (!context.principal) {
    // The runs of a repository marked authenticated stay with signed-in readers.
    for (const repo of modelMap.models.flatMap(model => model.repos).filter(repo => (repo as ModelRepo).visibility === "authenticated")) {
      filterClauses.push("NOT (provider=? AND repo=?)"); filterParams.push(repo.provider, repo.repo);
    }
  }
  const filterSql = filterClauses.length ? " AND " + filterClauses.join(" AND ") : "";

  const metaStatements: SqlStatement[] = [
    db.prepare(`SELECT MAX(
      COALESCE((SELECT queue_version FROM workflow_queue_meta WHERE id=1), 0),
      COALESCE((SELECT MAX(queue_ver) FROM queue_orders), 0)
    ) AS version`),
    db.prepare("SELECT meta_value FROM system_meta WHERE meta_key='capacity_purged_before_ts'"),
  ];
  if (showActive) {
    metaStatements.push(db.prepare(`
      SELECT * FROM workflow_runs WHERE is_active=1
      ORDER BY has_in_flight DESC,
        CASE WHEN is_test=0 AND queue_order_rank IS NOT NULL THEN 0 ELSE 1 END,
        queue_order_rank ASC,
        COALESCE(submitted_at, 9223372036854775807) ASC,
        provider ASC, repo ASC, run_id ASC, attempt ASC, is_test ASC
    `));
  }
  const cursorSql = cursor
    ? ` AND (COALESCE(finished_at,0)<? OR (COALESCE(finished_at,0)=? AND (
        provider>? OR (provider=? AND (repo>? OR (repo=? AND (run_id>? OR (run_id=? AND (attempt>? OR (attempt=? AND is_test>?)))))))
      )))`
    : "";
  const cursorParams = cursor
    ? [cursor.finished, cursor.finished, cursor.provider, cursor.provider, cursor.repo, cursor.repo, cursor.runId, cursor.runId, cursor.attempt, cursor.attempt, cursor.isTest]
    : [];
  if (showHistory) {
    metaStatements.push(
      db.prepare(`
        SELECT * FROM workflow_runs WHERE is_active=0${filterSql}${cursorSql}
        ORDER BY finished_at DESC, provider ASC, repo ASC, run_id ASC, attempt ASC, is_test ASC
        LIMIT ?
      `).bind(...filterParams, ...cursorParams, historyLimit + 1),
      db.prepare(`SELECT COUNT(*) AS count FROM workflow_runs WHERE is_active=0${filterSql}`).bind(...filterParams),
    );
  }
  const metaResults = await db.batch(metaStatements);
  let idx = 0;
  const queueVersion = Number((metaResults[idx++].results?.[0] as {version?: number} | undefined)?.version ?? 0);
  const purged = Boolean((metaResults[idx++].results?.[0] as {meta_value?: string} | undefined)?.meta_value);
  const allActiveRuns = showActive ? ((metaResults[idx++].results ?? []) as unknown as WorkflowRunRecord[]) : [];
  const rawHistoryRuns = showHistory ? ((metaResults[idx++].results ?? []) as unknown as WorkflowRunRecord[]) : [];
  const historyTotal = showHistory ? Number((metaResults[idx++].results?.[0] as {count?: number} | undefined)?.count ?? 0) : 0;

  // Assign global waiting sequence before filtering so filters never renumber.
  let waitingSeq = 0;
  const activeWithSeq = allActiveRuns.map(run => {
    const seq = run.is_test === 1 || run.has_in_flight === 1 || run.has_waiting_resource_case === 0 ? 0 : ++waitingSeq;
    return {run, sequence: seq};
  }).filter(({run}) => {
    const pools = JSON.parse(run.pools_json || "[]") as string[];
    return repoVisible(context, run.provider, run.repo) &&
      (!model || run.logical_model === model) && (!repo || run.repo === repo) &&
      (!platform || run.provider === platform) && (!pool || pools.includes(pool));
  });

  const hasMore = showHistory && rawHistoryRuns.length > historyLimit;
  const pageHistoryRuns = showHistory ? rawHistoryRuns.slice(0, historyLimit) : [];

  // Load case rows only for the visible workflows on this response.
  const activeRunIdentities = activeWithSeq.map(({run}) => ({provider: run.provider, repo: run.repo, run_id: run.run_id, attempt: run.attempt, is_test: run.is_test}));
  const mixedActiveIdentities = activeWithSeq
    .filter(({run}) => run.total_case_count > run.active_case_count)
    .map(({run}) => ({provider: run.provider, repo: run.repo, run_id: run.run_id, attempt: run.attempt, is_test: run.is_test}));
  const historyRunIdentities = pageHistoryRuns.map(run => ({provider: run.provider, repo: run.repo, run_id: run.run_id, attempt: run.attempt, is_test: run.is_test}));

  const detailStatements: SqlStatement[] = [];
  const activeCasesIdx = activeRunIdentities.length ? detailStatements.push(db.prepare(`
    SELECT a.*, (SELECT queue_pos FROM queue_orders q WHERE q.task_uid=a.task_uid
      AND q.worker_id=a.worker_id AND q.pool_name=a.target_pool AND q.kind=a.kind) AS queue_pos
    FROM tasks_active a JOIN json_each(?) k
      ON a.provider=json_extract(k.value,'$.provider') AND a.repo=json_extract(k.value,'$.repo')
      AND a.run_id=json_extract(k.value,'$.run_id') AND a.attempt=json_extract(k.value,'$.attempt')
      AND a.is_test=json_extract(k.value,'$.is_test')
    ORDER BY a.queued_at,a.task_uid
  `).bind(JSON.stringify(activeRunIdentities))) - 1 : -1;

  const indexTargets = [...mixedActiveIdentities, ...historyRunIdentities];
  const indexCasesIdx = indexTargets.length ? detailStatements.push(db.prepare(`
    SELECT i.* FROM task_index i JOIN json_each(?) k
      ON i.provider=json_extract(k.value,'$.provider') AND i.repo=json_extract(k.value,'$.repo')
      AND i.run_id=json_extract(k.value,'$.run_id') AND i.attempt=json_extract(k.value,'$.attempt')
      AND i.is_test=json_extract(k.value,'$.is_test')
    ORDER BY i.finished_at DESC, i.task_uid
  `).bind(JSON.stringify(indexTargets))) - 1 : -1;

  const historyRanksIdx = historyRunIdentities.length ? detailStatements.push(db.prepare(`
    SELECT r.provider,r.repo,r.run_id,r.attempt,r.is_test,
      1 + (SELECT COUNT(*) FROM workflow_runs w WHERE w.is_active=0 AND (
        COALESCE(w.finished_at,0)>COALESCE(r.finished_at,0) OR (
          COALESCE(w.finished_at,0)=COALESCE(r.finished_at,0) AND (
            w.provider<r.provider OR (w.provider=r.provider AND (
              w.repo<r.repo OR (w.repo=r.repo AND (
                w.run_id<r.run_id OR (w.run_id=r.run_id AND (w.attempt<r.attempt OR (w.attempt=r.attempt AND w.is_test<r.is_test)))
              ))
            ))
          )
        )
      )) AS rank
    FROM workflow_runs r JOIN json_each(?) k
      ON r.provider=json_extract(k.value,'$.provider') AND r.repo=json_extract(k.value,'$.repo')
      AND r.run_id=json_extract(k.value,'$.run_id') AND r.attempt=json_extract(k.value,'$.attempt')
      AND r.is_test=json_extract(k.value,'$.is_test')
  `).bind(JSON.stringify(historyRunIdentities))) - 1 : -1;

  const detailResults = detailStatements.length ? await db.batch(detailStatements) : [];
  const rawActiveCases = activeCasesIdx >= 0 ? ((detailResults[activeCasesIdx].results ?? []) as unknown as TaskRow[]) : [];
  const rawIndexCases = indexCasesIdx >= 0 ? ((detailResults[indexCasesIdx].results ?? []) as unknown as TaskRow[]) : [];
  const rawRanks = historyRanksIdx >= 0
    ? ((detailResults[historyRanksIdx].results ?? []) as unknown as Array<WorkflowRunRecord & {rank: number}>)
    : [];

  const allRawCases = [...rawActiveCases, ...rawIndexCases];
  const reliableMap = new Map(allRawCases.map(row => [row.task_uid, row.timing_reliable === 1]));
  const allSummaries = allRawCases.length ? await summaries(context, allRawCases) : [];
  const casesByWorkflow = new Map<string, TaskSummary[]>();
  for (const item of allSummaries) {
    const key = workflowIdentity(item);
    (casesByWorkflow.get(key) ?? (casesByWorkflow.set(key, []), casesByWorkflow.get(key)!)).push(item);
  }
  const rankByWorkflow = new Map(rawRanks.map(row => [workflowIdentity(row), -Number(row.rank)]));

  const activeRows = activeWithSeq.map(({run, sequence}) =>
    buildWorkflowRow(run, casesByWorkflow.get(workflowIdentity(run)) ?? [], sequence, context.now, reliableMap));
  const historyRows = pageHistoryRuns.map(run =>
    buildWorkflowRow(run, casesByWorkflow.get(workflowIdentity(run)) ?? [], rankByWorkflow.get(workflowIdentity(run)) ?? -1, context.now, reliableMap));

  const last = historyRows.at(-1);
  const next_cursor = hasMore && last ? base64url(new TextEncoder().encode(JSON.stringify([
    last.finished_at ?? 0, last.provider, last.repo, last.run_id, last.attempt, last.is_test ? 1 : 0,
  ]))) : null;

  return {
    queue_version: queueVersion,
    active: showActive ? activeRows : [],
    history: showHistory ? historyRows : [],
    history_total: showHistory ? historyTotal : 0,
    next_cursor,
    has_more: hasMore,
    truncated_by_capacity: purged,
    purged_notice: purged ? "更早的记录已因容量清理" : null,
  };
}

export async function taskDetail(context: Context): Promise<TaskDetail> {
  const {DB: db} = context.env;
  const uid = context.params.taskUid;
  let row = await db.prepare(ACTIVE_SELECT + " WHERE a.task_uid=?").bind(uid).first<TaskRow>();
  if (!row) {
    row = await db.prepare("SELECT * FROM task_index WHERE task_uid=?").bind(uid).first<TaskRow>();
    if (!row) throw new HttpError(404, "TASK_NOT_FOUND");
    let detail;
    if (row.storage_tier === "hot") {
      const hot = await db.prepare("SELECT detail_json FROM task_details_hot WHERE task_uid=?").bind(uid).first<string>("detail_json");
      detail = hot ? JSON.parse(hot) : {};
    } else {
      const blob = await db.prepare("SELECT gzip_blob FROM task_details_cold WHERE chunk_id=?")
        .bind(row.cold_chunk_id).first<ArrayBuffer | ArrayBufferView | number[]>("gzip_blob");
      if (!blob) throw new HttpError(503, "TASK_DETAIL_UNAVAILABLE");
      detail = JSON.parse(await gunzip(blobBuffer(blob)))[uid];
      if (!detail) throw new HttpError(503, "TASK_DETAIL_UNAVAILABLE");
    }
    for (const field of ["queued_at","reserved_at","staging_at","running_at","cleaning_at"] as const) {
      if (typeof detail[field] === "number") row[field] = detail[field];
    }
  }
  if (!repoVisible(context, row.provider, row.repo)) throw new HttpError(404, "TASK_NOT_FOUND");
  const [summary] = await summaries(context, [row]);
  return {...summary, reserved_at: row.reserved_at ?? null, staging_at: row.staging_at ?? null,
    running_at: row.running_at ?? null, cleaning_at: row.cleaning_at ?? null, duration_sec: row.duration_sec ?? null,
    exit_code: row.exit_code ?? null, timing_reliable: row.timing_reliable === 1,
    cleanup_verified: row.cleanup_verified == null ? null : row.cleanup_verified === 1};
}

const UNOBSERVED_COALESCE_MAX_GAP_SEC = 300;
const CLI_TASK_COALESCE_MAX_GAP_SEC = 1800;
const CLI_CONTAINER_RE = /^la-[A-Za-z0-9_-]{1,128}-n\d+$/;

function singleCliContainer(occupants?: OccupancyOccupant[]): OccupancyOccupant | null {
  return occupants?.length === 1 && occupants[0].container_name && CLI_CONTAINER_RE.test(occupants[0].container_name)
    ? occupants[0]
    : null;
}

function sameSingleCliTask(left?: OccupancyOccupant[], right?: OccupancyOccupant[]): boolean {
  const prevCli = singleCliContainer(left);
  const nextCli = singleCliContainer(right);
  return Boolean(
    prevCli && nextCli
    && prevCli.container_name === nextCli.container_name
    && (prevCli.username === nextCli.username || prevCli.username == null || nextCli.username == null),
  );
}

function sameOccupantOwners(left?: OccupancyOccupant[], right?: OccupancyOccupant[]): boolean {
  if (!left?.length || !right?.length || left.length !== right.length) return false;
  const rightKeys = new Set(right.map(occupantOwnerKey));
  return left.every(entry => rightKeys.has(occupantOwnerKey(entry)));
}

function mergeOccupants(left: OccupancyOccupant[], right: OccupancyOccupant[]): OccupancyOccupant[] {
  if (sameSingleCliTask(left, right)) {
    const username = left[0].username ?? right[0].username ?? null;
    return normalizeOccupants([{...left[0], username}, {...right[0], username}]);
  }
  return normalizeOccupants([...left, ...right]);
}

function shouldCoalesceOccupancy(prev: OccupancyBlock, next: OccupancyBlock): boolean {
  const isSingleCli = sameSingleCliTask(prev.occupants, next.occupants);
  if (!isSingleCli && !sameOccupantOwners(prev.occupants, next.occupants)) return false;
  const closedIdle = prev.close_reason === "idle" && prev.ended_at != null;
  const closedUnobserved = prev.close_reason === "unobserved" && prev.ended_at == null;
  if (!closedIdle && !closedUnobserved) return false;
  const gap = next.started_at - (prev.ended_at ?? prev.last_busy_at);
  if (next.started_at < prev.last_busy_at || gap < 0) return false;
  if (closedIdle && gap === 0) return true;
  if (isSingleCli) return gap <= CLI_TASK_COALESCE_MAX_GAP_SEC;
  return closedUnobserved && gap <= UNOBSERVED_COALESCE_MAX_GAP_SEC;
}

type CliTimelineRow = {
  task_id: string; task_name: string; user_id: string; gitea_repo: string; pool: string;
  status: CliTaskStatus; nnodes: number; ngpus_per_node: number; timeout_minute: number;
  requested_timeout_minute?: number | null;
  allocated_nodes_json: string; created_at: number;
  started_at: number | null; finished_at: number | null;
};
type CliLease = CliTimelineRow & {allocated_hosts: string[]};

function cliCandidateOptions(
  pool: Pool,
  physical: RawAllocation[],
  nnodes: number,
  ngpus: number,
): number[][] {
  if (nnodes < 1 || ngpus < 1 || !physical.length) return [];
  const eligibleHosts = new Set(
    pool.nodes
      .filter(node => resolveNodeSchedulingMode(pool, node) === "lite-actions"
        && (!Array.isArray(node.capabilities) || node.capabilities.includes("cli")))
      .map(node => node.host_id),
  );
  const byHost = new Map<string, number[]>();
  const indexByKey = new Map<string, number>();
  for (let idx = 0; idx < physical.length; idx += 1) {
    const {host_id, devices} = physical[idx];
    if (!eligibleHosts.has(host_id)) continue;
    indexByKey.set(JSON.stringify([host_id, devices]), idx);
    if (devices.length === ngpus) (byHost.get(host_id) ?? (byHost.set(host_id, []), byHost.get(host_id)!)).push(idx);
  }
  if (nnodes === 1) {
    const single = [...byHost.values()].flat().slice(0, 64).map(idx => [idx]);
    if (single.length) return single;
    // Fallback to whole-node multi-group aggregation matching ci_core/scheduler.py.
    const whole: number[][] = [];
    for (const hostId of eligibleHosts) {
      const idxs = physical.flatMap((alloc, idx) => alloc.host_id === hostId ? [idx] : []);
      if (idxs.length >= 2 && new Set(idxs.flatMap(idx => physical[idx].devices)).size === ngpus) {
        whole.push(idxs);
      }
    }
    return whole.slice(0, 64);
  }
  const verified = pool.verified_multinode_allocations ?? [];
  if (verified.length) {
    return verified
      .filter(alloc => alloc.length === nnodes && alloc.every(entry => entry.devices.length === ngpus))
      .map(alloc => alloc.map(entry => indexByKey.get(JSON.stringify([entry.host_id, entry.devices.slice().sort((a, b) => a - b)]))))
      .filter((idxs): idxs is number[] => idxs.every((idx): idx is number => idx !== undefined))
      .slice(0, 64);
  }
  const hosts = [...byHost.values()];
  const out: number[][] = [];
  const walk = (start: number, picked: number[]) => {
    if (out.length >= 32) return;
    if (picked.length === nnodes) { out.push([...picked]); return; }
    for (let i = start; i <= hosts.length - (nnodes - picked.length); i += 1) {
      for (const idx of hosts[i]) {
        picked.push(idx);
        walk(i + 1, picked);
        picked.pop();
        if (out.length >= 32) return;
      }
    }
  };
  if (hosts.length >= nnodes) walk(0, []);
  return out;
}

function mergeOrderedStreams(
  trainStream: Array<{at: number; task: QueueTask}>,
  cliStream: Array<{at: number; task: QueueTask}>,
): QueueTask[] {
  // Mirror ordered_queued() in-place slot replacement when move_up reorders within a stream.
  const trainSlots = trainStream.map(entry => entry.at).sort((a, b) => a - b);
  const cliSlots = cliStream.map(entry => entry.at).sort((a, b) => a - b);
  const merged: QueueTask[] = [];
  let ti = 0;
  let ci = 0;
  while (ti < trainStream.length && ci < cliStream.length) {
    merged.push(trainSlots[ti] <= cliSlots[ci] ? trainStream[ti++].task : cliStream[ci++].task);
  }
  while (ti < trainStream.length) merged.push(trainStream[ti++].task);
  while (ci < cliStream.length) merged.push(cliStream[ci++].task);
  return merged;
}

function collectQueuedCliStream(
  zone: WorkerId,
  poolName: string,
  pool: Pool,
  physical: RawAllocation[],
  queuedCliRows: CliTimelineRow[],
  cliTimelineMap: Map<string, TimelineCliTask>,
  now: number,
): Array<{at: number; task: QueueTask}> {
  if (pool.observe_only) return [];
  const limitMin = resolveEffectiveTimeoutLimitMin(pool.qrun_policy, now);
  const stream: Array<{at: number; task: QueueTask}> = [];
  for (const cli of queuedCliRows) {
    if (cli.pool !== poolName) continue;
    const effectiveMin = Math.max(1, Math.min(cli.requested_timeout_minute ?? cli.timeout_minute, limitMin));
    stream.push({
      at: cli.created_at,
      task: {
        task_uid: `cli:${cli.task_id}`,
        estimated_sec: effectiveMin * 60,
        backfill_sec: effectiveMin * 60,
        options: cliCandidateOptions(pool, physical, cli.nnodes, cli.ngpus_per_node),
      },
    });
    if (!cliTimelineMap.has(cli.task_id)) {
      cliTimelineMap.set(cli.task_id, {
        task_id: cli.task_id, task_name: cli.task_name, user_id: cli.user_id, gitea_repo: cli.gitea_repo,
        worker_id: zone, pool: cli.pool, status: cli.status, nnodes: cli.nnodes, ngpus_per_node: cli.ngpus_per_node,
        timeout_minute: effectiveMin, started_at: null, finished_at: null, allocation: [],
      });
    }
  }
  return stream;
}

function parseAllocatedHosts(raw: string | null | undefined): string[] {
  if (!raw || raw === "[]") return [];
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed)
      ? parsed.filter((item): item is string => typeof item === "string" && item.length > 0)
      : [];
  } catch {
    return [];
  }
}

function cliMatchesOccupants(taskId: string, occupants?: OccupancyOccupant[]): boolean {
  if (!occupants?.length) return false;
  const prefix = `la-${taskId}-n`;
  return occupants.some(occ => {
    const name = occ.container_name;
    return Boolean(name && name.startsWith(prefix) && /^\d+$/.test(name.slice(prefix.length)));
  });
}

function resolveCliGroupIndexes(
  cli: CliLease,
  groups: {devices: number[]}[],
  evidenceMatches: number[],
  claimedGroups: Set<number>,
  isActive: boolean,
): number[] {
  if (!groups.length) return [];
  if (groups.length === 1) return [0];
  const totalCards = groups.reduce((sum, group) => sum + group.devices.length, 0);
  if (cli.ngpus_per_node >= totalCards) return groups.map((_, index) => index);
  if (evidenceMatches.length) return evidenceMatches;
  const candidate = isActive
    ? groups.findIndex((group, index) => !claimedGroups.has(index) && group.devices.length >= cli.ngpus_per_node)
    : -1;
  if (candidate >= 0) return [candidate];
  const fallback = groups.findIndex(group => group.devices.length >= cli.ngpus_per_node);
  return [fallback >= 0 ? fallback : 0];
}

export async function timeline(context: Context): Promise<Timeline> {
  const {DB: db} = context.env;
  const requestedHistoryHours = context.url.searchParams.get("history_hours");
  const historyHours = Number(requestedHistoryHours ?? 0);
  if (!Number.isSafeInteger(historyHours) || historyHours < 0 || historyHours > 72) {
    throw new HttpError(400, "INVALID_HISTORY_HOURS");
  }
  const statements = [
    db.prepare("SELECT * FROM workers"),
    db.prepare(`SELECT revision,config_json FROM pools_configs WHERE revision IN
      (SELECT MAX(revision) FROM pools_configs UNION SELECT MIN(revision) FROM pools_configs UNION SELECT applied_rev FROM workers)
      ORDER BY revision`),
    db.prepare(ACTIVE_SELECT + " ORDER BY a.task_uid"),
    db.prepare("SELECT * FROM device_group_states"),
    db.prepare("SELECT * FROM queue_orders ORDER BY worker_id,pool_name,kind,queue_pos,task_uid"),
    db.prepare("SELECT worker_id,scope,pool_name,host_id,devices_json FROM cluster_drain_targets"),
    db.prepare(`SELECT task_id,task_name,user_id,gitea_repo,pool,status,nnodes,ngpus_per_node,timeout_minute,
        requested_timeout_minute,allocated_nodes_json,created_at,started_at,finished_at
      FROM cli_tasks
      WHERE status IN ('staging','running','cancelling') AND allocated_nodes_json != '[]'
      ORDER BY COALESCE(started_at,created_at) ASC, task_id ASC`),
    db.prepare(`SELECT task_id,task_name,user_id,gitea_repo,pool,status,nnodes,ngpus_per_node,timeout_minute,
        requested_timeout_minute,allocated_nodes_json,created_at,started_at,finished_at
      FROM cli_tasks
      WHERE status='queued'
      ORDER BY queue_priority ASC, created_at ASC, task_id ASC
      LIMIT 200`),
  ];
  if (historyHours > 0) {
    const since = context.now - historyHours * 3600;
    statements.push(db.prepare(`SELECT * FROM task_index
      WHERE finished_at >= ? AND finished_at <= ?
      AND started_at IS NOT NULL AND json_array_length(actual_allocation_json)>0
      ORDER BY finished_at DESC, task_uid DESC
      LIMIT 5000`).bind(since, context.now));
    statements.push(db.prepare(`SELECT worker_id,pool_name,host_id,devices_json,started_at,last_busy_at,ended_at,close_reason,occupants_json
      FROM (
      SELECT * FROM device_occupancy_intervals WHERE COALESCE(ended_at,last_busy_at)>=?
      UNION ALL
      SELECT * FROM device_occupancy_intervals WHERE close_reason IS NULL AND ended_at IS NULL AND last_busy_at<?
      ) AS visible_intervals WHERE started_at<=? ORDER BY started_at`).bind(since, since, context.now));
    statements.push(db.prepare(`SELECT task_id,task_name,user_id,gitea_repo,pool,status,nnodes,ngpus_per_node,timeout_minute,
        allocated_nodes_json,created_at,started_at,finished_at
      FROM cli_tasks
      WHERE status IN ('passed','failed','timed_out','cancelled')
        AND started_at IS NOT NULL AND finished_at IS NOT NULL
        AND finished_at >= ? AND finished_at <= ?
        AND allocated_nodes_json != '[]'
      ORDER BY finished_at DESC, task_id DESC
      LIMIT 2000`).bind(since, context.now));
  }
  const results = await db.batch(statements);
  const [health, versions, activeRows, observations, queueRows, drains, activeCliRows, queuedCliRows] = results.slice(0, 8).map(result => result.results ?? []) as unknown as
    [WorkerRow[], Revision[], TaskRow[], GroupRow[], QueueRow[], Array<{worker_id: WorkerId; scope: string; pool_name: string; host_id: string | null; devices_json: string | null}>, CliTimelineRow[], CliTimelineRow[]];
  // The tasks of a repository marked authenticated stay with signed-in readers.
  const visible = (rows: TaskRow[]) => rows.filter(task => repoVisible(context, task.provider, task.repo));
  const tasks = visible(activeRows);
  const historyTasks = historyHours > 0 ? visible((results[8]?.results ?? []) as unknown as TaskRow[]) : [];
  const occupancyRows = (results[9]?.results ?? []) as unknown as Array<OccupancyBlock & {
    worker_id: WorkerId; pool_name: string; host_id: string; devices_json: string; occupants_json?: string | null;
  }>;
  const historyCliRows = historyHours > 0 ? ((results[10]?.results ?? []) as unknown as CliTimelineRow[]) : [];
  const toCliLeases = (rows: CliTimelineRow[]): CliLease[] => rows
    .map(row => ({...row, allocated_hosts: parseAllocatedHosts(row.allocated_nodes_json)}))
    .filter(row => row.allocated_hosts.length > 0);
  const activeCliLeases = toCliLeases(activeCliRows);
  const historyCliLeases = toCliLeases(historyCliRows);
  const occupancy = new Map<string, OccupancyBlock[]>();
  for (const {worker_id, pool_name, host_id, devices_json, occupants_json, ...block} of occupancyRows) {
    const key = JSON.stringify([worker_id, pool_name, host_id, devices_json]);
    const blocks = occupancy.get(key) ?? [];
    const occupants = parseOccupants(occupants_json);
    const next: OccupancyBlock = {...block, ...(occupants.length ? {occupants} : {})};
    const prev = blocks.at(-1);
    if (prev && shouldCoalesceOccupancy(prev, next)) {
      prev.last_busy_at = Math.max(prev.last_busy_at, next.last_busy_at);
      prev.ended_at = next.ended_at;
      prev.close_reason = next.close_reason;
      prev.occupants = mergeOccupants(prev.occupants ?? [], next.occupants ?? []);
    } else {
      blocks.push(next);
    }
    occupancy.set(key, blocks);
  }
  const latest = versions.at(-1)?.revision ?? 0;
  const latestPools = JSON.parse(versions.at(-1)?.config_json ?? "{}") as Pools;
  const activeSamples = await estimates(db, tasks);
  const details = await summaries(context, tasks, activeSamples);
  const historyDetails = historyTasks.length ? await summaries(context, historyTasks) : [];
  const byUid = new Map(tasks.map((task, i) => [task.task_uid, {task, detail: details[i], allocation: allocation(task)}]));
  const activeLeases = [...byUid.values()].filter(lease => lease.allocation.length && lease.task.phase !== "QUEUED");
  const historyLeases = historyTasks.map(task => ({task, allocation: allocation(task)}));
  const probe = new Map(observations.map(row => [JSON.stringify([row.worker_id, row.pool_name, row.host_id, row.devices_json]), row]));
  const isPoolDraining = (zone: WorkerId, poolName: string) =>
    drains.some(row => row.worker_id === zone && row.scope === "pool" && row.pool_name === poolName);
  const isNodeDraining = (zone: WorkerId, poolName: string, host: string) =>
    isPoolDraining(zone, poolName) || drains.some(row => row.worker_id === zone && row.scope === "node" && row.pool_name === poolName && row.host_id === host);
  const isGroupDraining = (zone: WorkerId, poolName: string, host: string, ids: number[]) => {
    const key = JSON.stringify(ids);
    return isNodeDraining(zone, poolName, host) || drains.some(row =>
      row.worker_id === zone && row.scope === "device_group" && row.pool_name === poolName && row.host_id === host && row.devices_json === key);
  };
  const blocks = new Map<string, DeviceGroup[]>();
  const cliTimelineMap = new Map<string, TimelineCliTask>();
  const projections: Projection[] = [];

  const workers = await Promise.all(ZONES.map(async zone => {
    const worker = health.find(row => row.worker_id === zone);
    const revision = versions.find(row => row.revision === worker?.applied_rev) ?? versions[0];
    const workerPools = JSON.parse(revision?.config_json ?? "{}") as Pools;
    const status = workerStatus(context.now, zone, latest, worker);
    const entries = [
      ...Object.entries(workerPools).filter(([, pool]) => pool.owner === zone && !pool.observe_only),
      ...Object.entries(latestPools).filter(([, pool]) => pool.owner === zone && Boolean(pool.observe_only)),
    ].filter(([, pool]) => isPoolVisible(pool, context.principal));
    const poolTree: Timeline["workers"][number]["pools"] = [];
    for (const [pool_name, pool] of entries) {
      const rows: DeviceGroup[] = [];
      const states: ProjectionRow[] = [];
      const physical: RawAllocation[] = [];
      const nodes: Timeline["workers"][number]["pools"][number]["nodes"] = [];
      for (const node of pool.nodes) {
        const identity = await nodeIdentity(pepper(context), node.host_id, Boolean(context.principal));
        const device_groups: DeviceGroup[] = [];
        const nodeGroups = node.allocation_groups ?? [];
        const groupMeta = nodeGroups.map(group => {
          const ids = group.devices.slice().sort((a, b) => a - b);
          const matchesGroup = (lease: {task: TaskRow; allocation: RawAllocation[]}) =>
            lease.task.worker_id === zone && lease.task.target_pool === pool_name && overlaps(node.host_id, ids, lease.allocation);
          const groupKey = JSON.stringify([zone, pool_name, node.host_id, JSON.stringify(ids)]);
          const observation = probe.get(groupKey);
          const occBlocks = historyHours > 0 ? (occupancy.get(groupKey) ?? []) : [];
          return {
            group,
            ids,
            matchesGroup,
            activeForGroup: activeLeases.filter(matchesGroup),
            observation,
            occBlocks,
            liveOccupants: parseOccupants(observation?.occupants_json),
          };
        });
        const cliActiveByGroup = nodeGroups.map(() => [] as CliLease[]);
        const cliHistoryByGroup = nodeGroups.map(() => [] as CliLease[]);
        if (!pool.observe_only && nodeGroups.length) {
          const claimedGroups = new Set<number>(
            groupMeta.flatMap((meta, index) => (meta.activeForGroup.length > 0 ? [index] : [])),
          );
          const totalNodeCards = nodeGroups.reduce((sum, group) => sum + group.devices.length, 0);
          const evidenceForCli = (cli: CliLease, isActive: boolean) => groupMeta.flatMap((meta, index) => {
            const matchedLive = isActive && cliMatchesOccupants(cli.task_id, meta.liveOccupants);
            const matchedHistory = meta.occBlocks.some(block => cliMatchesOccupants(cli.task_id, block.occupants));
            return matchedLive || matchedHistory ? [index] : [];
          });
          // Two-pass assignment for active CLI tasks: place deterministic (single-group, full-node,
          // or evidence-backed) leases first so unattributed fallback leases never steal their groups.
          const nodeActiveCli = activeCliLeases.filter(cli => cli.pool === pool_name && cli.allocated_hosts.includes(node.host_id));
          const deferredActiveCli: CliLease[] = [];
          for (const cli of nodeActiveCli) {
            const evidence = evidenceForCli(cli, true);
            if (nodeGroups.length === 1 || cli.ngpus_per_node >= totalNodeCards || evidence.length > 0) {
              for (const index of resolveCliGroupIndexes(cli, nodeGroups, evidence, claimedGroups, true)) {
                cliActiveByGroup[index].push(cli);
                claimedGroups.add(index);
              }
            } else {
              deferredActiveCli.push(cli);
            }
          }
          for (const cli of deferredActiveCli) {
            for (const index of resolveCliGroupIndexes(cli, nodeGroups, [], claimedGroups, true)) {
              cliActiveByGroup[index].push(cli);
              claimedGroups.add(index);
            }
          }
          for (const cli of historyCliLeases) {
            if (cli.pool !== pool_name || !cli.allocated_hosts.includes(node.host_id)) continue;
            const indexes = resolveCliGroupIndexes(cli, nodeGroups, evidenceForCli(cli, false), claimedGroups, false);
            for (const index of indexes) cliHistoryByGroup[index].push(cli);
          }
        }
        for (let groupIdx = 0; groupIdx < groupMeta.length; groupIdx += 1) {
          const {group, ids, matchesGroup, activeForGroup, observation, occBlocks} = groupMeta[groupIdx];
          const activeCliForGroup = cliActiveByGroup[groupIdx];
          const historyCliForGroup = cliHistoryByGroup[groupIdx];
          const groupDraining = isGroupDraining(zone, pool_name, node.host_id, ids);
          const display = projectDevice(context.now, {
            worker, pool, node, group, observation,
            leased: activeForGroup.length > 0 || activeCliForGroup.length > 0,
            draining: groupDraining,
          });
          if (historyHours > 0) display.occupancy_blocks = occBlocks;
          let release_at = context.now;
          let uncertain = activeCliForGroup.length > 0;
          for (const {task, detail} of activeForGroup) {
            const start_at = task.running_at ?? task.reserved_at ?? task.started_at ?? context.now;
            const ending = detail.estimated_sec === null ? context.now : start_at + detail.estimated_sec;
            release_at = Math.max(release_at, ending);
            uncertain ||= detail.estimated_sec === null || ending <= context.now || task.phase === "CLEANING";
          }
          for (const cli of activeCliForGroup) {
            const ending = (cli.started_at ?? cli.created_at) + cli.timeout_minute * 60;
            if (ending > context.now) release_at = Math.max(release_at, ending);
          }
          for (const {task, allocation: allocatedNodes} of [...activeForGroup, ...historyLeases.filter(matchesGroup)]) {
            const start_at = task.running_at ?? task.reserved_at ?? task.started_at ?? context.now;
            const related = blocks.get(task.task_uid) ?? [];
            blocks.set(task.task_uid, related);
            display.solid_blocks.push({
              task_uid: task.task_uid, start_at, total_cards: allocatedNodes.reduce((count, node) => count + node.devices.length, 0),
              is_primary_row: related.length === 0, group_count: 0,
            });
            related.push(display);
          }
          for (const cli of [...activeCliForGroup, ...historyCliForGroup]) {
            const start_at = cli.started_at ?? cli.created_at;
            const uid = `cli:${cli.task_id}`;
            const related = blocks.get(uid) ?? [];
            blocks.set(uid, related);
            display.solid_blocks.push({
              task_uid: uid, start_at, total_cards: cli.nnodes * cli.ngpus_per_node,
              is_primary_row: related.length === 0, group_count: 0,
            });
            related.push(display);
            let entry = cliTimelineMap.get(cli.task_id);
            if (!entry) {
              entry = {
                task_id: cli.task_id,
                task_name: cli.task_name,
                user_id: cli.user_id,
                gitea_repo: cli.gitea_repo,
                worker_id: zone,
                pool: cli.pool,
                status: cli.status,
                nnodes: cli.nnodes,
                ngpus_per_node: cli.ngpus_per_node,
                timeout_minute: cli.timeout_minute,
                started_at: start_at,
                finished_at: cli.finished_at,
                allocation: [],
              };
              cliTimelineMap.set(cli.task_id, entry);
            }
            entry.allocation.push({...identity, devices: ids});
          }
          physical.push({host_id: node.host_id, devices: ids});
          states.push({...display, paused: display.paused || !pool.enabled || !group.verified, release_at, uncertain});
          rows.push(display);
          device_groups.push(display);
        }
        nodes.push({
          ...identity,
          draining: isNodeDraining(zone, pool_name, node.host_id),
          health: aggregateHealth(device_groups.map(item => item.health)),
          device_groups,
        });
      }
      for (let index = 0; index < states.length; index++) {
        const {host_id, devices} = physical[index];
        states[index].peers = physical.flatMap((other, i) => i !== index && overlaps(host_id, devices, [other]) ? [i] : []);
      }
      const trainStream: Array<{at: number; task: QueueTask}> = [];
      const smokeQueue: QueueTask[] = [];
      for (const queued of queueRows) {
        if (queued.worker_id !== zone || queued.pool_name !== pool_name) continue;
        const entry = byUid.get(queued.task_uid);
        if (!entry || entry.task.phase !== "QUEUED") continue;
        const candidates = JSON.parse(queued.candidate_group_idxs_json) as {rev: number; options: number[][]};
        if (candidates.rev !== (worker?.applied_rev ?? 0)) continue;
        const shapeSamples = activeSamples.get(durationKey(entry.detail)) ?? [];
        const qTask: QueueTask = {
          task_uid: queued.task_uid,
          estimated_sec: entry.detail.estimated_sec,
          backfill_sec: backfillEstimateSec(shapeSamples),
          options: candidates.options,
        };
        if (queued.kind === "npu_smoke") {
          smokeQueue.push(qTask);
        } else {
          trainStream.push({at: entry.task.queued_at ?? 0, task: qTask});
        }
      }
      const nonSmokeQueue = mergeOrderedStreams(
        trainStream,
        collectQueuedCliStream(zone, pool_name, pool, physical, queuedCliRows, cliTimelineMap, context.now),
      );
      const scheduleQueues = [nonSmokeQueue, smokeQueue].filter(q => q.length > 0);
      for (const {projection, groupIndexes} of projectSchedule(scheduleQueues, states, context.now)) {
        projections.push(projection);
        for (const index of groupIndexes) rows[index].dashed_blocks.push(projection);
      }
      poolTree.push({
        pool_name,
        type: pool.type,
        enabled: pool.enabled,
        paused: !pool.observe_only && pool.enabled === false || Boolean(pool.paused),
        draining: isPoolDraining(zone, pool_name),
        observe_only: Boolean(pool.observe_only),
        visibility: pool.visibility ?? "public",
        health: aggregateHealth(nodes.map(node => node.health)),
        nodes,
      });
    }
    return {...status, offline: offline(context.now, worker), pools: poolTree};
  }));
  for (const [uid, rows] of blocks) {
    for (const row of rows) {
      const block = row.solid_blocks.find(item => item.task_uid === uid);
      if (block) block.group_count = rows.length;
    }
  }
  const tasks_by_uid = Object.fromEntries([...details, ...historyDetails].map(task => [task.task_uid, task]));
  const queued_by_pool: Record<string, TaskSummary[]> = {};
  for (const task of details.filter(item => item.phase === "QUEUED")) {
    const key = `${task.worker_id}/${task.target_pool}`;
    (queued_by_pool[key] ??= []).push(task);
  }
  for (const tasksForPool of Object.values(queued_by_pool)) tasksForPool.sort((left, right) =>
    (left.queue_pos ?? Number.MAX_SAFE_INTEGER) - (right.queue_pos ?? Number.MAX_SAFE_INTEGER));
  return {workers, now: context.now, zero_card_tasks: details.filter(task => task.kind === "worker_probe"), projections,
    tasks_by_uid, queued_by_pool, cli_tasks: [...cliTimelineMap.values()],
    ...(context.url.searchParams.get("compact_history") === "1"
      ? {history_task_uids: historyDetails.map(task => task.task_uid)}
      : {history_tasks: historyDetails})};
}
