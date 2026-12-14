import {beforeAll, expect, test} from "vitest";
import {hmac, sha256} from "../src/utils/crypto";
import {bindings, db, migrate, request} from "./db";

const hostToken = "test-host-reporter-token-devices-123456";
const config = {...bindings};
const now = Math.floor(Date.now() / 1000);

const host275 = "123.60.114.238:10275";
const host283 = "123.60.114.238:10283";

const poolsConfig = {
  a3_shared_blue: {
    owner: "blue",
    type: "ascend-a3",
    enabled: true,
    process_indexing: "card",
    nodes: [{
      host_id: "113.46.17.205:153",
      ssh: "a3-153",
      node_ip: "176.176.1.153",
      network_interface: "enp34s0f1",
      machine_fingerprint: "1".repeat(64),
      device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
      allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
    }],
  },
  "a5-share-blue": {
    owner: "blue",
    type: "ascend-a5",
    enabled: true,
    visibility: "authenticated",
    scheduling_mode: "lite-actions",
    process_indexing: "card",
    nodes: [
      {
        host_id: host275,
        ssh: "a5-275",
        node_ip: "10.200.0.75",
        network_interface: "bond0",
        machine_fingerprint: "a".repeat(64),
        scheduling_mode: "lite-actions",
        device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
        allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
      },
      {
        host_id: host283,
        ssh: "a5-283",
        node_ip: "10.200.0.83",
        network_interface: "bond0",
        machine_fingerprint: "b".repeat(64),
        scheduling_mode: "lite-actions",
        device_ids: [0, 1, 2, 3, 4, 5, 6, 7],
        allocation_groups: [{devices: [0, 1, 2, 3, 4, 5, 6, 7], verified: true}],
      },
    ],
  },
};

type PublicClusterBody = {
  config: Record<string, {
    visibility: string;
    nodes: Array<Record<string, unknown>>;
  }>;
  history?: unknown;
  notes?: unknown;
};

beforeAll(async () => {
  await migrate();
  config.HOST_REPORTER_KEY_HASH = await hmac(bindings.KEY_PEPPER!, hostToken);
  const raw = JSON.stringify(poolsConfig);
  await db.prepare("INSERT INTO pools_configs VALUES(1,?,?, '{}','bootstrap',1,NULL)").bind(await sha256(raw), raw).run();
  await db.prepare(`INSERT INTO workers(worker_id,instance_id,applied_rev,code_sha,health_ok,active_count,queued_count,last_heartbeat_at,last_egress_used,updated_at)
    VALUES('blue','blue1234',1,'1234567890abcdef',1,0,0,?,0,?)`).bind(now, now).run();
});

test("public/cluster hides authenticated pools from anonymous & invalid bearer, but shows a5-share-blue to valid HOST_REPORTER_TOKEN without poisoning public cache", async () => {
  // 1. Anonymous request hides a5-share-blue and populates publicCache.
  const anonRes = await request("/public/cluster?check=host-auth", {now}, config);
  expect(anonRes.status).toBe(200);
  expect(anonRes.headers.get("Cache-Control")).toBe("public, max-age=10");
  const anonBody = await anonRes.json<PublicClusterBody>();
  expect(Object.keys(anonBody.config)).toEqual(["a3_shared_blue"]);

  // 2. Invalid bearer fails closed and still hides a5-share-blue.
  const invalidRes = await request("/public/cluster?check=host-auth", {
    headers: {Authorization: "Bearer wrong-host-reporter-token-00000000"},
    now,
  }, config);
  expect(invalidRes.status).toBe(200);
  const invalidBody = await invalidRes.json<PublicClusterBody>();
  expect(Object.keys(invalidBody.config)).toEqual(["a3_shared_blue"]);

  // 3. Valid HOST_REPORTER_TOKEN on the same URL bypasses publicCache, returns private no-store, and includes a5-share-blue (a5-275 & a5-283).
  const hostRes = await request("/public/cluster?check=host-auth", {
    headers: {Authorization: `Bearer ${hostToken}`},
    now,
  }, config);
  expect(hostRes.status).toBe(200);
  expect(hostRes.headers.get("Cache-Control")).toBe("private, no-store");
  const hostBody = await hostRes.json<PublicClusterBody>();
  expect(Object.keys(hostBody.config).sort()).toEqual(["a3_shared_blue", "a5-share-blue"]);
  expect(hostBody.config["a5-share-blue"].visibility).toBe("authenticated");
  const shareNodes = hostBody.config["a5-share-blue"].nodes;
  expect(shareNodes.map(n => n.display_host_id)).toEqual([
    "123.xxx.xxx.238:10275",
    "123.xxx.xxx.238:10283",
  ]);
  expect(shareNodes.every(n => n.scheduling_mode === "lite-actions")).toBe(true);
  // Public sanitization still strips sensitive/admin-only fields.
  expect(hostBody.history).toBeUndefined();
  expect(hostBody.notes).toBeUndefined();
  for (const node of shareNodes) {
    expect(node.host_id).toBeUndefined();
    expect(node.ssh).toBeUndefined();
    expect(node.node_ip).toBeUndefined();
    expect(node.machine_fingerprint).toBeUndefined();
  }

  // 4. Reverse order on a fresh URL: host-authenticated request first must NOT poison publicCache for subsequent anonymous caller.
  const hostFirst = await request("/public/cluster?check=reverse-order", {
    headers: {Authorization: `Bearer ${hostToken}`},
    now,
  }, config);
  expect(hostFirst.status).toBe(200);
  expect(hostFirst.headers.get("Cache-Control")).toBe("private, no-store");
  expect(Object.keys((await hostFirst.json<PublicClusterBody>()).config)).toContain("a5-share-blue");

  const anonAfter = await request("/public/cluster?check=reverse-order", {now}, config);
  expect(anonAfter.status).toBe(200);
  expect(anonAfter.headers.get("Cache-Control")).toBe("public, max-age=10");
  expect(Object.keys((await anonAfter.json<PublicClusterBody>()).config)).toEqual(["a3_shared_blue"]);

  // 5. Unconfigured HOST_REPORTER_KEY_HASH fails closed even when a bearer header is sent.
  const unconfigured = {...bindings, HOST_REPORTER_KEY_HASH: undefined};
  const unconfRes = await request("/public/cluster?check=unconfigured", {
    headers: {Authorization: `Bearer ${hostToken}`},
    now,
  }, unconfigured);
  expect(unconfRes.status).toBe(200);
  expect(Object.keys((await unconfRes.json<PublicClusterBody>()).config)).toEqual(["a3_shared_blue"]);
});
