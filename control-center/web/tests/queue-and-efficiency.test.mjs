import assert from "node:assert/strict";
import { test } from "node:test";
import { runs, workflowKey } from "../src/formal-data.js";
import {
  cliCardHours,
  cliDurationMinutes,
  cliMaxCards,
  percentile,
  rankTimingTasks,
  summarizePoolTimings,
  summarizeStageTimings,
} from "../src/cli-tasks.js";
import { buildQueueEntries, matchesQueueFilters, sortQueueEntries } from "../src/queue-model.js";

const nowSec = Math.floor(Date.parse("2026-12-17T00:00:00Z") / 1000);
const nowMs = nowSec * 1000;

function makeCliTask(overrides = {}) {
  return {
    task_id: "20261217-072940-u001-aa11bb",
    version_id: "ver-001",
    user_id: "u001",
    task_name: "qwen3-eval",
    pool: "a5_share",
    worker: "blue",
    status: "queued",
    nnodes: 1,
    ngpus_per_node: 8,
    timeout_minute: 30,
    image_ref: "img:latest",
    image_digest: "sha256:abc",
    gitea_repo: "org/repo",
    git_ref: "refs/runs/1",
    git_commit: "1234567890abcdef1234567890abcdef12345678",
    allocated_nodes: [],
    exit_codes: {},
    result_dir: null,
    assets_group: "ag-1",
    stage_timings: { submit_ms: 4200 },
    queue_priority: 1,
    queue_pos: 1,
    can_move_up: false,
    cancel_requested: false,
    created_at: nowSec - 600,
    updated_at: nowSec - 600,
    started_at: null,
    finished_at: null,
    ...overrides,
  };
}

test("buildQueueEntries unifies Workflow# and CLI# sequences, exposes queued CLI task_id, and unifies maxCards", () => {
  const activeRun = {
    id: "run-1", number: 10, attempt: 1, platform: "GitHub", repo: "org/vllm", owner: "组织仓",
    model: "vllm-ascend", action: "Smoke", title: "PR check", actor: "alice", trigger: "PR",
    pr: 42, author: "alice", submitted: nowMs - 180_000, sequence: 1,
  };
  const historyRun = {
    id: "run-0", number: 9, attempt: 1, platform: "GitCode", repo: "org/titan", owner: "组织仓",
    model: "torchtitan-npu", action: "Gate", title: "Nightly", actor: "bob", trigger: "手动",
    submitted: nowMs - 3_600_000, startedAt: nowMs - 3_500_000, finishedAt: nowMs - 2_000_000,
    sequence: -1, result: "PASS", resultLabel: "成功", cardHours: 2.5,
    cases: [{ historyId: "h-1", status: "成功", worker: "Blue", pool: "a3_ci", cards: 16, allocatedCards: 16 }],
  };
  const activeCases = [{
    id: "c-1", run: workflowKey(activeRun), status: "排队中", worker: "Blue", pool: "a3_ci",
    cards: 8, allocatedCards: 0, position: 1, kind: "npu_smoke",
  }];
  const prevRuns = runs.splice(0, runs.length, activeRun);
  try {
    const cliRunning = makeCliTask({
      task_id: "20261217-070000-u001-run001",
      status: "running",
      nnodes: 2,
      ngpus_per_node: 8,
      queue_pos: null,
      started_at: nowSec - 900,
      allocated_nodes: ["10.0.0.1:22", "10.0.0.2:22"],
    });
    const cliQueued = makeCliTask({
      task_id: "20261217-072940-u002-que001",
      user_id: "u002",
      status: "queued",
      queue_pos: 1,
    });
    const cliFinished = makeCliTask({
      task_id: "20261217-060000-u003-fin001",
      status: "passed",
      queue_pos: null,
      started_at: nowSec - 3000,
      finished_at: nowSec - 1200,
    });

    const { active, history } = buildQueueEntries({
      cases: activeCases,
      nodes: [],
      workflowOrder: [workflowKey(activeRun)],
      history: [historyRun],
      cliTasks: [cliRunning, cliQueued, cliFinished],
      nowMs,
    });

    assert.deepEqual(active.map((e) => e.seqLabel), ["CLI#0", "CLI#1", "Workflow#1"]);
    assert.equal(active[0].maxCards, 16);
    assert.equal(active[0].cardHours, 4);
    assert.equal(active[1].identityPrimary, "20261217-072940-u002-que001");
    assert.equal(active[1].maxCards, 8);
    assert.equal(active[2].maxCards, 8);
    assert.deepEqual(history.map((e) => e.seqLabel), ["CLI#-1", "Workflow#-1"]);
    assert.equal(cliMaxCards(cliRunning), 16);
    assert.equal(cliDurationMinutes(cliFinished, nowMs), 30);
    assert.equal(cliCardHours(cliFinished, nowMs), 4);
  } finally {
    runs.splice(0, runs.length, ...prevRuns);
  }
});

