import {beforeAll, beforeEach, expect, test} from "vitest";
import type {Env} from "../src/router";
import type {CliTaskView} from "../src/types/api";
import {hmac} from "../src/utils/crypto";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const NODE_TOKEN = "test-node-agent-credential-1234";
const WORKER_TOKEN = "test-blue-worker-credential-5678";
const BASE_NOW = 1_796_982_000;

let envConfig: Env;
let adminCookie: string;

function makePayload(overrides: Record<string, unknown> = {}) {
  return {
    task_id: "20261211-093015-a00888888",
    version_id: "7c1e9a0b42d3",
    user_id: "a00888888",
    task_name: "base-accuracy",
    pool: "a5_400g_blue",
    nnodes: 2,
    ngpus_per_node: 8,
    timeout_minute: 30,
    image_ref: "10.200.0.209:5000/a00888888/vllm-ascend:20261211-093015",
    image_digest: "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567",
    gitea_repo: "a00888888/vllm-ascend",
    git_ref: "refs/runs/20261211-093015-a00888888",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    commands: {
      "0": "benchmarks/online_pd_benchmark/kimi_k3/start_prefill.sh",
      "1": "benchmarks/online_pd_benchmark/kimi_k3/start_decode.sh",
    },
    env: {
      MODEL_PATH: "/mnt/share_assets/models/Kimi-K3",
      SECRET_HINT: "keep-private",
    },
    stage_timings: {submit_sec: 4.2},
    ...overrides,
  };
}

function nodeHeaders(userId?: string): Record<string, string> {
  return {
    Authorization: `Bearer ${NODE_TOKEN}`,
    ...(userId ? {"X-Lite-User-Id": userId} : {}),
  };
}

function workerHeaders(): Record<string, string> {
  return {Authorization: `Bearer ${WORKER_TOKEN}`};
}

beforeAll(async () => {
  await migrate();
  envConfig = {
    ...bindings,
    NODE_AGENT_KEY_HASH: await hmac(bindings.KEY_PEPPER!, NODE_TOKEN),
    WORKER_BLUE_KEY_HASH: await hmac(bindings.KEY_PEPPER!, WORKER_TOKEN),
  };
  adminCookie = sessionCookie(await signIn());
});

beforeEach(async () => {
  await db.prepare("DELETE FROM cli_tasks").run();
});

test("auth enforcement rejects forged credentials, mismatched user_id, and privilege escalation", async () => {
  // Unauthenticated access rejected on all private task routes
  for (const [path, method] of [
    ["/tasks", "POST"],
    ["/tasks", "GET"],
    ["/tasks/t1", "GET"],
    ["/tasks/t1/cancel", "POST"],
    ["/tasks/t1/resubmit", "POST"],
    ["/worker/tasks", "GET"],
  ] as const) {
    const res = await request(path, {method, data: method === "POST" ? makePayload() : undefined}, envConfig);
    expect(res.status, `${method} ${path}`).toBe(401);
  }

  // Bad bearer rejected
  const badBearer = await request("/tasks", {
    method: "POST",
    headers: {Authorization: "Bearer invalid-credential-0000", "X-Lite-User-Id": "a00888888"},
    data: makePayload(),
  }, envConfig);
  expect(badBearer.status).toBe(401);

  // Header vs body user_id spoofing rejected
  const mismatch = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("b00777777"),
    data: makePayload({user_id: "a00888888"}),
  }, envConfig);
  expect(mismatch.status).toBe(403);
  expect(await mismatch.json()).toMatchObject({code: "USER_MISMATCH"});

  // Missing user_id rejected
  const payloadNoUser = makePayload();
  delete (payloadNoUser as Record<string, unknown>).user_id;
  const missingUser = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders(),
    data: payloadNoUser,
  }, envConfig);
  expect(missingUser.status).toBe(400);

  // Admin cookie alone cannot submit via agent endpoint; node bearer cannot poll worker endpoint
  const adminSubmit = await request("/tasks", {
    method: "POST",
    cookie: adminCookie,
    data: makePayload(),
  }, envConfig);
  expect(adminSubmit.status).toBe(403);

  const nodeWorkerPoll = await request("/worker/tasks", {
    headers: nodeHeaders("a00888888"),
  }, envConfig);
  expect(nodeWorkerPoll.status).toBe(401);

  // Valid submit succeeds and public view hides env/commands & masks IPv4
  const created = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("a00888888"),
    data: makePayload(),
    now: BASE_NOW,
  }, envConfig);
  expect(created.status).toBe(201);

  // Non-admin bearer cannot call move-up
  const nonAdminMove = await request("/tasks/20261211-093015-a00888888/move-up", {
    method: "POST",
    headers: nodeHeaders("a00888888"),
  }, envConfig);
  expect(nonAdminMove.status).toBe(403);

  const publicRes = await request("/public/tasks", {}, envConfig);
  expect(publicRes.status).toBe(200);
  const publicBody = await publicRes.json<{tasks: CliTaskView[]}>();
  expect(publicBody.tasks).toHaveLength(1);
  expect(publicBody.tasks[0].env).toBeUndefined();
  expect(publicBody.tasks[0].commands).toBeUndefined();
  expect(publicBody.tasks[0].image_ref).toContain("10.xxx.xxx.209:5000");
});

