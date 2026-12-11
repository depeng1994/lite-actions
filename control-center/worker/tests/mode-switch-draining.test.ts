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

const workerHb = (rev: number, act: number, ts = now) => request("/worker/heartbeat", {
  headers: {Authorization: `Bearer ${blueToken}`},
  data: {w: "blue", i: "deadbeef", ts, rev, sha: "1234567890abcdef", ok: 1, act, q: 0, eu: 0},
  now: ts,
}, config);

const workerEmptySnapshot = (sid: string, seq: number, ts = now) => request("/worker/snapshots", {
  headers: {Authorization: `Bearer ${blueToken}`},
  data: {w: "blue", i: "deadbeef", sid, p: 1, n: 1, seq, kind: "task", items: []},
  now: ts,
}, config);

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

test("draining_to_la requires strict mode='draining_to_la' host ack and zero active qrun jobs", async () => {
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

  // Un-upgraded host reporting mode=null (or omitted) with active_qrun_jobs=0 must NOT prematurely complete draining_to_la.
  const legacyHb = await hostHb("a5_400g_blue", host281, {active_qrun_jobs: 0}, now + 3);
  expect(legacyHb.status).toBe(200);
  expect(await legacyHb.json()).toMatchObject({ok: true, mode: "draining_to_la", qrun_only: true});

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
    health: {status: "ONLINE"},
  });

  // Unreachable draining_to_la node shows OFFLINE once host heartbeat goes stale (>90s), even when worker is online.
  expect((await workerHb(2, 0, now + 100)).status).toBe(200);
  const adminStale = await (await request("/admin/cluster", {cookie, now: now + 100}, config)).json<any>();
  const nodeStale = adminStale.config.a5_400g_blue.nodes.find((n: any) => n.host_id === host281);
  expect(nodeStale.health.status).toBe("OFFLINE");

  // Once host acknowledges draining_to_la with 0 active qrun jobs, transition completes automatically.
  const drainedHb = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 105);
  expect(drainedHb.status).toBe(200);
  expect(await drainedHb.json()).toMatchObject({ok: true, mode: "lite-actions", qrun_only: false});

  const synced = await applyPendingSyncs(now + 106);
  expect(synced).toHaveLength(1);
  expect(synced[0].payload.revision).toBe(3);
  expect((await workerHb(3, 0, now + 106)).status).toBe(200);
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
          s: 1, t: "TU", ts: now + 112, p: run.provider, r: run.repo, run: run.run_id, att: run.attempt,
          cid: caseId, tid: identity.short_tid, lbl: "mode drain test", k: "train", pool: "a5_400g_blue",
          req: [1, 8], ph: "RUNNING", a: [{h: host281, d: [0, 1, 2, 3, 4, 5, 6, 7]}],
          tm: {QUEUED: now + 111, RUNNING: now + 112}, reliable: 1,
        },
      ],
    },
    now: now + 112,
  }, config);
  expect(startEv.status).toBe(200);

  // Admin initiates switch to qrun -> enters draining_to_qrun and reports the active lease in preview.
  const {preview, sync} = await publishOp(cookie, 3, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 115);
  expect(preview.active_leases).toEqual([identity.task_uid]);
  expect(sync.revision).toBe(4);

  // Worker applies draining_to_qrun and heartbeats with the active lease -> stays draining_to_qrun.
  await applyPendingSyncs(now + 116);
  expect((await workerHb(4, 1, now + 116)).status).toBe(200);
  const hbWhileRunning = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 117);
  expect(await hbWhileRunning.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Worker reports TF (task finished) -> active leases drop to 0 -> auto-completes draining_to_qrun -> qrun.
  const finishEv = await request("/worker/events", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {
      w: "blue", i: "deadbeef", ev: [
        {s: 2, t: "TF", ts: now + 120, tid: identity.short_tid, st: "PASS", cv: 1, ec: 0},
      ],
    },
    now: now + 120,
  }, config);
  expect(finishEv.status).toBe(200);

  const hbAfterRelease = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 121);
  expect(await hbAfterRelease.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 122);
  expect((await workerHb(5, 0, now + 122)).status).toBe(200);
});

