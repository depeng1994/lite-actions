import {beforeAll, expect, test} from "vitest";
import type {ClusterPreview, ClusterSync} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const hostToken = "test-mode-switch-host-token-999999";
const blueToken = "test-mode-switch-blue-worker-key";
const config = {...bindings};
const host281 = "123.60.114.238:10281";
const now = Math.floor(Date.now() / 1000);
const DIGEST = "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567";

const INITIAL_POOLS = {
  "a5-share-blue": {
    type: "ascend-a5",
    owner: "blue",
    enabled: true,
    visibility: "authenticated",
    process_indexing: "card",
    scheduling_mode: "lite-actions",
    nodes: [
      {
        host_id: host281,
        ssh: "a5-281",
        host_ssh: "a5-281",
        node_ip: "10.200.0.51",
        network_interface: "bond0",
        occupancy_policy: "wait",
        scheduling_mode: "qrun",
        assets_group: "211",
        device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
        allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
        machine_fingerprint: "a".repeat(64),
      },
    ],
  },
};

async function publishOp(cookie: string, baseRevision: number, operation: Record<string, unknown>, ts = now) {
  const prevRes = await request("/admin/cluster/preview", {
    cookie, data: {base_revision: baseRevision, operation}, now: ts,
  }, config);
  expect(prevRes.status).toBe(200);
  const preview = await prevRes.json<ClusterPreview>();
  const pubRes = await request("/admin/cluster/publish", {
    cookie, data: {base_revision: baseRevision, operation, preview_hash: preview.preview_hash}, now: ts,
  }, config);
  expect(pubRes.status).toBe(200);
  return pubRes.json<ClusterSync>();
}

const workerHb = (rev: number, act: number, ts = now) => request("/worker/heartbeat", {
  headers: {Authorization: `Bearer ${blueToken}`},
  data: {w: "blue", i: "deadbeef", ts, rev, sha: "1234567890abcdef", ok: 1, act, q: 0, eu: 0},
  now: ts,
}, config);

const hostHb = (qrunRuntime: Record<string, unknown>, ts = now) => request("/host/heartbeat", {
  data: {pool: "a5-share-blue", host_id: host281, samples: [{ts, cards: [{d: 0, st: "idle"}]}], qrun_runtime: qrunRuntime},
  headers: {Authorization: `Bearer ${hostToken}`},
  now: ts,
}, config);

const currentRev = async (cookie: string, ts: number) =>
  (await (await request("/admin/cluster", {cookie, now: ts}, config)).json<{revision: number}>()).revision;

beforeAll(async () => {
  await migrate();
  config.HOST_REPORTER_KEY_HASH = await hmac(bindings.KEY_PEPPER!, hostToken);
  config.WORKER_BLUE_KEY_HASH = await hmac(bindings.KEY_PEPPER!, blueToken);
  const raw = JSON.stringify(INITIAL_POOLS);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','bootstrap',1,NULL)").bind(await sha256(raw), raw).run();
  await db.prepare(`INSERT INTO workers(worker_id,instance_id,applied_rev,code_sha,health_ok,active_count,queued_count,last_heartbeat_at,last_egress_used,updated_at)
    VALUES('blue','deadbeef',1,'1234567890abcdef',1,0,0,?,0,?)`).bind(now, now).run();
});

test("qrun -> draining_to_la waits for mode='draining_to_la' and active_qrun_jobs=0 before switching to lite-actions", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  await publishOp(cookie, 1, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host281, mode: "lite-actions",
  });

  // Still draining while qrun jobs > 0 or host hasn't acked draining_to_la yet.
  for (const rt of [{mode: "draining_to_la", active_qrun_jobs: 2}, {mode: "qrun", active_qrun_jobs: 0}]) {
    const res = await hostHb(rt, now + 5);
    expect(await res.json()).toMatchObject({ok: true, mode: "draining_to_la", qrun_only: true});
  }

  // Host confirms draining_to_la with 0 active qrun jobs -> transitions to lite-actions.
  const drained = await hostHb({mode: "draining_to_la", active_qrun_jobs: 0}, now + 10);
  expect(await drained.json()).toMatchObject({ok: true, mode: "lite-actions", qrun_only: false});
});

