import {beforeAll, beforeEach, expect, test} from "vitest";
import type {Env} from "../src/router";
import type {TaskTimingsSummary} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const NODE_TOKEN = "test-stage-timings-node-token-1234";
const BLUE_TOKEN = "test-stage-timings-blue-token-5678";
const YELLOW_TOKEN = "test-stage-timings-yellow-token-9012";
const BASE_NOW = 1_796_990_000;
const DIGEST = "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567";

let envConfig: Env;
let adminCookie: string;

const POOLS_CONFIG = {
  a5_400g_blue: {type: "ascend-a5", owner: "blue", enabled: true, process_indexing: "card", nodes: []},
  a3_backup: {type: "ascend-a3", owner: "yellow", enabled: true, process_indexing: "card", nodes: []},
};

function makeTaskPayload(overrides: Record<string, unknown> = {}) {
  return {
    task_id: "20261211-100000-u1",
    version_id: "a1b2c3d4e5f6",
    user_id: "u1",
    task_name: "bench-kimi",
    pool: "a5_400g_blue",
    nnodes: 2,
    ngpus_per_node: 8,
    timeout_minute: 30,
    image_ref: `10.200.0.209:5000/u1/vllm-ascend@${DIGEST}`,
    image_digest: DIGEST,
    gitea_repo: "u1/vllm-ascend",
    git_ref: "refs/runs/20261211-100000-u1",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    commands: {"0": "bash prefill.sh", "1": "bash decode.sh"},
    env: {},
    ...overrides,
  };
}

function nodeHeaders(userId: string): Record<string, string> {
  return {Authorization: `Bearer ${NODE_TOKEN}`, "X-Lite-User-Id": userId};
}

function workerHeaders(zone: "blue" | "yellow" = "blue"): Record<string, string> {
  return {Authorization: `Bearer ${zone === "blue" ? BLUE_TOKEN : YELLOW_TOKEN}`};
}

beforeAll(async () => {
  await migrate();
  envConfig = {
    ...bindings,
    NODE_AGENT_KEY_HASH: await hmac(bindings.KEY_PEPPER!, NODE_TOKEN),
    WORKER_BLUE_KEY_HASH: await hmac(bindings.KEY_PEPPER!, BLUE_TOKEN),
    WORKER_YELLOW_KEY_HASH: await hmac(bindings.KEY_PEPPER!, YELLOW_TOKEN),
  };
  adminCookie = sessionCookie(await signIn());
});

beforeEach(async () => {
  await db.prepare("DELETE FROM cli_tasks").run();
  await db.prepare("DELETE FROM pools_configs").run();
  const raw = JSON.stringify(POOLS_CONFIG);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','test',?,NULL)")
    .bind(await sha256(raw), raw, BASE_NOW).run();
});

test("stage timings route enforces admin auth, handles empty state, and does not shadow /tasks/:taskUid", async () => {
  expect((await request("/admin/tasks/timings", {}, envConfig)).status).toBe(401);

  const emptyPublic = await request("/public/tasks/timings?limit=25", {}, envConfig);
  expect(emptyPublic.status).toBe(200);
  expect(await emptyPublic.json<TaskTimingsSummary>()).toMatchObject({
    sample_tasks: 0,
    stage_b_by_assets_group: [],
    available_assets_groups: [],
    tasks: [],
  });

  // Dynamic board detail route /public/tasks/:taskUid remains reachable
  const unknownUid = await request("/public/tasks/nonexistent-task-uid", {}, envConfig);
  expect(unknownUid.status).toBe(404);
});

