"""End-to-end failure-mode tests for CI Dockerfile caching & agent_runtime execution."""

from __future__ import annotations

import json
import tarfile
import tempfile
import threading
import time
import unittest
from concurrent.futures import wait as futures_wait
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ci_core.config import PoolDefaultError, runtime_case, validate_pools
from ci_core.contract import create_plan, normalize, parse_plan
from ci_core.executor import execute
from ci_core.registry import approve_case_environment
from ci_core.router import Router
from ci_core.ssh_runner import agent_ensure_ci_image, logical_repo_key


SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
IMAGE_REF = f"registry.internal:5000/ci/torchtitan-npu@{DIGEST}"


def _sample_workers() -> dict:
    return {
        "blue": {
            "enabled": True,
            "case_environments": {
                "a5-share-blue": {
                    "ASCEND_SET_ENV_PATH": ["/usr/local/Ascend/cann/set_env.sh"],
                    "HF_ASSETS_PATH": ["/mnt/share/assets/hf"],
                }
            },
        }
    }


def _sample_pools(*, with_agent_runtime: bool = True) -> dict:
    pool: dict = {
        "type": "ascend-a5",
        "owner": "blue",
        "enabled": True,
        "process_indexing": "card",
        "stage_root": "/var/lib/lite-actions/runs",
        "runtime_env": {"HCCL_WHITELIST_DISABLE": "1"},
        "nodes": [
            {
                "host_id": "10.0.0.10:22",
                "ssh": "exec-node-0",
                "node_ip": "10.0.0.10",
                "network_interface": "eth0",
                "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
                "allocation_groups": [{"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": True}],
                "capabilities": ["train", "npu_smoke", "cli"],
            }
        ],
    }
    if with_agent_runtime:
        pool["agent_runtime"] = {
            "user": "liteci",
            "builder_ssh": "builder-node-0",
            "build_args": {"BASE_IMAGE": "registry.internal:5000/base/cann:9.3.0"},
        }
    return {"a5-share-blue": pool}


