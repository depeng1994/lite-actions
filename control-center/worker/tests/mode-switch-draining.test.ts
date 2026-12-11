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
let eventSeq = 0;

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

const workerHb = (rev: number, act: number, ts = now) => request("/worker/heartbeat", {
  headers: {Authorization: `Bearer ${blueToken}`},
  data: {w: "blue", i: "deadbeef", ts, rev, sha: "1234567890abcdef", ok: 1, act, q: 0, eu: 0},
  now: ts,
}, config);

const hostHb = (pool: string, hostId: string, qrunRuntime: Record<string, unknown>, ts = now) => request("/host/heartbeat", {
  data: {pool, host_id: hostId, samples: [{ts, cards: [{d: 0, st: "idle"}]}], qrun_runtime: qrunRuntime},
  headers: {Authorization: `Bearer ${hostToken}`},
  now: ts,
}, config);

async function currentRev(cookie: string, ts: number) {
  return (await (await request("/admin/cluster", {cookie, now: ts}, config)).json<any>()).revision as number;
}

async function switchToLiteActions(cookie: string, baseRev: number, ts: number) {
  await publishOp(cookie, baseRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, ts);
  await applyPendingSyncs(ts);
  const res = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, ts + 1);
  expect(await res.json()).toMatchObject({ok: true, mode: "lite-actions"});
  await applyPendingSyncs(ts + 1);
  const rev = await currentRev(cookie, ts + 2);
  expect((await workerHb(rev, 0, ts + 2)).status).toBe(200);
  return rev;
}

async function emitTaskEvent(kind: "TU" | "TF", runId: string, caseId: string, ts: number, eventTs = ts) {
  const run = {provider: "github" as const, repo: "depeng1994/lite-actions", run_id: runId, attempt: 1};
  const identity = await taskIdentity(run, caseId, null, "blue");
  const event = kind === "TU"
    ? {
        s: ++eventSeq, t: "TU", ts: eventTs, p: run.provider, r: run.repo, run: run.run_id, att: run.attempt,
        cid: caseId, tid: identity.short_tid, lbl: caseId, k: "train", pool: "a5_400g_blue",
        req: [1, 8], ph: "RUNNING", a: [{h: host281, d: [0, 1, 2, 3, 4, 5, 6, 7]}],
        tm: {QUEUED: eventTs - 1, RUNNING: eventTs}, reliable: 1,
      }
    : {s: ++eventSeq, t: "TF", ts: eventTs, tid: identity.short_tid, st: "PASS", cv: 1, ec: 0};
  const res = await request("/worker/events", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {w: "blue", i: "deadbeef", ev: [event]},
    now: ts,
  }, config);
  expect(res.status).toBe(200);
  return identity;
}

beforeAll(async () => {
  await migrate();
  config.HOST_REPORTER_KEY_HASH = await hmac(bindings.KEY_PEPPER!, hostToken);
  config.WORKER_BLUE_KEY_HASH = await hmac(bindings.KEY_PEPPER!, blueToken);
  const raw = JSON.stringify(initialPools);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','bootstrap',1,NULL)").bind(await sha256(raw), raw).run();
  await db.prepare(`INSERT INTO workers(worker_id,instance_id,applied_rev,code_sha,health_ok,active_count,queued_count,last_heartbeat_at,last_egress_used,updated_at)
    VALUES('blue','deadbeef',1,'1234567890abcdef',1,0,0,?,0,?)`).bind(now, now).run();
});

