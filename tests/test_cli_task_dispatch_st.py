"""End-to-end failure-mode STs for Control Center CLI task dispatch, rollback, and cancel."""

from __future__ import annotations

import copy
import io
import json
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from ci_core.control_tasks import ControlCenterTaskClient
from ci_core.egress_policy import Egress
from ci_core.gitcode import MultiPlatformClient
from ci_core.router import Router
from tests.scenarios import write_workspace

SHA = "a" * 40
DIGEST = "b" * 64
VERSION_ID = "7c1e9a0b42d3"
CONTROL_TOKEN = "control-machine-token-123456"
RANK_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,32}\Z")
RUNNING_STATUSES = frozenset({"staging", "running", "cancelling"})
TERMINAL_STATUSES = frozenset({"passed", "failed", "timed_out", "cancelled"})


def _parse_agent_cmd(script: str) -> tuple[str, dict]:
    tokens = shlex.split(script)
    assert len(tokens) == 4 and tokens[0] == "lite-actions-agent"
    assert tokens[2] == "--payload"
    return tokens[1], json.loads(tokens[3])


def _ssh_json(data: dict | None = None, rc: int = 0) -> subprocess.CompletedProcess:
    stdout = json.dumps(data) + "\n" if data is not None else ""
    return subprocess.CompletedProcess(["ssh"], rc, stdout=stdout, stderr="")


def _sample_cli_task(
    task_id: str = "20261211-093015-a00888888",
    *,
    worker: str | None = "blue",
    pool: str = "pool_blue",
    nnodes: int = 2,
    submit_ms: int = 450,
    status: str = "queued",
    queue_priority: int = 1,
    created_at: str = "2026-12-11T01:30:15Z",
) -> dict:
    task = {
        "task_id": task_id,
        "task_name": "base-accuracy",
        "user": "a00888888",
        "user_id": "a00888888",
        "uid": 1001,
        "pool": pool,
        "status": status,
        "queue_priority": queue_priority,
        "created_at": created_at,
        "image_ref": f"10.200.0.209:5000/a00888888/vllm-ascend@sha256:{DIGEST}",
        "gitea_repo": "a00888888/vllm-ascend",
        "git_ref": f"refs/runs/{task_id}",
        "git_commit": SHA,
        "nnodes": nnodes,
        "ngpus_per_node": 8,
        "commands": (
            {
                "0": "benchmarks/kimi_k3/start_prefill.sh",
                "1": "benchmarks/kimi_k3/start_decode.sh",
            }
            if nnodes == 2
            else {"0": "python -c 'print(1)'"}
        ),
        "env": {"MODEL_PATH": "/mnt/share_assets/models/Kimi-K3"},
        "node_env": (
            {"0": {"ROLE": "prefill"}, "1": {"ROLE": "decode"}} if nnodes == 2 else {}
        ),
        "timeout_minute": 30,
        "version_id": VERSION_ID,
        "submit_ms": submit_ms,
    }
    if worker is not None:
        task["worker"] = worker
    return task


def _configure_pools(
    root: Path, *, assets_groups: tuple[str, str], include_yellow: bool = False
) -> list[dict]:
    write_workspace(root)
    pool_path = root / "config/pools.json"
    pools = json.loads(pool_path.read_text())
    pool = pools["pool_blue"]
    pool.update(type="ascend-a5", process_indexing="card")
    for idx, node in enumerate(pool["nodes"]):
        node.update(
            device_ids=list(range(8)),
            allocation_groups=[{"devices": list(range(8)), "verified": True}],
            capabilities=["train", "npu_smoke", "cli"],
            assets_group=assets_groups[idx],
        )
    pool["verified_multinode_allocations"] = [
        [{"host_id": n["host_id"], "devices": list(range(8))} for n in pool["nodes"]]
    ]
    if include_yellow:
        pools["pool_yellow"] = {
            "owner": "yellow",
            "enabled": True,
            "type": "ascend-a5",
            "process_indexing": "card",
            "max_jobs_per_host": 1,
            "nodes": [
                {
                    "host_id": "192.0.2.20:22",
                    "ssh": "192.0.2.20:22",
                    "node_ip": "192.0.2.20",
                    "device_ids": list(range(8)),
                    "allocation_groups": [
                        {"devices": list(range(8)), "verified": True}
                    ],
                    "capabilities": ["train", "npu_smoke", "cli"],
                    "assets_group": "211",
                    "environments": pool["nodes"][0]["environments"],
                }
            ],
            "verified_multinode_allocations": [],
        }
    pool_path.write_text(json.dumps(pools))
    return pool["nodes"]


