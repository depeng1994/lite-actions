# Copyright (c) 2026 Huawei Technologies Co., Ltd. All rights reserved.
#
# This source code is licensed under the BSD-style license found in the
# LICENSE file in the root directory of this source tree.

"""Independent schema-3 consumer validation for supported model repositories."""

import hashlib
import json
import os
import re
from pathlib import Path

_CLI_CONTRACT = json.loads(
    (
        Path(__file__).resolve().parents[1] / "lite_actions_cli" / "contract.json"
    ).read_text(encoding="utf-8")
)
_CLI_PATTERNS = _CLI_CONTRACT["patterns"]


def _cli_re(name: str) -> re.Pattern[str]:
    return re.compile(rf"^(?:{_CLI_PATTERNS[name]})\Z")


# A distinct worker process can serve vLLM, sharing physical resource locks
# with the existing TorchTitan worker. The default remains backwards compatible.
TORCHTITAN_REPO = "cann-framework/torchtitan-npu"
VLLM_REPO = "cann-framework/vllm-ascend"
VLLM_PRIVATE_REPO = "cann-framework/vllm-cann-private"
SELF_REPO = "depeng1994/lite-actions"
PRELAUNCH_BUSY_EXIT = 75
RANK_DISPATCH_MARKER = "RANK_DISPATCH_READY"
SELF_WORKFLOW = "lite_actions_self_smoke.yml"
PR_SMOKE_WORKFLOW = "lite_actions_pr_smoke.yml"
SUPPORTED_REPOS = frozenset({TORCHTITAN_REPO, VLLM_REPO, SELF_REPO, VLLM_PRIVATE_REPO})
# GitHub repositories that the Workers of a zone poll besides LITE_ACTIONS_MODEL_REPOS.
ZONE_POLLED_REPOS = {"blue": frozenset({VLLM_PRIVATE_REPO})}
# Repositories whose case logs are never published to a public release.
PRIVATE_REPOS = frozenset({VLLM_PRIVATE_REPO})
GITCODE_REPOS = frozenset({"depeng1994/torchtitan-npu", "cann/torchtitan-npu"})


def canonical_repo(repo):
    # Only configuration is migrated; plans still require the canonical repo.
    return VLLM_REPO if repo == "torchtitan-npu/vllm-ascend" else repo


REPO = canonical_repo(os.environ.get("LITE_ACTIONS_MODEL_REPO", TORCHTITAN_REPO))
REPOSITORY = _cli_re("repo")
if not REPOSITORY.fullmatch(REPO):
    raise ValueError("unsupported model repository")


def configured_repos():
    """Explicit dual mode, backwards compatible single-repo setting."""
    multi = os.environ.get("LITE_ACTIONS_MODEL_REPOS")
    if multi is None:
        single = canonical_repo(os.environ.get("LITE_ACTIONS_MODEL_REPO", REPO))
        if not REPOSITORY.fullmatch(single):
            raise ValueError("unsupported single repository")
        return (single,)
    repos = tuple(canonical_repo(x.strip()) for x in multi.split(","))
    if (
        not repos
        or any(not REPOSITORY.fullmatch(x) for x in repos)
        or len(set(repos)) != len(repos)
    ):
        raise ValueError("invalid/duplicate LITE_ACTIONS_MODEL_REPOS")
    if os.environ.get("LITE_ACTIONS_MODEL_REPO") not in (None, TORCHTITAN_REPO):
        raise ValueError("unset LITE_ACTIONS_MODEL_REPO in multi-repo mode")
    return repos


def trusted_repositories():
    """Built-in repositories plus repositories explicitly configured by the operator."""
    return SUPPORTED_REPOS | frozenset(configured_repos())


def polled_repositories(worker=None):
    """The configured GitHub repositories, followed by the built-in ones of the Worker's zone."""
    zone = parse_worker_identity(worker)["zone"] if worker else None
    return tuple(
        dict.fromkeys((*configured_repos(), *sorted(ZONE_POLLED_REPOS.get(zone, ()))))
    )


