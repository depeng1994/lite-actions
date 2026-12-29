import {beforeAll, beforeEach, expect, test} from "vitest";
import type {Context, Env} from "../src/router";
import {moveCliTaskUp, resolveEffectiveTimeoutLimitMin} from "../src/services/tasks";
import type {SqlStore} from "../src/storage/sqlStore";
import type {CliTaskView, Timeline} from "../src/types/api";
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
  "a5-share-blue": {type: "ascend-a5", owner: "blue", enabled: true, process_indexing: "card", nodes: []},
  a5_400g_yellow: {type: "ascend-a5", owner: "yellow", enabled: true, process_indexing: "card", nodes: []},
};

function makePayload(overrides: Record<string, unknown> = {}) {
  return {
    task_id: "20261211-093015-a00888888",
    version_id: "7c1e9a0b42d3",
    task_name: "base-accuracy",
    pool: "a5-share-blue",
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
  expect(await midReport.json()).toEqual({ok: true, status: "cancelling", cancel_requested: true, timeout_minute: 30, admin_timeout_minute: null, timeout_change_count: 0});

  // Terminal worker report completes cancellation.
  const finalReport = await request("/worker/tasks/t-cancel-r/report", {
    headers: workerHeaders("blue"),
    data: {status: "cancelled", exit_codes: {"0": 130, "1": 130}},
    now: BASE_NOW + 5,
  }, envConfig);
  expect(await finalReport.json()).toEqual({ok: true, status: "cancelled", cancel_requested: false, timeout_minute: 30, admin_timeout_minute: null, timeout_change_count: 0});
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

  const {tasks} = await (await request("/public/tasks?pool=a5-share-blue", {}, envConfig)).json<{tasks: CliTaskView[]}>();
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

  // Non-owner cannot resubmit another user's task by task_id or version_id.
  expect((await request("/tasks/t-orig-1/resubmit", {
    headers: hostHeaders("bob"), data: {}, now: BASE_NOW + 25,
  }, envConfig)).status).toBe(403);
  expect((await request("/tasks/deadbeef1234/resubmit", {
    headers: hostHeaders("bob"), data: {}, now: BASE_NOW + 26,
  }, envConfig)).status).toBe(403);

  // Admin can resubmit on behalf of the original owner.
  const adminResub = await request("/tasks/t-orig-1/resubmit", {
    cookie: adminCookie, data: {task_id: "t-admin-resub-1"}, now: BASE_NOW + 30,
  }, envConfig);
  expect(adminResub.status).toBe(201);
  expect(await adminResub.json<CliTaskView>()).toMatchObject({task_id: "t-admin-resub-1", user_id: "alice"});
});

test("enforces worker pool ownership isolation while exposing public queue read fields", async () => {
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
  expect(pubList.tasks[0].commands).toBeDefined();
  expect(pubList.tasks[0].env).toBeDefined();

  const workerGet = await (await request("/worker/tasks/t-yellow-1", {headers: workerHeaders("yellow")}, envConfig)).json<CliTaskView>();
  expect(workerGet.commands).toBeDefined();
  expect(workerGet.env).toBeDefined();
});