test("idempotent submit and per-user concurrency caps (2 running / 4 unfinished)", async () => {
  const first = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-alice-1", user_id: "alice", task_name: "run-1"}),
    now: BASE_NOW,
  }, envConfig);
  expect(first.status).toBe(201);
  const firstTask = await first.json<CliTaskView>();
  expect(firstTask).toMatchObject({task_id: "t-alice-1", shape: "2x8", status: "queued", queue_pos: 1});

  // Duplicate submit by same user is idempotent (200)
  const retry = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-alice-1", user_id: "alice", task_name: "run-1"}),
    now: BASE_NOW + 1,
  }, envConfig);
  expect(retry.status).toBe(200);
  expect((await retry.json<CliTaskView>()).task_id).toBe("t-alice-1");

  // Another user attempting to reuse alice's task_id gets 409 conflict
  const hijack = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("bob"),
    data: makePayload({task_id: "t-alice-1", user_id: "bob", task_name: "hijack"}),
    now: BASE_NOW + 2,
  }, envConfig);
  expect(hijack.status).toBe(409);

  // Fill alice to 4 unfinished tasks
  for (const n of [2, 3, 4]) {
    const res = await request("/tasks", {
      method: "POST",
      headers: nodeHeaders("alice"),
      data: makePayload({task_id: `t-alice-${n}`, user_id: "alice", task_name: `run-${n}`}),
      now: BASE_NOW + n,
    }, envConfig);
    expect(res.status).toBe(201);
  }

  // 5th unfinished task for alice is rejected (429), while idempotent retry of #4 still returns 200
  const fifth = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-alice-5", user_id: "alice", task_name: "run-5"}),
    now: BASE_NOW + 5,
  }, envConfig);
  expect(fifth.status).toBe(429);
  expect(await fifth.json()).toMatchObject({code: "USER_CONCURRENCY_LIMIT"});

  const retryAtCap = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-alice-4", user_id: "alice", task_name: "run-4"}),
    now: BASE_NOW + 5,
  }, envConfig);
  expect(retryAtCap.status).toBe(200);

  // Bob is unaffected by alice's cap
  const bobTask = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("bob"),
    data: makePayload({task_id: "t-bob-1", user_id: "bob", task_name: "bob-run"}),
    now: BASE_NOW + 6,
  }, envConfig);
  expect(bobTask.status).toBe(201);

  // Worker starts 2 tasks for alice -> allowed; 3rd running task for alice -> blocked with 409 USER_RUNNING_LIMIT
  expect((await request("/worker/tasks/t-alice-1/report", {
    method: "POST", headers: workerHeaders(), data: {status: "staging", allocated_nodes: ["server1", "server2"]}, now: BASE_NOW + 10,
  }, envConfig)).status).toBe(200);
  expect((await request("/worker/tasks/t-alice-2/report", {
    method: "POST", headers: workerHeaders(), data: {status: "running", allocated_nodes: ["server3", "server4"]}, now: BASE_NOW + 11,
  }, envConfig)).status).toBe(200);

  const thirdRunning = await request("/worker/tasks/t-alice-3/report", {
    method: "POST", headers: workerHeaders(), data: {status: "running", allocated_nodes: ["server5", "server6"]}, now: BASE_NOW + 12,
  }, envConfig);
  expect(thirdRunning.status).toBe(409);
  expect(await thirdRunning.json()).toMatchObject({code: "USER_RUNNING_LIMIT"});

  // Worker dispatchable poll excludes alice's capped queued tasks while keeping bob's task
  const dispatchable = await (await request("/worker/tasks?status=queued&dispatchable=1", {
    headers: workerHeaders(),
  }, envConfig)).json<{tasks: CliTaskView[]; user_running_counts: Record<string, number>}>();
  expect(dispatchable.user_running_counts).toEqual({alice: 2});
  expect(dispatchable.tasks.map(t => t.task_id)).toEqual(["t-bob-1"]);

  // Completing t-alice-1 frees both a running slot and an unfinished slot for alice
  expect((await request("/worker/tasks/t-alice-1/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {status: "passed", exit_codes: {"0": 0, "1": 0}, result_dir: "/mnt/share/lite-actions/results/alice/t-alice-1/"},
    now: BASE_NOW + 50,
  }, envConfig)).status).toBe(200);

  expect((await request("/worker/tasks/t-alice-3/report", {
    method: "POST", headers: workerHeaders(), data: {status: "running"}, now: BASE_NOW + 51,
  }, envConfig)).status).toBe(200);

  const fifthAfterFinish = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-alice-5", user_id: "alice", task_name: "run-5"}),
    now: BASE_NOW + 52,
  }, envConfig);
  expect(fifthAfterFinish.status).toBe(201);
});