test("command-receipt APPLIED alone does not prematurely flip draining_to_qrun before post-apply heartbeat or snapshot", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const currentRev = (await (await request("/admin/cluster", {cookie, now: now + 125}, config)).json<any>()).revision as number;

  // Start draining_to_la then cancel back to qrun immediately.
  const {sync: drainStart} = await publishOp(cookie, currentRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, now + 126);
  const {sync: cancelled} = await publishOp(cookie, drainStart.revision, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 127);
  const afterCancel = await hostHb("a5_400g_blue", host281, {mode: "qrun", active_qrun_jobs: 0}, now + 128);
  expect(await afterCancel.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 128);
  expect((await workerHb(cancelled.revision, 0, now + 128)).status).toBe(200);

  // Move to lite-actions with 0 active leases, then switch to qrun.
  await publishOp(cookie, cancelled.revision, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, now + 130);
  await applyPendingSyncs(now + 130);
  const toLa = await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 131);
  expect(await toLa.json()).toMatchObject({ok: true, mode: "lite-actions"});
  await applyPendingSyncs(now + 131);
  const laRev = (await (await request("/admin/cluster", {cookie, now: now + 132}, config)).json<any>()).revision as number;
  expect((await workerHb(laRev, 0, now + 132)).status).toBe(200);

  const {sync: drainQrun} = await publishOp(cookie, laRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 133);

  // Before worker applies SYNC_CONFIG, host heartbeat must stay draining_to_qrun.
  const beforeApply = await hostHb("a5_400g_blue", host281, {mode: "lite-actions", active_qrun_jobs: 0}, now + 134);
  expect(await beforeApply.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Race: worker sends command-receipt APPLIED BEFORE a delayed TU event is ingested.
  // Command-receipt APPLIED alone MUST NOT prematurely flip draining_to_qrun -> qrun.
  await applyPendingSyncs(now + 135);
  const afterApplyOnly = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 135);
  expect(await afterApplyOnly.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Even a heartbeat reporting act=1 before the delayed TU arrives must NOT advance sync state or flip to qrun.
  expect((await workerHb(drainQrun.revision, 1, now + 136)).status).toBe(200);
  const beforeDelayedTu = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 136);
  expect(await beforeDelayedTu.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Delayed TU arrives from worker outbox -> active lease is recorded and keeps draining_to_qrun open.
  const run = {provider: "github" as const, repo: "depeng1994/lite-actions", run_id: "9002", attempt: 1};
  const caseId = "case_001_delayed_tu";
  const identity = await taskIdentity(run, caseId, null, "blue");
  const delayedTu = await request("/worker/events", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {
      w: "blue", i: "deadbeef", ev: [
        {
          s: 3, t: "TU", ts: now + 134, p: run.provider, r: run.repo, run: run.run_id, att: run.attempt,
          cid: caseId, tid: identity.short_tid, lbl: "delayed tu race", k: "train", pool: "a5_400g_blue",
          req: [1, 8], ph: "RUNNING", a: [{h: host281, d: [0, 1, 2, 3, 4, 5, 6, 7]}],
          tm: {QUEUED: now + 133, RUNNING: now + 134}, reliable: 1,
        },
      ],
    },
    now: now + 137,
  }, config);
  expect(delayedTu.status).toBe(200);
  expect((await workerHb(drainQrun.revision, 1, now + 138)).status).toBe(200);
  const whileDelayedActive = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 138);
  expect(await whileDelayedActive.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});

  // Once the delayed task finishes (TF) while worker is online and synced at draining_rev, transition completes to qrun.
  const delayedTf = await request("/worker/events", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {
      w: "blue", i: "deadbeef", ev: [
        {s: 4, t: "TF", ts: now + 140, tid: identity.short_tid, st: "PASS", cv: 1, ec: 0},
      ],
    },
    now: now + 140,
  }, config);
  expect(delayedTf.status).toBe(200);
  const afterDelayedRelease = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 141);
  expect(await afterDelayedRelease.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});
  await applyPendingSyncs(now + 141);

  // Post-apply snapshot also confirms idle draining_to_qrun -> qrun (after APPLIED alone held it back).
  const qrunRev = (await (await request("/admin/cluster", {cookie, now: now + 142}, config)).json<any>()).revision as number;
  expect((await workerHb(qrunRev, 0, now + 142)).status).toBe(200);
  await publishOp(cookie, qrunRev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "lite-actions",
  }, now + 143);
  await applyPendingSyncs(now + 143);
  await hostHb("a5_400g_blue", host281, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 144);
  await applyPendingSyncs(now + 144);
  const laRev2 = (await (await request("/admin/cluster", {cookie, now: now + 145}, config)).json<any>()).revision as number;
  expect((await workerHb(laRev2, 0, now + 145)).status).toBe(200);

  await publishOp(cookie, laRev2, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5_400g_blue", host_id: host281, mode: "qrun",
  }, now + 146);
  await applyPendingSyncs(now + 147);
  // APPLIED alone keeps draining_to_qrun.
  const heldBeforeSnap = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 147);
  expect(await heldBeforeSnap.json()).toMatchObject({ok: true, mode: "draining_to_qrun"});
  // Post-apply snapshot with 0 active tasks completes draining_to_qrun -> qrun.
  expect((await workerEmptySnapshot("abcdef0123", 4, now + 148)).status).toBe(200);
  const afterSnap = await hostHb("a5_400g_blue", host281, {mode: "draining_to_qrun", active_qrun_jobs: 0}, now + 149);
  expect(await afterSnap.json()).toMatchObject({ok: true, mode: "qrun", qrun_only: true});

  // Unreachable qrun-mode node reports OFFLINE once host heartbeat expires (>90s), even while worker stays online.
  expect((await workerHb(laRev2 + 2, 0, now + 250)).status).toBe(200);
  const clusterAfterStaleQrun = await (await request("/admin/cluster", {cookie, now: now + 250}, config)).json<any>();
  const qrunNode = clusterAfterStaleQrun.config.a5_400g_blue.nodes.find((n: any) => n.host_id === host281);
  expect(qrunNode.scheduling_mode).toBe("qrun");
  expect(qrunNode.health.status).toBe("OFFLINE");
});