test("moveCliTaskUp conflict leaves zero partial writes and no duplicate queue_priority", async () => {
  for (let i = 1; i <= 3; i += 1) {
    expect((await request("/tasks", {
      headers: hostHeaders("alice"),
      data: makePayload({task_id: `t-race-${i}`}),
      now: BASE_NOW + i,
    }, envConfig)).status).toBe(201);
  }
  let raceInjected = false;
  const racingDb: SqlStore = {
    prepare(query: string) {
      const stmt = db.prepare(query);
      if (!query.includes("UPDATE cli_tasks") || raceInjected) return stmt;
      return {
        bind(...values: unknown[]) {
          const bound = stmt.bind(...values);
          return {
            ...bound,
            async run() {
              raceInjected = true;
              // Simulate predecessor claimed concurrently between SELECT and UPDATE.
              await db.prepare("UPDATE cli_tasks SET status='staging' WHERE task_id='t-race-2'").run();
              return bound.run();
            },
          };
        },
        first: stmt.first.bind(stmt),
        all: stmt.all.bind(stmt),
        run: stmt.run.bind(stmt),
      };
    },
    batch: db.batch.bind(db),
    dbSizeBytes: db.dbSizeBytes.bind(db),
  };
  const ctx = {
    env: {...envConfig, DB: racingDb},
    now: BASE_NOW + 100,
    principal: {username: "super", role: "super"},
    request: new Request("https://control.test/api/v1/admin/tasks/t-race-3/move-up", {method: "POST"}),
    url: new URL("https://control.test/api/v1/admin/tasks/t-race-3/move-up"),
    params: {id: "t-race-3"},
  } as unknown as Context;

  await expect(moveCliTaskUp(ctx, "t-race-3")).rejects.toMatchObject({status: 409, code: "TASK_STATE_CONFLICT"});
  const rows = (await db.prepare("SELECT task_id, status, queue_priority FROM cli_tasks ORDER BY task_id")
    .all<{task_id: string; status: string; queue_priority: number}>()).results;
  expect(rows).toEqual([
    {task_id: "t-race-1", status: "queued", queue_priority: 1},
    {task_id: "t-race-2", status: "staging", queue_priority: 2},
    {task_id: "t-race-3", status: "queued", queue_priority: 3},
  ]);
});