test("queue ordering and admin move-up stay consistent across CLI, web, and worker views", async () => {
  for (const [idx, user] of [["1", "u1"], ["2", "u2"], ["3", "u3"]] as const) {
    expect((await request("/tasks", {
      method: "POST",
      headers: nodeHeaders(user),
      data: makePayload({task_id: `q-${idx}`, user_id: user, task_name: `job-${idx}`}),
      now: BASE_NOW + Number(idx),
    }, envConfig)).status).toBe(201);
  }

  // Move q-3 up twice to reach queue head: [q-1, q-2, q-3] -> [q-1, q-3, q-2] -> [q-3, q-1, q-2]
  const move1 = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 10}, envConfig);
  expect(move1.status).toBe(200);
  expect(await move1.json()).toMatchObject({status: "APPLIED", from_pos: 3, to_pos: 2, swapped_task_id: "q-2"});

  const move2 = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 11}, envConfig);
  expect(move2.status).toBe(200);
  expect(await move2.json()).toMatchObject({status: "APPLIED", from_pos: 2, to_pos: 1, swapped_task_id: "q-1"});

  // Moving head again returns NOOP
  const noop = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 12}, envConfig);
  expect(noop.status).toBe(200);
  expect(await noop.json()).toMatchObject({status: "NOOP", reason: "ALREADY_AT_HEAD"});

  // All 4 read views agree on the exact queue order and positions
  const [cliList, adminList, publicList, workerList] = await Promise.all([
    request("/tasks?pool=a5_400g_blue&status=queued", {headers: nodeHeaders("u1")}, envConfig).then(r => r.json<{tasks: CliTaskView[]}>()),
    request("/admin/tasks?pool=a5_400g_blue", {cookie: adminCookie}, envConfig).then(r => r.json<{tasks: CliTaskView[]}>()),
    request("/public/tasks?pool=a5_400g_blue", {}, envConfig).then(r => r.json<{tasks: CliTaskView[]}>()),
    request("/worker/tasks?pool=a5_400g_blue", {headers: workerHeaders()}, envConfig).then(r => r.json<{tasks: CliTaskView[]}>()),
  ]);
  const expected = [["q-3", 1, false], ["q-1", 2, true], ["q-2", 3, true]];
  for (const view of [cliList, adminList, publicList, workerList]) {
    expect(view.tasks.map(t => [t.task_id, t.queue_pos, t.can_move_up])).toEqual(expected);
  }

  // Filtering by ?user=u2 preserves its real pool queue_pos (3)
  const u2Only = await (await request("/tasks?user=u2", {headers: nodeHeaders("u2")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(u2Only.tasks).toHaveLength(1);
  expect(u2Only.tasks[0]).toMatchObject({task_id: "q-2", queue_pos: 3, can_move_up: true});

  // Moving a running task fails with 409 TASK_NOT_QUEUED
  await request("/worker/tasks/q-3/report", {
    method: "POST", headers: workerHeaders(), data: {status: "running"}, now: BASE_NOW + 20,
  }, envConfig);
  const moveRunning = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 21}, envConfig);
  expect(moveRunning.status).toBe(409);
  expect(await moveRunning.json()).toMatchObject({code: "TASK_NOT_QUEUED"});
});