test("lite-actions -> draining_to_qrun holds until worker applies latest rev and active cli_tasks drain", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const rev0 = await currentRev(cookie, now + 20);

  // Submit and start a CLI task leased on host281.
  expect((await request("/tasks", {
    headers: {Authorization: `Bearer ${hostToken}`, "X-Lite-User-Id": "u1"},
    data: {
      task_id: "t-drain-1", version_id: "a1b2c3d4e5f6", task_name: "drain-job", pool: "a5-share-blue",
      nnodes: 1, ngpus_per_node: 8, timeout_minute: 30,
      image_ref: `10.200.0.209:5000/u1/vllm@${DIGEST}`, image_digest: DIGEST,
      gitea_repo: "u1/vllm", git_ref: "refs/runs/t-drain-1", git_commit: "b".repeat(40),
      commands: {"0": "bash run.sh"}, env: {},
    },
    now: now + 21,
  }, config)).status).toBe(201);
  expect((await request("/worker/tasks/t-drain-1/report", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {status: "running", allocated_nodes: [host281]},
    now: now + 22,
  }, config)).status).toBe(200);

  // Active CLI task projects single-group A5 node as LEASED and blocks delete preview with active_leases.
  const clusterSnap = await (await request("/admin/cluster", {cookie, now: now + 22}, config)).json<{
    config: {"a5-share-blue": {nodes: Array<{active_la_leases: number; allocation_groups: Array<{occupancy_state: string}>}>}};
  }>();
  expect(clusterSnap.config["a5-share-blue"].nodes[0].active_la_leases).toBe(1);
  expect(clusterSnap.config["a5-share-blue"].nodes[0].allocation_groups[0].occupancy_state).toBe("LEASED");
  const activePreview = await (await request("/admin/cluster/preview", {
    cookie,
    data: {base_revision: rev0, operation: {op: "DELETE_NODE", pool: "a5-share-blue", host_id: host281}},
    now: now + 22,
  }, config)).json<ClusterPreview>();
  expect(activePreview.active_leases).toContain("cli:t-drain-1");
  expect(activePreview.blocking_reasons).toContain("ACTIVE_LEASES_REMAINING");

  // Initiate draining_to_qrun.
  const sync = await publishOp(cookie, rev0, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host281, mode: "qrun",
  }, now + 23);

  // Heartbeat with applied_rev < latest OR active CLI lease still held keeps draining_to_qrun.
  await workerHb(rev0, 1, now + 24);
  expect(await (await hostHb({mode: "lite-actions", active_qrun_jobs: 0}, now + 25)).json()).toMatchObject({mode: "draining_to_qrun"});
  await workerHb(sync.revision, 1, now + 26);
  expect(await (await hostHb({mode: "lite-actions", active_qrun_jobs: 0}, now + 27)).json()).toMatchObject({mode: "draining_to_qrun"});

  // Finish CLI task -> next worker heartbeat with applied_rev >= latest completes transition to qrun.
  expect((await request("/worker/tasks/t-drain-1/report", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {status: "passed", exit_codes: {"0": 0}},
    now: now + 28,
  }, config)).status).toBe(200);
  const hb = await workerHb(sync.revision, 0, now + 29);
  expect(await hb.json()).toMatchObject({ok: true, latest_revision: sync.revision + 1});
  expect(await (await hostHb({mode: "lite-actions", active_qrun_jobs: 0}, now + 30)).json()).toMatchObject({
    ok: true, mode: "qrun", qrun_only: true,
  });

  // Queued CLI task in pool blocks DELETE_NODE/DELETE_POOL with QUEUED_TASKS_REMAINING.
  const revAfter = await currentRev(cookie, now + 31);
  expect((await request("/tasks", {
    headers: {Authorization: `Bearer ${hostToken}`, "X-Lite-User-Id": "u1"},
    data: {
      task_id: "t-queued-block-1", version_id: "a1b2c3d4e5f7", task_name: "queued-job", pool: "a5-share-blue",
      nnodes: 1, ngpus_per_node: 8, timeout_minute: 30,
      image_ref: `10.200.0.209:5000/u1/vllm@${DIGEST}`, image_digest: DIGEST,
      gitea_repo: "u1/vllm", git_ref: "refs/runs/t-queued-block-1", git_commit: "c".repeat(40),
      commands: {"0": "bash run.sh"}, env: {},
    },
    now: now + 32,
  }, config)).status).toBe(201);
  const queuedPreview = await (await request("/admin/cluster/preview", {
    cookie,
    data: {base_revision: revAfter, operation: {op: "DELETE_NODE", pool: "a5-share-blue", host_id: host281}},
    now: now + 33,
  }, config)).json<ClusterPreview>();
  expect(queuedPreview.blocking_reasons).toContain("QUEUED_TASKS_REMAINING");
});

