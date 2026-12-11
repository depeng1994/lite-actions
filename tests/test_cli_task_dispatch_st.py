"""End-to-end failure-mode STs for Control Center CLI task dispatch, rollback, and cancel."""

from __future__ import annotations

import copy
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_core.contract import CLI_PROVIDER, digest, parse_plan
from ci_core.control_tasks import ControlCenterTaskClient
from ci_core.egress_policy import Egress
from ci_core.gitcode import MultiPlatformClient
from ci_core.router import Router
from tests.scenarios import write_workspace

SHA = "a" * 40
DIGEST = "b" * 64
VERSION_ID = "7c1e9a0b42d3"
CONTROL_TOKEN = "control-machine-token-123456"


def _parse_agent_invocation(script: str) -> tuple[str, dict]:
    tokens = shlex.split(script)
    assert len(tokens) == 4, f"unexpected agent command: {script!r}"
    assert tokens[0] == "lite-actions-agent"
    assert tokens[2] == "--payload"
    return tokens[1], json.loads(tokens[3])


def _sample_cli_task(
    task_id: str = "20261211-093015-a00888888",
    *,
    pool: str = "pool_blue",
    nnodes: int = 2,
    ngpus: int = 8,
    submit_ms: int = 450,
) -> dict:
    return {
        "task_id": task_id,
        "task_name": "base-accuracy",
        "user": "a00888888",
        "uid": 1001,
        "worker": "blue",
        "pool": pool,
        "status": "QUEUED",
        "created_at": "2026-12-11T01:30:15Z",
        "image_ref": f"10.200.0.209:5000/a00888888/vllm-ascend@sha256:{DIGEST}",
        "gitea_repo": "a00888888/vllm-ascend",
        "git_ref": f"refs/runs/{task_id}",
        "git_commit": SHA,
        "nnodes": nnodes,
        "ngpus_per_node": ngpus,
        "commands": {
            "0": "benchmarks/kimi_k3/start_prefill.sh",
            "1": "benchmarks/kimi_k3/start_decode.sh",
        }
        if nnodes == 2
        else {"0": "python -c 'print(1)'"},
        "env": {
            "MODEL_PATH": "/mnt/share_assets/models/Kimi-K3",
            "LD_LIBRARY_PATH": "/mnt/share/a00888888/lib:${LD_LIBRARY_PATH:-}",
        },
        "node_env": {"0": {"ROLE": "prefill"}, "1": {"ROLE": "decode"}}
        if nnodes == 2
        else {},
        "timeout_minute": 30,
        "version_id": VERSION_ID,
        "submit_ms": submit_ms,
    }


def _configure_two_node_pool(
    root: Path, *, assets_groups: tuple[str, str]
) -> list[dict]:
    write_workspace(root)
    pool_path = root / "config/pools.json"
    pools = json.loads(pool_path.read_text())
    pool = pools["pool_blue"]
    pool["type"] = "ascend-a5"
    pool["process_indexing"] = "card"
    for idx, node in enumerate(pool["nodes"]):
        node["device_ids"] = list(range(8))
        node["allocation_groups"] = [{"devices": list(range(8)), "verified": True}]
        node["capabilities"] = ["train", "npu_smoke", "cli"]
        node["assets_group"] = assets_groups[idx]
    pool["verified_multinode_allocations"] = [
        [
            {"host_id": node["host_id"], "devices": list(range(8))}
            for node in pool["nodes"]
        ]
    ]
    pool_path.write_text(json.dumps(pools))
    return pool["nodes"]