class FakeControlServer:
    """In-process Control Center stub enforcing PR #95 wire invariants."""

    def __init__(self, tasks: list[dict], *, pool_owners: dict[str, str]):
        self.lock = threading.Lock()
        self.tasks = {t["task_id"]: copy.deepcopy(t) for t in tasks}
        self.pool_owners = dict(pool_owners)
        self.results: dict[str, dict] = {}
        self.statuses: list[dict] = []
        self.rejected_409: list[str] = []

    def _http_err(self, path: str, code: int, error: str, headers=None):
        return urllib.error.HTTPError(
            f"https://control.example.test{path}",
            code,
            error,
            headers or {},
            io.BytesIO(json.dumps({"error": error}).encode()),
        )

    def handle(self, method: str, path: str, data=None, *, caller_worker: str):
        with self.lock:
            if method == "GET" and path == "/api/v1/worker/tasks":
                return {"tasks": [copy.deepcopy(t) for t in self.tasks.values()]}
            parts = path.strip("/").split("/")
            task_id = parts[4]
            task = self.tasks[task_id]
            if self.pool_owners.get(task["pool"]) != caller_worker:
                raise self._http_err(path, 403, "POOL_OWNER_MISMATCH")
            if method == "GET" and len(parts) == 5:
                return {"task": copy.deepcopy(task)}
            if method == "POST" and len(parts) == 6 and parts[5] == "report":
                encoded = json.dumps(data, separators=(",", ":")).encode()
                if len(encoded) > 1999:
                    raise ValueError(f"BODY_TOO_LARGE: {len(encoded)}")
                for key in data.get("exit_codes") or {}:
                    if not RANK_KEY.fullmatch(str(key)):
                        raise ValueError(f"invalid RANK_KEY: {key!r}")
                cur = str(task.get("status") or "queued").lower()
                req = str(data.get("status") or "").lower()
                if cur == "queued" and req in RUNNING_STATUSES:
                    user = task["user_id"]
                    running = sum(
                        1
                        for tid, other in self.tasks.items()
                        if tid != task_id
                        and other["user_id"] == user
                        and str(other["status"]).lower() in RUNNING_STATUSES
                    )
                    if running >= 2:
                        self.rejected_409.append(task_id)
                        raise self._http_err(
                            path, 409, "USER_RUNNING_LIMIT", {"Retry-After": "0.05"}
                        )
                nxt = (
                    req
                    if cur != "cancelling" or req in TERMINAL_STATUSES
                    else "cancelling"
                )
                task["status"] = nxt or cur
                if nxt in TERMINAL_STATUSES:
                    self.results[task_id] = copy.deepcopy(data)
                else:
                    self.statuses.append(copy.deepcopy(data))
                return {"ok": True, "cancel_requested": task["status"] == "cancelling"}
            raise ValueError(f"unexpected call: {method} {path}")

    def request_cancel(self, task_id: str) -> None:
        with self.lock:
            self.tasks[task_id].update(status="cancelling", cancel_requested=True)

    def mark_finished(self, task_id: str, status: str = "passed") -> None:
        with self.lock:
            self.tasks[task_id]["status"] = status

    def move_up(self, task_id: str) -> None:
        with self.lock:
            target = self.tasks[task_id]
            queued = sorted(
                (
                    t
                    for t in self.tasks.values()
                    if t["status"] == "queued" and t["pool"] == target["pool"]
                ),
                key=lambda t: (t["queue_priority"], t["created_at"], t["task_id"]),
            )
            idx = next(i for i, t in enumerate(queued) if t["task_id"] == task_id)
            pred = queued[idx - 1]
            pred["queue_priority"], target["queue_priority"] = (
                target["queue_priority"],
                pred["queue_priority"],
            )


