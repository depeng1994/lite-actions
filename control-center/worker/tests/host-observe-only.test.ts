import {beforeAll, expect, test} from "vitest";
import type {ClusterPreview, ClusterSync, Timeline} from "../src/types/api";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request, sessionCookie, signIn} from "./db";

const hostToken = "test-host-reporter-token-123456";
const yellowToken = "test-yellow-worker-key";
const config = {...bindings};
const host = "198.51.100.91:10291";
const now = Math.floor(Date.now() / 1000);

const poolsConfig = {
  shared_pool: {
    owner: "yellow",
    type: "ascend-a5",
    enabled: true,
    process_indexing: "card",
    nodes: [{
      host_id: "198.51.100.10:22",
      ssh: "198.51.100.10:22",
      node_ip: "176.176.1.10",
      network_interface: "enp34s0f1",
      machine_fingerprint: "1".repeat(64),
      device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
      allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
    }],
  },
  private_obs_pool: {
    owner: "yellow",
    type: "ascend-a5",
    enabled: false,
    observe_only: true,
    visibility: "authenticated",
    process_indexing: "card",
    qrun_policy: {day_timeout_min: 30, night_timeout_min: 120, night_start_hour: 22, night_end_hour: 8},
    nodes: [{
      host_id: host,
      ssh: host,
      node_ip: "176.176.3.91",
      network_interface: "enp34s0f1",
      machine_fingerprint: "2".repeat(64),
      device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
      allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: false}],
    }],
  },
};

const hb = (samples: unknown[], qrunRuntime?: unknown, ts = now) => request("/host/heartbeat", {
  data: {pool: "private_obs_pool", host_id: host, samples, ...(qrunRuntime ? {qrun_runtime: qrunRuntime} : {})},
  headers: {Authorization: `Bearer ${hostToken}`},
  now: ts,
}, config);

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

beforeAll(async () => {
  await migrate();
  config.HOST_REPORTER_KEY_HASH = await hmac(bindings.KEY_PEPPER!, hostToken);
  config.WORKER_YELLOW_KEY_HASH = await hmac(bindings.KEY_PEPPER!, yellowToken);
  const raw = JSON.stringify(poolsConfig);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','bootstrap',1,NULL)").bind(await sha256(raw), raw).run();
  await db.prepare(`INSERT INTO workers(worker_id,instance_id,applied_rev,code_sha,health_ok,active_count,queued_count,last_heartbeat_at,last_egress_used,updated_at)
    VALUES('yellow','abcd1234',1,'1234567890abcdef',1,0,0,?,0,?)`).bind(now, now).run();
});

test("authenticated visibility hides observe-only pool from public endpoints and requires host token", async () => {
  const pubCluster = await (await request("/public/cluster", {now}, config)).json<{config: Record<string, unknown>}>();
  const pubTimeline = await (await request("/public/timeline?history_hours=72", {now}, config)).json<Timeline>();
  expect(Object.keys(pubCluster.config)).toEqual(["shared_pool"]);
  expect(pubTimeline.workers.find(w => w.worker_id === "yellow")?.pools.map(p => p.pool_name)).toEqual(["shared_pool"]);

  const unauthHb = await request("/host/heartbeat", {
    data: {pool: "private_obs_pool", host_id: host, samples: [{ts: now - 5, cards: [{d: 0, st: "idle"}]}]},
    now,
  }, config);
  expect(unauthHb.status).toBe(401);

  const nonObsHb = await request("/host/heartbeat", {
    data: {pool: "shared_pool", host_id: "198.51.100.10:22", samples: [{ts: now - 5, cards: [{d: 0, st: "idle"}]}]},
    headers: {Authorization: `Bearer ${hostToken}`},
    now,
  }, config);
  expect(nonObsHb.status).toBe(403);
});

