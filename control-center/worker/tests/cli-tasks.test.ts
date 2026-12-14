import {beforeAll, beforeEach, expect, test} from "vitest";
import type {Env} from "../src/router";
import type {CliTaskView} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const HOST_TOKEN = "test-node-agent-credential-1234";
const BLUE_WORKER_TOKEN = "test-blue-worker-credential-5678";
const YELLOW_WORKER_TOKEN = "test-yellow-worker-credential-9012";
const BASE_NOW = 1_796_982_000;
const CANONICAL_DIGEST = "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567";

let envConfig: Env;
let adminCookie: string;

const DEFAULT_POOLS_CONFIG = {
  a5_400g_blue: {type: "ascend-a5", owner: "blue", enabled: true, process_indexing: "card", nodes: []},
  a5_400g_yellow: {type: "ascend-a5", owner: "yellow", enabled: true, process_indexing: "card", nodes: []},
};

function makePayload(overrides: Record<string, unknown> = {}) {
  return {
    task_id: "20261211-093015-a00888888",
    version_id: "7c1e9a0b42d3",
    task_name: "base-accuracy",
    pool: "a5_400g_blue",
    nnodes: 2,
    ngpus_per_node: 8,
    timeout_minute: 30,
    image_ref: `10.200.0.209:5000/a00888888/vllm-ascend@${CANONICAL_DIGEST}`,
    image_digest: CANONICAL_DIGEST,
    gitea_repo: "a00888888/vllm-ascend",
    git_ref: "refs/runs/20261211-093015-a00888888",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    commands: {
      "0": "benchmarks/kimi_k3/start_prefill.sh",
      "1": "benchmarks/kimi_k3/start_decode.sh",
    },
    env: {
      global: {MODEL_PATH: "/mnt/share_assets/models/Kimi-K3", SECRET_HINT: "keep-private"},
      nodes: {"0": {ROLE: "prefill"}},
    },
    stage_timings: {submit_ms: 4200},
    ...overrides,
  };
}

const hostHeaders = (userId?: string): Record<string, string> => ({
  Authorization: `Bearer ${HOST_TOKEN}`,
  ...(userId ? {"X-Lite-User-Id": userId} : {}),
});

const workerHeaders = (zone: "blue" | "yellow" = "blue"): Record<string, string> => ({
  Authorization: `Bearer ${zone === "blue" ? BLUE_WORKER_TOKEN : YELLOW_WORKER_TOKEN}`,
});

beforeAll(async () => {
  await migrate();
  envConfig = {
    ...bindings,
    HOST_REPORTER_KEY_HASH: await hmac(bindings.KEY_PEPPER!, HOST_TOKEN),
    WORKER_BLUE_KEY_HASH: await hmac(bindings.KEY_PEPPER!, BLUE_WORKER_TOKEN),
    WORKER_YELLOW_KEY_HASH: await hmac(bindings.KEY_PEPPER!, YELLOW_WORKER_TOKEN),
  };
  adminCookie = sessionCookie(await signIn());
});

beforeEach(async () => {
  await db.prepare("DELETE FROM cli_tasks").run();
  await db.prepare("DELETE FROM pools_configs").run();
  const raw = JSON.stringify(DEFAULT_POOLS_CONFIG);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','test',?,NULL)")
    .bind(await sha256(raw), raw, BASE_NOW).run();
});

test("auth enforces host bearer on /tasks and blocks body user_id spoofing without X-Lite-User-Id header", async () => {
  expect((await request("/tasks", {data: makePayload()}, envConfig)).status).toBe(401);
  // Worker credentials cannot access user task API.
  expect((await request("/tasks", {headers: workerHeaders("blue"), data: makePayload()}, envConfig)).status).toBe(401);
  // Missing X-Lite-User-Id header MUST be rejected even when body.user_id is supplied (prevents spoofing).
  const spoofed = await request("/tasks", {
    headers: hostHeaders(),
    data: makePayload({user_id: "victim_user"}),
    now: BASE_NOW,
  }, envConfig);
  expect(spoofed.status).toBe(400);
  // Mismatched header vs body user_id is rejected with 403 USER_MISMATCH.
  const mismatch = await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({user_id: "bob"}),
    now: BASE_NOW,
  }, envConfig);
  expect(mismatch.status).toBe(403);
  expect((await mismatch.json<{code: string}>()).code).toBe("USER_MISMATCH");
  // Non-owner cannot cancel another user's task.
  const created = await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({task_id: "t-auth-1"}),
    now: BASE_NOW,
  }, envConfig);
  expect(created.status).toBe(201);
  expect((await request("/tasks/t-auth-1/cancel", {method: "POST", headers: hostHeaders("bob"), now: BASE_NOW}, envConfig)).status).toBe(403);
});