def _make_client(
    state_dir: Path, server: FakeControlServer, *, worker: str = "blue", clock=None
) -> MultiPlatformClient:
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "state_dir": str(state_dir),
        "daily_upload_bytes": 10 * 1024 * 1024,
        "control_center": {
            "url": "https://control.example.test",
            "ci_reserve_bytes": 0,
        },
    }
    policy = Egress(worker, cfg, clock=clock or time.time)
    task_client = ControlCenterTaskClient(worker, cfg, CONTROL_TOKEN, policy=policy)

    def routed(method: str, path: str, data=None, *, timeout: int = 15):
        policy.before(
            task_client._request(path, data, method=method), repo="", provider="control"
        )
        return server.handle(method, path, data, caller_worker=worker)

    task_client.request = routed
    return MultiPlatformClient(None, {}, control_tasks=task_client)


def _run_until_reported(
    root: Path,
    worker: str,
    client: MultiPlatformClient,
    transport,
    server: FakeControlServer,
    task_ids: list[str],
    *,
    tag: str = "",
    before_wait=None,
) -> Router:
    env = {
        "LITE_ACTIONS_STATE_DIR": str(root / f"state{tag}"),
        "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / f"locks{tag}"),
    }
    with (
        patch.dict(os.environ, env, clear=False),
        patch("ci_core.transport.run", side_effect=transport),
    ):
        router = Router(root, worker, client, "bot")
        try:
            router.tick()
            if before_wait is not None:
                before_wait(router)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not all(
                tid in server.results for tid in task_ids
            ):
                router.tick()
                time.sleep(0.05)
        finally:
            router.close()
    return router


