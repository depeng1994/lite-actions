"""End-to-end failure-mode STs for schema-3 plan.image + host agent_runtime CI."""

import io
import json
import shlex
import tarfile
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from subprocess import CompletedProcess as CP
from unittest import mock

from ci_core.config import load_active_pools
from ci_core.contract import create_plan, normalize, validate_plan_image
from ci_core.executor import execute_cli
from ci_core.registry import approve_case_environment as approve_env
from ci_core.resources import PhysicalResourceCoordinator
from ci_core.router import Router
from ci_core.ssh_runner import _build_ci_image_context_archive as build_ctx
from ci_core.test_broker import TestBrokerServer
from tests.scenarios import DEFAULTS, Service, definition, write_workspace

REF = "registry.internal:5000/ci/torchtitan-npu@sha256:" + "a" * 64
IMG = {"dockerfile": ".ci/a5.dockerfile", "context": ".", "dependencies": ["req.txt"]}


class _Fake:
    def __init__(self, fail_host=None, *, fail_build=False, delay=0.0):
        self.fail_host, self.fail_build, self.fail_prep = fail_host, fail_build, False
        self.hold, self.started = threading.Event(), threading.Event()
        self.delay, self.lock, self.builds, self.actions = (
            delay,
            threading.Lock(),
            [],
            [],
        )

    def tr(self, host, cmd, *, input=None, **_kw):
        if "ensure-ci-image" not in cmd:
            return CP([], 0, "ok\n", "")
        time.sleep(self.delay)
        with tarfile.open(fileobj=io.BytesIO(input), mode="r:gz") as tf:
            pl = json.loads(tf.extractfile("payload.json").read().decode())
            self.builds.append((host, sorted(tf.getnames()), pl, cmd))
        if self.fail_build or host == self.fail_host:
            return (
                CP([], 255, b"", b"ssh reset")
                if isinstance(input, bytes)
                else CP([], 255, "", "ssh reset")
            )
        out = json.dumps({"ok": True, "status": "HIT", "image_ref": self.ref_for(pl)})
        return (
            CP([], 0, out.encode(), b"")
            if isinstance(input, bytes)
            else CP([], 0, out, "")
        )

    def ref_for(self, pl):
        return REF

    def ssh(self, host, cmd, **_kw):
        if "lite-actions-agent" not in cmd:
            return CP([], 0, "999999999999\n", "")
        toks = shlex.split(cmd)
        act = toks[toks.index("lite-actions-agent") + 1]
        pl = json.loads(toks[toks.index("--payload") + 1])
        with self.lock:
            self.actions.append((host, act, pl))
        if act == "prepare":
            sr = pl.get("stage_root") or "/var/lib/lite-actions/runs"
            rd = f"{sr}/{pl['task_id']}/node{pl['rank']}"
            ok = json.dumps({"ok": True, "run_dir": rd})
            out = '{"ok":false}' if self.fail_prep else ok
            return CP([], int(self.fail_prep), out, "")
        if act == "run":
            self.started.set()
            while self.hold.is_set():
                time.sleep(0.02)
            return CP([], 0, '{"ok":true,"exit_code":0}', "")
        if act == "prewarm":
            return CP([], 0, '{"ok":true}', "")
        self.hold.clear()
        return CP([], 0, '{"ok":true,"lease_released":true}', "")


def _plan(svc, rid, att=1, w="blue", ctx="."):
    run, _ = svc.add_run(rid, attempt=att)
    ds = svc.definitions
    items = [{**normalize(d, DEFAULTS, i), "worker": w} for i, d in enumerate(ds)]
    img = {**IMG, "context": ctx}
    kw = dict(run_id=rid, attempt=att, sha=run["head_sha"], image=img)
    kw.update(workflow="lite-ci-fixture.yml", defaults={**DEFAULTS, "worker": w})
    svc.plans[rid] = create_plan(items, **kw)


