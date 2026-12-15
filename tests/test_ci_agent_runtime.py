"""End-to-end failure-mode ST suite for CI Dockerfile caching & agent_runtime execution."""

from __future__ import annotations

import hashlib
import io
import json
import shlex
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ci_core.config import PoolDefaultError, runtime_case, validate_pools
from ci_core.contract import create_plan, digest as plan_digest, normalize, parse_plan
from ci_core.registry import approve_case_environment
from ci_core.resources import PhysicalResourceCoordinator
from ci_core.router import Router
from ci_core.test_broker import TestBrokerServer


SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
IMAGE_REF = f"registry.internal:5000/ci/model-x@{DIGEST}"


def _sample_workers() -> dict:
    return {
        "blue": {
            "enabled": True,
            "case_environments": {
                "pool-agent": {
                    "ASCEND_SET_ENV_PATH": ["/usr/local/Ascend/cann/set_env.sh"],
                    "HF_ASSETS_PATH": ["/mnt/share/assets/hf"],
                },
                "pool-empty": {},
                "default": {
                    "ASCEND_SET_ENV_PATH": ["/usr/local/Ascend/legacy/set_env.sh"],
                },
            },
        }
    }


def _sample_pools(*, with_agent_runtime: bool = True) -> dict:
    pool: dict = {
        "type": "ascend-a5",
        "owner": "blue",
        "enabled": True,
        "process_indexing": "card",
        "scheduling_mode": "lite-actions",
        "stage_root": "/var/lib/lite-actions/custom-runs",
        "stage_min_free_gb": 50,
        "runtime_env": {"HCCL_WHITELIST_DISABLE": "1"},
        "nodes": [
            {
                "host_id": "192.0.2.10:22",
                "ssh": "node-qrun",
                "node_ip": "192.0.2.10",
                "network_interface": "eth0",
                "scheduling_mode": "qrun",
                "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
                "allocation_groups": [{"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": True}],
                "capabilities": ["train", "npu_smoke", "cli"],
            },
            {
                "host_id": "192.0.2.11:22",
                "ssh": "node-down",
                "node_ip": "192.0.2.11",
                "network_interface": "eth0",
                "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
                "allocation_groups": [{"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": False}],
                "capabilities": ["train", "npu_smoke", "cli"],
            },
            {
                "host_id": "192.0.2.12:22",
                "ssh": "node-a",
                "node_ip": "192.0.2.12",
                "network_interface": "eth0",
                "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
                "allocation_groups": [{"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": True}],
                "capabilities": ["train", "npu_smoke", "cli"],
            },
            {
                "host_id": "192.0.2.13:22",
                "ssh": "node-b",
                "node_ip": "192.0.2.13",
                "network_interface": "eth0",
                "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
                "allocation_groups": [{"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": True}],
                "capabilities": ["train", "npu_smoke", "cli"],
            },
        ],
        "verified_multinode_allocations": [
            [
                {"host_id": "192.0.2.12:22", "devices": [0, 1, 2, 3, 4, 5, 6, 7]},
                {"host_id": "192.0.2.13:22", "devices": [0, 1, 2, 3, 4, 5, 6, 7]},
            ]
        ],
    }
    if with_agent_runtime:
        pool["agent_runtime"] = {
            "user": "liteci",
            "build_args": {"BASE_IMAGE": "registry.internal:5000/base/cann:9.3.0"},
        }
    return {"pool-agent": pool}