test("cli task timeout clamps at dispatch time by busy/idle policy (22:00-09:00 & Sunday idle)", async () => {
  const policy = {day_timeout_min: 30, night_timeout_min: 120, night_start_hour: 22, night_end_hour: 9};
  const busyNow = Math.floor(Date.parse("2026-12-17T09:22:00+08:00") / 1000); // Thursday 09:22 (busy)
  const idleMorning = Math.floor(Date.parse("2026-12-17T08:30:00+08:00") / 1000); // Thursday 08:30 (idle)
  const idleNight = Math.floor(Date.parse("2026-12-17T22:05:00+08:00") / 1000); // Thursday 22:05 (idle)
  const idleSunday = Math.floor(Date.parse("2026-12-20T14:00:00+08:00") / 1000); // Sunday 14:00 (all-day idle)
  expect(resolveEffectiveTimeoutLimitMin(policy, busyNow)).toBe(30);
  expect(resolveEffectiveTimeoutLimitMin(policy, idleMorning)).toBe(120);
  expect(resolveEffectiveTimeoutLimitMin(policy, idleNight)).toBe(120);
  expect(resolveEffectiveTimeoutLimitMin(policy, idleSunday)).toBe(120);
  expect(resolveEffectiveTimeoutLimitMin({...policy, night_start_hour: 9, night_end_hour: 9}, idleSunday)).toBe(30);

  await db.prepare(
    "INSERT INTO pools_configs (revision, sha256, config_json, created_by, created_at) VALUES (2, 'sha-pol', ?, 'admin', ?)",
  ).bind(
    JSON.stringify({"a5-share-blue": {...DEFAULT_POOLS_CONFIG["a5-share-blue"], qrun_policy: policy}}),
    idleMorning,
  ).run();

  // Submitted during idle (08:30) with 118m, kept as 118m while queued, then clamped to 30m when dispatched during busy (09:22).
  const subIdle = await request("/tasks", {
    method: "POST", headers: hostHeaders("u_to1"), data: makePayload({task_id: "t-idle-to-busy", timeout_minute: 118}), now: idleMorning,
  }, envConfig);
  expect(subIdle.status).toBe(201);
  expect((await subIdle.json<CliTaskView>()).timeout_minute).toBe(118);

  const dispatchBusy = await request("/worker/tasks/t-idle-to-busy/report", {
    method: "POST", headers: workerHeaders("blue"), data: {status: "staging"}, now: busyNow,
  }, envConfig);
  expect(dispatchBusy.status).toBe(200);
  expect((await dispatchBusy.json<{timeout_minute: number}>()).timeout_minute).toBe(30);
  const afterBusy = await request("/tasks/t-idle-to-busy", {headers: hostHeaders("u_to1"), now: busyNow}, envConfig);
  expect((await afterBusy.json<CliTaskView>()).timeout_minute).toBe(30);

  // Resubmitting a busy-clamped task preserves original requested_timeout_minute (118m) and honors 118m on Sunday dispatch.
  const resubResp = await request("/tasks/t-idle-to-busy/resubmit", {
    method: "POST", headers: hostHeaders("u_to1"), data: {task_id: "t-resub-sun"}, now: busyNow,
  }, envConfig);
  expect(resubResp.status).toBe(201);
  expect((await resubResp.json<CliTaskView>()).timeout_minute).toBe(118);
  const dispatchResub = await request("/worker/tasks/t-resub-sun/report", {
    method: "POST", headers: workerHeaders("blue"), data: {status: "staging"}, now: idleSunday,
  }, envConfig);
  expect(dispatchResub.status).toBe(200);
  expect((await dispatchResub.json<{timeout_minute: number}>()).timeout_minute).toBe(118);

  // Returning a clamped staging task back to queued restores requested_timeout_minute (118m).
  const requeueBusy = await request("/worker/tasks/t-idle-to-busy/report", {
    method: "POST", headers: workerHeaders("blue"), data: {status: "queued"}, now: busyNow + 1,
  }, envConfig);
  expect(requeueBusy.status).toBe(200);
  expect((await requeueBusy.json<{timeout_minute: number}>()).timeout_minute).toBe(118);

  // Submitted during busy (09:22) with 90m is NOT prematurely clamped, and honors 90m when dispatched on Sunday afternoon.
  const subBusy = await request("/tasks", {
    method: "POST", headers: hostHeaders("u_to2"), data: makePayload({task_id: "t-busy-to-sun", timeout_minute: 90}), now: busyNow,
  }, envConfig);
  expect(subBusy.status).toBe(201);
  expect((await subBusy.json<CliTaskView>()).timeout_minute).toBe(90);

  const dispatchSun = await request("/worker/tasks/t-busy-to-sun/report", {
    method: "POST", headers: workerHeaders("blue"), data: {status: "staging"}, now: idleSunday,
  }, envConfig);
  expect(dispatchSun.status).toBe(200);
  expect((await dispatchSun.json<{timeout_minute: number}>()).timeout_minute).toBe(90);

  // 300m request dispatched during idle clamps to idle ceiling (120m).
  await request("/tasks", {
    method: "POST", headers: hostHeaders("u_to3"), data: makePayload({task_id: "t-idle-clamp", timeout_minute: 300}), now: busyNow,
  }, envConfig);
  const dispatchIdle = await request("/worker/tasks/t-idle-clamp/report", {
    method: "POST", headers: workerHeaders("blue"), data: {status: "staging"}, now: idleNight,
  }, envConfig);
  expect((await dispatchIdle.json<{timeout_minute: number}>()).timeout_minute).toBe(120);

  // Omitted timeout defaults to 15m; if pool busy ceiling is 10m, dispatch clamps default 15m -> 10m; /public/cluster exposes qrun_policy.
  const tightPolicy = {day_timeout_min: 10, night_timeout_min: 60, night_start_hour: 22, night_end_hour: 9};
  await db.prepare(
    "INSERT INTO pools_configs (revision, sha256, config_json, created_by, created_at) VALUES (3, 'sha-pol3', ?, 'admin', ?)",
  ).bind(
    JSON.stringify({"a5-share-blue": {...DEFAULT_POOLS_CONFIG["a5-share-blue"], qrun_policy: tightPolicy}}),
    busyNow + 1,
  ).run();
  const defPayload = makePayload({task_id: "t-to-tight"});
  delete (defPayload as Record<string, unknown>).timeout_minute;
  const tightSub = await request("/tasks", {
    method: "POST", headers: hostHeaders("u_to4"), data: defPayload, now: busyNow + 1,
  }, envConfig);
  expect((await tightSub.json<CliTaskView>()).timeout_minute).toBe(15);
  const tightDispatch = await request("/worker/tasks/t-to-tight/report", {
    method: "POST", headers: workerHeaders("blue"), data: {status: "staging"}, now: busyNow + 2,
  }, envConfig);
  expect((await tightDispatch.json<{timeout_minute: number}>()).timeout_minute).toBe(10);

  const pubResp = await request("/public/cluster", {headers: hostHeaders()}, envConfig);
  expect(pubResp.status).toBe(200);
  const pubBody = await pubResp.json<{config: Record<string, {qrun_policy?: unknown}>}>();
  expect(pubBody.config["a5-share-blue"]?.qrun_policy).toEqual(tightPolicy);
});

