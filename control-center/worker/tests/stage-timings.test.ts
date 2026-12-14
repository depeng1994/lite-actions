import {beforeAll, beforeEach, expect, test} from "vitest";
import type {Env} from "../src/router";
import type {TaskTimingsSummary} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request} from "./db";

const HOST_TOKEN = "test-stage-timings-host-token-1234";
const BLUE_TOKEN = "test-stage-timings-blue-token-5678";
const BASE_NOW = 1_796_990_000;
const DIGEST = "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567";

let envConfig: Env;

const POOLS_CONFIG = {
  "a5-share-blue": {type: "ascend-a5", owner: "blue", enabled: true, process_indexing: "card", nodes: []},
};

function makeTaskPayload(overrides: Record<string, unknown> = {}) {
  return {
    task_id: "20261211-100000-u1",
    version_id: "a1b2c3d4e5f6",
    task_name: "bench-kimi",
    pool: "a5-share-blue",
    nnodes: 1,
    ngpus_per_node: 8,
    timeout_minute: 30,
    image_ref: `10.200.0.209:5000/u1/vllm-ascend@${DIGEST}`,
    image_digest: DIGEST,
    gitea_repo: "u1/vllm-ascend",
    git_ref: "refs/runs/20261211-100000-u1",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    commands: {"0": "bash run.sh"},
    env: {},
    ...overrides,
  };
}

beforeAll(async () => {
  await migrate();
  envConfig = {
    ...bindings,
    HOST_REPORTER_KEY_HASH: await hmac(bindings.KEY_PEPPER!, HOST_TOKEN),
    WORKER_BLUE_KEY_HASH: await hmac(bindings.KEY_PEPPER!, BLUE_TOKEN),
  };
});

beforeEach(async () => {
  await db.prepare("DELETE FROM cli_tasks").run();
  await db.prepare("DELETE FROM pools_configs").run();
  const raw = JSON.stringify(POOLS_CONFIG);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','test',?,NULL)")
    .bind(await sha256(raw), raw, BASE_NOW).run();
});

test("public task-timings aggregates 4-stage p50/p95/SLA and excludes missing stage samples", async () => {
  const emptyRes = await request("/public/task-timings?limit=25", {}, envConfig);
  expect(emptyRes.status).toBe(200);
  expect(await emptyRes.json<TaskTimingsSummary>()).toMatchObject({sample_tasks: 0});

  const samples = [
    {id: "t-1", submit: {submit_ms: 5000}, report: {status: "passed", stage_timings: {stage_a_ms: 10000, stage_b_ms: 40000, stage_c_ms: 8000}, assets_group: "209"}},
    {id: "t-2", submit: {submit_ms: 10000}, report: {status: "passed", stage_timings: {stage_a_ms: 20000, stage_b_ms: 70000, stage_c_ms: 12000}, assets_group: "211"}},
    {id: "t-queued", submit: {submit_ms: 20000}, report: null},
  ];
  for (let i = 0; i < samples.length; i += 1) {
    const s = samples[i];
    expect((await request("/tasks", {
      headers: {Authorization: `Bearer ${HOST_TOKEN}`, "X-Lite-User-Id": `u${i}`},
      data: makeTaskPayload({task_id: s.id, stage_timings: s.submit}),
      now: BASE_NOW + i,
    }, envConfig)).status).toBe(201);
    if (s.report) {
      expect((await request(`/worker/tasks/${s.id}/report`, {
        headers: {Authorization: `Bearer ${BLUE_TOKEN}`},
        data: s.report,
        now: BASE_NOW + 100 + i,
      }, envConfig)).status).toBe(200);
    }
  }
  // Invalid assets_group rejected consistently with shared ASSETS_GROUP regex.
  expect((await request("/worker/tasks/t-1/report", {
    headers: {Authorization: `Bearer ${BLUE_TOKEN}`},
    data: {assets_group: ".bad-leading-dot"},
    now: BASE_NOW + 200,
  }, envConfig)).status).toBe(400);

  const summary = await (await request("/public/task-timings?pool=a5-share-blue&limit=50", {}, envConfig)).json<TaskTimingsSummary>();
  expect(summary.sample_tasks).toBe(3);
  expect(summary.stages.submit_ms).toMatchObject({count: 3, p50: 10000, p95: 19000, sla_pass: false});
  // Queued task without stage_a/b/c is excluded from those stage counts.
  expect(summary.stages.stage_a_ms).toMatchObject({count: 2, p50: 15000, p95: 19500, sla_pass: true});
  expect(summary.stages.stage_b_ms).toMatchObject({count: 2, p50: 55000, p95: 68500, sla_pass: false});
  expect(summary.stages.stage_c_ms).toMatchObject({count: 2, p50: 10000, p95: 11800, sla_pass: true});
});