def _make_source_archive(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        with tempfile.TemporaryDirectory() as src:
            sp = Path(src)
            (sp / ".ci").mkdir()
            (sp / "src").mkdir()
            (sp / ".ci" / "a5.dockerfile").write_text("FROM alpine:3.19\n", encoding="utf-8")
            (sp / "requirements.txt").write_text("pytest==8.3.2\n", encoding="utf-8")
            (sp / "src" / "app.py").write_text("print('business code')\n", encoding="utf-8")
            for item in sp.rglob("*"):
                if item.is_file():
                    tf.add(item, arcname=item.relative_to(sp).as_posix())
    return path


class _FakePlatformClient:
    def __init__(self, plans_by_run: dict[tuple[str, int], dict]):
        self.plans_by_run = plans_by_run
        self.results: list[dict] = []
        self.repo = "cann/torchtitan-npu"
        self._comment_seq = 0

    def for_run(self, _run):
        return self

    def for_repo(self, _repo):
        return self

    def validate_current(self, _run):
        return None

    def ci_request(self, run):
        return self.plans_by_run.get((str(run["id"]), int(run.get("run_attempt", 1))))

    def commit_comments(self, _sha, *, category="lookup"):
        return []

    def request(self, _method, _path, _body=None):
        return {}

    def send_result(self, _sha, body, *, category="terminal"):
        self._comment_seq += 1
        if category in ("terminal", "terminal_retry") and isinstance(body, str):
            lines = body.splitlines()
            if len(lines) >= 2 and lines[1].startswith("{"):
                self.results.append(json.loads(lines[1]))
        return {"id": self._comment_seq}

    def check_run_status(self, _run):
        return {"status": "in_progress"}


def _make_run(run_id: str, archive: Path, *, attempt: int = 1) -> dict:
    return {
        "id": run_id,
        "run_number": 42,
        "name": "lite-ci-per-pr-alltest",
        "run_attempt": attempt,
        "head_sha": SHA,
        "path": ".gitcode/workflows/per_pr_alltest.yml",
        "status": "in_progress",
        "event": "workflow_dispatch",
        "created_at": "2026-12-15T00:00:00Z",
        "_ci_repo": "cann/torchtitan-npu",
        "_ci_provider": "gitcode",
        "_ci_stage_archive": str(archive),
    }


def _make_case_item(test_name: str, *, nnodes: int = 1, worker: str = "blue", index: int = 0) -> dict:
    defaults = {"worker": worker, "target_pool": "pool-agent", "docker": ""}
    obj = SimpleNamespace(
        test_name=test_name,
        test_descr=f"{test_name} descr",
        nnodes=nnodes,
        ngpu=8,
        timeout=1200,
        ci_kind="train",
        ci_overrides={"worker": worker, "target_pool": "pool-agent", "docker": None},
        env_vars={"ASCEND_SET_ENV_PATH": "/usr/local/Ascend/cann/set_env.sh"},
    )
    return normalize(obj, defaults, index)


def _make_plan(items: list[dict], *, run_id: str, attempt: int = 1, worker: str = "blue") -> dict:
    return create_plan(
        items,
        run_id=run_id,
        attempt=attempt,
        sha=SHA,
        workflow="per_pr_alltest.yml",
        defaults={"worker": worker, "target_pool": "pool-agent", "docker": ""},
        repo="cann/torchtitan-npu",
        provider="gitcode",
        image={
            "dockerfile": ".ci/a5.dockerfile",
            "context": ".",
            "build_args": {"BASE_IMAGE": "public.registry/cann:9.3.0"},
            "dependencies": ["requirements.txt"],
            "repo_key": "model-x",
        },
    )


def _extract_tar_members(raw: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
        return sorted(m.name for m in tf.getmembers() if m.isfile())


def _parse_agent_cmd(command: str) -> tuple[str | None, dict | None]:
    tokens = shlex.split(command)
    if len(tokens) >= 4 and tokens[0] == "lite-actions-agent" and tokens[2] == "--payload":
        return tokens[1], (None if tokens[3] == "-" else json.loads(tokens[3]))
    return None, None


class _FakeClusterTransport:
    """Minimal SSH/transport boundary stub driving real Router/Executor/Broker code end-to-end."""

    def __init__(
        self,
        *,
        down_hosts: set[str] | None = None,
        fail_ensure_hosts: set[str] | None = None,
        fail_prepare_hosts: set[str] | None = None,
        run_started: threading.Event | None = None,
        release_run: threading.Event | None = None,
    ):
        self.down_hosts = set(down_hosts or ())
        self.fail_ensure_hosts = set(fail_ensure_hosts or ())
        self.fail_prepare_hosts = set(fail_prepare_hosts or ())
        self.run_started = run_started
        self.release_run = release_run
        self.ensure_calls: list[tuple[str, dict]] = []
        self.context_tar_members: list[list[str]] = []
        self.agent_calls: list[tuple[str, str, dict]] = []
        self.disk_checks: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def transport_run(self, host: str, command: str, *, input=None, stdin=None, check=True, **_kw):
        if host in self.down_hosts:
            if check:
                raise RuntimeError(f"SSH operation failed on {host}: exit=255")
            return SimpleNamespace(returncode=255, stdout="", stderr="ssh unreachable")
        if "tar -xzf - -C" in command and isinstance(input, (bytes, bytearray)):
            with self._lock:
                self.context_tar_members.append(_extract_tar_members(bytes(input)))
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "cat >" in command and stdin is not None:
            _ = stdin.read()
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        action, payload = _parse_agent_cmd(command)
        if action == "ensure-ci-image" and isinstance(input, str):
            parsed = json.loads(input)
            with self._lock:
                self.ensure_calls.append((host, parsed))
            if host in self.fail_ensure_hosts:
                out = json.dumps({"ok": False, "error": "E_IMAGE_BUILD_FAILED", "message": "build boom"})
                return SimpleNamespace(returncode=1, stdout=out, stderr="")
            out = json.dumps({
                "ok": True,
                "status": "HIT",
                "cache_tag": "ci-aarch64-1111111111111111",
                "image_ref": IMAGE_REF,
                "digest": DIGEST,
            })
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return self.ssh(host, command, check=check)

    def ssh(self, host: str, command: str, *, check=True, **_kw):
        if host in self.down_hosts:
            if check:
                raise RuntimeError(f"SSH operation failed on {host}: exit=255")
            return SimpleNamespace(returncode=255, stdout="", stderr="ssh unreachable")
        if "df -B1" in command:
            with self._lock:
                self.disk_checks.append((host, command))
            return SimpleNamespace(returncode=0, stdout=f"{120 * 1024**3}\n", stderr="")
        action, payload = _parse_agent_cmd(command)
        if action is not None and payload is not None:
            with self._lock:
                self.agent_calls.append((host, action, payload))
            if action == "prepare":
                if host in self.fail_prepare_hosts:
                    out = json.dumps({"ok": False, "error": "E_DOCKER_PULL_FAILED", "message": "pull boom"})
                    return SimpleNamespace(returncode=1, stdout=out, stderr="")
                stage_root = payload.get("stage_root", "/var/lib/lite-actions/runs")
                run_dir = f"{stage_root}/{payload['task_id']}/node{payload['rank']}"
                return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "run_dir": run_dir}), stderr="")
            if action == "run":
                if self.run_started is not None:
                    self.run_started.set()
                if self.release_run is not None:
                    self.release_run.wait(timeout=5.0)
                return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "exit_code": 0, "tail": ["step 1 loss=1.2"]}), stderr="")
            if action in ("cancel", "finalize"):
                return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "lease_released": True}), stderr="")
        # Handle archive cache check / sha256sum / extract commands from stage()
        if "test -f " in command and ".archive-cache" in command:
            if check:
                raise RuntimeError("cache miss")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class TestCiAgentRuntime(unittest.TestCase):
    def _make_router(
        self,
        tmp: Path,
        plans_by_run: dict[tuple[str, int], dict],
        *,
        pools: dict | None = None,
    ) -> tuple[Router, _FakePlatformClient, PhysicalResourceCoordinator, Path]:
        cfg = tmp / "config"
        cfg.mkdir(exist_ok=True)
        (cfg / "workers.json").write_text(json.dumps(_sample_workers()), encoding="utf-8")
        (cfg / "pools.json").write_text(
            json.dumps(pools if pools is not None else _sample_pools()), encoding="utf-8"
        )
        archive = _make_source_archive(tmp / "src.tar.gz")
        client = _FakePlatformClient(plans_by_run)
        router = Router(tmp, "blue", client, "reporter")
        self.addCleanup(router.close)
        return router, client, router.coordinator, archive

    def _drive_router(self, router: Router, *, expect_results: int, client: _FakePlatformClient, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            router.pump()
            router.flush()
            if len(client.results) >= expect_results and not router.active:
                return
            time.sleep(0.03)
        self.fail(f"timed out waiting for {expect_results} results; got {client.results!r}")

    def test_contract_and_config_validation_boundaries(self) -> None:
        item = _make_case_item("smoke_a5")
        plan = _make_plan([item], run_id="r-1")
        parsed = parse_plan(
            plan,
            {"id": "r-1", "run_attempt": 1, "head_sha": SHA, "_ci_provider": "gitcode"},
            "per_pr_alltest.yml",
            repo="cann/torchtitan-npu",
        )
        self.assertEqual(len(parsed), 1)
        for bad_image in (
            {"dockerfile": ".ci/a5.dockerfile", "cache_files": ["requirements.txt"]},
            {"dockerfile": ".ci/a5.dockerfile", "reference": "reg/ns/app:1"},
            {"dockerfile": "../escape.dockerfile"},
            {"dockerfile": ".ci/a5.dockerfile", "repo_key": "BAD/KEY"},
        ):
            with self.subTest(bad_image=bad_image):
                with self.assertRaises(ValueError):
                    create_plan(
                        [item], run_id="r-1", attempt=1, sha=SHA, workflow="per_pr_alltest.yml",
                        defaults={"worker": "blue", "target_pool": "pool-agent", "docker": ""},
                        repo="cann/torchtitan-npu", provider="gitcode", image=bad_image,
                    )

        workers = _sample_workers()
        for bad_rt in (
            {"user": "liteci", "builder_ssh": "node-a"},
            {"user": "liteci", "default_image_ref": None},
            {"user": "liteci", "build_args": None},
        ):
            pools = _sample_pools()
            pools["pool-agent"]["agent_runtime"] = bad_rt
            with self.subTest(bad_rt=bad_rt):
                with self.assertRaises(ValueError):
                    validate_pools(pools, workers)

        # Without agent_runtime, docker=None still fails closed when no permanent container exists.
        with self.assertRaises(PoolDefaultError):
            runtime_case(item, _sample_pools(with_agent_runtime=False), "blue")

        # Empty pool rule {} must NOT fall through to a legacy "default" entry.
        with self.assertRaises(ValueError):
            approve_case_environment(
                {"ASCEND_SET_ENV_PATH": "/usr/local/Ascend/legacy/set_env.sh"},
                workers["blue"]["case_environments"],
                None,
                kind="train",
                pool_name="pool-empty",
            )

    def test_router_e2e_off_card_failover_multicase_pass_and_task_id_uniqueness(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            c1 = _make_case_item("case_single_train_very_long_identifier_a", nnodes=1, index=0)
            c2 = _make_case_item("case_multinode_train_very_long_identifier_b", nnodes=2, index=1)
            run_id = "21a3c679f67c484eb5dedaeaf9ffe631"
            plan = _make_plan([c1, c2], run_id=run_id)
            router, client, coord, archive = self._make_router(tmp, {(run_id, 1): plan})
            fake = _FakeClusterTransport(down_hosts={"node-down"})

            run = _make_run(run_id, archive, attempt=1)
            with (
                mock.patch("ci_core.transport.run", side_effect=fake.transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake.ssh),
                mock.patch("ci_core.executor.select_remote", return_value=["step 1 loss=1.23"]),
            ):
                router.receive([run])
                self._drive_router(router, expect_results=2, client=client)

            self.assertEqual([r["status"] for r in client.results], ["PASS", "PASS"])
            self.assertEqual(coord.all_active_leases(), [])
            # Off-card image resolution skipped node-qrun, failed over from node-down -> node-a, and ran ONCE for both cases.
            self.assertEqual(len(fake.ensure_calls), 1)
            self.assertEqual(fake.ensure_calls[0][0], "node-a")
            self.assertEqual(fake.ensure_calls[0][1]["dependencies"], ["requirements.txt"])
            # Minimal KB-sized context tar contains ONLY dockerfile + declared dependencies (no src/app.py).
            self.assertEqual(fake.context_tar_members, [[".ci/a5.dockerfile", "requirements.txt"]])
            # check_stage_disk ran and prepare received pool's custom stage_root.
            self.assertTrue(fake.disk_checks)
            prep_payloads = [p for _, act, p in fake.agent_calls if act == "prepare"]
            self.assertTrue(all(p["stage_root"] == "/var/lib/lite-actions/custom-runs" for p in prep_payloads))
            self.assertTrue(all(p.get("keep_image") is True for p in prep_payloads))
            # Multi-node case ran `entrypoint verify` on rank 0 after launch.
            run_cmds = [p["command"] for _, act, p in fake.agent_calls if act == "run"]
            self.assertTrue(any("entrypoint verify" in cmd for cmd in run_cmds))
            # Same-run task_ids sent to agent are <= 48 chars and distinct so container names never collide.
            task_ids = {p["task_id"] for p in prep_payloads}
            self.assertEqual(len(task_ids), 2)
            self.assertTrue(all(len(tid) <= 48 for tid in task_ids))

    def test_router_e2e_image_failure_no_negative_cache_and_prepare_infra_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            c1 = _make_case_item("case_alpha", nnodes=1, index=0)
            c2 = _make_case_item("case_beta", nnodes=1, index=1)
            run_id = "run-img-fail"
            plan_a1 = _make_plan([c1, c2], run_id=run_id, attempt=1)
            plan_a2 = _make_plan([c1], run_id=run_id, attempt=2)
            router, client, coord, archive = self._make_router(
                tmp, {(run_id, 1): plan_a1, (run_id, 2): plan_a2}
            )
            fake = _FakeClusterTransport(down_hosts={"node-down"}, fail_ensure_hosts={"node-a"})

            # 1. Attempt 1: off-card image build fails -> 0 NPU leases acquired, both cases finish INFRA_ERROR.
            run1 = _make_run(run_id, archive, attempt=1)
            with (
                mock.patch("ci_core.transport.run", side_effect=fake.transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake.ssh),
                mock.patch.object(coord, "acquire", wraps=coord.acquire) as m_acquire,
            ):
                router.receive([run1])
                self._drive_router(router, expect_results=2, client=client)
            self.assertEqual(m_acquire.call_count, 0)
            self.assertEqual([r["status"] for r in client.results], ["INFRA_ERROR", "INFRA_ERROR"])

            # 2. Attempt 2 (Re-run on same commit after transient fix): MUST NOT hit negative cache;
            #    here prepare fails -> must rollback all nodes and map non-cli infra_error to INFRA_ERROR.
            fake.fail_ensure_hosts.clear()
            fake.fail_prepare_hosts.add("node-a")
            fake.fail_prepare_hosts.add("node-b")
            run2 = {**run1, "run_attempt": 2}
            with (
                mock.patch("ci_core.transport.run", side_effect=fake.transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake.ssh),
            ):
                router.receive([run2])
                self._drive_router(router, expect_results=3, client=client)
            self.assertEqual(client.results[-1]["status"], "INFRA_ERROR")
            self.assertEqual(coord.all_active_leases(), [])
            # cancel never passes redundant keep_image (prepare lease is sole source of truth).
            cancel_payloads = [p for _, act, p in fake.agent_calls if act == "cancel"]
            self.assertTrue(cancel_payloads)
            self.assertTrue(all("keep_image" not in p for p in cancel_payloads))

    def test_router_e2e_cancel_mid_run_releases_lease_without_redundant_keep_image(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            c1 = _make_case_item("case_cancel", nnodes=1, index=0)
            run_id = "run-cancel-1"
            plan = _make_plan([c1], run_id=run_id)
            router, client, coord, archive = self._make_router(tmp, {(run_id, 1): plan})
            run_started = threading.Event()
            release_run = threading.Event()
            fake = _FakeClusterTransport(
                down_hosts={"node-down"}, run_started=run_started, release_run=release_run
            )

            run = _make_run(run_id, archive, attempt=1)
            with (
                mock.patch("ci_core.transport.run", side_effect=fake.transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake.ssh),
                mock.patch("ci_core.executor.select_remote", return_value=["step 1 loss=1.0"]),
            ):
                router.receive([run])
                deadline = time.monotonic() + 5.0
                while not run_started.is_set() and time.monotonic() < deadline:
                    router.pump()
                    time.sleep(0.02)
                self.assertTrue(run_started.is_set())
                for _fut, ev, _rid in list(router.active.values()):
                    ev.set()
                release_run.set()
                self._drive_router(router, expect_results=1, client=client)

            self.assertEqual(client.results[0]["status"], "CANCELLED")
            self.assertTrue(client.results[0]["cleanup_verified"])
            self.assertEqual(coord.all_active_leases(), [])
            for _, act, payload in fake.agent_calls:
                if act in ("cancel", "finalize"):
                    self.assertNotIn("keep_image", payload)

    def test_broker_e2e_pool_env_off_card_image_pass_and_infra_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pools = _sample_pools()
            workers = _sample_workers()
            (tmp / "config").mkdir()
            (tmp / "config/pools.json").write_text(json.dumps(pools), encoding="utf-8")
            (tmp / "config/workers.json").write_text(json.dumps(workers), encoding="utf-8")
            archive = _make_source_archive(tmp / "src.tar.gz")
            item = _make_case_item("case_broker_ci", nnodes=1, worker="blue-test-id77a1")
            plan = _make_plan([item], run_id="run-broker-1", worker="blue-test-id77a1")
            client = _FakePlatformClient({("run-broker-1", 1): plan})
            coord = PhysicalResourceCoordinator(tmp / "broker-locks")
            broker = TestBrokerServer(
                socket_path=tmp / "broker.sock",
                worker_id="blue-test-id77a1",
                main_root=tmp,
                state_dir=tmp / "broker-state",
                pools_path=tmp / "config/pools.json",
                pools=pools,
                pools_revision=1,
                workers=workers,
                author="reporter",
                address="192.0.2.1",
                release_sha=SHA,
                client=client,
                coordinator=coord,
                repos=("cann/torchtitan-npu",),
                gitcode_repos=("cann/torchtitan-npu",),
                scope={
                    "gitcode_repo": "cann/torchtitan-npu",
                    "allow_gitcode_test_worker": True,
                },
                enforce_peercred=False,
            )
            fake = _FakeClusterTransport(down_hosts={"node-down"})
            run = _make_run("run-broker-1", archive, attempt=1)
            payload = {
                "key": "k-broker-pass",
                "run": run,
                "item": item,
                "digest": plan_digest(plan),
                "defaults": plan["defaults"],
                "plan_image": plan["image"],
            }
            with (
                mock.patch("ci_core.transport.run", side_effect=fake.transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake.ssh),
                mock.patch("ci_core.executor.select_remote", return_value=["step 1 loss=0.9"]),
            ):
                res_pass = broker._handle_request_run(payload)
            self.assertEqual(res_pass["status"], "PASS")
            self.assertEqual(coord.all_active_leases(), [])
            # Verified pool-scoped case_environments injected HF_ASSETS_PATH for docker=None under Broker.
            run_env = next(p["env"] for _, act, p in fake.agent_calls if act == "run")
            self.assertEqual(run_env["HF_ASSETS_PATH"], "/mnt/share/assets/hf")

            # Prepare failure under Broker maps infra_error=True -> INFRA_ERROR with zero lease leak.
            fake.fail_prepare_hosts.update({"node-a", "node-b"})
            with (
                mock.patch("ci_core.transport.run", side_effect=fake.transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake.ssh),
            ):
                res_err = broker._handle_request_run({**payload, "key": "k-broker-infra"})
            self.assertEqual(res_err["status"], "INFRA_ERROR")
            self.assertEqual(coord.all_active_leases(), [])


if __name__ == "__main__":
    unittest.main()