test("host heartbeat attributes mixed-user cards, protects from worker clobber, and updates qrun policy", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));

  // Sample 1: userA occupies 4 cards, userB occupies 2 cards -> dominant occupant is userA (4 cards)
  const r1 = await hb([{
    ts: now - 40,
    cards: [
      {d: 0, st: "busy", occupants: [{u: "userA", c: "root-workspace", p: "python3", m: 300}]},
      {d: 1, st: "busy", occupants: [{u: "userA", c: "root-workspace", p: "python3", m: 300}]},
      {d: 2, st: "busy", occupants: [{u: "userA", c: "root-workspace", p: "python3", m: 300}]},
      {d: 3, st: "busy", occupants: [{u: "userA", c: "root-workspace", p: "python3", m: 300}]},
      {d: 4, st: "busy", occupants: [{u: "userB", c: "c_userB", p: "vllm", m: 12000}]},
      {d: 5, st: "busy", occupants: [{u: "userB", c: "c_userB", p: "vllm", m: 12000}]},
      {d: 6, st: "idle"},
      {d: 7, st: "idle"},
    ],
  }, {
    ts: now - 10,
    cards: [
      {d: 0, st: "idle"}, {d: 1, st: "idle"}, {d: 2, st: "idle"}, {d: 3, st: "idle"},
      {d: 4, st: "busy", occupants: [{u: "userB", c: "c_userB", p: "vllm", m: 12000}]},
      {d: 5, st: "busy", occupants: [{u: "userB", c: "c_userB", p: "vllm", m: 12000}]},
      {d: 6, st: "idle"}, {d: 7, st: "idle"},
    ],
  }], {
    effective_timeout_sec: 1800,
    applied_policy: {day_timeout_min: 30, night_timeout_min: 120, night_start_hour: 22, night_end_hour: 8},
  });
  expect(r1.status).toBe(200);
  expect(await r1.json()).toMatchObject({ok: true, qrun_policy: {day_timeout_min: 30, night_timeout_min: 120}});

  // CI worker IP event targeting observe-only pool must be ignored rather than wiping attribution.
  const workerEv = await request("/worker/events", {
    data: {w: "yellow", i: "abcd1234", ev: [
      {s: 1, t: "IP", ts: now - 5, pool: "private_obs_pool", h: host, d: [0, 1, 2, 3, 4, 5, 6, 7], st: "idle", v: 0, mc: 0, lo: now - 5, pr: 1},
    ]},
    headers: {Authorization: `Bearer ${yellowToken}`},
    now,
  }, config);
  expect(workerEv.status).toBe(200);

  const adminTimeline = await (await request("/admin/timeline?history_hours=72", {cookie, now}, config)).json<Timeline>();
  const yellowPool = adminTimeline.workers.find(w => w.worker_id === "yellow")?.pools.find(p => p.pool_name === "private_obs_pool");
  expect(yellowPool?.observe_only).toBe(true);
  const group = yellowPool?.nodes[0]?.device_groups[0];
  expect(group?.occupants).toEqual([{username: "userB", container_name: "c_userB", cards: [4, 5]}]);
  expect(group?.cards?.filter(c => c.state === "busy").map(c => c.device_id)).toEqual([4, 5]);
  expect(group?.occupancy_blocks).toHaveLength(2);
  expect(group?.occupancy_blocks?.[0]).toMatchObject({
    started_at: now - 40,
    ended_at: now - 10,
    occupants: [
      {username: "userA", container_name: "root-workspace", cards: [0, 1, 2, 3]},
      {username: "userB", container_name: "c_userB", cards: [4, 5]},
    ],
  });
  expect(group?.occupancy_blocks?.[1]).toMatchObject({
    started_at: now - 10,
    ended_at: null,
    occupants: [{username: "userB", container_name: "c_userB", cards: [4, 5]}],
  });

  // Admin updates node qrun_policy -> no SYNC_CONFIG command queued for yellow CI worker, and heartbeat gets new policy.
  const op = {op: "SET_QRUN_POLICY", scope: "node", pool: "private_obs_pool", host_id: host, qrun_policy: {
    day_timeout_min: 1, night_timeout_min: 60, night_start_hour: 22, night_end_hour: 8,
  }};
  const sync = await publishOp(cookie, 1, op);
  expect(sync.revision).toBe(2);
  expect(sync.command_ids).toEqual([]);

  const r2 = await hb([{ts: now, cards: [{d: 4, st: "busy", occupants: [{u: "userB", c: "c_userB"}]}]}]);
  expect(await r2.json()).toMatchObject({
    ok: true,
    qrun_policy: {day_timeout_min: 1, night_timeout_min: 60, night_start_hour: 22, night_end_hour: 8},
    qrun_only: true,
  });
});