@contextmanager
def _env(specs, *, fake=None, sel=None, ssh_fn=None, w="blue", sr=None, ctx="."):
    fake = fake or _Fake()
    defs = [definition(nm, nodes=cnt) for nm, cnt in specs]
    for d in defs:
        d.ci_overrides = {"worker": "blue", "docker": None}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write_workspace(root)
        pf, wf = root / "config/pools.json", root / "config/workers.json"
        pools, workers = json.loads(pf.read_text()), json.loads(wf.read_text())
        pb = pools["pool_blue"]
        art = {"user": "ci-bot", "build_args": {"PYBIND11": "3.0.1"}}
        pb.update(type="ascend-a5", process_indexing="card", agent_runtime=art)
        pb["scheduling_mode"] = "lite-actions"
        if sr:
            pb["stage_root"] = sr
        for n in pb["nodes"]:
            n["scheduling_mode"], n["environments"] = "lite-actions", {}
            n["capabilities"] = ["train", "cli"]
        pf.write_text(json.dumps(pools))
        ce = workers["blue"]["case_environments"]
        ce["pool_blue"] = ce["training"]
        wf.write_text(json.dumps(workers))
        svc = Service(defs, root)
        with tarfile.open(svc.archive, "r:gz") as orig:
            cat = orig.extractfile(".ci/lite-actions.json").read()
        entries = [
            (".ci/lite-actions.json", cat),
            (".ci/a5.dockerfile", b"FROM b\n"),
            (".ci/a3.dockerfile", b"FROM a3\n"),
        ]
        entries += [("deps/n.txt", b"t\n"), ("docker/keep", b"")]
        with tarfile.open(svc.archive, "w:gz") as tf:
            for nm, b in entries:
                ti = tarfile.TarInfo(nm)
                ti.size = len(b)
                tf.addfile(ti, io.BytesIO(b))
            sym = tarfile.TarInfo("req.txt")
            sym.type, sym.linkname = tarfile.SYMTYPE, "deps/n.txt"
            tf.addfile(sym)
        _plan(svc, 20, w=w, ctx=ctx)
        ok_sel = sel or (lambda *_a, **_kw: ["step 1 loss=0.5"])
        with (
            svc.connected(),
            mock.patch("ci_core.ssh_runner.model_archive", return_value=svc.archive),
            mock.patch("ci_core.transport.run", side_effect=fake.tr),
            mock.patch("ci_core.ssh_runner.ssh", side_effect=ssh_fn or fake.ssh),
            mock.patch("ci_core.executor.select_remote", side_effect=ok_sel),
            mock.patch("ci_core.logs.blue_remote", return_value=(b"diag", False)),
        ):
            yield root, svc, fake, pools, workers


def _drive(router, svc, n, hook=None):
    for _ in range(500):
        router.tick()
        hook = None if (hook and hook()) else hook
        if len(svc.results()) >= n and not router.active:
            return svc.results()
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting {n} results, got {svc.results()}")


def _broker(root, svc, pools, workers, wid, *, code_dir=None, tag=""):
    coord = PhysicalResourceCoordinator(root / f"locks{tag}")
    broker = TestBrokerServer(
        coordinator=coord,
        execution_code_dir=code_dir or root,
        socket_path=root / f"b{tag}.sock",
        worker_id=wid,
        main_root=root,
        state_dir=root / f"bs{tag}",
        pools_path=root / "config/pools.json",
        pools=pools,
        pools_revision=1,
        workers=workers,
        author="reporter",
        address="127.0.0.1",
        release_sha="a" * 40,
        client=svc,
    )
    return coord, broker