def trusted_gitcode_repositories():
    repos = tuple(
        filter(None, os.environ.get("LITE_ACTIONS_GITCODE_REPOS", "").split(","))
    )
    if any(not REPOSITORY.fullmatch(repo) for repo in repos):
        raise ValueError("invalid GitCode repository")
    return GITCODE_REPOS | frozenset(repos)


WORKER_ZONES = frozenset({"blue", "yellow"})
WORKERS = WORKER_ZONES
TEST_WORKER_ID = re.compile(r"^(blue|yellow)-test-id([0-9]{1,20})a([0-9]{1,4})\Z")
TARGET_TEST_SUFFIX = re.compile(r"^id([0-9]{1,20})a([0-9]{1,4})\Z")
SHA40 = _cli_re("sha40")
TEST = re.compile(r"[a-z][a-z0-9_]{0,79}\Z")
LIFECYCLE_KINDS = frozenset({"test_worker_deploy", "test_worker_cleanup"})
CLI_PROVIDER = "lite-cli"


def is_valid_cli_repo(repo) -> bool:
    return isinstance(repo, str) and bool(REPOSITORY.fullmatch(repo))


CLI_IMAGE_REF = _cli_re("image_ref")
PLAN_IMAGE_REPO_KEY = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")
PLAN_IMAGE_KEYS = frozenset(
    {"dockerfile", "context", "build_args", "dependencies", "repo_key"}
)
MAX_PLAN_DEPENDENCIES = 256
CLI_GIT_REF = _cli_re("git_ref")
CLI_VERSION_ID = _cli_re("version_id")
ENV_KEY_RE = _cli_re("env_key")
CLI_USER = _cli_re("user_id")
CLI_TASK_ID = _cli_re("task_id")
CLI_FORBIDDEN_ENV_KEYS = frozenset(_CLI_CONTRACT["forbidden_env_keys"])
CLI_FORBIDDEN_ENV_KEY_PREFIXES = tuple(_CLI_CONTRACT["forbidden_env_key_prefixes"])
CLI_FORBIDDEN_ENV_VAL_SUBSTRINGS = tuple(_CLI_CONTRACT["forbidden_env_val_substrings"])
CLI_POOL = _cli_re("cli_pool")
CLI_CTRL_RE = re.compile(_CLI_PATTERNS["ctrl_char"])
CLI_CMD_CTRL_RE = re.compile(_CLI_PATTERNS["cmd_ctrl_char"])
CLI_MAX_NODES = _CLI_CONTRACT["max_nnodes"]
CLI_MAX_GPUS_PER_NODE = _CLI_CONTRACT["max_ngpus_per_node"]
CLI_MAX_TIMEOUT_MINUTES = _CLI_CONTRACT["max_timeout_minute"]
MAX_ENV_KEYS = _CLI_CONTRACT["max_env_keys"]
CLI_MAX_CMD_LEN = _CLI_CONTRACT["max_cmd_bytes"]
MAX_ENV_VAL_LEN = _CLI_CONTRACT["max_env_val_bytes"]
CLI_MAX_ENV_JSON_BYTES = _CLI_CONTRACT["max_env_json_bytes"]
CLI_MAX_IMAGE_REF_BYTES = _CLI_CONTRACT["max_image_ref_bytes"]
CLI_MAX_SUBMIT_MS = _CLI_CONTRACT["max_submit_ms"]
KINDS = {
    "train",
    "npu_smoke",
    "cli",
    "worker_probe",
    "test_worker_deploy",
    "test_worker_cleanup",
}
STATUS = {
    "PASS",
    "FAIL",
    "INFRA_ERROR",
    "RESOURCE_TIMEOUT",
    "TIMED_OUT",
    "CANCELLED",
    "NOT_RUN",
}
CASE_KEYS = {
    "case_id",
    "order",
    "test_id",
    "label",
    "kind",
    "worker",
    "target_pool",
    "resources",
    "docker",
    "execution_timeout_seconds",
}
OPTIONAL_CASE_KEYS = {"env_vars", "lifecycle", "cli", "image"}