class CliTaskDispatchEndToEndST(unittest.TestCase):
    def test_st1_multinode_prepare_failure_rolls_back_and_releases_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "209"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}
            task = _sample_cli_task(submit_ms=450)
            task_id = task["task_id"]
            server = FakeControlServer([task], pool_owners={"pool_blue": "blue"})
            client = _make_client(root / "state", server)
            calls: list[tuple[str, str, dict]] = []
            lock = threading.Lock()

            def transport(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                host_id = ssh_to_host[host]
                with lock:
                    calls.append((host_id, action, payload))
                if action == "prepare":
                    if host_id == host1:
                        return _ssh_json({"error": "docker pull failed: 401"}, rc=1)
                    return _ssh_json({"staged_at": 1700000000, "stage_a_ms": 1200})
                if action == "cancel":
                    return _ssh_json({"cancelled": True, "lease_released": True})
                raise AssertionError(f"unexpected action: {action}")

            router = _run_until_reported(
                root, "blue", client, transport, server, [task_id]
            )
            rep = server.results[task_id]
            self.assertEqual(rep["status"], "failed")
            self.assertEqual(rep["result_status"], "INFRA_ERROR")
            self.assertTrue(rep["cleanup_verified"])
            self.assertEqual(rep["exit_codes"], {"0": 0, "1": 1})
            self.assertEqual(rep["allocated_nodes"], [host0, host1])
            self.assertEqual(rep["assets_group"], "209")
            self.assertEqual(rep["stage_timings"]["submit_ms"], 450)
            self.assertEqual(rep["stage_timings"]["stage_a_ms"], 1200)
            self.assertTrue(any(host1 in line for line in rep["last_20_lines"]))
            self.assertEqual(
                [(s["status"], s["allocated_nodes"]) for s in server.statuses],
                [("staging", [host0, host1])],
            )
            for h in (host0, host1):
                seq = [(a, p.get("reason")) for hh, a, p in calls if hh == h]
                self.assertEqual(
                    seq, [("prepare", None), ("cancel", "prepare_rollback")]
                )
            self.assertEqual(router.coordinator.all_active_leases(), [])

    def test_st2_running_task_cancelled_via_control_center_propagates_to_all_nodes(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "211"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}
            task = _sample_cli_task(task_id="20261211-094420-a00888888", submit_ms=300)
            task_id = task["task_id"]
            result_dir = f"/mnt/share/lite-actions/results/a00888888/{task_id}/"
            server = FakeControlServer([task], pool_owners={"pool_blue": "blue"})
            client = _make_client(root / "state", server)
            started = {host0: threading.Event(), host1: threading.Event()}
            stopped = {host0: threading.Event(), host1: threading.Event()}
            calls: list[tuple[str, str, dict]] = []
            lock = threading.Lock()

            def transport(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                host_id = ssh_to_host[host]
                with lock:
                    calls.append((host_id, action, payload))
                if action == "prepare":
                    return _ssh_json(
                        {
                            "staged_at": 1700000100,
                            "stage_a_ms": 800 if host_id == host0 else 950,
                        }
                    )
                if action == "run":
                    started[host_id].set()
                    stopped[host_id].wait(timeout=10.0)
                    return _ssh_json(
                        {"exit_code": 130, "tail": [f"{host_id} stopped"]}, rc=130
                    )
                if action == "cancel":
                    stopped[host_id].set()
                    return _ssh_json({"cancelled": True, "lease_released": True})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "result_dir": result_dir,
                            "lease_released": True,
                            "stage_b_ms": 1400,
                            "stage_c_ms": 2100,
                        }
                    )
                raise AssertionError(f"unexpected action: {action}")

            def trigger_cancel(_router):
                self.assertTrue(started[host0].wait(timeout=5.0))
                self.assertTrue(started[host1].wait(timeout=5.0))
                server.request_cancel(task_id)

            router = _run_until_reported(
                root,
                "blue",
                client,
                transport,
                server,
                [task_id],
                before_wait=trigger_cancel,
            )
            rep = server.results[task_id]
            self.assertEqual(rep["status"], "cancelled")
            self.assertEqual(rep["result_status"], "CANCELLED")
            self.assertEqual(rep["exit_code"], 130)
            self.assertEqual(rep["exit_codes"], {"0": 130, "1": 130})
            self.assertEqual(rep["allocated_nodes"], [host0, host1])
            self.assertEqual(rep["result_dir"], result_dir)
            self.assertEqual(rep["assets_group"], "mixed")
            self.assertEqual(
                rep["stage_timings"],
                {
                    "submit_ms": 300,
                    "stage_a_ms": 950,
                    "stage_b_ms": 1400,
                    "stage_c_ms": 2100,
                },
            )
            self.assertEqual(
                [(s["status"], s["allocated_nodes"]) for s in server.statuses],
                [("staging", [host0, host1]), ("running", [host0, host1])],
            )
            self.assertEqual(
                {
                    h
                    for h, a, p in calls
                    if a == "cancel" and p.get("reason") == "cancelled"
                },
                {host0, host1},
            )
            self.assertEqual(
                {h for h, a, _ in calls if a == "finalize"}, {host0, host1}
            )
            self.assertEqual(router.coordinator.all_active_leases(), [])

    def test_st4_yellow_cross_zone_isolation_409_cap_and_move_up_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_pools(root, assets_groups=("209", "209"), include_yellow=True)
            blue_explicit = _sample_cli_task(
                "20261211-100001-a00888888", worker="blue", pool="pool_blue", nnodes=1
            )
            blue_implicit = _sample_cli_task(
                "20261211-100002-a00888888", worker=None, pool="pool_blue", nnodes=1
            )
            run1 = _sample_cli_task(
                "20261211-090001-a00888888",
                worker="blue",
                pool="pool_blue",
                nnodes=1,
                status="running",
            )
            run2 = _sample_cli_task(
                "20261211-090002-a00888888",
                worker="blue",
                pool="pool_blue",
                nnodes=1,
                status="running",
            )
            task_a = _sample_cli_task(
                "20261211-100010-a00888888",
                worker="yellow",
                pool="pool_yellow",
                nnodes=1,
                queue_priority=1,
                created_at="2026-12-11T02:00:10Z",
            )
            task_b = _sample_cli_task(
                "20261211-100011-a00888888",
                worker="yellow",
                pool="pool_yellow",
                nnodes=1,
                queue_priority=2,
                created_at="2026-12-11T02:00:11Z",
            )
            server = FakeControlServer(
                [blue_explicit, blue_implicit, run1, run2, task_a, task_b],
                pool_owners={"pool_blue": "blue", "pool_yellow": "yellow"},
            )
            now = [time.time()]

            def clock():
                now[0] += 10.0
                return now[0]

            client = _make_client(root / "state", server, worker="yellow", clock=clock)
            launch_order: list[str] = []
            lock = threading.Lock()

            def transport(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prepare":
                    with lock:
                        launch_order.append(payload["task_id"])
                    return _ssh_json({"staged_at": 1700000200, "stage_a_ms": 250})
                if action == "run":
                    return _ssh_json(
                        {"exit_code": 0, "stage_b_ms": 400, "tail": ["ok"]}
                    )
                if action == "finalize":
                    return _ssh_json(
                        {
                            "result_dir": f"/mnt/share/lite-actions/results/a00888888/{payload['task_id']}/",
                            "lease_released": True,
                            "stage_c_ms": 120,
                        }
                    )
                raise AssertionError(f"unexpected action: {action}")

            def verify_409_then_move_up(router: Router):
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and (
                    not server.rejected_409 or router.active
                ):
                    router.pump()
                    time.sleep(0.02)
                self.assertIn(task_a["task_id"], server.rejected_409)
                self.assertEqual(launch_order, [])
                self.assertEqual(router.coordinator.all_active_leases(), [])
                self.assertEqual(
                    {r["run"]["id"] for r in router.state.read().values()},
                    {task_a["task_id"], task_b["task_id"]},
                )
                server.move_up(task_b["task_id"])
                server.mark_finished(run1["task_id"])
                server.mark_finished(run2["task_id"])
                router.next_discovery = 0.0
                time.sleep(0.08)

            _run_until_reported(
                root,
                "yellow",
                client,
                transport,
                server,
                [task_a["task_id"], task_b["task_id"]],
                before_wait=verify_409_then_move_up,
            )
            self.assertEqual(launch_order, [task_b["task_id"], task_a["task_id"]])
            for tid in (task_b["task_id"], task_a["task_id"]):
                phases = [
                    (s["status"], s["allocated_nodes"])
                    for s in server.statuses
                    if s["task_id"] == tid
                ]
                self.assertEqual(
                    phases,
                    [("staging", ["192.0.2.20:22"]), ("running", ["192.0.2.20:22"])],
                )
                self.assertEqual(server.results[tid]["exit_codes"], {"0": 0})
            self.assertNotIn(blue_explicit["task_id"], server.results)
            self.assertNotIn(blue_implicit["task_id"], server.results)

    def test_st6_prepare_exception_rollback_hung_grace_cancel_and_unconfirmed_release(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "209"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}

            # Part A: Unexpected exception during prepare rolls back all sibling nodes cleanly.
            task_a = _sample_cli_task("20261211-110001-a00888888")
            server_a = FakeControlServer([task_a], pool_owners={"pool_blue": "blue"})
            client_a = _make_client(root / "state_a", server_a)
            calls_a: list[tuple[str, str, dict]] = []
            lock = threading.Lock()

            def boom_transport(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                host_id = ssh_to_host[host]
                with lock:
                    calls_a.append((host_id, action, payload))
                if action == "prepare":
                    if host_id == host1:
                        raise ValueError("unexpected prepare crash")
                    return _ssh_json({"staged_at": 1700000300, "stage_a_ms": 500})
                if action == "cancel":
                    return _ssh_json({"cancelled": True, "lease_removed": True})
                raise AssertionError(f"unexpected action: {action}")

            router_a = _run_until_reported(
                root,
                "blue",
                client_a,
                boom_transport,
                server_a,
                [task_a["task_id"]],
                tag="_a",
            )
            rep_a = server_a.results[task_a["task_id"]]
            self.assertEqual(rep_a["status"], "failed")
            self.assertTrue(rep_a["cleanup_verified"])
            self.assertEqual(set(rep_a["exit_codes"]), {"0", "1"})
            self.assertEqual(router_a.coordinator.all_active_leases(), [])
            self.assertEqual(
                {
                    h
                    for h, a, p in calls_a
                    if a == "cancel" and p.get("reason") == "prepare_rollback"
                },
                {host0, host1},
            )

            # Part B: Hung run past grace_deadline triggers cancel BEFORE finalize, and
            # empty stdout without explicit lease_released flags cleanup_verified=False.
            task_b = _sample_cli_task("20261211-110003-a00888888")
            server_b = FakeControlServer([task_b], pool_owners={"pool_blue": "blue"})
            client_b = _make_client(root / "state_b", server_b)
            release_hung = threading.Event()
            seq: list[tuple[str, str]] = []

            def hung_transport(host, script, *, timeout=90, check=True, stdin=None):
                action, _ = _parse_agent_cmd(script)
                host_id = ssh_to_host[host]
                with lock:
                    seq.append((host_id, action))
                if action == "prepare":
                    return _ssh_json({"staged_at": 1700000400, "stage_a_ms": 200})
                if action == "run":
                    if host_id == host0:
                        return _ssh_json(
                            {"exit_code": 2, "tail": ["rank0 failed"]}, rc=2
                        )
                    release_hung.wait(timeout=5.0)
                    return _ssh_json({"exit_code": 137}, rc=137)
                if action == "cancel":
                    # host1 returns empty stdout (missing lease_released); host0 confirms explicitly.
                    return (
                        _ssh_json(None, rc=0)
                        if host_id == host1
                        else _ssh_json({"cancelled": True, "lease_released": True})
                    )
                if action == "finalize":
                    return (
                        _ssh_json(None, rc=0)
                        if host_id == host1
                        else _ssh_json({"lease_released": True, "stage_c_ms": 100})
                    )
                raise AssertionError(f"unexpected action: {action}")

            try:
                with patch("ci_core.executor._CLI_RUN_GRACE_SECONDS", 0.15):
                    _run_until_reported(
                        root,
                        "blue",
                        client_b,
                        hung_transport,
                        server_b,
                        [task_b["task_id"]],
                        tag="_b",
                    )
            finally:
                release_hung.set()

            rep_b = server_b.results[task_b["task_id"]]
            self.assertEqual(rep_b["status"], "failed")
            self.assertEqual(rep_b["result_status"], "INFRA_ERROR")
            self.assertEqual(rep_b["exit_codes"], {"0": 2, "1": 125})
            # Empty stdout without explicit lease_released: true MUST fail cleanup verification!
            self.assertFalse(rep_b["cleanup_verified"])
            host1_actions = [a for h, a in seq if h == host1]
            self.assertGreaterEqual(host1_actions.count("cancel"), 2)
            # Initial sibling_failed + grace-expiry cancel both occur before finalize.
            self.assertLess(
                host1_actions.index("cancel"), host1_actions.index("finalize")
            )
            self.assertGreaterEqual(
                host1_actions[: host1_actions.index("finalize")].count("cancel"), 2
            )


if __name__ == "__main__":
    unittest.main()