test("regular admin can toggle qrun_only on observe-only pool/node with audit log and heartbeat sync", async () => {
  const superCookie = sessionCookie(await signIn("super", "test-super-secret"));
  const createUserRes = await request("/admin/users", {cookie: superCookie, data: {username: "ops-qrun"}, now}, config);
  expect(createUserRes.status).toBe(201);
  const created = await createUserRes.json<{username: string; secret_once: string}>();
  const adminCookie = sessionCookie(await signIn(created.username, created.secret_once));

  const clusterBefore = await (await request("/admin/cluster", {cookie: adminCookie, now}, config)).json<any>();
  const baseRevision = clusterBefore.revision as number;
  expect(clusterBefore.config.private_obs_pool.qrun_only).toBe(true);

  // Non-observe-only pool rejects SET_QRUN_ONLY with 403.
  const badRes = await request("/admin/cluster/preview", {
    cookie: adminCookie,
    data: {base_revision: baseRevision, operation: {op: "SET_QRUN_ONLY", scope: "pool", pool: "shared_pool", qrun_only: false}},
    now,
  }, config);
  expect(badRes.status).toBe(403);

  // Pause qrun_only at node scope as regular admin (stray host_id shouldn't leak on pool scope later).
  const nodePauseOp = {op: "SET_QRUN_ONLY", scope: "node", pool: "private_obs_pool", host_id: host, qrun_only: false};
  const sync1 = await publishOp(adminCookie, baseRevision, nodePauseOp);
  expect(sync1).toMatchObject({revision: baseRevision + 1, command_ids: []});

  const hbPaused = await hb([{ts: now + 10, cards: [{d: 0, st: "idle"}]}], {effective_timeout_sec: 1800, qrun_only: false}, now + 10);
  expect(hbPaused.status).toBe(200);
  expect(await hbPaused.json()).toMatchObject({ok: true, qrun_only: false});

  const clusterAfterPause = await (await request("/admin/cluster", {cookie: adminCookie, now: now + 10}, config)).json<any>();
  expect(clusterAfterPause.config.private_obs_pool.nodes.find((item: any) => item.host_id === host)).toMatchObject({
    qrun_only: false,
    qrun_runtime: {qrun_only: false},
  });
  expect(clusterAfterPause.history[0]).toMatchObject({
    revision: sync1.revision,
    created_by: "ops-qrun",
    operation: nodePauseOp,
  });

  const audits = await (await request("/admin/audits?limit=10", {cookie: adminCookie, now: now + 10}, config)).json<any>();
  expect(audits.records[0]).toMatchObject({
    actor_username: "ops-qrun",
    action: "PUBLISH_CLUSTER",
    target_type: "configuration",
    target_id: String(sync1.revision),
    summary: {operation: nodePauseOp},
  });

  // Pool-level resume clears node override, ignores stray host_id in audit summary, and returns qrun_only: true.
  const poolResumeOp = {op: "SET_QRUN_ONLY", scope: "pool", pool: "private_obs_pool", host_id: host, qrun_only: true};
  const sync2 = await publishOp(adminCookie, sync1.revision, poolResumeOp, now + 20);
  expect(sync2).toMatchObject({revision: sync1.revision + 1, command_ids: []});

  const hbResumed = await hb([{ts: now + 20, cards: [{d: 0, st: "idle"}]}], {effective_timeout_sec: 1800, qrun_only: true}, now + 20);
  expect(await hbResumed.json()).toMatchObject({ok: true, qrun_only: true});

  const clusterAfterResume = await (await request("/admin/cluster", {cookie: adminCookie, now: now + 20}, config)).json<any>();
  expect(clusterAfterResume.config.private_obs_pool.qrun_only).toBe(true);
  expect(clusterAfterResume.config.private_obs_pool.nodes.find((item: any) => item.host_id === host)?.qrun_only).toBeNull();
  expect(clusterAfterResume.history[0].operation).toEqual({op: "SET_QRUN_ONLY", pool: "private_obs_pool", scope: "pool", qrun_only: true});
});