class FakeControlServer:
    """In-process stub for Control Center /api/v1/worker/tasks endpoints."""

    def __init__(self, tasks: list[dict]):
        self.lock = threading.Lock()
        self.tasks = {t["task_id"]: copy.deepcopy(t) for t in tasks}
        self.results: dict[str, dict] = {}
        self.statuses: list[dict] = []

    def handle(self, method: str, path: str, data=None, *, timeout: int = 15):
        with self.lock:
            if method == "GET" and path == "/api/v1/worker/tasks":
                return {"tasks": [copy.deepcopy(t) for t in self.tasks.values()]}
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[:4] == ["api", "v1", "worker", "tasks"]:
                task_id = parts[4]
                if method == "GET":
                    return {"task": copy.deepcopy(self.tasks[task_id])}
            if len(parts) == 6 and parts[:4] == ["api", "v1", "worker", "tasks"]:
                task_id, sub = parts[4], parts[5]
                if method == "POST" and sub == "report":
                    status = str(data.get("status") or "")
                    allowed = {
                        "queued",
                        "staging",
                        "running",
                        "passed",
                        "failed",
                        "timed_out",
                        "cancelled",
                    }
                    if status and status not in allowed:
                        raise ValueError(f"invalid report status: {status!r}")
                    if status in {"passed", "failed", "timed_out", "cancelled"}:
                        self.results[task_id] = copy.deepcopy(data)
                        self.tasks[task_id]["status"] = status
                    else:
                        self.statuses.append(copy.deepcopy(data))
                        if status:
                            self.tasks[task_id]["status"] = status
                    return {"ok": True}
            raise ValueError(f"unexpected Control Center call: {method} {path}")

    def request_cancel(self, task_id: str) -> None:
        with self.lock:
            self.tasks[task_id]["status"] = "CANCEL_REQUESTED"
            self.tasks[task_id]["cancel_requested"] = True


