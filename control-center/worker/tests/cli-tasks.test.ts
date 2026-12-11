import {beforeAll, beforeEach, expect, test} from "vitest";
import type {Env} from "../src/router";
import type {SqlStatement, SqlStore} from "../src/storage/sqlStore";
import type {CliTaskView} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const NODE_TOKEN = "test-node-agent-credential-1234";
const BLUE_WORKER_TOKEN = "test-blue-worker-credential-5678";
const YELLOW_WORKER_TOKEN = "test-yellow-worker-credential-9012";
const BASE_NOW = 1_796_982_000;
const CANONICAL_DIGEST = "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567";

let envConfig: Env;
let adminCookie: string;

const DEFAULT_POOLS_CONFIG = {
  a5_400g_blue: {
    type: "ascend-a5",
    owner: "blue",
    enabled: true,
    process_indexing: "card",
    nodes: [],
  },
  a5_400g_yellow: {
    type: "ascend-a5",
    owner: "yellow",
    enabled: true,
    process_indexing: "card",
    nodes: [],
  },
};

async function seedPoolsConfig(pools: Record<string, unknown> = DEFAULT_POOLS_CONFIG) {
  await db.prepare("DELETE FROM pools_configs").run();
  const raw = JSON.stringify(pools);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','test',?,NULL)")
    .bind(await sha256(raw), raw, BASE_NOW).run();
}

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
    image_ref: `10.200.0.209:5000/a00888888/vllm-ascend@${CANONICAL_DIGEST}`,
    image_digest: CANONICAL_DIGEST,
    gitea_repo: "a00888888/vllm-ascend",
    git_ref: "refs/runs/20261211-093015-a00888888",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    commands: {
      "0": "benchmarks/online_pd_benchmark/kimi_k3/start_prefill.sh",
      "1": "benchmarks/online_pd_benchmark/kimi_k3/start_decode.sh",
    },
    env: {
      global: {
        MODEL_PATH: "/mnt/share_assets/models/Kimi-K3",
        SECRET_HINT: "keep-private",
      },
      nodes: {
        "0": {ROLE: "prefill"},
      },
    },
    stage_timings: {submit_ms: 4200},
    ...overrides,
  };
}

function nodeHeaders(userId?: string): Record<string, string> {
  return {
    Authorization: `Bearer ${NODE_TOKEN}`,
    ...(userId ? {"X-Lite-User-Id": userId} : {}),
  };
}

function workerHeaders(zone: "blue" | "yellow" = "blue"): Record<string, string> {
  return {Authorization: `Bearer ${zone === "blue" ? BLUE_WORKER_TOKEN : YELLOW_WORKER_TOKEN}`};
}

function interceptOnceBeforeRun(store: SqlStore, sqlMatch: RegExp, hook: () => Promise<void>): SqlStore {
  let fired = false;
  return {
    prepare(query: string): SqlStatement {
      const inner = store.prepare(query);
      if (!sqlMatch.test(query)) return inner;
      const wrapped: SqlStatement = {
        bind(...values: unknown[]) {
          inner.bind(...values);
          return wrapped;
        },
        first: (...args) => inner.first(...args),
        all: () => inner.all(),
        async run<T = unknown>() {
          if (!fired) {
            fired = true;
            await hook();
          }
          return inner.run<T>();
        },
      };
      return wrapped;
    },
    batch: statements => store.batch(statements),
    dbSizeBytes: () => store.dbSizeBytes(),
  };
}

beforeAll(async () => {
  await migrate();
  envConfig = {
    ...bindings,
    NODE_AGENT_KEY_HASH: await hmac(bindings.KEY_PEPPER!, NODE_TOKEN),
    WORKER_BLUE_KEY_HASH: await hmac(bindings.KEY_PEPPER!, BLUE_WORKER_TOKEN),
    WORKER_YELLOW_KEY_HASH: await hmac(bindings.KEY_PEPPER!, YELLOW_WORKER_TOKEN),
  };
  adminCookie = sessionCookie(await signIn());
});

beforeEach(async () => {
  await db.prepare("DELETE FROM cli_tasks").run();
  await seedPoolsConfig();
});