class TestCIAgentRuntime(unittest.TestCase):
    def test_contract_symlinks_and_cli_task_id(self) -> None:
        with _env([("case_a", 1)]) as (root, svc, fake, pools, _):
            tb = build_ctx(
                svc.archive, IMG["dockerfile"], ["req.txt"], b"{}", context="docker"
            )
            with tarfile.open(fileobj=io.BytesIO(tb), mode="r:gz") as tf:
                want = "payload.json src/.ci/a5.dockerfile src/deps/n.txt src/req.txt"
                self.assertEqual(sorted(tf.getnames()), want.split())
                self.assertTrue(tf.getmember("src/req.txt").issym())
            with self.assertRaisesRegex(ValueError, "E_INVALID_PARAM"):
                build_ctx(svc.archive, IMG["dockerfile"], ["missing"])
            with self.assertRaisesRegex(ValueError, "E_INVALID_PARAM"):
                build_ctx(svc.archive, IMG["dockerfile"], [], context="no-such-dir")
            for k, v in (("cache_files", ["a"]), ("reference", "x/y:1")):
                self.assertRaises(ValueError, validate_plan_image, {**IMG, k: v})
            lid = "20261215-120000-alice-" + "x" * 50  # CLI preserves >48 chars
            cli = {"user": "alice", "version_id": "v1", "image_ref": REF}
            cli.update(git_commit="a" * 40, gitea_repo="a/r", commands={"0": "ok"})
            cli["git_ref"] = f"refs/runs/{lid}"
            alloc = [{"host_id": "192.0.2.10:22", "devices": [0, 1]}]
            case = {**normalize(definition("cli"), DEFAULTS, 0), "kind": "cli"}
            case.update(pool="pool_blue", docker=None, allocation=alloc, cli=cli)
            run = {"id": lid, "created_at": "2026-01-01T00:00:00Z"}
            self.assertEqual(execute_cli(case, run, root=root).exit_code, 0)
            self.assertTrue(all(p["task_id"] == lid for _, _, p in fake.actions))
            pools["pool_blue"]["agent_runtime"]["builder_ssh"] = "legacy"
            (root / "config/pools.json").write_text(json.dumps(pools))
            self.assertRaises(ValueError, load_active_pools, root, "blue")
            ev = {"ASCEND_SET_ENV_PATH": "/bad"}
            emap = {"pool_blue": {}, "default": {"ASCEND_SET_ENV_PATH": ["/bad"]}}
            with self.assertRaisesRegex(ValueError, "MODEL_ENV_NOT_APPROVED"):
                approve_env(ev, emap, None, kind="train", pool_name="pool_blue")

    def test_router_e2e_failover_verify_and_finalize_order(self) -> None:
        fake, order = _Fake("192.0.2.10:22"), []

        def sel(*_a, **_kw):
            order.append("select")
            if order.count("select") == 2:
                raise ValueError("missing loss")
            return ["step 1 loss=0.5"]

        def traced(host, cmd, **kw):
            if "finalize" in cmd:
                order.append("finalize")
            return fake.ssh(host, cmd, **kw)

        sp, csr = [("case_2n", 2), ("case_1n", 1)], "/data/lite-actions/runs"
        kw = dict(fake=fake, sel=sel, ssh_fn=traced, sr=csr, ctx="docker")
        with _env(sp, **kw) as (root, svc, *_):
            with closing(Router(root, "blue", svc, "reporter")) as router:
                res = _drive(router, svc, 2)
        hosts = [h for h, _, _, _ in fake.builds]
        st = sorted(r["status"] for r in res)
        fins = [p["status"] for _, a, p in fake.actions if a == "finalize"]
        preps = [p for _, a, p in fake.actions if a == "prepare"]
        self.assertEqual(hosts, ["192.0.2.10:22", "192.0.2.11:22"])
        self.assertTrue(all("/src/docker" in c for *_, c in fake.builds))
        self.assertTrue(all(p.get("stage_root") == csr for p in preps))
        got = (st, order[0], "FAIL" in fins)
        self.assertEqual(got, (["FAIL", "PASS"], "select", True))
        runs = [p for _, a, p in fake.actions if a == "run"]
        v0 = [p for p in runs if p["nnodes"] == 2 and p["rank"] == 0]
        tids = [p["task_id"] for p in runs]
        self.assertTrue(
            any(
                "entrypoint verify" in p["command"]
                and "/tmp/verify.log" in p["command"]
                for p in v0
            )
        )
        self.assertEqual((max(map(len, tids)) <= 48, len(set(tids))), (True, 2))

    def test_router_e2e_no_neg_cache_prepare_infra_and_cancel(self) -> None:
        fake = _Fake(fail_build=True)
        with _env([("case_a", 1)], fake=fake) as (root, svc, *_):
            with closing(Router(root, "blue", svc, "reporter")) as router:
                r1 = _drive(router, svc, 1)[0]["status"]
                self.assertEqual(
                    (r1, fake.actions, router._image_resolver._inflight),
                    ("INFRA_ERROR", [], {}),
                )
                fake.fail_build, fake.fail_prep = False, True
                _plan(svc, 20, att=2)
                self.assertEqual(_drive(router, svc, 2)[-1]["status"], "INFRA_ERROR")
                self.assertTrue(any(a == "cancel" for _, a, _ in fake.actions))
                fake.fail_prep = False
                fake.hold.set()
                _plan(svc, 20, att=3)
                r20 = svc.runs[20]

                def _stop():
                    return fake.started.is_set() and not r20.update(status="completed")

                r3 = _drive(router, svc, 3, _stop)[-1]["status"]
                cancels = [p for _, a, p in fake.actions if a == "cancel"]
                self.assertEqual(r3, "CANCELLED")
                self.assertTrue(all("keep_image" not in p for p in cancels))

    def test_broker_e2e_singleflight_and_infra_error(self) -> None:
        fake, wid = _Fake(delay=0.08), "blue-test-id77a1"
        sp = [("case_a", 1), ("case_b", 1)]
        with _env(sp, fake=fake, w=wid) as (root, svc, _, pl, wk):
            _, broker = _broker(root, svc, pl, wk, wid)

            def _req(i, k):
                p = svc.plans[20]
                d = dict(key=k, run=svc.runs[20], item=p["cases"][i], plan_image=IMG)
                return {**d, "digest": p["plan_digest"], "defaults": p["defaults"]}

            fn = broker._handle_request_run
            with ThreadPoolExecutor(max_workers=2) as ex:
                out = list(ex.map(fn, [_req(0, "k0"), _req(1, "k1")]))
            st = [r["status"] for r in out]
            self.assertEqual((st, len(fake.builds)), (["PASS", "PASS"], 1))
            fake.fail_prep = True
            _plan(svc, 20, att=2, w=wid)
            self.assertEqual(fn(_req(0, "k-err"))["status"], "INFRA_ERROR")

    def test_broker_subprocess_lease_proxy_forwards_agent_task_id_and_fallback_revoke(
        self,
    ) -> None:
        """PR executor subprocess crashing after mark_launching must revoke via agent_task_id."""
        wid = "blue-test-id77a2"
        with _env([("case_a", 1)], fake=_Fake(), w=wid) as (root, svc, _, pl, wk):
            code_dir = root / "pr-code"
            (code_dir / "ci_core").mkdir(parents=True)
            (code_dir / "ci_core/__init__.py").write_text("")
            (code_dir / "ci_core/gitcode.py").write_text(
                "class RunChanged(Exception):\n    pass\n"
            )
            (code_dir / "ci_core/executor.py").write_text(
                "import os\n"
                "class ExternalNpuOccupancy(Exception):\n    pass\n"
                "def execute(case, run, **kw):\n"
                "    run['_ci_lease'].mark_launching(\n"
                "        remote_nodes=[{'host_id': '192.0.2.10:22', 'ssh': '192.0.2.10:22', 'position': 0, 'devices': [0]}],\n"
                "        agent_task_id='ci-proxy-crash-task',\n"
                "    )\n"
                "    os._exit(9)\n"
            )
            coord, broker = _broker(root, svc, pl, wk, wid, code_dir=code_dir)
            revoked_leases: list[dict] = []

            def fake_revoke(lease_doc, **kwargs):
                revoked_leases.append(lease_doc)
                return {n["ssh"] for n in lease_doc["remote_nodes"]}

            p = svc.plans[20]
            req = dict(
                key="k-proxy",
                run=svc.runs[20],
                item=p["cases"][0],
                plan_image=IMG,
                digest=p["plan_digest"],
                defaults=p["defaults"],
            )
            with mock.patch(
                "ci_core.test_broker.revoke_remote_lease", side_effect=fake_revoke
            ):
                out = broker._handle_request_run(req)

            self.assertEqual(out["status"], "FAIL")
            self.assertTrue(out["release_verified"])
            self.assertEqual(len(revoked_leases), 1)
            self.assertEqual(revoked_leases[0]["agent_task_id"], "ci-proxy-crash-task")
            self.assertEqual(revoked_leases[0]["remote_nodes"][0]["position"], 0)
            self.assertEqual(coord.all_active_leases(), [])

    def test_case_level_image_override_and_cache_isolation(self) -> None:
        img_a3 = {"dockerfile": ".ci/a3.dockerfile", "context": ".", "dependencies": []}
        ref_a3 = "registry.internal:5000/ci/torchtitan-npu@sha256:" + "b" * 64
        fake = _Fake()
        fake.ref_for = lambda pl: (
            ref_a3 if pl["dockerfile"] == ".ci/a3.dockerfile" else REF
        )

        # Contract guards: disallow image on non-train/smoke kinds or bound docker.
        probe = definition("probe_case")
        probe.ci_kind, probe.nnodes, probe.ngpu, probe.image = (
            "worker_probe",
            0,
            0,
            img_a3,
        )
        probe.ci_overrides = {"worker": "blue"}
        self.assertRaises(ValueError, normalize, probe, DEFAULTS, 0)
        bound = definition("bound_case")
        bound.ci_overrides = {"worker": "blue", "docker": "fixed_ctr"}
        bound.image = img_a3
        self.assertRaises(ValueError, normalize, bound, DEFAULTS, 0)

        with _env([("case_a", 1), ("case_b", 1)], fake=fake) as (
            root,
            svc,
            _,
            pl,
            wk,
        ):
            svc.definitions[0].image = img_a3
            _plan(svc, 20, att=1, w="blue")
            with closing(Router(root, "blue", svc, "reporter")) as router:
                res = _drive(router, svc, 2)
            self.assertEqual([r["status"] for r in res], ["PASS", "PASS"])
            built_dfs = sorted(pl_doc["dockerfile"] for _, _, pl_doc, _ in fake.builds)
            self.assertEqual(built_dfs, [".ci/a3.dockerfile", ".ci/a5.dockerfile"])
            used_refs = sorted(
                p["image_ref"] for _, act, p in fake.actions if act == "prepare"
            )
            self.assertEqual(used_refs, sorted([REF, ref_a3]))

            # Broker: item["image"] overrides payload["plan_image"], distinct Dockerfiles
            # isolate cache in the same plan/pool, and explicit "image": None fails closed.
            wid = "blue-test-id78a1"
            _, broker = _broker(root, svc, pl, wk, wid, tag="2")
            _plan(svc, 20, att=2, w=wid)
            b_plan = svc.plans[20]
            before = len(fake.actions)
            for idx, key in ((0, "k-case-img"), (1, "k-plan-img")):
                req = dict(
                    key=key,
                    run=svc.runs[20],
                    item=b_plan["cases"][idx],
                    plan_image=IMG,
                    digest=b_plan["plan_digest"],
                    defaults=b_plan["defaults"],
                )
                self.assertEqual(broker._handle_request_run(req)["status"], "PASS")
            broker_refs = [
                p["image_ref"]
                for _, act, p in fake.actions[before:]
                if act == "prepare"
            ]
            self.assertEqual(broker_refs, [ref_a3, REF])
            bad_req = dict(
                key="k-none-img",
                run=svc.runs[20],
                item={**b_plan["cases"][1], "image": None},
                plan_image=IMG,
                digest=b_plan["plan_digest"],
                defaults=b_plan["defaults"],
            )
            self.assertRaises(ValueError, broker._handle_request_run, bad_req)