test("timeline projects active and historical CLI tasks as LEASED solid blocks even when NPU probe reports idle", async () => {
  const host275 = "123.60.114.238:10275";
  const host283 = "123.60.114.238:10283";
  const multiHost = "113.46.17.205:153";
  const poolsCfg = {
    "a5-share-blue": {
      type: "ascend-a5", owner: "blue", enabled: true, visibility: "authenticated", process_indexing: "card",
      nodes: [
        {host_id: host275, allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}]},
        {host_id: host283, allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}]},
      ],
    },
    a3_public_blue: {
      type: "ascend-a3", owner: "blue", enabled: true, visibility: "public", process_indexing: "card-die",
      nodes: [
        {
          host_id: multiHost,
          allocation_groups: [
            {devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true},
            {devices: [8, 9, 10, 11, 12, 13, 14, 15], verified: true},
          ],
        },
      ],
    },
  };
  const cfgJson = JSON.stringify(poolsCfg);
  await db.prepare("DELETE FROM pools_configs").run();
  await db.prepare("INSERT INTO pools_configs VALUES(2,?,?, '{}','test',?,NULL)")
    .bind(await sha256(cfgJson), cfgJson, BASE_NOW).run();
  await db.prepare("DELETE FROM workers").run();
  await db.prepare(`INSERT INTO workers(
      worker_id,instance_id,applied_rev,code_sha,health_ok,active_count,queued_count,last_heartbeat_at,last_egress_used,updated_at
    ) VALUES('blue','inst-blue',2,'sha-blue',1,0,0,?,0,?)`)
    .bind(BASE_NOW + 300, BASE_NOW + 300).run();
  await db.prepare("DELETE FROM device_group_states").run();
  // Host collector reports NPU idle on 10283 while a CPU-only CLI probe task is running there.
  await db.prepare(`INSERT INTO device_group_states(
      worker_id,pool_name,host_id,devices_json,occupancy_state,probe_at,quarantined,updated_at
    ) VALUES('blue','a5-share-blue',?,'[0,1,2,3,4,5,6,7]','idle',?,0,?)`)
    .bind(host283, BASE_NOW + 295, BASE_NOW + 295).run();

  // 1. Active single-node CLI task on 10283 (CPU-only probe, zero NPU occupancy).
  await request("/tasks", {
    headers: hostHeaders("z00894965"),
    data: makePayload({
      task_id: "20261218-130544-z00894965-ccb4", task_name: "bf-probe",
      gitea_repo: "z00894965/bf-probe-repo", nnodes: 1, ngpus_per_node: 8, timeout_minute: 4,
      commands: {"0": "sleep 120"},
    }),
    now: BASE_NOW,
  }, envConfig);
  expect((await request("/worker/tasks/20261218-130544-z00894965-ccb4/report", {
    headers: workerHeaders("blue"),
    data: {status: "running", allocated_nodes: [host283]},
    now: BASE_NOW + 180,
  }, envConfig)).status).toBe(200);

  // 2. Finished 2-node CLI task on 10275 + 10283 within history window.
  await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({task_id: "t-cli-hist-2n", task_name: "hist-16p", nnodes: 2, ngpus_per_node: 8}),
    now: BASE_NOW - 1000,
  }, envConfig);
  await request("/worker/tasks/t-cli-hist-2n/report", {
    headers: workerHeaders("blue"),
    data: {status: "running", allocated_nodes: [host275, host283]},
    now: BASE_NOW - 900,
  }, envConfig);
  await request("/worker/tasks/t-cli-hist-2n/report", {
    headers: workerHeaders("blue"),
    data: {status: "passed", allocated_nodes: [host275, host283], exit_codes: {"0": 0, "1": 0}},
    now: BASE_NOW - 300,
  }, envConfig);

  // 3. Two active 8P CLI tasks on a public 2-group host: later-started t-pub-g1 has live evidence
  // on group 0 (0-7), while earlier-started t-pub-g0 has no NPU evidence; two-pass assignment must
  // place t-pub-g1 on 0-7 and t-pub-g0 on 8-15 without stacking.
  for (const [id, ts] of [["t-pub-g0", BASE_NOW + 100], ["t-pub-g1", BASE_NOW + 120]] as const) {
    await request("/tasks", {
      headers: hostHeaders("bob"),
      data: makePayload({
        task_id: id, task_name: id, pool: "a3_public_blue", nnodes: 1, ngpus_per_node: 8, commands: {"0": "echo ok"},
      }),
      now: ts,
    }, envConfig);
    await request(`/worker/tasks/${id}/report`, {
      headers: workerHeaders("blue"),
      data: {status: "running", allocated_nodes: [multiHost]},
      now: ts + 5,
    }, envConfig);
  }
  await db.prepare(`INSERT INTO device_group_states(
      worker_id,pool_name,host_id,devices_json,occupancy_state,probe_at,quarantined,occupants_json,updated_at
    ) VALUES('blue','a3_public_blue',?,'[0,1,2,3,4,5,6,7]','busy',?,0,?,?)`)
    .bind(
      multiHost,
      BASE_NOW + 295,
      JSON.stringify([{username: "bob", container_name: "la-t-pub-g1-n0", cards: [0, 1, 2, 3, 4, 5, 6, 7]}]),
      BASE_NOW + 295,
    ).run();

  const adminHist = await (await request("/admin/timeline?history_hours=72", {
    cookie: adminCookie, now: BASE_NOW + 300,
  }, envConfig)).json<Timeline>();
  const a5Pool = adminHist.workers.find(w => w.worker_id === "blue")?.pools.find(p => p.pool_name === "a5-share-blue");
  const node275 = a5Pool?.nodes.find(n => n.host_id === host275);
  const node283 = a5Pool?.nodes.find(n => n.host_id === host283);
  expect(node283?.device_groups[0].state).toBe("LEASED");
  expect(node283?.device_groups[0].solid_blocks).toEqual(expect.arrayContaining([
    expect.objectContaining({task_uid: "cli:20261218-130544-z00894965-ccb4", group_count: 1, is_primary_row: true, total_cards: 8}),
    expect.objectContaining({task_uid: "cli:t-cli-hist-2n", group_count: 2, total_cards: 16}),
  ]));
  expect(node275?.device_groups[0].solid_blocks).toEqual(expect.arrayContaining([
    expect.objectContaining({task_uid: "cli:t-cli-hist-2n", group_count: 2, total_cards: 16}),
  ]));
  const activeCli = adminHist.cli_tasks?.find(t => t.task_id === "20261218-130544-z00894965-ccb4");
  expect(activeCli).toMatchObject({
    task_name: "bf-probe",
    user_id: "z00894965",
    gitea_repo: "z00894965/bf-probe-repo",
    worker_id: "blue",
    pool: "a5-share-blue",
    status: "running",
    started_at: BASE_NOW + 180,
    finished_at: null,
  });
  expect(activeCli?.allocation).toEqual([
    expect.objectContaining({node_ref: node283?.node_ref, host_id: host283, devices: [0, 1, 2, 3, 4, 5, 6, 7]}),
  ]);
  const histCli = adminHist.cli_tasks?.find(t => t.task_id === "t-cli-hist-2n");
  expect(histCli?.allocation).toHaveLength(2);

  // Two active 8P CLI tasks on 2-group node occupy distinct groups: evidence-backed t-pub-g1 takes 0-7, t-pub-g0 takes 8-15.
  const a3Pool = adminHist.workers.find(w => w.worker_id === "blue")?.pools.find(p => p.pool_name === "a3_public_blue");
  const a3Node = a3Pool?.nodes[0];
  expect(a3Node?.device_groups.map(g => g.state)).toEqual(["LEASED", "LEASED"]);
  expect(adminHist.cli_tasks?.find(t => t.task_id === "t-pub-g1")?.allocation[0].devices).toEqual([0, 1, 2, 3, 4, 5, 6, 7]);
  expect(adminHist.cli_tasks?.find(t => t.task_id === "t-pub-g0")?.allocation[0].devices).toEqual([8, 9, 10, 11, 12, 13, 14, 15]);

  // history_hours=0 includes active CLI tasks only (no finished history CLI tasks).
  const adminLive = await (await request("/admin/timeline", {
    cookie: adminCookie, now: BASE_NOW + 300,
  }, envConfig)).json<Timeline>();
  expect(adminLive.cli_tasks?.map(t => t.task_id).sort()).toEqual([
    "20261218-130544-z00894965-ccb4", "t-pub-g0", "t-pub-g1",
  ]);

  // Public timeline excludes authenticated-pool CLI tasks and masks host IPs on public pools.
  const pubTimeline = await (await request("/public/timeline?history_hours=72", {
    now: BASE_NOW + 300,
  }, envConfig)).json<Timeline>();
  expect(pubTimeline.cli_tasks?.map(t => t.task_id).sort()).toEqual(["t-pub-g0", "t-pub-g1"]);
  const pubCli = pubTimeline.cli_tasks?.find(t => t.task_id === "t-pub-g0");
  const pubA3Node = pubTimeline.workers.find(w => w.worker_id === "blue")?.pools.find(p => p.pool_name === "a3_public_blue")?.nodes[0];
  expect(pubCli?.allocation[0].node_ref).toBe(pubA3Node?.node_ref);
  expect(pubCli?.allocation[0].host_id).toBeUndefined();
  expect(pubCli?.allocation[0].display_host_id).toBe("113.xxx.xxx.205:153");
  expect((pubCli as unknown as Record<string, unknown>).commands).toBeUndefined();
  expect((pubCli as unknown as Record<string, unknown>).env).toBeUndefined();
});