def parse_worker_identity(worker_id: object) -> dict:
    """Separate physical zone from isolated test worker instance identity."""
    if not isinstance(worker_id, str):
        raise ValueError("invalid worker identity")
    if worker_id in WORKER_ZONES:
        return {
            "worker_id": worker_id,
            "zone": worker_id,
            "is_test": False,
            "run_id": None,
            "attempt": None,
            "test_suffix": None,
        }
    match = TEST_WORKER_ID.fullmatch(worker_id)
    if not match:
        raise ValueError("invalid worker identity")
    run_id = int(match.group(2))
    attempt = int(match.group(3))
    if run_id < 1 or attempt < 1:
        raise ValueError("invalid worker identity")
    return {
        "worker_id": worker_id,
        "zone": match.group(1),
        "is_test": True,
        "run_id": run_id,
        "attempt": attempt,
        "test_suffix": f"id{match.group(2)}a{match.group(3)}",
    }


def is_valid_worker_id(worker_id: object) -> bool:
    try:
        parse_worker_identity(worker_id)
        return True
    except ValueError:
        return False


def worker_zone(worker_id: object) -> str:
    return parse_worker_identity(worker_id)["zone"]


def validate_lifecycle_payload(kind, lifecycle, *, worker, run=None):
    if worker not in WORKER_ZONES or not isinstance(lifecycle, dict):
        raise ValueError("invalid test worker lifecycle payload")
    allowed = {
        "pr_number",
        "pr_head_sha",
        "target_test_id",
        "target_worker",
        "github_run_id",
        "github_attempt",
    }
    if kind == "test_worker_deploy":
        allowed = allowed | {"generation", "ttl_seconds"}
        required = {
            "pr_number",
            "pr_head_sha",
            "target_test_id",
            "target_worker",
            "github_run_id",
            "github_attempt",
            "ttl_seconds",
        }
    elif kind == "test_worker_cleanup":
        required = {
            "target_test_id",
            "target_worker",
            "github_run_id",
            "github_attempt",
        }
    else:
        raise ValueError("unsupported lifecycle kind")
    if not required <= set(lifecycle) or set(lifecycle) - allowed:
        raise ValueError("invalid test worker lifecycle fields")
    github_run_id = lifecycle["github_run_id"]
    github_attempt = lifecycle["github_attempt"]
    if (
        type(github_run_id) is not int
        or github_run_id < 1
        or type(github_attempt) is not int
        or not 1 <= github_attempt <= 9999
    ):
        raise ValueError("invalid test worker lifecycle run identity")
    if run is not None and (
        github_run_id != run["id"] or github_attempt != run.get("run_attempt", 1)
    ):
        raise ValueError("test worker lifecycle run mismatch")
    target_test_id = lifecycle["target_test_id"]
    if (
        not isinstance(target_test_id, str)
        or not TARGET_TEST_SUFFIX.fullmatch(target_test_id)
        or target_test_id != f"id{github_run_id}a{github_attempt}"
    ):
        raise ValueError("invalid target_test_id")
    expected_worker = f"{worker}-test-{target_test_id}"
    if lifecycle["target_worker"] != expected_worker:
        raise ValueError("invalid target_worker")
    if "pr_number" in lifecycle:
        pr_number = lifecycle["pr_number"]
        if type(pr_number) is not int or pr_number < 1:
            raise ValueError("invalid PR number in lifecycle")
    if "pr_head_sha" in lifecycle:
        pr_sha = lifecycle["pr_head_sha"]
        if not isinstance(pr_sha, str) or not SHA40.fullmatch(pr_sha):
            raise ValueError("invalid PR SHA in lifecycle")
    if kind == "test_worker_deploy":
        ttl = lifecycle["ttl_seconds"]
        if type(ttl) is not int or not 300 <= ttl <= 14400:
            raise ValueError("invalid test worker TTL")
        if "generation" in lifecycle:
            gen = lifecycle["generation"]
            if type(gen) is not int or gen < 1:
                raise ValueError("invalid test worker generation")
    return dict(lifecycle)


