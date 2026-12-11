import {readFileSync} from "node:fs";
import {beforeAll, expect, test} from "vitest";
import type {ClusterPreview, ClusterSync} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {taskIdentity} from "../src/utils/taskIdentity";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const hostToken = "test-mode-switch-host-token-999999";
const blueToken = "test-mode-switch-blue-worker-key";
const config = {...bindings};
const host281 = "123.60.114.238:10281";
const now = Math.floor(Date.now() / 1000);

const repoPools = JSON.parse(
  readFileSync(new URL("../../../config/pools.json", import.meta.url), "utf8"),
) as Record<string, any>;

const initialPools = {
  ...repoPools,
  a5_400g_blue: {
    ...repoPools.a5_400g_blue,
    enabled: true,
    nodes: repoPools.a5_400g_blue.nodes.map((node: any) => ({
      ...node,
      allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
    })),
  },
};

async function publishOp(cookie: string, baseRevision: number, operation: Record<string, unknown>, ts = now) {
  const prevRes = await request("/admin/cluster/preview", {
    cookie, data: {base_revision: baseRevision, operation}, now: ts,
  }, config);
  expect(prevRes.status).toBe(200);
  const preview = await prevRes.json<ClusterPreview>();
  expect(preview.blocking_reasons ?? []).toEqual([]);
  expect(preview.drain_cancel_tasks).toEqual([]);
  const pubRes = await request("/admin/cluster/publish", {
    cookie, data: {base_revision: baseRevision, operation, preview_hash: preview.preview_hash}, now: ts,
  }, config);
  expect(pubRes.status).toBe(200);
  return {preview, sync: await pubRes.json<ClusterSync>()};
}

async function applyPendingSyncs(ts = now) {
  const cmdRes = await request("/worker/commands", {
    headers: {Authorization: `Bearer ${blueToken}`}, now: ts,
  }, config);
  expect(cmdRes.status).toBe(200);
  const {commands} = await cmdRes.json<{commands: Array<{cmd_id: string; cmd_type: string; payload: {revision: number}}>}>();
  for (const cmd of commands) {
    if (cmd.cmd_type !== "SYNC_CONFIG") continue;
    for (const status of ["ACKED", "APPLIED"] as const) {
      const receipt = await request("/worker/command-receipts", {
        headers: {Authorization: `Bearer ${blueToken}`},
        data: {cmd_id: cmd.cmd_id, status, rev: cmd.payload.revision},
        now: ts,
      }, config);
      expect(receipt.status).toBe(200);
    }
  }
  return commands;
}

const hostHb = (pool: string, hostId: string, qrunRuntime: Record<string, unknown>, ts = now) => request("/host/heartbeat", {
  data: {pool, host_id: hostId, samples: [{ts, cards: [{d: 0, st: "idle"}]}], qrun_runtime: qrunRuntime},
  headers: {Authorization: `Bearer ${hostToken}`},
  now: ts,
}, config);

beforeAll(async () => {
  await migrate();
  config.HOST_REPORTER_KEY_HASH = await hmac(bindings.KEY_PEPPER!, hostToken);
  config.WORKER_BLUE_KEY_HASH = await hmac(bindings.KEY_PEPPER!, blueToken);
  const raw = JSON.stringify(initialPools);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','bootstrap',1,NULL)").bind(await sha256(raw), raw).run();
  await db.prepare(`INSERT INTO workers(worker_id,instance_id,applied_rev,code_sha,health_ok,active_count,queued_count,last_heartbeat_at,last_egress_used,updated_at)
    VALUES('blue','deadbeef',1,'1234567890abcdef',1,0,0,?,0,?)`).bind(now, now).run();
});

test("repo pools config validates and draining_to_la waits for host ack and zero active qrun jobs", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));

  // Observe-only pool cannot switch to lite-actions; plain shared pool rejects host heartbeat.
  const obsReject = await request("/admin/cluster/preview", {
    cookie,
    data: {base_revision: 1, operation: {op: "SET_SCHEDULING_MODE", pool: "a5-private-blue", host_id: "123.60.114.238:10290", mode: "lite-actions"}},
    now,
  }, config);
  expect(obsReject.status).toBe(409);

  const plainHbReject = await hostHb("a3_shared_blue", "113.46.17.205:153", {mode: "lite-actions", active_qrun_jobs: 0});
  expect(plainHbReject.status).toBe(403);

  // Switch a5-281 from qrun -> lite-actions enters draining_to_la.
  const {sync} = await publishOp(cookie, 1, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  });
  expect(sync.revision).toBe(2);
  expect(sync.command_ids).toHaveLength(1);
  await applyPendingSyncs(now + 1);

  // Stale heartbeat reporting pre-drain mode="qrun" must NOT prematurely complete transition.
  const staleHb = await hostHb("a5_400g_blue", host281, {mode: "qrun", active_qrun_jobs: 0}, now + 2);
  expect(staleHb.status).toBe(200);
  expect(await staleHb.json()).toMatchObject({ok: true, mode: "draining_to_la", qrun_only: true});

  // Active qrun jobs remaining keeps the node in draining_to_la.
  const busyHb = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 2}, now + 5);
  expect(busyHb.status).toBe(200);
  expect(await busyHb.json()).toMatchObject({ok: true, mode: "draining_to_la", qrun_only: true});

  const adminDuring = await (await request("/admin/cluster", {cookie, now: now + 5}, config)).json<any>();
  const nodeDuring = adminDuring.config.a5_400g_blue.nodes.find((n: any) => n.host_id === host281);
  expect(nodeDuring).toMatchObject({
    scheduling_mode: "draining_to_la",
    mode_switch_supported: true,
    qrun_runtime: {mode: "draining_to_la", active_qrun_jobs: 2},
  });

  // Once host acknowledges draining_to_la with 0 active qrun jobs, transition completes automatically.
  const drainedHb = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 10);
  expect(drainedHb.status).toBe(200);
  expect(await drainedHb.json()).toMatchObject({ok: true, mode: "lite-actions", qrun_only: false});

  const synced = await applyPendingSyncs(now + 11);
  expect(synced).toHaveLength(1);
  expect(synced[0].payload.revision).toBe(3);
});