test("matchesQueueFilters isolates cross-worker same-name pools and supports seq label & numeric filters", () => {
  const tasks = [
    makeCliTask({ task_id: "cli-a", worker: "blue", pool: "shared", status: "queued", queue_pos: 1, nnodes: 1, ngpus_per_node: 8 }),
    makeCliTask({ task_id: "cli-b", worker: "yellow", pool: "shared", status: "running", queue_pos: null, nnodes: 2, ngpus_per_node: 8, started_at: nowSec - 600 }),
    makeCliTask({ task_id: "cli-c", worker: null, pool: "shared", status: "queued", queue_pos: 2 }),
  ];
  const { active } = buildQueueEntries({ cliTasks: tasks, nowMs });

  assert.equal(active.filter((e) => matchesQueueFilters(e, { source: "CLI", status: "running" })).length, 1);
  assert.deepEqual(
    active.filter((e) => matchesQueueFilters(e, { pool: "Blue/shared" })).map((e) => e.taskId),
    ["cli-a", "cli-c"],
  );
  assert.equal(active.filter((e) => matchesQueueFilters(e, { keyword: "cli-b" })).length, 1);
  assert.equal(active.filter((e) => matchesQueueFilters(e, {}, { seq: ">=1" })).length, 2);
  assert.deepEqual(
    active.filter((e) => matchesQueueFilters(e, {}, { seq: "CLI#1" })).map((e) => e.taskId),
    ["cli-a"],
  );

  const desc = sortQueueEntries(active, { key: "seq", direction: "descending" });
  assert.deepEqual(desc.map((e) => e.taskId), ["cli-c", "cli-a", "cli-b"]);
});

test("stage timing stats match backend percentiles, guard passRate, handle 0ms, and sort focused stage", () => {
  assert.equal(percentile([5000, 10000, 20000], 0.5), 10000);
  assert.equal(percentile([5000, 10000, 20000], 0.95), 19000);

  const tasks = [
    makeCliTask({
      task_id: "t-zero", pool: "a3_ci", status: "passed",
      stage_timings: { submit_ms: 0, stage_a_ms: 10000, stage_b_ms: 10000, stage_c_ms: 5000 },
    }),
    makeCliTask({
      task_id: "t-slow", pool: "a5_share", status: "failed",
      stage_timings: { submit_ms: 18000, stage_a_ms: 35000, stage_b_ms: 90000, stage_c_ms: 12000 },
    }),
    makeCliTask({
      task_id: "t-mid", pool: "a5_share", status: "passed",
      stage_timings: { submit_ms: 6000, stage_a_ms: 25000, stage_b_ms: 45000, stage_c_ms: 10000 },
    }),
  ];

  const cards = summarizeStageTimings(tasks, {
    submit_ms: { label: "提交", sla_ms: 15000, count: 3, p50: 6000, p95: 16800, sla_pass: false },
    stage_c_ms: { label: "结果回传", sla_ms: 30000, count: 0, p50: null, p95: null, sla_pass: null },
  });
  assert.equal(cards[0].p95, 16800);
  assert.equal(cards[0].slaPass, false);
  assert.equal(cards[0].passRate, 67);
  assert.equal(cards[3].passRate, null);

  const pools = summarizePoolTimings(tasks);
  assert.deepEqual(pools.map((p) => [p.pool, p.slowCount, p.allPassRate]), [
    ["a3_ci", 0, 100],
    ["a5_share", 1, 50],
  ]);

  const slowOnly = rankTimingTasks(tasks, { onlySlow: true });
  assert.deepEqual(slowOnly.map((item) => item.task.task_id), ["t-slow"]);
  assert.equal(slowOnly[0].meta.overCount, 3);

  const focusedStage = rankTimingTasks(tasks, { stage: "stage_c_ms" });
  assert.deepEqual(focusedStage.map((item) => item.task.task_id), ["t-slow", "t-mid", "t-zero"]);
  assert.equal(focusedStage[2].meta.measuredCount, 4);
});

test("timeout column prioritizes admin override over policy limit and user timeout, and sorts/filters numerically", () => {
  const tasks = [
    makeCliTask({
      task_id: "t-user", status: "queued", queue_pos: 1,
      timeout_minute: 20, requested_timeout_minute: 20, pool_timeout_limit_minute: 30, admin_timeout_minute: null,
    }),
    makeCliTask({
      task_id: "t-policy", status: "queued", queue_pos: 2,
      timeout_minute: 60, requested_timeout_minute: 60, pool_timeout_limit_minute: 30, admin_timeout_minute: null,
    }),
    makeCliTask({
      task_id: "t-admin", status: "running", queue_pos: null, started_at: nowSec - 600,
      timeout_minute: 240, requested_timeout_minute: 60, pool_timeout_limit_minute: 30,
      admin_timeout_minute: 240, admin_timeout_by: "depeng",
    }),
  ];
  const { active } = buildQueueEntries({ cliTasks: tasks, nowMs });
  const byId = Object.fromEntries(active.map((e) => [e.taskId, e]));

  assert.equal(byId["t-user"].timeoutMinute, 20);
  assert.equal(byId["t-user"].timeoutInfo.timeoutSource, "user");
  assert.equal(byId["t-policy"].timeoutMinute, 30);
  assert.equal(byId["t-policy"].timeoutInfo.timeoutSource, "policy");
  assert.equal(byId["t-admin"].timeoutMinute, 240);
  assert.equal(byId["t-admin"].timeoutInfo.timeoutSource, "admin");
  assert.equal(byId["t-admin"].timeoutInfo.remainingMinutes, 230);

  const asc = sortQueueEntries(active, { key: "timeout", direction: "ascending" });
  assert.deepEqual(asc.map((e) => e.taskId), ["t-user", "t-policy", "t-admin"]);
  assert.deepEqual(
    active.filter((e) => matchesQueueFilters(e, {}, { timeout: ">=60" })).map((e) => e.taskId),
    ["t-admin"],
  );
  assert.deepEqual(
    active.filter((e) => matchesQueueFilters(e, {}, { timeout: "管理员" })).map((e) => e.taskId),
    ["t-admin"],
  );
});