test("worker leased IP refresh and snapshot do not split host-reported occupancy on lite-actions share pool", async () => {
  const cookie = sessionCookie(await signIn("super", "test-super-secret"));
  const shareHost = "198.51.100.75:10275";
  const clusterBefore = await (await request("/admin/cluster", {cookie, now: now + 100}, config)).json<{revision: number}>();
  await publishOp(cookie, clusterBefore.revision, {
    op: "ADD_POOL",
    pool: "share_la_pool",
    value: {
      owner: "yellow",
      type: "ascend-a5",
      enabled: true,
      visibility: "authenticated",
      process_indexing: "card",
      scheduling_mode: "lite-actions",
      nodes: [{
        host_id: shareHost,
        ssh: shareHost,
        node_ip: "176.176.3.75",
        network_interface: "enp34s0f1",
        machine_fingerprint: "3".repeat(64),
        scheduling_mode: "lite-actions",
        device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
        allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
      }],
    },
  }, now + 100);

  const taskId = "20261217-095520-u001-8e9d";
  const digest = "sha256:ade25af20123456789abcdef0123456789abcdef0123456789abcdef01234567";
  expect((await request("/tasks", {
    headers: {Authorization: `Bearer ${hostToken}`, "X-Lite-User-Id": "u001"},
    data: {
      task_id: taskId, version_id: "a1b2c3d4e5f6", task_name: "k3-long-eval", pool: "share_la_pool",
      nnodes: 2, ngpus_per_node: 8, timeout_minute: 30,
      image_ref: `10.200.0.209:5000/u001/vllm@${digest}`, image_digest: digest,
      gitea_repo: "u001/vllm", git_ref: `refs/runs/${taskId}`, git_commit: "a".repeat(40),
      commands: {"0": "bash run.sh", "1": "bash run.sh"}, env: {global: {MODE: "eval"}},
    },
    now: now + 101,
  }, config)).status).toBe(201);

  const busyCards = Array.from({length: 8}, (_, d) => ({
    d, st: "busy", occupants: [{u: "u001", c: `la-${taskId}-n0`, p: "python3", m: 24000}],
  }));
  const postShareHb = (ts: number) => request("/host/heartbeat", {
    data: {pool: "share_la_pool", host_id: shareHost, samples: [{ts, cards: busyCards}]},
    headers: {Authorization: `Bearer ${hostToken}`},
    now: ts,
  }, config);

  // Host collector reports continuous busy occupancy, interrupted at T+900s by worker IP(sk=1) refresh + snapshot.
  const t0 = now + 110;
  expect((await postShareHb(t0)).status).toBe(200);
  expect((await postShareHb(t0 + 60)).status).toBe(200);
  expect((await request("/worker/events", {
    data: {w: "yellow", i: "abcd1234", ev: [
      {s: 2, t: "IP", ts: t0 + 75, pool: "share_la_pool", h: shareHost, d: [0, 1, 2, 3, 4, 5, 6, 7], sk: 1, qu: 1, v: 0, mc: 0, lo: t0 + 75, pr: 2},
    ]},
    headers: {Authorization: `Bearer ${yellowToken}`},
    now: t0 + 75,
  }, config)).status).toBe(200);
  expect((await postShareHb(t0 + 90)).status).toBe(200);
  // Seed a stale removed-group row and push a non-empty recovery snapshot containing share_la_pool with st:"idle":
  // snapshot must clean up removed groups while NOT clobbering host-reported busy occupancy/attribution on active groups.
  await db.prepare(`INSERT INTO device_group_states(worker_id,pool_name,host_id,devices_json,occupancy_state,probe_at,visibility_state,updated_at)
    VALUES ('yellow','share_la_pool',?,'[8,9]','idle',?,'online',?)`).bind(shareHost, t0, t0).run();
  expect((await request("/worker/snapshots", {
    data: {w: "yellow", i: "abcd1234", sid: "aa11bb22cc", p: 1, n: 1, seq: 2, kind: "device", items: [
      {pool: "share_la_pool", h: shareHost, d: [0, 1, 2, 3, 4, 5, 6, 7], st: "idle", ts: t0 + 95, qu: 1, v: 0, mc: 0, lo: t0 + 95, pr: 3},
    ]},
    headers: {Authorization: `Bearer ${yellowToken}`},
    now: t0 + 95,
  }, config)).status).toBe(200);

  // Timeline must keep a single gap-free interval, preserve host busy occupancy + worker quarantine, and prune removed group [8,9].
  expect(await db.prepare("SELECT count(*) AS n FROM device_group_states WHERE pool_name='share_la_pool' AND devices_json='[8,9]'").first("n")).toBe(0);
  const latestRev = (await (await request("/admin/cluster", {cookie, now: t0 + 95}, config)).json<{revision: number}>()).revision;
  await db.prepare("UPDATE workers SET applied_rev=? WHERE worker_id='yellow'").bind(latestRev).run();
  const tl = await (await request("/admin/timeline?history_hours=72", {cookie, now: t0 + 100}, config)).json<Timeline>();
  const group = tl.workers.find(w => w.worker_id === "yellow")?.pools.find(p => p.pool_name === "share_la_pool")?.nodes[0]?.device_groups[0];
  expect(group?.quarantined).toBe(true);
  expect(group?.state).toBe("UNKNOWN_BUSY");
  expect(group?.occupants).toEqual([{username: "u001", container_name: `la-${taskId}-n0`, cards: [0, 1, 2, 3, 4, 5, 6, 7]}]);
  expect(group?.occupancy_blocks).toEqual([{
    started_at: t0,
    last_busy_at: t0 + 90,
    ended_at: null,
    close_reason: null,
    occupants: [{username: "u001", container_name: `la-${taskId}-n0`, cards: [0, 1, 2, 3, 4, 5, 6, 7]}],
  }]);

  // Timeline read-time coalescing:
  // 1) Same ephemeral CLI container (`la-<task_id>-n0`) merges seamless card-subset ramp-up (incl. duplicate/whitespace
  //    occupants), >90s unobserved splits (incl. transient username=null), and <=1800s intra-task idle pauses,
  //    while staying separate across >1800s gaps, multi-container co-occupancy idle gaps, or different CLI containers.
  // 2) Persistent non-CLI container merges seamless card-subset changes and <=300s unobserved splits,
  //    while keeping genuine idle gaps (>0s) and >300s unobserved blackouts separate.
  // 3) Unattributed occupancy (NULL or whitespace-only occupants) never coalesces.
  const cli4Dup = JSON.stringify([
    {username: " u001 ", container_name: ` la-${taskId}-n0 `, cards: [0, 1]},
    {username: "u001", container_name: `la-${taskId}-n0`, cards: [2, 3]},
  ]);
  const cli7NullUser = JSON.stringify([{username: null, container_name: `la-${taskId}-n0`, cards: [0, 1, 2, 3, 4, 5, 6]}]);
  const cli8 = JSON.stringify([{username: "u001", container_name: `la-${taskId}-n0`, cards: [0, 1, 2, 3, 4, 5, 6, 7]}]);
  const otherCli = JSON.stringify([{username: "u001", container_name: "la-20261217-091000-u001-prev-n0", cards: [0, 1, 2, 3, 4, 5, 6, 7]}]);
  const sharedCliAndDev = JSON.stringify([
    {username: "u001", container_name: "la-20261217-091000-u001-prev-n0", cards: [0, 1, 2, 3]},
    {username: "u002", container_name: "qrun-devbox", cards: [4, 5, 6, 7]},
  ]);
  const dev4 = JSON.stringify([{username: "u002", container_name: "qrun-devbox", cards: [0, 1, 2, 3]}]);
  const dev8 = JSON.stringify([{username: "u002", container_name: "qrun-devbox", cards: [0, 1, 2, 3, 4, 5, 6, 7]}]);
  const blankOcc = JSON.stringify([{username: "   ", container_name: "  ", cards: [0]}]);
  const histStart = t0 - 1500;
  const insertInterval = (s: number, lb: number, e: number | null, reason: "idle" | "unobserved", occ: string | null) =>
    db.prepare(`INSERT INTO device_occupancy_intervals(worker_id,pool_name,host_id,devices_json,started_at,last_busy_at,ended_at,close_reason,occupants_json)
      VALUES ('yellow','share_la_pool',?,'[0,1,2,3,4,5,6,7]',?,?,?,?,?)`).bind(shareHost, s, lb, e, reason, occ);
  await db.batch([
    // Unattributed occupancy (NULL & whitespace-only): never merges even at 0s gap or <=300s unobserved.
    insertInterval(histStart - 5000, histStart - 4950, histStart - 4940, "idle", null),
    insertInterval(histStart - 4940, histStart - 4900, null, "unobserved", null),
    insertInterval(histStart - 4850, histStart - 4800, histStart - 4790, "idle", blankOcc),
    // Single CLI container with >1800s gap (1860s) stays separate from later same-container segment.
    insertInterval(histStart - 4600, histStart - 4500, histStart - 4490, "idle", otherCli),
    insertInterval(histStart - 2630, histStart - 2550, histStart - 2540, "idle", otherCli),
    // Multi-container co-occupancy including a CLI container does NOT merge across a 40s idle gap.
    insertInterval(histStart - 2400, histStart - 2300, histStart - 2290, "idle", sharedCliAndDev),
    insertInterval(histStart - 2250, histStart - 2150, histStart - 2140, "idle", sharedCliAndDev),
    // Persistent non-CLI container: seamless card change + 150s unobserved merge; 40s genuine idle & 360s unobserved stay split.
    insertInterval(histStart - 2000, histStart - 1900, histStart - 1890, "idle", dev4),
    insertInterval(histStart - 1890, histStart - 1700, null, "unobserved", dev8),
    insertInterval(histStart - 1550, histStart - 1400, histStart - 1390, "idle", dev8),
    insertInterval(histStart - 1350, histStart - 1200, null, "unobserved", dev8),
    insertInterval(histStart - 840, histStart - 700, histStart - 690, "idle", dev8),
    // Different CLI task immediately before our CLI task stays separate.
    insertInterval(histStart - 300, histStart - 10, histStart, "idle", otherCli),
    // Our CLI task: duplicate/whitespace 4-card ramp-up -> seamless 7-card username=null unobserved (150s) -> 8-card 40s intra-task idle -> live segment at t0.
    insertInterval(histStart, histStart + 60, histStart + 70, "idle", cli4Dup),
    insertInterval(histStart + 70, histStart + 900, null, "unobserved", cli7NullUser),
    insertInterval(histStart + 1050, t0 - 50, t0 - 40, "idle", cli8),
  ]);
  const tlCoalesced = await (await request("/admin/timeline?history_hours=72", {cookie, now: t0 + 105}, config)).json<Timeline>();
  const mergedBlocks = tlCoalesced.workers.find(w => w.worker_id === "yellow")?.pools.find(p => p.pool_name === "share_la_pool")?.nodes[0]?.device_groups[0]?.occupancy_blocks;
  expect(mergedBlocks).toHaveLength(12);
  // 0..2: unattributed NULL & whitespace-only stay 3 separate blocks with no occupants
  expect(mergedBlocks?.slice(0, 3).map(b => [b.started_at, b.occupants])).toEqual([
    [histStart - 5000, undefined],
    [histStart - 4940, undefined],
    [histStart - 4850, undefined],
  ]);
  // 3..4: >1800s CLI gap stays separate; 5..6: multi-container co-occupancy 40s idle gap stays separate
  expect(mergedBlocks?.slice(3, 7).map(b => b.started_at)).toEqual([
    histStart - 4600, histStart - 2630, histStart - 2400, histStart - 2250,
  ]);
  // 7..9: persistent non-CLI container (merged seamless+150s unobserved, then 40s idle split, then 360s unobserved split)
  expect(mergedBlocks?.[7]).toMatchObject({
    started_at: histStart - 2000, last_busy_at: histStart - 1400, ended_at: histStart - 1390, close_reason: "idle",
    occupants: [{username: "u002", container_name: "qrun-devbox", cards: [0, 1, 2, 3, 4, 5, 6, 7]}],
  });
  expect(mergedBlocks?.[8]).toMatchObject({started_at: histStart - 1350, last_busy_at: histStart - 1200, ended_at: null, close_reason: "unobserved"});
  expect(mergedBlocks?.[9]).toMatchObject({started_at: histStart - 840, last_busy_at: histStart - 700, ended_at: histStart - 690, close_reason: "idle"});
  // 10: different CLI task stays separate
  expect(mergedBlocks?.[10]).toMatchObject({started_at: histStart - 300, last_busy_at: histStart - 10, ended_at: histStart, close_reason: "idle"});
  // 11: our CLI task coalesced into 1 bar preserving non-null username and union of all 8 cards
  expect(mergedBlocks?.[11]).toMatchObject({
    started_at: histStart, last_busy_at: t0 + 90, ended_at: null, close_reason: null,
    occupants: [{username: "u001", container_name: `la-${taskId}-n0`, cards: [0, 1, 2, 3, 4, 5, 6, 7]}],
  });

  // Public queue task endpoints expose all CLI tasks (including authenticated pools and commands/env)
  // while /public/cluster continues hiding authenticated pools.
  expect((await request(`/public/cli-tasks/${taskId}`, {now: t0 + 105}, config)).status).toBe(200);
  const pubList = await (await request("/public/tasks", {now: t0 + 105}, config)).json<{tasks: Array<{task_id: string}>}>();
  expect(pubList.tasks.some(item => item.task_id === taskId)).toBe(true);
  const pubFiltered = await (await request("/public/tasks?pool=share_la_pool", {now: t0 + 105}, config)).json<{tasks: Array<{task_id: string}>}>();
  expect(pubFiltered.tasks.map(item => item.task_id)).toContain(taskId);
  const pubCluster = await (await request("/public/cluster", {now: t0 + 105}, config)).json<{config: Record<string, unknown>}>();
  expect(pubCluster.config.share_la_pool).toBeUndefined();

  const pubTaskId = "20261217-095800-u001-pub1";
  expect((await request("/tasks", {
    headers: {Authorization: `Bearer ${hostToken}`, "X-Lite-User-Id": "u001"},
    data: {
      task_id: pubTaskId, version_id: "b1c2d3e4f5a6", task_name: "public-smoke", pool: "shared_pool",
      nnodes: 1, ngpus_per_node: 8, timeout_minute: 30,
      image_ref: `10.200.0.209:5000/u001/vllm@${digest}`, image_digest: digest,
      gitea_repo: "u001/vllm", git_ref: `refs/runs/${pubTaskId}`, git_commit: "b".repeat(40),
      commands: {"0": "bash public.sh"}, env: {global: {SECRET: "visible"}},
    },
    now: t0 + 106,
  }, config)).status).toBe(201);
  const pubTask = await (await request(`/public/cli-tasks/${pubTaskId}`, {now: t0 + 107}, config)).json<any>();
  expect(pubTask).toMatchObject({
    task_id: pubTaskId, task_name: "public-smoke", nnodes: 1, ngpus_per_node: 8,
    commands: {"0": "bash public.sh"}, env: {global: {SECRET: "visible"}},
  });

  const adminTask = await (await request(`/tasks/${taskId}`, {cookie, now: t0 + 107}, config)).json<any>();
  expect(adminTask).toMatchObject({task_id: taskId, task_name: "k3-long-eval", commands: {"0": "bash run.sh", "1": "bash run.sh"}});
});