test("auth enforcement rejects forged credentials, mismatched user_id, and privilege escalation", async () => {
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

  const badBearer = await request("/tasks", {
    method: "POST",
    headers: {Authorization: "Bearer invalid-credential-0000", "X-Lite-User-Id": "a00888888"},
    data: makePayload(),
  }, envConfig);
  expect(badBearer.status).toBe(401);

  const mismatch = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("b00777777"),
    data: makePayload({user_id: "a00888888"}),
  }, envConfig);
  expect(mismatch.status).toBe(403);
  expect(await mismatch.json()).toMatchObject({code: "USER_MISMATCH"});

  const payloadNoUser = makePayload();
  delete (payloadNoUser as Record<string, unknown>).user_id;
  const missingUser = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders(),
    data: payloadNoUser,
  }, envConfig);
  expect(missingUser.status).toBe(400);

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

  const created = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("a00888888"),
    data: makePayload(),
    now: BASE_NOW,
  }, envConfig);
  expect(created.status).toBe(201);
  expect(await created.json<CliTaskView>()).toMatchObject({worker: "blue"});

  // Duplicate /tasks/:id/move-up route is removed; admin move-up rejects non-admin bearer
  const removedRoute = await request("/tasks/20261211-093015-a00888888/move-up", {
    method: "POST",
    headers: nodeHeaders("a00888888"),
  }, envConfig);
  expect(removedRoute.status).toBe(404);

  const nonAdminMove = await request("/admin/tasks/20261211-093015-a00888888/move-up", {
    method: "POST",
    headers: nodeHeaders("a00888888"),
  }, envConfig);
  expect(nonAdminMove.status).toBe(401);

  const publicRes = await request("/public/tasks", {}, envConfig);
  expect(publicRes.status).toBe(200);
  const publicBody = await publicRes.json<{tasks: CliTaskView[]}>();
  expect(publicBody.tasks).toHaveLength(1);
  expect(publicBody.tasks[0].worker).toBe("blue");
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
  expect(firstTask).toMatchObject({task_id: "t-alice-1", shape: "2x8", status: "queued", queue_pos: 1, worker: "blue"});

  const retry = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-alice-1", user_id: "alice", task_name: "run-1"}),
    now: BASE_NOW + 1,
  }, envConfig);
  expect(retry.status).toBe(200);
  expect((await retry.json<CliTaskView>()).task_id).toBe("t-alice-1");

  const hijack = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("bob"),
    data: makePayload({task_id: "t-alice-1", user_id: "bob", task_name: "hijack"}),
    now: BASE_NOW + 2,
  }, envConfig);
  expect(hijack.status).toBe(409);

  for (const n of [2, 3, 4]) {
    const res = await request("/tasks", {
      method: "POST",
      headers: nodeHeaders("alice"),
      data: makePayload({task_id: `t-alice-${n}`, user_id: "alice", task_name: `run-${n}`}),
      now: BASE_NOW + n,
    }, envConfig);
    expect(res.status).toBe(201);
  }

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

  const bobTask = await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("bob"),
    data: makePayload({task_id: "t-bob-1", user_id: "bob", task_name: "bob-run"}),
    now: BASE_NOW + 6,
  }, envConfig);
  expect(bobTask.status).toBe(201);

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

  const dispatchable = await (await request("/worker/tasks?status=queued&dispatchable=1", {
    headers: workerHeaders(),
  }, envConfig)).json<{tasks: CliTaskView[]; user_running_counts: Record<string, number>}>();
  expect(dispatchable.user_running_counts).toEqual({alice: 2});
  expect(dispatchable.tasks.map(t => t.task_id)).toEqual(["t-bob-1"]);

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

  const move1 = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 10}, envConfig);
  expect(move1.status).toBe(200);
  expect(await move1.json()).toMatchObject({status: "APPLIED", from_pos: 3, to_pos: 2, swapped_task_id: "q-2"});

  const move2 = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 11}, envConfig);
  expect(move2.status).toBe(200);
  expect(await move2.json()).toMatchObject({status: "APPLIED", from_pos: 2, to_pos: 1, swapped_task_id: "q-1"});

  const noop = await request("/admin/tasks/q-3/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 12}, envConfig);
  expect(noop.status).toBe(200);
  expect(await noop.json()).toMatchObject({status: "NOOP", reason: "ALREADY_AT_HEAD"});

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

  // Both ?user= and ?user_id= filters preserve the real pool queue_pos
  for (const query of ["/tasks?user=u2", "/tasks?user_id=u2"]) {
    const u2Only = await (await request(query, {headers: nodeHeaders("u2")}, envConfig)).json<{tasks: CliTaskView[]}>();
    expect(u2Only.tasks).toHaveLength(1);
    expect(u2Only.tasks[0]).toMatchObject({task_id: "q-2", queue_pos: 3, can_move_up: true});
  }

  // Concurrent status change on predecessor during move-up aborts cleanly with 409 without corrupting queue_priority
  const q1Before = await db.prepare("SELECT queue_priority FROM cli_tasks WHERE task_id='q-1'").first<number>("queue_priority");
  const q2Before = await db.prepare("SELECT queue_priority FROM cli_tasks WHERE task_id='q-2'").first<number>("queue_priority");
  const racedEnv: Env = {
    ...envConfig,
    DB: interceptOnceBeforeRun(db, /UPDATE cli_tasks[\s\S]*SET queue_priority/, async () => {
      await db.prepare("UPDATE cli_tasks SET status='running', updated_at=? WHERE task_id='q-1'")
        .bind(BASE_NOW + 19).run();
    }),
  };
  const racedMove = await request("/admin/tasks/q-2/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 20}, racedEnv);
  expect(racedMove.status).toBe(409);
  expect(await racedMove.json()).toMatchObject({code: "TASK_STATE_CONFLICT"});
  expect(await db.prepare("SELECT queue_priority FROM cli_tasks WHERE task_id='q-1'").first<number>("queue_priority")).toBe(q1Before);
  expect(await db.prepare("SELECT queue_priority FROM cli_tasks WHERE task_id='q-2'").first<number>("queue_priority")).toBe(q2Before);

  // Moving a running task fails with 409 TASK_NOT_QUEUED
  const moveRunning = await request("/admin/tasks/q-1/move-up", {method: "POST", cookie: adminCookie, now: BASE_NOW + 21}, envConfig);
  expect(moveRunning.status).toBe(409);
  expect(await moveRunning.json()).toMatchObject({code: "TASK_NOT_QUEUED"});
});