def validate_env_map(
    raw, *, context="env", reserved=CLI_FORBIDDEN_ENV_KEYS
) -> dict[str, str]:
    if not isinstance(raw, dict) or len(raw) > MAX_ENV_KEYS:
        raise ValueError(f"invalid {context}")
    cleaned = {}
    for key, value in raw.items():
        if (
            not isinstance(key, str)
            or not ENV_KEY_RE.fullmatch(key)
            or key.startswith(CLI_FORBIDDEN_ENV_KEY_PREFIXES)
            or key in reserved
            or not isinstance(value, str)
            or len(value.encode("utf-8")) > MAX_ENV_VAL_LEN
            or CLI_CTRL_RE.search(value)
            or any(tok in value for tok in CLI_FORBIDDEN_ENV_VAL_SUBSTRINGS)
        ):
            raise ValueError(f"invalid {context} entry: {key}")
        cleaned[key] = value
    return cleaned


def _validate_plan_relpath(raw, label: str, *, allow_dot: bool = False) -> str:
    bad_ch = isinstance(raw, str) and any(ord(c) < 32 or ord(c) == 127 for c in raw)
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > 256
        or "\\" in raw
        or raw.startswith("/")
        or bad_ch
    ):
        raise ValueError(f"invalid {label}")
    segs = raw.split("/")
    if ".." in segs:
        raise ValueError(f"invalid {label}")
    parts = [s for s in segs if s and s != "."]
    if not parts:
        if allow_dot and raw in (".", "./"):
            return "."
        raise ValueError(f"invalid {label}")
    return "/".join(parts)


def validate_plan_image(raw) -> dict:
    """Validate optional schema-3 `plan.image` or per-case `image` descriptor."""
    if not isinstance(raw, dict) or not raw or set(raw) - PLAN_IMAGE_KEYS:
        raise ValueError("invalid plan image")
    if "dockerfile" not in raw:
        raise ValueError("plan image missing dockerfile")
    cleaned: dict = {
        "dockerfile": _validate_plan_relpath(raw["dockerfile"], "plan image dockerfile")
    }
    if "context" in raw:
        cleaned["context"] = _validate_plan_relpath(
            raw["context"], "plan image context", allow_dot=True
        )
    if "build_args" in raw:
        cleaned["build_args"] = validate_env_map(
            raw["build_args"], context="plan image build_args"
        )
    if "dependencies" in raw:
        files = raw["dependencies"]
        if not isinstance(files, list) or len(files) > MAX_PLAN_DEPENDENCIES:
            raise ValueError("invalid plan image dependencies")
        cleaned["dependencies"] = [
            _validate_plan_relpath(i, "plan image dependencies entry") for i in files
        ]
    if "repo_key" in raw:
        key = raw["repo_key"]
        if not isinstance(key, str) or not PLAN_IMAGE_REPO_KEY.fullmatch(key):
            raise ValueError("invalid plan image repo_key")
        cleaned["repo_key"] = key
    return cleaned