test("3-state transitions: qrun -> draining_to_manual -> manual -> lite-actions -> draining_to_manual -> manual -> qrun", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  let rev = await currentRev(cookie, now + 40);

  // qrun -> draining_to_manual holds while qrun jobs remain or host hasn't acked draining_to_manual.
  const toManualFromQrun = await publishOp(cookie, rev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host281, mode: "manual",
  }, now + 41);
  rev = toManualFromQrun.revision;
  for (const rt of [{mode: "draining_to_manual", active_qrun_jobs: 1}, {mode: "qrun", active_qrun_jobs: 0}]) {
    expect(await (await hostHb(rt, now + 42)).json()).toMatchObject({ok: true, mode: "draining_to_manual", qrun_only: false});
  }
  // Host confirms draining_to_manual with 0 active qrun jobs -> transitions immediately to manual.
  expect(await (await hostHb({mode: "draining_to_manual", active_qrun_jobs: 0}, now + 43)).json()).toMatchObject({
    ok: true, mode: "manual", qrun_only: false,
  });

  // manual -> lite-actions is immediate.
  rev = await currentRev(cookie, now + 44);
  const toLa = await publishOp(cookie, rev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host281, mode: "lite-actions",
  }, now + 45);
  expect(await (await hostHb({mode: "manual", active_qrun_jobs: 0}, now + 46)).json()).toMatchObject({
    ok: true, mode: "lite-actions", qrun_only: false,
  });
  await workerHb(toLa.revision, 0, now + 47);

  // Start an active CLI lease on host281, then initiate lite-actions -> draining_to_manual.
  expect((await request("/tasks", {
    headers: {Authorization: `Bearer ${hostToken}`, "X-Lite-User-Id": "u1"},
    data: {
      task_id: "t-manual-drain-1", version_id: "d1e2f3a4b5c6", task_name: "manual-drain-job", pool: "a5-share-blue",
      nnodes: 1, ngpus_per_node: 8, timeout_minute: 30,
      image_ref: `10.200.0.209:5000/u1/vllm@${DIGEST}`, image_digest: DIGEST,
      gitea_repo: "u1/vllm", git_ref: "refs/runs/t-manual-drain-1", git_commit: "d".repeat(40),
      commands: {"0": "bash run.sh"}, env: {},
    },
    now: now + 48,
  }, config)).status).toBe(201);
  expect((await request("/worker/tasks/t-manual-drain-1/report", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {status: "running", allocated_nodes: [host281]},
    now: now + 49,
  }, config)).status).toBe(200);

  const toManualFromLa = await publishOp(cookie, toLa.revision, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host281, mode: "manual",
  }, now + 50);

  // Host reporting draining_to_manual + active_qrun_jobs=0 must NOT complete while LA lease is active or worker unsynced.
  expect(await (await hostHb({mode: "draining_to_manual", active_qrun_jobs: 0}, now + 51)).json()).toMatchObject({
    ok: true, mode: "draining_to_manual", qrun_only: false,
  });
  await workerHb(toLa.revision, 1, now + 52);
  expect(await (await hostHb({mode: "draining_to_manual", active_qrun_jobs: 0}, now + 53)).json()).toMatchObject({
    ok: true, mode: "draining_to_manual", qrun_only: false,
  });

  // Finish LA lease, but worker still hasn't applied toManualFromLa.revision -> still draining_to_manual.
  expect((await request("/worker/tasks/t-manual-drain-1/report", {
    headers: {Authorization: `Bearer ${blueToken}`},
    data: {status: "passed", exit_codes: {"0": 0}},
    now: now + 54,
  }, config)).status).toBe(200);
  expect(await (await hostHb({mode: "draining_to_manual", active_qrun_jobs: 0}, now + 55)).json()).toMatchObject({
    ok: true, mode: "draining_to_manual", qrun_only: false,
  });

  // Worker applies revision with 0 active leases -> reconcileDrainingModes completes transition to manual!
  const hbDone = await workerHb(toManualFromLa.revision, 0, now + 56);
  expect(await hbDone.json()).toMatchObject({ok: true, latest_revision: toManualFromLa.revision + 1});
  expect(await (await hostHb({mode: "draining_to_manual", active_qrun_jobs: 0}, now + 57)).json()).toMatchObject({
    ok: true, mode: "manual", qrun_only: false,
  });

  // manual -> qrun is immediate.
  rev = await currentRev(cookie, now + 58);
  await publishOp(cookie, rev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host281, mode: "qrun",
  }, now + 59);
  expect(await (await hostHb({mode: "manual", active_qrun_jobs: 0}, now + 60)).json()).toMatchObject({
    ok: true, mode: "qrun", qrun_only: true,
  });
});