test("owner/admin cancel handshake, worker reporting, and resubmit by task_id or version_id", async () => {
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-queued", user_id: "alice", version_id: "ver111111111"}),
    now: BASE_NOW,
  }, envConfig);
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-running", user_id: "alice", version_id: "ver222222222"}),
    now: BASE_NOW + 1,
  }, envConfig);

  // Non-owner bob cannot cancel alice's task
  const forbidden = await request("/tasks/t-queued/cancel", {
    method: "POST",
    headers: nodeHeaders("bob"),
    now: BASE_NOW + 2,
  }, envConfig);
  expect(forbidden.status).toBe(403);

  // Owner alice cancels queued task -> immediately cancelled
  const cancelQueued = await request("/tasks/t-queued/cancel", {
    method: "POST",
    headers: nodeHeaders("alice"),
    now: BASE_NOW + 3,
  }, envConfig);
  expect(cancelQueued.status).toBe(200);
  expect((await cancelQueued.json<{task: CliTaskView}>()).task).toMatchObject({
    task_id: "t-queued", status: "cancelled", finished_at: BASE_NOW + 3,
  });

  // Worker starts t-running with stage A timing, then admin cancels it
  await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {
      status: "running",
      allocated_nodes: ["server5", "server9"],
      stage_timings: {stage_a_sec: 8.5},
    },
    now: BASE_NOW + 10,
  }, envConfig);

  const adminCancel = await request("/admin/tasks/t-running/cancel", {
    method: "POST",
    cookie: adminCookie,
    now: BASE_NOW + 15,
  }, envConfig);
  expect(adminCancel.status).toBe(200);
  expect((await adminCancel.json<{task: CliTaskView}>()).task).toMatchObject({
    status: "cancelling", cancel_requested: true,
  });

  // Racing worker progress report must NOT revert cancelling back to running
  const racingReport = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {status: "running", stage_timings: {stage_b_sec: 12.1}},
    now: BASE_NOW + 16,
  }, envConfig);
  expect(racingReport.status).toBe(200);
  expect(await racingReport.json()).toMatchObject({
    cancel_requested: true,
    task: {status: "cancelling", stage_timings: {submit_sec: 4.2, stage_a_sec: 8.5, stage_b_sec: 12.1}},
  });

  // Worker confirms cancelled + result_dir + exit_codes
  const finalReport = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {
      status: "cancelled",
      exit_codes: {"0": 143, "1": 143},
      result_dir: "/mnt/share/lite-actions/results/alice/t-running/",
    },
    now: BASE_NOW + 25,
  }, envConfig);
  expect(finalReport.status).toBe(200);
  expect((await finalReport.json<{task: CliTaskView}>()).task).toMatchObject({
    status: "cancelled",
    finished_at: BASE_NOW + 25,
    exit_codes: {"0": 143, "1": 143},
    result_dir: "/mnt/share/lite-actions/results/alice/t-running/",
    stage_timings: {submit_sec: 4.2, stage_a_sec: 8.5, stage_b_sec: 12.1},
  });

  // Idempotent result_dir backfill on terminal task succeeds; changing terminal status fails (409)
  const backfill = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {status: "cancelled", stage_timings: {upload_sec: 1.4}},
    now: BASE_NOW + 30,
  }, envConfig);
  expect(backfill.status).toBe(200);
  const badTransition = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {status: "running"},
    now: BASE_NOW + 31,
  }, envConfig);
  expect(badTransition.status).toBe(409);

  // Resubmit by task_id and by version_id produce fresh task_ids preserving image/code/commands/version_id
  const cloneByTask = await request("/tasks/t-running/resubmit", {
    method: "POST",
    headers: nodeHeaders("alice"),
    now: BASE_NOW + 40,
  }, envConfig);
  expect(cloneByTask.status).toBe(201);
  const cloned1 = await cloneByTask.json<CliTaskView & {source_task_id: string}>();
  expect(cloned1.task_id).not.toBe("t-running");
  expect(cloned1).toMatchObject({
    source_task_id: "t-running",
    version_id: "ver222222222",
    status: "queued",
    user_id: "alice",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    result_dir: null,
  });

  const cloneByVersion = await request("/tasks/ver222222222/resubmit", {
    method: "POST",
    headers: nodeHeaders("bob"),
    now: BASE_NOW + 40,
  }, envConfig);
  expect(cloneByVersion.status).toBe(201);
  const cloned2 = await cloneByVersion.json<CliTaskView & {source_task_id: string}>();
  expect(cloned2.task_id).not.toBe(cloned1.task_id);
  expect(cloned2).toMatchObject({
    version_id: "ver222222222",
    user_id: "bob",
    status: "queued",
    queue_pos: 2,
  });

  // Task detail returns full cloned spec
  const detail = await request(`/tasks/${encodeURIComponent(cloned2.task_id)}`, {
    headers: nodeHeaders("bob"),
  }, envConfig);
  expect(detail.status).toBe(200);
  expect(await detail.json()).toMatchObject({
    task_id: cloned2.task_id,
    version_id: "ver222222222",
    commands: {
      "0": "benchmarks/online_pd_benchmark/kimi_k3/start_prefill.sh",
      "1": "benchmarks/online_pd_benchmark/kimi_k3/start_decode.sh",
    },
  });
});