test("draining_to_qrun preserves active LA lease until TF release and prevents dual-scheduler race", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const run = {provider: "github" as const, repo: "depeng1994/lite-actions", run_id: "9001", attempt: 1};
  const caseId = "case_000_mode_drain";
  const identity = await taskIdentity(run, caseId, null, "blue");

  // Worker starts a running Lite Actions lease on a5-281.
  const startEv = await request("/worker/events", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {
      w: "blue", i: "deadbeef", ev: [
        {
          s: 1, t: "TU", ts: now + 12, p: run.provider, r: run.repo, run: run.run_id, att: run.attempt,
          cid: caseId, tid: identity.short_tid, lbl: "mode drain test", k: "train", pool: "a5_400g_blue",
          req: [1, 8], ph: "RUNNING", a: [{h: host281, d: [0, 1, 2, 3, 4, 5, 6, 7]}],
          tm: {QUEUED: now + 11, RUNNING: now + 12}, reliable: 1,
        },
      ],
    },
    now: now + 12,
  }, config);
  expect(startEv.status).toBe(200);

  // Admin initiates switch to qrun -> enters draining_to_qrun and reports the active lease in preview.
  const {preview, sync} = await publishOp(cookie, 3, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 15);
  expect(preview.active_leases).toEqual([identity.task_uid]);
  expect(sync.revision).toBe(4);

  // Worker applies draining_to_qrun, but active lease is still running -> stays draining_to_qrun.
  await applyPendingSyncs(now + 16);
  const hbWhileRunning = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 17);
  expect(await hbWhileRunning.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Worker reports TF (task finished) -> active leases drop to 0 -> auto-completes draining_to_qrun -> qrun.
  const finishEv = await request("/worker/events", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {
      w: "blue", i: "deadbeef", ev: [
        {s: 2, t: "TF", ts: now + 20, tid: identity.short_tid, st: "PASS", cv: 1, ec: 0},
      ],
    },
    now: now + 20,
  }, config);
  expect(finishEv.status).toBe(200);

  const hbAfterRelease = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 21);
  expect(await hbAfterRelease.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 22);
});

test("idle draining_to_qrun waits for worker SYNC_CONFIG APPLIED before opening qrun, and draining can be cancelled", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const currentRev = (await (await request("/admin/cluster", {cookie, now: now + 25}, config)).json<any>()).revision as number;

  // Start draining_to_la then cancel back to qrun immediately.
  const {sync: drainStart} = await publishOp(cookie, currentRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, now + 26);
  const {sync: cancelled} = await publishOp(cookie, drainStart.revision, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 27);
  const afterCancel = await hostHb("a5_400g_blue", host281, {mode: "qrun", active_qrun_jobs: 0}, now + 28);
  expect(await afterCancel.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 28);

  // Move to lite-actions with 0 active leases, then switch to qrun and verify qrun stays closed until worker APPLIED.
  const {sync: toDrainLa} = await publishOp(cookie, cancelled.revision, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, now + 30);
  await applyPendingSyncs(now + 30);
  const toLa = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 31);
  expect(await toLa.json()).toMatchObject({ok: true, mode: "lite-actions"});
  await applyPendingSyncs(now + 31);

  const laRev = (await (await request("/admin/cluster", {cookie, now: now + 32}, config)).json<any>()).revision as number;
  await publishOp(cookie, laRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 33);

  // Before worker confirms SYNC_CONFIG APPLIED, host heartbeat must NOT receive mode="qrun".
  const beforeApply = await hostHb("a5_400g_blue", host281, {mode: "lite-actions", active_qrun_jobs: 0}, now + 34);
  expect(await beforeApply.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Once worker applies SYNC_CONFIG with 0 active leases, draining_to_qrun auto-completes to qrun.
  await applyPendingSyncs(now + 35);
  const afterApply = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 36);
  expect(await afterApply.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
});