test("draining_to_la requires strict mode='draining_to_la' host ack, zero active qrun jobs, and tracks host liveness", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));

  const {sync} = await publishOp(cookie, 1, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  });
  expect(sync.revision).toBe(2);
  await applyPendingSyncs(now + 1);

  // Stale mode="qrun" and un-upgraded mode=null heartbeats must NOT prematurely complete draining_to_la.
  for (const runtime of [{mode: "qrun", active_qrun_jobs: 0}, {active_qrun_jobs: 0}, {mode: "draining_to_la", active_qrun_jobs: 2}]) {
    const res = await hostHb("a5_400g_blue", host281, runtime, now + 5);
    expect(await res.json()).toMatchObject({ok: true, mode: "draining_to_la", qrun_only: true});
  }

  const adminDuring = await (await request("/admin/cluster", {cookie, now: now + 5}, config)).json<any>();
  expect(adminDuring.config.a5_400g_blue.nodes.find((n: any) => n.host_id === host281)).toMatchObject({
    scheduling_mode: "draining_to_la",
    mode_switch_supported: true,
    qrun_runtime: {mode: "draining_to_la", active_qrun_jobs: 2},
    health: {status: "ONLINE"},
  });

  // Unreachable draining_to_la/qrun node reports OFFLINE once host heartbeat expires (>90s), even while worker stays online.
  expect((await workerHb(2, 0, now + 100)).status).toBe(200);
  const adminStale = await (await request("/admin/cluster", {cookie, now: now + 100}, config)).json<any>();
  expect(adminStale.config.a5_400g_blue.nodes.find((n: any) => n.host_id === host281).health.status).toBe("OFFLINE");

  // Once host acknowledges draining_to_la with 0 active qrun jobs, transition completes automatically.
  const drainedHb = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 105);
  expect(await drainedHb.json()).toMatchObject({ok: true, mode: "lite-actions", qrun_only: false});
  const synced = await applyPendingSyncs(now + 106);
  expect(synced).toHaveLength(1);
  expect(synced[0].payload.revision).toBe(3);
  expect((await workerHb(3, 0, now + 106)).status).toBe(200);
});

test("draining_to_qrun preserves active LA lease until TF release and prevents dual-scheduler race", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const identity = await emitTaskEvent("TU", "9001", "case_000_mode_drain", now + 112);

  const {preview, sync} = await publishOp(cookie, 3, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 115);
  expect(preview.active_leases).toEqual([identity.task_uid]);
  expect(sync.revision).toBe(4);

  await applyPendingSyncs(now + 116);
  expect((await workerHb(4, 1, now + 116)).status).toBe(200);
  const hbWhileRunning = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 117);
  expect(await hbWhileRunning.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  await emitTaskEvent("TF", "9001", "case_000_mode_drain", now + 120);
  const hbAfterRelease = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 121);
  expect(await hbAfterRelease.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 122);
  expect((await workerHb(5, 0, now + 122)).status).toBe(200);
});

test("command-receipt APPLIED alone does not prematurely flip draining_to_qrun before post-apply heartbeat or snapshot", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));

  // Start draining_to_la then cancel back to qrun immediately.
  const {sync: drainStart} = await publishOp(cookie, await currentRev(cookie, now + 125), {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, now + 126);
  const {sync: cancelled} = await publishOp(cookie, drainStart.revision, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 127);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "qrun", active_qrun_jobs: 0}, now + 128)).json())
    .toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 128);
  expect((await workerHb(cancelled.revision, 0, now + 128)).status).toBe(200);

  // Switch to lite-actions, then initiate draining_to_qrun.
  const laRev = await switchToLiteActions(cookie, cancelled.revision, now + 130);
  const {sync: drainQrun} = await publishOp(cookie, laRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 133);

  // Command-receipt APPLIED alone (and a pre-TU heartbeat reporting act=1) must NOT prematurely flip to qrun.
  await applyPendingSyncs(now + 135);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 135)).json())
    .toMatchObject({ok: true, mode: "draining_to_qrun"});
  expect((await workerHb(drainQrun.revision, 1, now + 136)).status).toBe(200);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 136)).json())
    .toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Delayed TU arrives -> active lease blocks flip until TF completes.
  await emitTaskEvent("TU", "9002", "case_001_delayed_tu", now + 137, now + 134);
  expect((await workerHb(drainQrun.revision, 1, now + 138)).status).toBe(200);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 138)).json())
    .toMatchObject({ok: true, mode: "draining_to_qrun"});
  await emitTaskEvent("TF", "9002", "case_001_delayed_tu", now + 140);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 141)).json())
    .toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 141);

  // Post-apply snapshot also confirms idle draining_to_qrun -> qrun (after APPLIED alone held it back).
  const qrunRev = await currentRev(cookie, now + 142);
  expect((await workerHb(qrunRev, 0, now + 142)).status).toBe(200);
  const laRev2 = await switchToLiteActions(cookie, qrunRev, now + 143);
  await publishOp(cookie, laRev2, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 146);
  await applyPendingSyncs(now + 147);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 147)).json())
    .toMatchObject({ok: true, mode: "draining_to_qrun"});
  const snap = await request("/worker/snapshots", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {w: "blue", i: "deadbeef", sid: "abcdef0123", p: 1, n: 1, seq: eventSeq, kind: "task", items: []},
    now: now + 148,
  }, config);
  expect(snap.status).toBe(200);
  expect(await (await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 149)).json())
    .toMatchObject({ok: true, mode: "qrun", qrun_only: true});
});