test("aligns CLI submission validation with worker contract (allows multiline commands, rejects worker-invalid payloads)", async () => {
  const multiline = await request("/tasks", {
    headers: hostHeaders("z00841254"),
    data: makePayload({
      task_id: "20261219-193031-z00841254-ok01",
      nnodes: 1,
      commands: {"0": "bash -lc '\n\tset -euo pipefail\n\techo ok\n'"},
      env: {global: {EMPTY_OK: "", MODEL_PATH: "/mnt/share/m"}, nodes: {"0": {ROLE: "prefill"}}},
    }),
    now: BASE_NOW,
  }, envConfig);
  expect(multiline.status).toBe(201);

  const invalidCases: Array<[string, Record<string, unknown>]> = [
    ["nul_in_cmd", {nnodes: 1, commands: {"0": "echo a\x00b"}, env: {}}],
    ["cr_in_cmd", {nnodes: 1, commands: {"0": "echo a\rb"}, env: {}}],
    ["uppercase_pool", {pool: "A5-share-blue"}],
    ["dot_pool", {pool: "a5.share"}],
    ["bad_env_key", {env: {global: {"1BAD": "v"}}}],
    ["forbidden_env_key", {env: {global: {BASH_ENV: "/tmp/x"}}}],
    ["bash_func_env_key", {env: {global: {"BASH_FUNC_foo": "bar"}}}],
    ["cmd_subst_env_val", {env: {global: {FOO: "$(id)"}}}],
    ["backtick_env_val", {env: {global: {FOO: "`date`"}}}],
    ["newline_env_val", {env: {global: {FOO: "a\nb"}}}],
    ["node_env_rank_oob", {nnodes: 1, commands: {"0": "echo ok"}, env: {nodes: {"1": {A: "1"}}}}],
    ["too_many_env_keys", {env: {global: Object.fromEntries(Array.from({length: 129}, (_, i) => [`K${i}`, "1"]))}}],
    ["submit_ms_overflow", {stage_timings: {submit_ms: 3_600_001}}],
    ["trailing_nl_task_name", {task_name: "ok\n"}],
    ["image_digest_mismatch", {image_digest: "sha256:" + "0".repeat(64)}],
  ];

  for (const [label, overrides] of invalidCases) {
    const res = await request("/tasks", {
      headers: hostHeaders("z00841254"),
      data: makePayload({task_id: `20261219-bad-${label}`, ...overrides}),
      now: BASE_NOW,
    }, envConfig);
    expect(res.status, label).toBe(400);
  }

  // resubmit rejects non-string task_name with 400 (matching submitCliTask).
  const badResubmit = await request("/tasks/20261219-193031-z00841254-ok01/resubmit", {
    headers: hostHeaders("z00841254"),
    data: {task_name: 123},
    now: BASE_NOW + 10,
  }, envConfig);
  expect(badResubmit.status).toBe(400);
});