def validate_cli_payload(cli, *, nodes, ngpu, timeout_seconds, run=None):
    if not isinstance(cli, dict):
        raise ValueError("invalid cli payload")
    required = {
        "image_ref",
        "gitea_repo",
        "git_ref",
        "git_commit",
        "nnodes",
        "ngpus_per_node",
        "commands",
        "env",
        "timeout_minute",
        "version_id",
        "user",
    }
    optional = {"task_id", "submit_ms"}
    if not required <= set(cli) or set(cli) - required - optional:
        raise ValueError("invalid cli payload fields")
    image_ref = cli["image_ref"]
    if (
        not isinstance(image_ref, str)
        or len(image_ref.encode("utf-8")) > CLI_MAX_IMAGE_REF_BYTES
        or not CLI_IMAGE_REF.fullmatch(image_ref)
    ):
        raise ValueError("invalid cli image_ref")
    gitea_repo = cli["gitea_repo"]
    if not is_valid_cli_repo(gitea_repo):
        raise ValueError("invalid cli gitea_repo")
    git_ref = cli["git_ref"]
    if not isinstance(git_ref, str) or not CLI_GIT_REF.fullmatch(git_ref):
        raise ValueError("invalid cli git_ref")
    git_commit = cli["git_commit"]
    if not isinstance(git_commit, str) or not SHA40.fullmatch(git_commit):
        raise ValueError("invalid cli git_commit")
    if run is not None and run.get("head_sha") and git_commit != run["head_sha"]:
        raise ValueError("cli git_commit mismatch")
    nnodes = cli["nnodes"]
    ngpus = cli["ngpus_per_node"]
    if (
        type(nnodes) is not int
        or type(ngpus) is not int
        or not 1 <= nnodes <= CLI_MAX_NODES
        or not 1 <= ngpus <= CLI_MAX_GPUS_PER_NODE
        or nnodes != nodes
        or ngpus != ngpu
    ):
        raise ValueError("invalid cli resource shape")
    timeout_minute = cli["timeout_minute"]
    if (
        type(timeout_minute) is not int
        or not 1 <= timeout_minute <= CLI_MAX_TIMEOUT_MINUTES
        or timeout_minute * 60 != timeout_seconds
    ):
        raise ValueError("invalid cli timeout_minute")
    version_id = cli["version_id"]
    if not isinstance(version_id, str) or not CLI_VERSION_ID.fullmatch(version_id):
        raise ValueError("invalid cli version_id")
    expected_ranks = {str(rank) for rank in range(nnodes)}
    commands = cli["commands"]
    if not isinstance(commands, dict) or set(commands) != expected_ranks:
        raise ValueError("invalid cli rank commands")
    clean_commands = {}
    for rank, cmd in commands.items():
        if (
            not isinstance(rank, str)
            or not isinstance(cmd, str)
            or not cmd.strip()
            or len(cmd.encode("utf-8")) > CLI_MAX_CMD_LEN
            or CLI_CMD_CTRL_RE.search(cmd)
        ):
            raise ValueError("invalid cli command")
        clean_commands[rank] = cmd
    raw_env = cli["env"]
    if not isinstance(raw_env, dict) or set(raw_env) - {"global", "nodes"}:
        raise ValueError("invalid cli env")
    clean_env = {}
    if "global" in raw_env:
        clean_env["global"] = validate_env_map(raw_env["global"], context="cli env")
    if "nodes" in raw_env:
        nodes_env = raw_env["nodes"]
        if not isinstance(nodes_env, dict) or set(nodes_env) - expected_ranks:
            raise ValueError("invalid cli node env ranks")
        clean_env["nodes"] = {
            rank: validate_env_map(values, context="cli node env")
            for rank, values in nodes_env.items()
        }
    if (
        len(
            json.dumps(clean_env, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        )
        > CLI_MAX_ENV_JSON_BYTES
    ):
        raise ValueError("cli env exceeds 32KB limit")
    user = cli["user"]
    if not isinstance(user, str) or not CLI_USER.fullmatch(user):
        raise ValueError("invalid cli user")
    result = {
        "image_ref": image_ref,
        "gitea_repo": gitea_repo,
        "git_ref": git_ref,
        "git_commit": git_commit,
        "nnodes": nnodes,
        "ngpus_per_node": ngpus,
        "commands": clean_commands,
        "env": clean_env,
        "timeout_minute": timeout_minute,
        "version_id": version_id,
        "user": user,
    }
    if "task_id" in cli:
        task_id = cli["task_id"]
        if not isinstance(task_id, str) or not CLI_TASK_ID.fullmatch(task_id):
            raise ValueError("invalid cli task_id")
        if run is not None and task_id != str(run["id"]):
            raise ValueError("cli task_id mismatch")
        result["task_id"] = task_id
    if "submit_ms" in cli:
        submit_ms = cli["submit_ms"]
        if (
            type(submit_ms) not in (int, float)
            or not 0 <= submit_ms <= CLI_MAX_SUBMIT_MS
        ):
            raise ValueError("invalid cli submit_ms")
        result["submit_ms"] = submit_ms
    return result


def digest(plan):
    return hashlib.sha256(
        json.dumps(
            plan, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def normalize(test, defaults, order, *, run=None):
    override = getattr(test, "ci_overrides", None) or {}
    if not isinstance(override, dict) or set(override) - {
        "worker",
        "target_pool",
        "docker",
    }:
        raise ValueError("unknown case override")
    config = dict(defaults)
    for k, v in override.items():
        if k == "docker" and v is None:
            config[k] = None
            continue
        if (
            not isinstance(v, str)
            or not v
            or len(v) > 256
            or any(ord(c) < 32 for c in v)
        ):
            raise ValueError("invalid case override")
        config[k] = v
    kind = getattr(test, "ci_kind", "train")
    worker = config.get("worker")
    if kind not in KINDS or not is_valid_worker_id(worker):
        raise ValueError("invalid case kind/worker")
    if not TEST.fullmatch(test.test_name):
        raise ValueError("invalid test ID")
    if kind in LIFECYCLE_KINDS:
        if worker not in WORKER_ZONES:
            raise ValueError("lifecycle requests must target main zone worker")
        if (
            set(override) & {"target_pool", "docker"}
            or test.nnodes != 0
            or test.ngpu != 0
        ):
            raise ValueError("lifecycle cannot request resources")
        if getattr(test, "env_vars", None) is not None:
            raise ValueError("lifecycle cannot define environment")
        pool = docker = None
        nodes = ngpu = 0
    elif kind == "worker_probe":
        if set(override) & {"target_pool", "docker"}:
            raise ValueError("probe cannot request resources")
        pool = docker = None
        nodes = ngpu = 0
    elif kind == "cli":
        pool = config.get("target_pool")
        raw_docker = config.get("docker")
        if not isinstance(pool, str) or not CLI_POOL.fullmatch(pool):
            raise ValueError("invalid pool")
        if raw_docker not in (None, ""):
            raise ValueError("cli cases do not use bound docker environments")
        docker = None
        nodes, ngpu = test.nnodes, test.ngpu
        if (
            type(nodes) is not int
            or type(ngpu) is not int
            or not 1 <= nodes <= CLI_MAX_NODES
            or not 1 <= ngpu <= CLI_MAX_GPUS_PER_NODE
        ):
            raise ValueError("invalid topology")
    else:
        pool, docker = config.get("target_pool"), config.get("docker")
        if not isinstance(pool, str) or not CLI_POOL.fullmatch(pool):
            raise ValueError("invalid pool")
        if docker is not None and (
            not isinstance(docker, str)
            or not docker
            or len(docker) > 256
            or any(ord(c) < 33 for c in docker)
        ):
            raise ValueError("invalid docker")
        nodes, ngpu = test.nnodes, test.ngpu
        if (
            type(nodes) is not int
            or type(ngpu) is not int
            or not 1 <= nodes <= 16
            or not 1 <= ngpu <= 256
        ):
            raise ValueError("invalid topology")
    label = test.test_descr.strip()
    if not label or len(label) > 115 or any(ord(c) < 32 for c in label):
        raise ValueError("invalid label")
    timeout = test.timeout or (
        90 if kind == "worker_probe" or kind in LIFECYCLE_KINDS else 7200
    )
    max_timeout = CLI_MAX_TIMEOUT_MINUTES * 60 if kind == "cli" else 14400
    if type(timeout) is not int or not 1 <= timeout <= max_timeout:
        raise ValueError("invalid execution timeout")
    case = dict(
        case_id=f"case_{order:03d}_{test.test_name}",
        order=order,
        test_id=test.test_name,
        label=label,
        kind=kind,
        worker=worker,
        target_pool=pool,
        resources=dict(nodes=nodes, devices_per_node=ngpu),
        docker=docker,
        execution_timeout_seconds=timeout,
    )
    if kind in LIFECYCLE_KINDS:
        case["lifecycle"] = validate_lifecycle_payload(
            kind, getattr(test, "lifecycle", None), worker=worker
        )
    if kind == "cli":
        case["cli"] = validate_cli_payload(
            getattr(test, "cli", None),
            nodes=nodes,
            ngpu=ngpu,
            timeout_seconds=timeout,
            run=run,
        )
    raw_image = getattr(test, "image", None)
    if raw_image is not None:
        if kind not in {"train", "npu_smoke"}:
            raise ValueError("image is not allowed for this case kind")
        if docker is not None:
            raise ValueError("case image cannot be combined with docker")
        case["image"] = validate_plan_image(raw_image)
    raw_env = getattr(test, "env_vars", None)
    if raw_env is not None:
        if kind == "worker_probe":
            raise ValueError("probe cannot define environment")
        if kind == "cli":
            raise ValueError("cli cannot define environment")
        from ci_core.registry import validate_case_environment

        case["env_vars"] = validate_case_environment(
            raw_env, kind=kind, require_setup=False
        )
    return case


def create_plan(
    cases,
    *,
    run_id,
    attempt,
    sha,
    workflow,
    defaults,
    repo=REPO,
    provider="github",
    image=None,
):
    plan = dict(
        schema=3,
        repo=repo,
        workflow=workflow,
        run_id=run_id,
        attempt=attempt,
        sha=sha,
        defaults=defaults,
        cases=cases,
    )
    if image is not None:
        plan["image"] = validate_plan_image(image)
    plan["plan_digest"] = digest(plan)
    parse_plan(
        plan,
        dict(id=run_id, run_attempt=attempt, head_sha=sha, _ci_provider=provider),
        workflow,
        repo=repo,
    )
    return plan


def plan_sha(run):
    """Expected source from the platform-bound run, never from the proposed plan."""
    if (
        run.get("_ci_provider") == "gitcode"
        and run.get("event") in {"MR", "Note"}
        and run.get("_ci_pr_number")
    ):
        return run.get("_ci_execution_sha")
    return run["head_sha"]


def parse_plan(plan, run, workflow, *, repo=REPO):
    provider = run.get("_ci_provider", "github")
    gitcode = provider == "gitcode"
    cli_provider = provider == CLI_PROVIDER
    if cli_provider:
        if not is_valid_cli_repo(repo):
            raise ValueError("unsupported plan repository")
    elif repo not in (
        trusted_gitcode_repositories() if gitcode else trusted_repositories()
    ):
        raise ValueError("unsupported plan repository")
    required_plan_keys = {
        "schema",
        "repo",
        "workflow",
        "run_id",
        "attempt",
        "sha",
        "defaults",
        "cases",
        "plan_digest",
    }
    optional_plan_keys = {"image"}
    if (
        not isinstance(plan, dict)
        or not required_plan_keys <= set(plan)
        or set(plan) - required_plan_keys - optional_plan_keys
    ):
        raise ValueError("invalid plan structure")
    if "image" in plan:
        if validate_plan_image(plan["image"]) != plan["image"]:
            raise ValueError("noncanonical plan image")
    run_id = plan["run_id"]
    valid_run_id = (
        isinstance(run_id, str) and bool(CLI_TASK_ID.fullmatch(run_id))
        if (gitcode or cli_provider)
        else type(run_id) is int and run_id > 0
    )
    if (
        plan["schema"] != 3
        or plan["repo"] != repo
        or not isinstance(workflow, str)
        or not workflow
        or plan["workflow"] != workflow
        or not valid_run_id
        or type(plan["attempt"]) is not int
        or plan["attempt"] < 1
        or plan["run_id"] != run["id"]
        or plan["attempt"] != run.get("run_attempt", 1)
        or plan["sha"] != plan_sha(run)
        or not re.fullmatch(r"[0-9a-f]{40}", str(plan["sha"]))
    ):
        raise ValueError("plan identity mismatch")
    if (
        digest({k: v for k, v in plan.items() if k != "plan_digest"})
        != plan["plan_digest"]
    ):
        raise ValueError("plan digest mismatch")
    defaults = plan["defaults"]
    if (
        not isinstance(defaults, dict)
        or set(defaults) != {"worker", "target_pool", "docker"}
        or any(not isinstance(x, str) for x in defaults.values())
    ):
        raise ValueError("invalid defaults")
    items = plan["cases"]
    if not isinstance(items, list) or not 1 <= len(items) <= 256:
        raise ValueError("invalid case count")
    seen = {}
    for i, c in enumerate(items):
        if (
            not isinstance(c, dict)
            or not CASE_KEYS <= set(c)
            or set(c) - CASE_KEYS - OPTIONAL_CASE_KEYS
        ):
            raise ValueError("invalid case structure")
        if not isinstance(c["test_id"], str) or not TEST.fullmatch(c["test_id"]):
            raise ValueError("duplicate/invalid test")
        prior = seen.get(c["test_id"])
        if prior is not None:
            # Repeated smoke instances refer to the same pinned definition;
            # only their position and corresponding case identity may differ.
            if (
                prior["kind"] != "npu_smoke"
                or c["kind"] != "npu_smoke"
                or set(prior) != set(c)
                or any(prior[key] != c[key] for key in set(c) - {"case_id", "order"})
            ):
                raise ValueError("duplicate/invalid test")
        seen[c["test_id"]] = c
        if (
            c["order"] != i
            or type(c["order"]) is not int
            or c["case_id"] != f"case_{i:03d}_{c['test_id']}"
        ):
            raise ValueError("invalid case order/ID")
        from types import SimpleNamespace

        extra = {k: c[k] for k in OPTIONAL_CASE_KEYS if k in c}
        if c["kind"] in LIFECYCLE_KINDS:
            if repo != SELF_REPO or workflow != PR_SMOKE_WORKFLOW:
                raise ValueError("lifecycle requests are restricted to PR smoke")
            validate_lifecycle_payload(
                c["kind"], c.get("lifecycle"), worker=c["worker"], run=run
            )
        elif cli_provider and c["kind"] != "cli":
            raise ValueError("lite-cli plans may only contain cli cases")
        elif "cli" in c and c["kind"] != "cli":
            raise ValueError("cli payload is only allowed for cli cases")
        expected = normalize(
            SimpleNamespace(
                test_name=c["test_id"],
                test_descr=c["label"],
                nnodes=c["resources"].get("nodes"),
                ngpu=c["resources"].get("devices_per_node"),
                ci_kind=c["kind"],
                ci_overrides=(
                    {"worker": c["worker"]}
                    if c["kind"] == "worker_probe" or c["kind"] in LIFECYCLE_KINDS
                    else {
                        "worker": c["worker"],
                        "target_pool": c["target_pool"],
                        "docker": c["docker"],
                    }
                ),
                timeout=c["execution_timeout_seconds"],
                **extra,
            ),
            defaults,
            i,
            run=run,
        )
        if c["kind"] == "cli" and expected["cli"]["gitea_repo"] != repo:
            raise ValueError("cli repository mismatch")
        if expected != c:
            raise ValueError("noncanonical case")
    return items