def _make_source_archive(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        with tempfile.TemporaryDirectory() as src:
            sp = Path(src)
            (sp / ".ci").mkdir()
            (sp / ".ci" / "a5.dockerfile").write_text("FROM alpine:3.19\n", encoding="utf-8")
            (sp / "requirements.txt").write_text("pytest==8.3.2\n", encoding="utf-8")
            for item in sp.rglob("*"):
                if item.is_file():
                    tf.add(item, arcname=item.relative_to(sp).as_posix())
    return path


class TestCiAgentRuntime(unittest.TestCase):
    def test_contract_config_and_env_approval_for_agent_runtime_pool(self) -> None:
        defaults = {"worker": "blue", "target_pool": "a5-share-blue", "docker": ""}
        test_obj = SimpleNamespace(
            test_name="dsv4_a5_case",
            test_descr="A5 training case",
            nnodes=1,
            ngpu=8,
            timeout=1800,
            ci_kind="train",
            ci_overrides={"worker": "blue", "target_pool": "a5-share-blue", "docker": None},
            env_vars={"ASCEND_SET_ENV_PATH": "/usr/local/Ascend/cann/set_env.sh"},
        )
        case_item = normalize(test_obj, defaults, 0)
        self.assertEqual(case_item["target_pool"], "a5-share-blue")
        self.assertIsNone(case_item["docker"])

        plan = create_plan(
            [case_item],
            run_id="run-100",
            attempt=1,
            sha=SHA,
            workflow="per_pr_alltest.yml",
            defaults=defaults,
            repo="depeng1994/torchtitan-npu",
            provider="gitcode",
            image={
                "dockerfile": ".ci/a5.dockerfile",
                "context": ".",
                "build_args": {"BASE_IMAGE": "public.registry/cann:9.3.0"},
                "cache_files": ["requirements.txt"],
            },
        )
        parsed = parse_plan(
            plan,
            {"id": "run-100", "run_attempt": 1, "head_sha": SHA, "_ci_provider": "gitcode"},
            "per_pr_alltest.yml",
            repo="depeng1994/torchtitan-npu",
        )
        self.assertEqual(len(parsed), 1)
        self.assertEqual(plan["image"]["dockerfile"], ".ci/a5.dockerfile")

        workers = _sample_workers()
        pools_with_rt = _sample_pools(with_agent_runtime=True)
        validate_pools(pools_with_rt, workers)
        rt_case = runtime_case(case_item, pools_with_rt, "blue")
        self.assertIsNone(rt_case["docker"])
        self.assertEqual(rt_case["agent_runtime"]["builder_ssh"], "builder-node-0")

        # Without agent_runtime, a pool with no bound containers still fails with CONTAINER_BINDING_MISSING.
        pools_no_rt = _sample_pools(with_agent_runtime=False)
        with self.assertRaises(PoolDefaultError):
            runtime_case(case_item, pools_no_rt, "blue")

        # Pool-scoped case_environments approval injects site assets when docker=None.
        approved = approve_case_environment(
            {"ASCEND_SET_ENV_PATH": "/usr/local/Ascend/cann/set_env.sh"},
            workers["blue"]["case_environments"],
            None,
            kind="train",
            pool_name="a5-share-blue",
        )
        self.assertEqual(approved["HF_ASSETS_PATH"], "/mnt/share/assets/hf")
        self.assertEqual(logical_repo_key("depeng1994/torchtitan-npu"), "torchtitan-npu")
        self.assertEqual(logical_repo_key("cann/torchtitan-npu"), "torchtitan-npu")

    def test_agent_ensure_ci_image_streams_merges_build_args_and_cleans_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = _make_source_archive(Path(tmp) / "src.tar.gz")
            transport_cmds: list[tuple[str, str]] = []
            ssh_cmds: list[tuple[str, str]] = []
            invoked: list[tuple[str, str, dict]] = []

            def fake_transport_run(host, command, **_kw):
                transport_cmds.append((host, command))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def fake_ssh(host, command, **_kw):
                ssh_cmds.append((host, command))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def fake_invoke(node, action, payload, **_kw):
                invoked.append((node["ssh"], action, payload))
                return (
                    0,
                    {
                        "ok": True,
                        "status": "HIT",
                        "cache_tag": "ci-aarch64-0123456789abcdef",
                        "image_ref": IMAGE_REF,
                        "digest": DIGEST,
                        "build_ms": 5,
                    },
                    "",
                    "",
                )

            with (
                mock.patch("ci_core.transport.run", side_effect=fake_transport_run),
                mock.patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh),
                mock.patch("ci_core.ssh_runner.agent_invoke", side_effect=fake_invoke),
            ):
                res = agent_ensure_ci_image(
                    "builder-node-0",
                    repo_key="torchtitan-npu",
                    archive=archive,
                    plan_image={
                        "dockerfile": ".ci/a5.dockerfile",
                        "context": ".",
                        "build_args": {"BASE_IMAGE": "public/cann:1", "PYBIND11_VERSION": "3.0.1"},
                        "cache_files": ["requirements.txt"],
                    },
                    site_build_args={"BASE_IMAGE": "registry.internal:5000/base/cann:9.3.0"},
                )

            self.assertEqual(res["status"], "HIT")
            self.assertEqual(res["image_ref"], IMAGE_REF)
            self.assertEqual(len(invoked), 1)
            host, action, payload = invoked[0]
            self.assertEqual((host, action), ("builder-node-0", "ensure-ci-image"))
            self.assertEqual(payload["build_args"]["BASE_IMAGE"], "registry.internal:5000/base/cann:9.3.0")
            self.assertEqual(payload["build_args"]["PYBIND11_VERSION"], "3.0.1")
            self.assertEqual(payload["cache_files"], ["requirements.txt"])
            # Remote staging dir cleaned in finally
            self.assertTrue(any("rm -rf --" in cmd for _, cmd in ssh_cmds))

    def test_execute_ci_via_agent_happy_path_and_cancel_preserves_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = _make_source_archive(root / "src.tar.gz")
            pools = _sample_pools(with_agent_runtime=True)
            base_case = {
                "name": "case_000_dsv4_a5_case",
                "pool": "a5-share-blue",
                "resources": {"nodes": 1, "devices_per_node": 8},
                "enabled": True,
                "docker": None,
                "kind": "train",
                "timeout_seconds": 900,
                "execution_timeout_seconds": 120,
                "agent_runtime": pools["a5-share-blue"]["agent_runtime"],
                "resolved_image_ref": IMAGE_REF,
                "allocation": [{"host_id": "10.0.0.10:22", "devices": [0, 1, 2, 3, 4, 5, 6, 7]}],
                "pools_snapshot": pools,
                "verified_env": {
                    "ASCEND_SET_ENV_PATH": "/usr/local/Ascend/cann/set_env.sh",
                    "HF_ASSETS_PATH": "/mnt/share/assets/hf",
                },
                "master_port": 16000,
                "hccl_if_base_port": 20000,
                "hccl_host_port_range": "24000-24063",
                "hccl_npu_port_range": "28000-28063",
                "_ci_stage_archive": str(archive),
            }
            run = {
                "id": "run-200",
                "name": "lite-ci-per-pr-alltest",
                "path": ".gitcode/workflows/per_pr_alltest.yml",
                "run_number": 24,
                "run_attempt": 1,
                "created_at": "2026-12-15T08:00:00Z",
                "head_sha": SHA,
                "_ci_repo": "depeng1994/torchtitan-npu",
                "_ci_provider": "gitcode",
                "_ci_test_id": "dsv4_a5_case",
                "_ci_pipeline_folder": root / "logs_ok",
            }

            prep_calls: list[dict] = []
            run_calls: list[dict] = []
            fin_calls: list[dict] = []

            def fake_prepare(nodes, case, task_id, lease_id, **kw):
                prep_calls.append(kw)
                return {n["host_id"]: {"rc": 0, "data": {"ok": True, "run_dir": f"/var/lib/lite-actions/runs/{task_id}/node0"}} for n in nodes}, {}

            def fake_invoke(node, action, payload, **_kw):
                run_calls.append(payload)
                return 0, {"ok": True, "exit_code": 0, "tail": ["step 10 loss: 1.2345"]}, "", ""

            def fake_finalize(nodes, case, task_id, lease_id, **kw):
                fin_calls.append(kw)
                return {n["host_id"]: {"rc": 0, "data": {"ok": True, "lease_released": True}} for n in nodes}, {n["ssh"] for n in nodes}, {}

            with (
                mock.patch("ci_core.ssh_runner.stage_agent_repo", return_value="/var/lib/lite-actions/runs/t/node0"),
                mock.patch("ci_core.ssh_runner.agent_prepare_all", side_effect=fake_prepare),
                mock.patch("ci_core.ssh_runner.agent_invoke", side_effect=fake_invoke),
                mock.patch("ci_core.ssh_runner.agent_finalize_all", side_effect=fake_finalize),
            ):
                res = execute(base_case, run, root=root)

            self.assertEqual(res.exit_code, 0)
            self.assertTrue(res.release_verified)
            self.assertEqual(prep_calls[0]["source_mode"], "staged")
            self.assertTrue(prep_calls[0]["keep_image"])
            self.assertEqual(prep_calls[0]["ci_meta"]["image_ref"], IMAGE_REF)
            self.assertTrue(fin_calls[0]["keep_image"])
            self.assertIn("entrypoint launch --test-id dsv4_a5_case", run_calls[0]["command"])
            self.assertIn("step 10 loss: 1.2345", res.log.read_text(encoding="utf-8"))

            # Cancellation during run propagates agent_cancel_all with keep_image=True
            cancel_event = threading.Event()
            unblock_run = threading.Event()
            cancel_calls: list[dict] = []

            def fake_blocking_run(node, action, payload, **_kw):
                cancel_event.set()
                unblock_run.wait(timeout=3.0)
                return 130, {"ok": True, "exit_code": 130, "tail": ["terminated"]}, "", ""

            def fake_cancel(nodes, task_id, lease_id, **kw):
                cancel_calls.append(kw)
                unblock_run.set()
                return {n["ssh"] for n in nodes}, {}

            run_cancel = {**run, "_ci_pipeline_folder": root / "logs_cancel", "_ci_cancel_event": cancel_event}
            with (
                mock.patch("ci_core.ssh_runner.stage_agent_repo", return_value="/var/lib/lite-actions/runs/t/node0"),
                mock.patch("ci_core.ssh_runner.agent_prepare_all", side_effect=fake_prepare),
                mock.patch("ci_core.ssh_runner.agent_invoke", side_effect=fake_blocking_run),
                mock.patch("ci_core.ssh_runner.agent_cancel_all", side_effect=fake_cancel),
                mock.patch("ci_core.ssh_runner.agent_finalize_all", side_effect=fake_finalize),
            ):
                res_cancel = execute(base_case, run_cancel, root=root)

            self.assertEqual(res_cancel.exit_code, 130)
            self.assertTrue(res_cancel.release_verified)
            self.assertTrue(any(c.get("keep_image") is True for c in cancel_calls))

    def test_router_dedups_plan_image_build_off_card_and_fails_without_claiming_npu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "state").mkdir()
            workers = _sample_workers()
            pools = _sample_pools(with_agent_runtime=True)
            (root / "config" / "workers.json").write_text(json.dumps(workers), encoding="utf-8")
            (root / "config" / "pools.json").write_text(json.dumps(pools), encoding="utf-8")

            archive = _make_source_archive(root / "src.tar.gz")
            defaults = {"worker": "blue", "target_pool": "a5-share-blue", "docker": ""}
            items = [
                normalize(
                    SimpleNamespace(
                        test_name=f"case_a5_{idx}",
                        test_descr=f"Case {idx}",
                        nnodes=1,
                        ngpu=8,
                        timeout=1800,
                        ci_kind="train",
                        ci_overrides={"worker": "blue", "target_pool": "a5-share-blue", "docker": None},
                        env_vars={"ASCEND_SET_ENV_PATH": "/usr/local/Ascend/cann/set_env.sh"},
                    ),
                    defaults,
                    idx,
                )
                for idx in range(2)
            ]
            plan = create_plan(
                items,
                run_id="run-300",
                attempt=1,
                sha=SHA,
                workflow="per_pr_alltest.yml",
                defaults=defaults,
                repo="depeng1994/torchtitan-npu",
                provider="gitcode",
                image={"dockerfile": ".ci/a5.dockerfile", "cache_files": ["requirements.txt"]},
            )
            run = {
                "id": "run-300",
                "name": "lite-ci-per-pr-alltest",
                "path": ".gitcode/workflows/per_pr_alltest.yml",
                "run_number": 24,
                "run_attempt": 1,
                "created_at": "2026-12-15T08:00:00Z",
                "head_sha": SHA,
                "_ci_repo": "depeng1994/torchtitan-npu",
                "_ci_provider": "gitcode",
                "_ci_stage_archive": str(archive),
            }

            client = SimpleNamespace(repo="depeng1994/torchtitan-npu")
            router = Router(root, "blue", client, "test-author")
            self.addCleanup(router.close)
            router._admit_plan(run, plan)

            claim_count = 0

            def spy_claim(*_a, **_kw):
                nonlocal claim_count
                claim_count += 1
                return None

            ensure_calls = 0

            def failing_ensure(*_a, **_kw):
                nonlocal ensure_calls
                ensure_calls += 1
                raise RuntimeError("CI_IMAGE_ENSURE_FAILED host=builder-node-0 detail=E_BUILD_UNSUPPORTED_ON_OVERLAYBD")

            with (
                mock.patch.object(router, "claim", side_effect=spy_claim),
                mock.patch("ci_core.ssh_runner.agent_ensure_ci_image", side_effect=failing_ensure),
            ):
                router.pump()
                # Wait for background plan-image resolution future to finish without re-raising.
                futures_wait(list(router._image_builds.values()), timeout=5)
                router.pump()

            # Build ran only ONCE for both cases in the plan, and ZERO NPU leases were claimed.
            self.assertEqual(ensure_calls, 1)
            self.assertEqual(claim_count, 0)
            records = router.state.read()
            self.assertEqual(len(records), 2)
            for rec in records.values():
                self.assertEqual(rec["phase"], "PENDING_REPORT")
                self.assertEqual(rec["report"]["status"], "INFRA_ERROR")
                self.assertIn("E_BUILD_UNSUPPORTED_ON_OVERLAYBD", "\n".join(rec["report"]["last_20_lines"]))

            # Also verify happy path: one plan-level build feeds resolved_image_ref into claim() for both cases.
            (root / "r2" / "config").mkdir(parents=True)
            (root / "r2" / "state").mkdir(parents=True)
            (root / "r2" / "config" / "workers.json").write_text(json.dumps(workers), encoding="utf-8")
            (root / "r2" / "config" / "pools.json").write_text(json.dumps(pools), encoding="utf-8")
            router2 = Router(root / "r2", "blue", client, "test-author")
            self.addCleanup(router2.close)
            router2._admit_plan({**run, "id": "run-301"}, create_plan(
                items,
                run_id="run-301",
                attempt=1,
                sha=SHA,
                workflow="per_pr_alltest.yml",
                defaults=defaults,
                repo="depeng1994/torchtitan-npu",
                provider="gitcode",
                image={"dockerfile": ".ci/a5.dockerfile", "cache_files": ["requirements.txt"]},
            ))
            claimed_refs: list[str] = []
            ensure_ok_calls = 0

            def ok_ensure(*_a, **_kw):
                nonlocal ensure_ok_calls
                ensure_ok_calls += 1
                return {"ok": True, "status": "BUILT", "image_ref": IMAGE_REF, "cache_tag": "ci-aarch64-1234567890abcdef"}

            def capture_claim(case, **_kw):
                claimed_refs.append(case.get("resolved_image_ref", ""))
                return None

            with (
                mock.patch.object(router2, "claim", side_effect=capture_claim),
                mock.patch("ci_core.ssh_runner.agent_ensure_ci_image", side_effect=ok_ensure),
            ):
                router2.pump()
                self.assertEqual(claimed_refs, [])
                futures_wait(list(router2._image_builds.values()), timeout=5)
                router2.pump()

            self.assertEqual(ensure_ok_calls, 1)
            self.assertEqual(claimed_refs, [IMAGE_REF])


if __name__ == "__main__":
    unittest.main()