test("owner/admin cancel handshake, worker reporting, CAS cancelling race, and resubmit by task_id or version_id", async () => {
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-queued", user_id: "alice", version_id: "a1b2c3d4e5f6"}),
    now: BASE_NOW,
  }, envConfig);
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-running", user_id: "alice", version_id: "112233445566"}),
    now: BASE_NOW + 1,
  }, envConfig);

  const forbidden = await request("/tasks/t-queued/cancel", {
    method: "POST",
    headers: nodeHeaders("bob"),
    now: BASE_NOW + 2,
  }, envConfig);
  expect(forbidden.status).toBe(403);

  const cancelQueued = await request("/tasks/t-queued/cancel", {
    method: "POST",
    headers: nodeHeaders("alice"),
    now: BASE_NOW + 3,
  }, envConfig);
  expect(cancelQueued.status).toBe(200);
  expect((await cancelQueued.json<{task: CliTaskView}>()).task).toMatchObject({
    task_id: "t-queued", status: "cancelled", finished_at: BASE_NOW + 3,
  });

  await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {
      status: "running",
      allocated_nodes: ["server5", "server9"],
      stage_timings: {stage_a_ms: 8500},
    },
    now: BASE_NOW + 10,
  }, envConfig);

  // Simulate true concurrent cancel between reportWorkerCliTask's SELECT and UPDATE:
  // optimistic CAS WHERE task_id=? AND status=? must re-read and preserve cancelling!
  const casRaceEnv: Env = {
    ...envConfig,
    DB: interceptOnceBeforeRun(db, /UPDATE cli_tasks[\s\S]*WHERE task_id=\? AND status=\?/, async () => {
      await db.prepare("UPDATE cli_tasks SET status='cancelling', updated_at=? WHERE task_id='t-running'")
        .bind(BASE_NOW + 15).run();
    }),
  };
  const racingReport = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {status: "running", stage_timings: {stage_b_ms: 12100}},
    now: BASE_NOW + 16,
  }, casRaceEnv);
  expect(racingReport.status).toBe(200);
  expect(await racingReport.json()).toMatchObject({
    cancel_requested: true,
    task: {status: "cancelling", stage_timings: {submit_ms: 4200, stage_a_ms: 8500, stage_b_ms: 12100}},
  });

  // Worker confirms cancelled with both rank and host_id exit_codes keys
  const finalReport = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {
      status: "cancelled",
      exit_codes: {"0": 143, "10.200.0.209:22": 143},
      result_dir: "/mnt/share/lite-actions/results/alice/t-running/",
    },
    now: BASE_NOW + 25,
  }, envConfig);
  expect(finalReport.status).toBe(200);
  expect((await finalReport.json<{task: CliTaskView}>()).task).toMatchObject({
    status: "cancelled",
    finished_at: BASE_NOW + 25,
    exit_codes: {"0": 143, "10.200.0.209:22": 143},
    result_dir: "/mnt/share/lite-actions/results/alice/t-running/",
    stage_timings: {submit_ms: 4200, stage_a_ms: 8500, stage_b_ms: 12100},
  });

  // Idempotent backfill on terminal task succeeds; changing terminal status fails (409)
  const backfill = await request("/worker/tasks/t-running/report", {
    method: "POST",
    headers: workerHeaders(),
    data: {status: "cancelled", stage_timings: {stage_c_ms: 1400}},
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

  // Resubmit by task_id and by hex version_id produce fresh task_ids preserving spec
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
    version_id: "112233445566",
    status: "queued",
    user_id: "alice",
    git_commit: "d0f4a9e11234567890abcdef1234567890abcdef",
    result_dir: null,
  });

  const cloneByVersion = await request("/tasks/112233445566/resubmit", {
    method: "POST",
    headers: nodeHeaders("bob"),
    now: BASE_NOW + 40,
  }, envConfig);
  expect(cloneByVersion.status).toBe(201);
  const cloned2 = await cloneByVersion.json<CliTaskView & {source_task_id: string}>();
  expect(cloned2.task_id).not.toBe(cloned1.task_id);
  expect(cloned2).toMatchObject({
    version_id: "112233445566",
    user_id: "bob",
    status: "queued",
    queue_pos: 2,
  });

  const detail = await request(`/tasks/${encodeURIComponent(cloned2.task_id)}`, {
    headers: nodeHeaders("bob"),
  }, envConfig);
  expect(detail.status).toBe(200);
  expect(await detail.json()).toMatchObject({
    task_id: cloned2.task_id,
    version_id: "112233445566",
    commands: {
      "0": "benchmarks/online_pd_benchmark/kimi_k3/start_prefill.sh",
      "1": "benchmarks/online_pd_benchmark/kimi_k3/start_decode.sh",
    },
  });
});