test("paired pools: qrun <-> lite-actions auto-migrates between a5-private-blue and a5-share-blue; manual never migrates", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const host280 = "123.60.114.238:10280";
  const hostHbFor = (pool: string, hostId: string, qrunRuntime: Record<string, unknown>, ts: number) =>
    request("/host/heartbeat", {
      data: {pool, host_id: hostId, samples: [{ts, cards: [{d: 0, st: "idle"}]}], qrun_runtime: qrunRuntime},
      headers: {Authorization: `Bearer ${hostToken}`},
      now: ts,
    }, config);

  // Add paired observe_only pool a5-private-blue containing host280 (without fingerprint, matching real pools.json).
  let rev = await currentRev(cookie, now + 70);
  const addPriv = await publishOp(cookie, rev, {
    op: "ADD_POOL",
    pool: "a5-private-blue",
    value: {
      type: "ascend-a5",
      owner: "blue",
      enabled: false,
      observe_only: true,
      visibility: "authenticated",
      process_indexing: "card",
      qrun_only: true,
      scheduling_mode: "qrun",
      nodes: [
        {
          host_id: host280,
          ssh: "a5-280",
          host_ssh: "a5-280",
          node_ip: "10.200.0.47",
          network_interface: "bond0",
          occupancy_policy: "wait",
          scheduling_mode: "qrun",
          assets_group: "211",
          device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
          allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
          machine_fingerprint: "b".repeat(64),
        },
      ],
    },
  }, now + 71);
  rev = addPriv.revision;

  // 1. qrun -> lite-actions in a5-private-blue previews migration to a5-share-blue, drains, then migrates.
  const privToLaOp = {op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-private-blue", host_id: host280, mode: "lite-actions"};
  const prev1 = await (await request("/admin/cluster/preview", {
    cookie, data: {base_revision: rev, operation: privToLaOp}, now: now + 72,
  }, config)).json<ClusterPreview>();
  expect(prev1.migrate_from_pool).toBe("a5-private-blue");
  expect(prev1.migrate_to_pool).toBe("a5-share-blue");
  await publishOp(cookie, rev, privToLaOp, now + 72);

  // Host still has active qrun job -> stays draining_to_la in a5-private-blue.
  expect(await (await hostHbFor("a5-private-blue", host280, {mode: "draining_to_la", active_qrun_jobs: 1}, now + 73)).json())
    .toMatchObject({ok: true, pool: "a5-private-blue", mode: "draining_to_la", qrun_only: true});

  // Host qrun jobs reach 0 -> automatically migrates host280 from a5-private-blue to a5-share-blue!
  expect(await (await hostHbFor("a5-private-blue", host280, {mode: "draining_to_la", active_qrun_jobs: 0}, now + 74)).json())
    .toMatchObject({ok: true, pool: "a5-share-blue", mode: "lite-actions", qrun_only: false});

  // Subsequent heartbeat still carrying old pool='a5-private-blue' transparently resolves to a5-share-blue!
  expect(await (await hostHbFor("a5-private-blue", host280, {mode: "lite-actions", active_qrun_jobs: 0}, now + 75)).json())
    .toMatchObject({ok: true, pool: "a5-share-blue", mode: "lite-actions", qrun_only: false});

  type ClusterBody = {
    revision: number;
    config: Record<string, {nodes: Array<{host_id: string; scheduling_mode: string; qrun_only?: boolean | null; assets_group?: string}>}>;
  };
  let snap = await (await request("/admin/cluster", {cookie, now: now + 76}, config)).json<ClusterBody>();
  expect(snap.config["a5-private-blue"].nodes.some(n => n.host_id === host280)).toBe(false);
  const movedToShare = snap.config["a5-share-blue"].nodes.find(n => n.host_id === host280);
  expect(movedToShare).toMatchObject({host_id: host280, scheduling_mode: "lite-actions", assets_group: "211"});
  expect(movedToShare?.qrun_only ?? null).toBeNull();

  // 2. Switching to manual in a5-share-blue does NOT migrate pool!
  rev = snap.revision;
  const toManualOp = {op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host280, mode: "manual"};
  const prevManual = await (await request("/admin/cluster/preview", {
    cookie, data: {base_revision: rev, operation: toManualOp}, now: now + 77,
  }, config)).json<ClusterPreview>();
  expect(prevManual.migrate_to_pool).toBeUndefined();
  const manualSync = await publishOp(cookie, rev, toManualOp, now + 78);
  await workerHb(manualSync.revision, 0, now + 79);
  expect(await (await hostHbFor("a5-share-blue", host280, {mode: "draining_to_manual", active_qrun_jobs: 0}, now + 80)).json())
    .toMatchObject({ok: true, pool: "a5-share-blue", mode: "manual", qrun_only: false});

  // 3. manual -> qrun in a5-share-blue immediately migrates host280 back to a5-private-blue!
  rev = await currentRev(cookie, now + 81);
  const manualToQrunOp = {op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host280, mode: "qrun"};
  const prevBack = await (await request("/admin/cluster/preview", {
    cookie, data: {base_revision: rev, operation: manualToQrunOp}, now: now + 81,
  }, config)).json<ClusterPreview>();
  expect(prevBack.migrate_from_pool).toBe("a5-share-blue");
  expect(prevBack.migrate_to_pool).toBe("a5-private-blue");
  await publishOp(cookie, rev, manualToQrunOp, now + 82);

  snap = await (await request("/admin/cluster", {cookie, now: now + 83}, config)).json<ClusterBody>();
  expect(snap.config["a5-share-blue"].nodes.some(n => n.host_id === host280)).toBe(false);
  expect(snap.config["a5-private-blue"].nodes.find(n => n.host_id === host280)).toMatchObject({
    host_id: host280, scheduling_mode: "qrun", qrun_only: true,
  });

  // 4. Switching to manual in a5-private-blue stays in a5-private-blue, then manual -> lite-actions immediately migrates to a5-share-blue!
  rev = snap.revision;
  const privToManualOp = {op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-private-blue", host_id: host280, mode: "manual"};
  const prevPrivManual = await (await request("/admin/cluster/preview", {
    cookie, data: {base_revision: rev, operation: privToManualOp}, now: now + 84,
  }, config)).json<ClusterPreview>();
  expect(prevPrivManual.migrate_to_pool).toBeUndefined();
  await publishOp(cookie, rev, privToManualOp, now + 84);
  expect(await (await hostHbFor("a5-private-blue", host280, {mode: "draining_to_manual", active_qrun_jobs: 0}, now + 85)).json())
    .toMatchObject({ok: true, pool: "a5-private-blue", mode: "manual", qrun_only: false});

  rev = await currentRev(cookie, now + 86);
  const manualToLaOp = {op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-private-blue", host_id: host280, mode: "lite-actions"};
  await publishOp(cookie, rev, manualToLaOp, now + 86);
  snap = await (await request("/admin/cluster", {cookie, now: now + 87}, config)).json<ClusterBody>();
  expect(snap.config["a5-share-blue"].nodes.find(n => n.host_id === host280)).toMatchObject({
    host_id: host280, scheduling_mode: "lite-actions",
  });

  // 5. lite-actions -> draining_to_qrun in a5-share-blue drains via worker heartbeat, then migrates to a5-private-blue!
  rev = snap.revision;
  const shareToQrun = await publishOp(cookie, rev, {
    op: "SET_SCHEDULING_MODE", scope: "node", pool: "a5-share-blue", host_id: host280, mode: "qrun",
  }, now + 88);
  await workerHb(shareToQrun.revision, 0, now + 89);
  expect(await (await hostHbFor("a5-share-blue", host280, {mode: "lite-actions", active_qrun_jobs: 0}, now + 90)).json())
    .toMatchObject({ok: true, pool: "a5-private-blue", mode: "qrun", qrun_only: true});
  snap = await (await request("/admin/cluster", {cookie, now: now + 91}, config)).json<ClusterBody>();
  expect(snap.config["a5-share-blue"].nodes.some(n => n.host_id === host280)).toBe(false);
  expect(snap.config["a5-private-blue"].nodes.find(n => n.host_id === host280)).toMatchObject({
    host_id: host280, scheduling_mode: "qrun", qrun_only: true,
  });
});