def _make_client(
    state_dir: Path, server: FakeControlServer
) -> tuple[ControlCenterTaskClient, MultiPlatformClient]:
    cfg = {
        "state_dir": str(state_dir),
        "control_center": {"url": "https://control.example.test"},
    }
    policy = Egress("blue", cfg)
    task_client = ControlCenterTaskClient("blue", cfg, CONTROL_TOKEN, policy=policy)

    def routed_request(method: str, path: str, data=None, *, timeout: int = 15):
        # Validate every request through Egress before delivering to the stub.
        import urllib.request

        payload = (
            json.dumps(
                data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
            if data is not None
            else None
        )
        req = urllib.request.Request(
            task_client.origin + path,
            data=payload,
            headers=task_client.headers,
            method=method,
        )
        policy.before(req, repo="", provider="control")
        return server.handle(method, path, data, timeout=timeout)

    task_client.request = routed_request
    return task_client, MultiPlatformClient(None, {}, control_tasks=task_client)


class CliTaskDispatchEndToEndST(unittest.TestCase):
    def test_st1_multinode_cli_prepare_failure_rolls_back_all_nodes_and_releases_lease(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_two_node_pool(root, assets_groups=("209", "209"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}
            task = _sample_cli_task(submit_ms=450)
            task_id = task["task_id"]
            server = FakeControlServer([task])
            _, client = _make_client(root / "state", server)

            calls_lock = threading.Lock()
            calls: list[tuple[str, str, dict]] = []

            def fake_transport_run(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_invocation(script)
                host_id = ssh_to_host[host]
                with calls_lock:
                    calls.append((host_id, action, payload))
                if action == "prepare":
                    if host_id == host1:
                        return subprocess.CompletedProcess(
                            ["ssh"],
                            1,
                            stdout=json.dumps(
                                {"error": "docker pull failed: 401 unauthorized"}
                            )
                            + "\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"staged_at": 1700000000, "stage_a_ms": 1200})
                        + "\n",
                        stderr="",
                    )
                if action == "cancel":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"cancelled": True, "lease_released": True})
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(
                    f"unexpected action after prepare failure: {action}"
                )

            env = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks"),
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch("ci_core.transport.run", side_effect=fake_transport_run),
            ):
                router = Router(root, "blue", client, "bot")
                try:
                    router.tick()
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and task_id not in server.results:
                        router.tick()
                        time.sleep(0.05)
                finally:
                    router.close()

            self.assertIn(task_id, server.results)
            reported = server.results[task_id]
            self.assertEqual(reported["status"], "failed")
            self.assertEqual(reported["result_status"], "INFRA_ERROR")
            self.assertTrue(reported["cleanup_verified"])
            self.assertEqual(reported["version_id"], VERSION_ID)
            self.assertEqual(reported["exit_codes"], {host0: 0, host1: 1})
            self.assertEqual(reported["assets_group"], "209")
            self.assertEqual(reported["assets_groups"], {host0: "209", host1: "209"})
            self.assertEqual(reported["stage_timings"]["submit_ms"], 450)
            self.assertEqual(reported["stage_timings"]["stage_a_ms"], 1200)
            self.assertTrue(
                any(host1 in line for line in reported["last_20_lines"]),
                f"failing host {host1} missing from {reported['last_20_lines']}",
            )

            actions_by_host = {}
            for host_id, action, payload in calls:
                actions_by_host.setdefault(host_id, []).append((action, payload))
            self.assertEqual(
                [a for a, _ in actions_by_host[host0]], ["prepare", "cancel"]
            )
            self.assertEqual(
                [a for a, _ in actions_by_host[host1]], ["prepare", "cancel"]
            )
            self.assertEqual(actions_by_host[host0][1][1]["reason"], "prepare_rollback")
            self.assertEqual(actions_by_host[host1][1][1]["reason"], "prepare_rollback")
            self.assertEqual(router.coordinator.all_active_leases(), [])

    def test_st2_running_cli_task_cancelled_via_control_center_propagates_to_all_nodes(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_two_node_pool(root, assets_groups=("209", "211"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}
            task = _sample_cli_task(task_id="20261211-094420-a00888888", submit_ms=300)
            task_id = task["task_id"]
            expected_result_dir = (
                f"/mnt/share/lite-actions/results/a00888888/{task_id}/"
            )
            server = FakeControlServer([task])
            _, client = _make_client(root / "state", server)

            run_started = {host0: threading.Event(), host1: threading.Event()}
            stop_run = {host0: threading.Event(), host1: threading.Event()}
            calls_lock = threading.Lock()
            calls: list[tuple[str, str, dict]] = []

            def fake_transport_run(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_invocation(script)
                host_id = ssh_to_host[host]
                with calls_lock:
                    calls.append((host_id, action, payload))
                if action == "prepare":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "staged_at": 1700000100,
                                "stage_a_ms": 800 if host_id == host0 else 950,
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                if action == "run":
                    run_started[host_id].set()
                    stop_run[host_id].wait(timeout=10.0)
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        130,
                        stdout=json.dumps(
                            {"exit_code": 130, "tail": [f"{host_id} stopped"]}
                        )
                        + "\n",
                        stderr="",
                    )
                if action == "cancel":
                    stop_run[host_id].set()
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"cancelled": True, "lease_released": True})
                        + "\n",
                        stderr="",
                    )
                if action == "finalize":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "result_dir": expected_result_dir,
                                "lease_released": True,
                                "stage_b_ms": 1400,
                                "stage_c_ms": 2100,
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(f"unexpected action: {action}")

            env = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks"),
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch("ci_core.transport.run", side_effect=fake_transport_run),
            ):
                router = Router(root, "blue", client, "bot")
                try:
                    router.tick()
                    self.assertTrue(run_started[host0].wait(timeout=5.0))
                    self.assertTrue(run_started[host1].wait(timeout=5.0))
                    server.request_cancel(task_id)
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and task_id not in server.results:
                        router.tick()
                        time.sleep(0.05)
                finally:
                    router.close()

            self.assertIn(task_id, server.results)
            reported = server.results[task_id]
            self.assertEqual(reported["status"], "cancelled")
            self.assertEqual(reported["result_status"], "CANCELLED")
            self.assertEqual(reported["exit_code"], 130)
            self.assertEqual(reported["result_dir"], expected_result_dir)
            self.assertEqual(reported["version_id"], VERSION_ID)
            self.assertEqual(reported["exit_codes"], {host0: 130, host1: 130})
            self.assertTrue(reported["cleanup_verified"])
            self.assertEqual(reported["assets_group"], "mixed")
            self.assertEqual(reported["assets_groups"], {host0: "209", host1: "211"})
            self.assertEqual(
                reported["stage_timings"],
                {
                    "submit_ms": 300,
                    "stage_a_ms": 950,
                    "stage_b_ms": 1400,
                    "stage_c_ms": 2100,
                },
            )

            cancelled_hosts = {
                host_id
                for host_id, action, payload in calls
                if action == "cancel" and payload.get("reason") == "cancelled"
            }
            finalized_hosts = {
                host_id for host_id, action, _ in calls if action == "finalize"
            }
            self.assertEqual(cancelled_hosts, {host0, host1})
            self.assertEqual(finalized_hosts, {host0, host1})
            self.assertEqual(router.coordinator.all_active_leases(), [])

    def test_st3_parse_plan_rejects_unsafe_cli_plans(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = FakeControlServer([_sample_cli_task()])
            task_client, _ = _make_client(Path(tmp), server)
            runs = task_client.running_workflows()
            self.assertEqual(len(runs), 1)
            run = runs[0]
            valid_plan = task_client.ci_request(run)
            self.assertIsNotNone(valid_plan)
            # Baseline canonical plan must pass.
            parse_plan(valid_plan, run, CLI_PROVIDER, repo=run["_ci_repo"])

            def redigest(plan: dict) -> dict:
                updated = copy.deepcopy(plan)
                updated.pop("plan_digest", None)
                updated["plan_digest"] = digest(updated)
                return updated

            # 1. Mutable image_ref without @sha256: digest.
            no_digest = copy.deepcopy(valid_plan)
            no_digest["cases"][0]["cli"]["image_ref"] = (
                "10.200.0.209:5000/a00888888/vllm-ascend:latest"
            )
            with self.assertRaisesRegex(ValueError, "image_ref"):
                parse_plan(redigest(no_digest), run, CLI_PROVIDER, repo=run["_ci_repo"])

            # 2. Shell injection in image_ref, git_ref, env value, and newline in command.
            bad_image = copy.deepcopy(valid_plan)
            bad_image["cases"][0]["cli"]["image_ref"] = (
                f"10.200.0.209:5000/a/b;rm -rf /@sha256:{DIGEST}"
            )
            with self.assertRaisesRegex(ValueError, "image_ref"):
                parse_plan(redigest(bad_image), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_ref = copy.deepcopy(valid_plan)
            bad_ref["cases"][0]["cli"]["git_ref"] = "refs/heads/main"
            with self.assertRaisesRegex(ValueError, "git_ref"):
                parse_plan(redigest(bad_ref), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_env = copy.deepcopy(valid_plan)
            bad_env["cases"][0]["cli"]["env"]["MODEL_PATH"] = "$(id)"
            with self.assertRaisesRegex(ValueError, "env"):
                parse_plan(redigest(bad_env), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_cmd = copy.deepcopy(valid_plan)
            bad_cmd["cases"][0]["cli"]["commands"]["0"] = "echo ok\nrm -rf /"
            with self.assertRaisesRegex(ValueError, "command"):
                parse_plan(redigest(bad_cmd), run, CLI_PROVIDER, repo=run["_ci_repo"])

            # 3. Invalid rank in commands and node_env.
            bad_rank = copy.deepcopy(valid_plan)
            bad_rank["cases"][0]["cli"]["commands"] = {
                "0": "echo 0",
                "2": "echo out-of-range",
            }
            with self.assertRaisesRegex(ValueError, "rank"):
                parse_plan(redigest(bad_rank), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_node_env = copy.deepcopy(valid_plan)
            bad_node_env["cases"][0]["cli"]["node_env"] = {"9": {"FOO": "bar"}}
            with self.assertRaisesRegex(ValueError, "node_env"):
                parse_plan(
                    redigest(bad_node_env), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

            # 4. Oversized resource topology (nnodes / ngpus_per_node) and timeout.
            too_many_nodes = copy.deepcopy(valid_plan)
            too_many_nodes["cases"][0]["resources"]["nodes"] = 32
            too_many_nodes["cases"][0]["cli"]["nnodes"] = 32
            too_many_nodes["cases"][0]["cli"]["commands"] = {
                str(i): "echo ok" for i in range(32)
            }
            with self.assertRaisesRegex(ValueError, "resource|topology"):
                parse_plan(
                    redigest(too_many_nodes), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

            too_many_gpus = copy.deepcopy(valid_plan)
            too_many_gpus["cases"][0]["resources"]["devices_per_node"] = 32
            too_many_gpus["cases"][0]["cli"]["ngpus_per_node"] = 32
            with self.assertRaisesRegex(ValueError, "resource|topology"):
                parse_plan(
                    redigest(too_many_gpus), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

            oversized_timeout = copy.deepcopy(valid_plan)
            oversized_timeout["cases"][0]["execution_timeout_seconds"] = 300 * 60
            oversized_timeout["cases"][0]["cli"]["timeout_minute"] = 300
            with self.assertRaisesRegex(ValueError, "timeout"):
                parse_plan(
                    redigest(oversized_timeout), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )


if __name__ == "__main__":
    unittest.main()