test("stage timings aggregate 4-stage percentiles, SLA status, pool/assets_group filtering, and Stage B comparison", async () => {
  const samples = [
    {
      id: "t-nfs-1", user: "u1", pool: "a5_400g_blue", zone: "blue" as const, finishOffset: 10,
      submit: {submit_ms: 5000},
      report: {status: "passed", stage_timings: {stage_a_ms: 10000, stage_b_ms: 40000, stage_c_ms: 8000}, assets_group: "storage1-nfs"},
    },
    {
      id: "t-nfs-2", user: "u2", pool: "a5_400g_blue", zone: "blue" as const, finishOffset: 20,
      submit: {submit_ms: 9000}, assetsGroup: "storage1-nfs",
      report: {status: "passed", stage_timings: {stage_a_ms: 20000, stage_b_ms: 70000, stage_c_ms: 12000}},
    },
    {
      id: "t-3fs-1", user: "u3", pool: "a5_400g_blue", zone: "blue" as const, finishOffset: 30,
      submit: {submit_ms: 12000},
      report: {status: "passed", stage_timings: {stage_a_ms: 15000, stage_b_ms: 14000, stage_c_ms: 18000}, assets_group: "storage2-3fs"},
    },
    {
      id: "t-3fs-2", user: "u4", pool: "a5_400g_blue", zone: "blue" as const, finishOffset: 40,
      submit: {submit_ms: 16000},
      report: {status: "passed", stage_timings: {stage_a_ms: 25000, stage_b_ms: 18000, stage_c_ms: 35000}, assets_group: "storage2-3fs"},
    },
    {
      // Queued task with only submit_ms must not inflate stage A/B/C counts
      id: "t-queued-partial", user: "u5", pool: "a5_400g_blue", zone: "blue" as const, finishOffset: null,
      submit: {submit_ms: 7000},
      report: null,
    },
    {
      // Separate pool task verifies pool isolation
      id: "t-other-pool", user: "u6", pool: "a3_backup", zone: "yellow" as const, finishOffset: 50,
      submit: {submit_ms: 2000},
      report: {status: "passed", stage_timings: {stage_a_ms: 5000, stage_b_ms: 9000, stage_c_ms: 4000}, assets_group: "storage1-nfs"},
    },
  ];

  for (let i = 0; i < samples.length; i += 1) {
    const sample = samples[i];
    const created = await request("/tasks", {
      method: "POST",
      headers: nodeHeaders(sample.user),
      data: makeTaskPayload({
        task_id: sample.id,
        user_id: sample.user,
        task_name: `job-${sample.id}`,
        pool: sample.pool,
        assets_group: sample.assetsGroup,
        stage_timings: sample.submit,
      }),
      now: BASE_NOW + i,
    }, envConfig);
    expect(created.status).toBe(201);

    if (sample.report) {
      const reported = await request(`/worker/tasks/${sample.id}/report`, {
        method: "POST",
        headers: workerHeaders(sample.zone),
        data: sample.report,
        now: BASE_NOW + (sample.finishOffset ?? 100),
      }, envConfig);
      expect(reported.status).toBe(200);
    }
  }

  const blueRes = await request("/admin/tasks/timings?pool=a5_400g_blue&limit=50", {cookie: adminCookie}, envConfig);
  expect(blueRes.status).toBe(200);
  const blue = await blueRes.json<TaskTimingsSummary>();
  expect(blue.sample_tasks).toBe(5);
  expect(blue.tasks.map(t => t.task_id)).not.toContain("t-other-pool");
  expect(blue.available_assets_groups).toEqual(["storage1-nfs", "storage2-3fs"]);

  expect(blue.stages.submit_ms).toMatchObject({
    count: 5, min: 5000, p50: 9000, p95: 15200, mean: 9800, max: 16000, sla_ms: 15000, sla_pass: false,
  });
  expect(blue.stages.stage_a_ms).toMatchObject({
    count: 4, min: 10000, p50: 17500, p95: 24250, mean: 17500, max: 25000, sla_ms: 30000, sla_pass: true,
  });
  expect(blue.stages.stage_b_ms).toMatchObject({
    count: 4, min: 14000, p50: 29000, p95: 65500, mean: 35500, max: 70000, sla_ms: 60000, sla_pass: false,
  });
  expect(blue.stages.stage_c_ms).toMatchObject({
    count: 4, min: 8000, p50: 15000, p95: 32450, mean: 18250, max: 35000, sla_ms: 30000, sla_pass: false,
  });

  expect(blue.stage_b_by_assets_group).toEqual([
    {
      assets_group: "storage1-nfs",
      task_count: 2,
      stage_b: expect.objectContaining({count: 2, min: 40000, p50: 55000, p95: 68500, mean: 55000, max: 70000, sla_pass: false}),
    },
    {
      assets_group: "storage2-3fs",
      task_count: 2,
      stage_b: expect.objectContaining({count: 2, min: 14000, p50: 16000, p95: 17800, mean: 16000, max: 18000, sla_pass: true}),
    },
  ]);

  const filteredPublic = await request("/public/tasks/timings?pool=a5_400g_blue&assets_group=storage2-3fs&limit=10", {}, envConfig);
  expect(filteredPublic.status).toBe(200);
  const only3fs = await filteredPublic.json<TaskTimingsSummary>();
  expect(only3fs.sample_tasks).toBe(2);
  expect(only3fs.tasks.map(t => t.task_id).sort()).toEqual(["t-3fs-1", "t-3fs-2"]);
  expect(only3fs.stages.stage_b_ms).toMatchObject({count: 2, p50: 16000, p95: 17800, sla_pass: true});
  expect(only3fs.available_assets_groups).toEqual(["storage1-nfs", "storage2-3fs"]);

  const limited = await (await request("/admin/tasks/timings?pool=a5_400g_blue&limit=2", {cookie: adminCookie}, envConfig)).json<TaskTimingsSummary>();
  expect(limited.sample_tasks).toBe(2);
  expect(limited.tasks.map(t => t.task_id)).toEqual(["t-3fs-2", "t-3fs-1"]);
});