test("admin final timeout overrides busy policy & user timeout, restores on clear, and records atomic history under CAS race", async () => {
  // Busy window: 2026-12-17 10:00 Beijing (day_timeout_min=30, night_timeout_min=180).
  const busyNow = Math.floor(Date.parse("2026-12-17T02:00:00Z") / 1000);
  await db.prepare("INSERT INTO pools_configs(revision,sha256,config_json,created_by,created_at) VALUES(2,'sha2',?,'admin',?)")
    .bind(JSON.stringify({
      "a5-share-blue": {
        type: "ascend-a5", owner: "blue", enabled: true, visibility: "authenticated", process_indexing: "card",
        qrun_policy: {day_timeout_min: 30, night_timeout_min: 180, night_start_hour: 22, night_end_hour: 9},
        nodes: [{host_id: "10.0.0.1:22", ssh: "root@10.0.0.1", device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
          allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}]}],
      },
    }), busyNow - 10).run();

  expect((await request("/tasks", {
    headers: hostHeaders("alice"),
    data: makePayload({task_id: "t-adm-to-1", timeout_minute: 60}),
    now: busyNow,
  }, envConfig)).status).toBe(201);

  // 1. Unauthenticated caller cannot set admin timeout.
  expect((await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", data: {timeout_minute: 120}, now: busyNow + 1,
  }, envConfig)).status).toBe(401);

  // 2. Queued task: admin sets 120m (exceeding busy ceiling 30m and user request 60m).
  const set1 = await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", cookie: adminCookie, data: {timeout_minute: 120}, now: busyNow + 2,
  }, envConfig);
  expect(set1.status).toBe(200);
  expect(await set1.json()).toMatchObject({
    ok: true, status: "APPLIED",
    task: {admin_timeout_minute: 120, admin_timeout_by: "super", timeout_change_count: 1},
  });

  // Same value is NOOP and does not append history.
  const noop = await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", cookie: adminCookie, data: {timeout_minute: 120}, now: busyNow + 3,
  }, envConfig);
  expect(await noop.json()).toMatchObject({ok: true, status: "NOOP", task: {timeout_change_count: 1}});

  // 3. Entering staging/running during busy window honors admin_timeout_minute (120m, not clamped to 30m).
  const enterStaging = await request("/worker/tasks/t-adm-to-1/report", {
    headers: workerHeaders("blue"),
    data: {status: "staging", allocated_nodes: ["10.0.0.1:22"]},
    now: busyNow + 10,
  }, envConfig);
  expect(await enterStaging.json()).toMatchObject({ok: true, status: "staging", timeout_minute: 120, admin_timeout_minute: 120});
  await request("/worker/tasks/t-adm-to-1/report", {
    headers: workerHeaders("blue"),
    data: {status: "running"},
    now: busyNow + 20,
  }, envConfig);

  // 4. Mid-run shorten to 45m while injecting a concurrent worker report to force CAS retry (zero orphan rows).
  let raceInjected = false;
  const racingDb: SqlStore = {
    prepare(query: string) {
      return db.prepare(query);
    },
    async batch(statements) {
      if (!raceInjected) {
        raceInjected = true;
        await db.prepare("UPDATE cli_tasks SET updated_at=? WHERE task_id=?")
          .bind(busyNow + 600, "t-adm-to-1").run();
      }
      return db.batch(statements);
    },
    dbSizeBytes: () => db.dbSizeBytes(),
  };
  const raceEnv = {...envConfig, DB: racingDb};
  const set2 = await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", cookie: adminCookie, data: {timeout_minute: 45}, now: busyNow + 610,
  }, raceEnv);
  expect(set2.status).toBe(200);
  expect(await set2.json()).toMatchObject({
    ok: true, status: "APPLIED",
    task: {timeout_minute: 45, admin_timeout_minute: 45, timeout_change_count: 2},
  });
  const workerTasks = await (await request("/worker/tasks", {headers: workerHeaders("blue")}, envConfig)).json<{tasks: CliTaskView[]}>();
  expect(workerTasks.tasks[0]).toMatchObject({task_id: "t-adm-to-1", timeout_minute: 45, admin_timeout_minute: 45});

  // 5. Clear admin override while running: restores min(requested=60, busy_limit@started_at=30) = 30.
  const clear = await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", cookie: adminCookie, data: {timeout_minute: null}, now: busyNow + 670,
  }, envConfig);
  expect(clear.status).toBe(200);
  expect(await clear.json()).toMatchObject({
    ok: true, status: "APPLIED",
    task: {timeout_minute: 30, admin_timeout_minute: null, admin_timeout_by: null, timeout_change_count: 3},
  });

  // 6. Anonymous reader fetches detail and sees exact 3-step history (no orphan from CAS retry).
  const pubDetail = await (await request("/public/cli-tasks/t-adm-to-1", {}, envConfig)).json<CliTaskView>();
  expect(pubDetail.timeout_change_count).toBe(3);
  expect(pubDetail.timeout_changes).toHaveLength(3);
  expect(pubDetail.timeout_changes).toMatchObject([
    {actor_username: "super", task_status: "queued", from_admin_minute: null, to_admin_minute: 120, from_effective_minute: 30, to_effective_minute: 120, elapsed_sec: null},
    {actor_username: "super", task_status: "running", from_admin_minute: 120, to_admin_minute: 45, from_effective_minute: 120, to_effective_minute: 45, elapsed_sec: 600},
    {actor_username: "super", task_status: "running", from_admin_minute: 45, to_admin_minute: null, from_effective_minute: 45, to_effective_minute: 30, elapsed_sec: 660},
  ]);

  // Audit logs contain exactly 3 SET_TASK_TIMEOUT records.
  const auditCount = await db.prepare("SELECT COUNT(*) AS c FROM audit_logs WHERE action='SET_TASK_TIMEOUT' AND target_id='t-adm-to-1'").first<number>("c");
  expect(auditCount).toBe(3);

  // 7. Cancelling and terminal tasks reject timeout edits with 409 TASK_STATE_CONFLICT.
  await request("/tasks/t-adm-to-1/cancel", {method: "POST", cookie: adminCookie, now: busyNow + 680}, envConfig);
  expect((await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", cookie: adminCookie, data: {timeout_minute: 90}, now: busyNow + 685,
  }, envConfig)).status).toBe(409);
  await request("/worker/tasks/t-adm-to-1/report", {
    headers: workerHeaders("blue"), data: {status: "cancelled"}, now: busyNow + 700,
  }, envConfig);
  expect((await request("/admin/tasks/t-adm-to-1/timeout", {
    method: "POST", cookie: adminCookie, data: {timeout_minute: 90}, now: busyNow + 710,
  }, envConfig)).status).toBe(409);

  // 8. Authenticated pool remains hidden on /public/cluster (pool board unchanged).
  const pubCluster = await (await request("/public/cluster", {}, envConfig)).json<{config: Record<string, unknown>}>();
  expect(pubCluster.config["a5-share-blue"]).toBeUndefined();
});