test("cross-zone isolation enforces pool ownership and fails closed without published cluster config", async () => {
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-blue-1", user_id: "alice", pool: "a5_400g_blue"}),
    now: BASE_NOW,
  }, envConfig);
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("bob"),
    data: makePayload({task_id: "t-yellow-1", user_id: "bob", pool: "a5_400g_yellow"}),
    now: BASE_NOW + 1,
  }, envConfig);

  // Each worker only sees tasks from pools it owns, with worker owner attached
  const blueList = await (await request("/worker/tasks", {headers: workerHeaders("blue")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(blueList.tasks.map(t => [t.task_id, t.worker])).toEqual([["t-blue-1", "blue"]]);

  const yellowList = await (await request("/worker/tasks", {headers: workerHeaders("yellow")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(yellowList.tasks.map(t => [t.task_id, t.worker])).toEqual([["t-yellow-1", "yellow"]]);

  // Explicit cross-zone pool query returns empty
  const blueAskYellow = await (await request("/worker/tasks?pool=a5_400g_yellow", {headers: workerHeaders("blue")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(blueAskYellow.tasks).toEqual([]);

  // Cross-zone GET and POST report are rejected with 403 FORBIDDEN_POOL_OWNER
  const crossGet = await request("/worker/tasks/t-yellow-1", {headers: workerHeaders("blue")}, envConfig);
  expect(crossGet.status).toBe(403);
  expect(await crossGet.json()).toMatchObject({code: "FORBIDDEN_POOL_OWNER"});

  const crossReport = await request("/worker/tasks/t-yellow-1/report", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {status: "running"},
    now: BASE_NOW + 5,
  }, envConfig);
  expect(crossReport.status).toBe(403);
  expect(await crossReport.json()).toMatchObject({code: "FORBIDDEN_POOL_OWNER"});

  // Same-zone GET succeeds and attaches worker owner
  const ownGet = await request("/worker/tasks/t-yellow-1", {headers: workerHeaders("yellow")}, envConfig);
  expect(ownGet.status).toBe(200);
  expect(await ownGet.json<CliTaskView>()).toMatchObject({task_id: "t-yellow-1", worker: "yellow"});

  // Fail closed when no pools_configs revision has been published yet
  await db.prepare("DELETE FROM pools_configs").run();
  const noConfigList = await (await request("/worker/tasks", {headers: workerHeaders("blue")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(noConfigList.tasks).toEqual([]);
  const noConfigReport = await request("/worker/tasks/t-blue-1/report", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {status: "running"},
    now: BASE_NOW + 6,
  }, envConfig);
  expect(noConfigReport.status).toBe(403);
  expect(await noConfigReport.json()).toMatchObject({code: "FORBIDDEN_POOL_OWNER"});
});

test("worker report preserves 1999B body limit and rejects canonical schema violations on submit", async () => {
  await request("/tasks", {
    method: "POST",
    headers: nodeHeaders("alice"),
    data: makePayload({task_id: "t-limit-1", user_id: "alice"}),
    now: BASE_NOW,
  }, envConfig);

  // Oversized worker report (>1999B) is rejected with 413 BODY_TOO_LARGE
  const oversized = await request("/worker/tasks/t-limit-1/report", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {
      status: "running",
      allocated_nodes: Array.from({length: 40}, (_, i) => `10.200.0.${i + 1}:22-node-padding-xxxxxxxxxxxxxxxxxxxx`),
    },
    now: BASE_NOW + 1,
  }, envConfig);
  expect(oversized.status).toBe(413);
  expect(await oversized.json()).toMatchObject({code: "BODY_TOO_LARGE"});

  // Canonical schema validation rejects malformed fields
  const invalidCases: Array<[string, Record<string, unknown>]> = [
    ["task_id with dot", {task_id: "20261211.bad.id"}],
    ["non-hex version_id", {task_id: "t-bad-1", version_id: "ver222222222"}],
    ["short image_digest", {task_id: "t-bad-2", image_digest: "sha256:abcdef123456"}],
    ["tag-only image_ref", {task_id: "t-bad-3", image_ref: "10.200.0.209:5000/a/b:latest"}],
    ["double digest image_ref", {task_id: "t-bad-4", image_ref: `10.200.0.209:5000/a/b@${CANONICAL_DIGEST}@${CANONICAL_DIGEST}`}],
    ["short git_commit", {task_id: "t-bad-5", git_commit: "abcdef1"}],
    ["non-runs git_ref", {task_id: "t-bad-6", git_ref: "refs/heads/main"}],
    ["nnodes > 16", {task_id: "t-bad-7", nnodes: 17}],
    ["ngpus_per_node > 16", {task_id: "t-bad-8", ngpus_per_node: 17}],
    ["timeout_minute > 240", {task_id: "t-bad-9", timeout_minute: 241}],
    ["array commands", {task_id: "t-bad-10", commands: ["echo hi", "echo hi"]}],
    ["missing rank command", {task_id: "t-bad-11", nnodes: 2, commands: {"0": "echo hi"}}],
    ["gitea_repo path traversal", {task_id: "t-bad-12", gitea_repo: "alice/..bad"}],
  ];
  for (const [label, overrides] of invalidCases) {
    const res = await request("/tasks", {
      method: "POST",
      headers: nodeHeaders("alice"),
      data: makePayload({user_id: "alice", ...overrides}),
      now: BASE_NOW + 2,
    }, envConfig);
    expect(res.status, label).toBe(400);
  }
});

test("worker telemetry ingest accepts provider=lite-cli and kind=cli across TU, QP, TF, and snapshots", async () => {
  await db.prepare("DELETE FROM worker_event_dedup").run();
  await db.prepare("DELETE FROM worker_ingest_state").run();
  await db.prepare("DELETE FROM snapshot_staging").run();
  await db.prepare("DELETE FROM queue_orders").run();
  await db.prepare("DELETE FROM tasks_active").run();
  await db.prepare("DELETE FROM task_index").run();
  await db.prepare("DELETE FROM workflow_runs").run();
  await db.prepare("DELETE FROM workers").run();

  const instance = "a1b2c3d4";
  const hb = await request("/worker/heartbeat", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {w: "blue", i: instance, rev: 1, ok: 1, act: 1, q: 1},
    now: BASE_NOW,
  }, envConfig);
  expect(hb.status).toBe(200);

  const taskId = "20261211-093015-a00888888";
  const repo = "a00888888/vllm-ascend";
  const caseId = "case_000_cli_task";
  // Must match Python ci_core/router.py: f"{provider}:{repo}:{run_id}:{attempt}:{case_id}"
  const keyHash = await sha256(`lite-cli:${repo}:${taskId}:1:${caseId}`);
  const expectedTid = keyHash.slice(0, 12);
  const expectedTaskUid = `t_${keyHash.slice(0, 32)}`;

  const tuEvent = {
    s: 1,
    t: "TU",
    tid: expectedTid,
    p: "lite-cli",
    r: repo,
    run: taskId,
    att: 1,
    cid: caseId,
    lbl: "base-accuracy",
    k: "cli",
    pool: "a5_400g_blue",
    req: [2, 8],
    ph: "QUEUED",
    ts: BASE_NOW,
    tm: {QUEUED: BASE_NOW},
    reliable: 1,
    vid: "7c1e9a0b42d3",
  };
  const qpEvent = {
    s: 2,
    t: "QP",
    ts: BASE_NOW + 1,
    pool: "a5_400g_blue",
    k: "cli",
    v: 1,
    rev: 1,
    last: 1,
    items: [{tid: expectedTid, pos: 0, ix: [[0]]}],
  };
  const evRes = await request("/worker/events", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {w: "blue", i: instance, ev: [tuEvent, qpEvent]},
    now: BASE_NOW + 2,
  }, envConfig);
  expect(evRes.status).toBe(200);
  expect(await evRes.json()).toMatchObject({ok: true, need_snapshot: false});

  // Snapshot containing cli task & cli queue must also succeed
  const snapTask = await request("/worker/snapshots", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {
      w: "blue",
      i: instance,
      sid: "1234567890",
      n: 2,
      p: 1,
      seq: 2,
      kind: "task",
      items: [tuEvent],
    },
    now: BASE_NOW + 3,
  }, envConfig);
  expect(snapTask.status).toBe(200);

  const snapQueue = await request("/worker/snapshots", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {
      w: "blue",
      i: instance,
      sid: "1234567890",
      n: 2,
      p: 2,
      seq: 2,
      kind: "queue",
      items: [{pool: "a5_400g_blue", k: "cli", v: 2, rev: 1, items: [{tid: expectedTid, pos: 0, ix: [[0]]}]}],
    },
    now: BASE_NOW + 4,
  }, envConfig);
  expect(snapQueue.status).toBe(200);
  expect(await snapQueue.json()).toMatchObject({ok: true, complete: true});

  // TF finishes the cli task cleanly
  const tfRes = await request("/worker/events", {
    method: "POST",
    headers: workerHeaders("blue"),
    data: {
      w: "blue",
      i: instance,
      ev: [{s: 3, t: "TF", tid: expectedTid, st: "PASS", cv: 1, ec: 0, ts: BASE_NOW + 20, tm: {RUNNING: BASE_NOW + 5}}],
    },
    now: BASE_NOW + 21,
  }, envConfig);
  expect(tfRes.status).toBe(200);
  const indexed = await db.prepare("SELECT provider, kind, status FROM task_index WHERE task_uid=?")
    .bind(expectedTaskUid).first<{provider: string; kind: string; status: string}>();
  expect(indexed).toEqual({provider: "lite-cli", kind: "cli", status: "PASS"});

  // Public board read endpoints handle ingested lite-cli records cleanly
  expect((await request("/public/timeline", {now: BASE_NOW + 22}, envConfig)).status).toBe(200);
  expect((await request("/public/workflows", {now: BASE_NOW + 22}, envConfig)).status).toBe(200);
});