test("E19 enforces 4-task unfinished quota and explicit task_id idempotency", async () => {
  for (let i = 1; i <= 4; i += 1) {
    const res = await request("/tasks", {
      headers: hostHeaders("alice"),
      data: makePayload({task_id: `t-quota-${i}`}),
      now: BASE_NOW + i,
    }, envConfig);
    expect(res.status).toBe(201);
  }
  const fifth = await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({task_id: "t-quota-5"}),
    now: BASE_NOW + 5,
  }, envConfig);
  expect(fifth.status).toBe(429);
  expect((await fifth.json<{code: string}>()).code).toBe("USER_CONCURRENCY_LIMIT");

  // Retry with same task_id returns 200 idempotently even while at quota.
  const retry = await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({task_id: "t-quota-1"}),
    now: BASE_NOW + 6,
  }, envConfig);
  expect(retry.status).toBe(200);

  // Another user reusing the same task_id gets 409 TASK_ID_CONFLICT.
  const conflict = await request("/tasks", {
    headers: hostHeaders("bob"),
    data: makePayload({task_id: "t-quota-1"}),
    now: BASE_NOW + 7,
  }, envConfig);
  expect(conflict.status).toBe(409);
});

test("enforces max 2 running tasks per user with 409 USER_RUNNING_LIMIT", async () => {
  for (let i = 1; i <= 3; i += 1) {
    expect((await request("/tasks", {
      headers: hostHeaders("alice"),
      data: makePayload({task_id: `t-run-${i}`}),
      now: BASE_NOW + i,
    }, envConfig)).status).toBe(201);
  }
  for (let i = 1; i <= 2; i += 1) {
    const start = await request(`/worker/tasks/t-run-${i}/report`, {
      headers: workerHeaders("blue"),
      data: {status: "staging", allocated_nodes: ["123.60.114.238:10281"]},
      now: BASE_NOW + 10 + i,
    }, envConfig);
    expect(start.status).toBe(200);
  }
  const list = await (await request("/worker/tasks", {headers: workerHeaders("blue")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(list.tasks.find(t => t.task_id === "t-run-3")?.can_start).toBe(false);

  const third = await request("/worker/tasks/t-run-3/report", {
    headers: workerHeaders("blue"),
    data: {status: "staging", allocated_nodes: ["123.60.114.238:10282"]},
    now: BASE_NOW + 20,
  }, envConfig);
  expect(third.status).toBe(409);
  expect((await third.json<{code: string}>()).code).toBe("USER_RUNNING_LIMIT");
});

test("E07 cancel transitions queued immediately and keeps running in cancelling until worker finalizes", async () => {
  for (const id of ["t-cancel-q", "t-cancel-r"]) {
    expect((await request("/tasks", {
      headers: hostHeaders("alice"),
      data: makePayload({task_id: id}),
      now: BASE_NOW,
    }, envConfig)).status).toBe(201);
  }
  const qCancel = await request("/tasks/t-cancel-q/cancel", {
    method: "POST", headers: hostHeaders("alice"), now: BASE_NOW + 1,
  }, envConfig);
  expect(await qCancel.json()).toEqual({ok: true, task_id: "t-cancel-q", status: "cancelled"});

  expect((await request("/worker/tasks/t-cancel-r/report", {
    headers: workerHeaders("blue"),
    data: {status: "running", allocated_nodes: ["123.60.114.238:10281"]},
    now: BASE_NOW + 2,
  }, envConfig)).status).toBe(200);

  const rCancel = await request("/tasks/t-cancel-r/cancel", {
    method: "POST", cookie: adminCookie, now: BASE_NOW + 3,
  }, envConfig);
  expect(await rCancel.json()).toEqual({ok: true, task_id: "t-cancel-r", status: "cancelling"});

  // Subsequent non-terminal worker report keeps cancelling and signals cancel_requested=true.
  const midReport = await request("/worker/tasks/t-cancel-r/report", {
    headers: workerHeaders("blue"),
    data: {status: "running"},
    now: BASE_NOW + 4,
  }, envConfig);
  expect(await midReport.json()).toEqual({ok: true, status: "cancelling", cancel_requested: true});

  // Terminal worker report completes cancellation.
  const finalReport = await request("/worker/tasks/t-cancel-r/report", {
    headers: workerHeaders("blue"),
    data: {status: "cancelled", exit_codes: {"0": 130, "1": 130}},
    now: BASE_NOW + 5,
  }, envConfig);
  expect(await finalReport.json()).toEqual({ok: true, status: "cancelled", cancel_requested: false});
});

test("E15 admin move-up swaps adjacent queued tasks and returns NOOP at queue head", async () => {
  for (let i = 1; i <= 3; i += 1) {
    expect((await request("/tasks", {
      headers: hostHeaders("alice"),
      data: makePayload({task_id: `t-ord-${i}`}),
      now: BASE_NOW + i,
    }, envConfig)).status).toBe(201);
  }
  const move1 = await request("/admin/tasks/t-ord-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 10}, envConfig);
  expect(await move1.json()).toMatchObject({ok: true, status: "APPLIED", from_pos: 3, to_pos: 2, swapped_task_id: "t-ord-2"});
  const move2 = await request("/admin/tasks/t-ord-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 11}, envConfig);
  expect(await move2.json()).toMatchObject({ok: true, status: "APPLIED", from_pos: 2, to_pos: 1, swapped_task_id: "t-ord-1"});
  const noop = await request("/admin/tasks/t-ord-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 12}, envConfig);
  expect(await noop.json()).toMatchObject({ok: true, status: "NOOP", from_pos: 1, to_pos: 1});

  const {tasks} = await (await request("/public/tasks?pool=a5_400g_blue", {}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(tasks.map(t => t.task_id)).toEqual(["t-ord-3", "t-ord-1", "t-ord-2"]);
});

test("E21 resubmit by task_id and version_id reuses immutable image_ref and git_commit", async () => {
  const source = makePayload({task_id: "t-orig-1", version_id: "deadbeef1234"});
  expect((await request("/tasks", {headers: hostHeaders("alice"), data: source, now: BASE_NOW}, envConfig)).status).toBe(201);

  const byTask = await request("/tasks/t-orig-1/resubmit", {
    headers: hostHeaders("alice"), data: {task_id: "t-resub-1"}, now: BASE_NOW + 10,
  }, envConfig);
  expect(byTask.status).toBe(201);
  expect(await byTask.json<CliTaskView & {source_task_id: string}>()).toMatchObject({
    task_id: "t-resub-1",
    source_task_id: "t-orig-1",
    image_ref: source.image_ref,
    git_commit: source.git_commit,
  });

  const byVersion = await request("/tasks/deadbeef1234/resubmit", {
    headers: hostHeaders("alice"), data: {}, now: BASE_NOW + 20,
  }, envConfig);
  expect(byVersion.status).toBe(201);
  expect((await byVersion.json<CliTaskView>()).version_id).toBe("deadbeef1234");
});

test("enforces worker pool ownership isolation and masks commands/env on public view", async () => {
  expect((await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({task_id: "t-yellow-1", pool: "a5_400g_yellow"}),
    now: BASE_NOW,
  }, envConfig)).status).toBe(201);

  expect((await request("/worker/tasks/t-yellow-1", {headers: workerHeaders("blue")}, envConfig)).status).toBe(403);
  expect((await request("/worker/tasks/t-yellow-1/report", {
    headers: workerHeaders("blue"),
    data: {status: "running"},
    now: BASE_NOW + 1,
  }, envConfig)).status).toBe(403);
  const blueList = await (await request("/worker/tasks", {headers: workerHeaders("blue")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(blueList.tasks).toEqual([]);

  const pubList = await (await request("/public/tasks", {}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(pubList.tasks).toHaveLength(1);
  expect(pubList.tasks[0].commands).toBeUndefined();
  expect(pubList.tasks[0].env).toBeUndefined();
});
