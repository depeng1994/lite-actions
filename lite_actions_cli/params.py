"""Submit parameter validation, canonicalization, version_id & task_id (M2-12, M2-14)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

DEFAULT_POOL = "a5-share-blue"
DEFAULT_TIMEOUT_MINUTE = 15
DEFAULT_NNODES = 1
DEFAULT_NGPUS_PER_NODE = 8

_CONTRACT = json.loads(
    Path(__file__).with_name("contract.json").read_text(encoding="utf-8")
)
_PATTERNS = _CONTRACT["patterns"]


def _fullmatch_re(name: str) -> re.Pattern[str]:
    return re.compile(rf"^(?:{_PATTERNS[name]})\Z")


MAX_NNODES: int = _CONTRACT["max_nnodes"]
MAX_NGPUS_PER_NODE: int = _CONTRACT["max_ngpus_per_node"]
MAX_TIMEOUT_MINUTE: int = _CONTRACT["max_timeout_minute"]
MAX_TASK_NAME_BYTES: int = _CONTRACT["max_task_name_bytes"]
MAX_CMD_BYTES: int = _CONTRACT["max_cmd_bytes"]
MAX_ENV_KEYS: int = _CONTRACT["max_env_keys"]
MAX_ENV_VAL_BYTES: int = _CONTRACT["max_env_val_bytes"]
MAX_ENV_JSON_BYTES: int = _CONTRACT["max_env_json_bytes"]
MAX_IMAGE_REF_BYTES: int = _CONTRACT["max_image_ref_bytes"]
MAX_LIST_LIMIT: int = _CONTRACT["max_list_limit"]
FORBIDDEN_ENV_KEYS = frozenset(_CONTRACT["forbidden_env_keys"])
FORBIDDEN_ENV_KEY_PREFIXES = tuple(_CONTRACT["forbidden_env_key_prefixes"])
FORBIDDEN_ENV_VAL_SUBSTRINGS = tuple(_CONTRACT["forbidden_env_val_substrings"])
LIST_STATUSES = frozenset(_CONTRACT["list_statuses"])

_BJ_TZ = dt.timezone(dt.timedelta(hours=8))
_RANK_RE = _fullmatch_re("rank")
_POOL_RE = _fullmatch_re("cli_pool")
_POOL_FILTER_RE = _fullmatch_re("pool_filter")
_ENV_KEY_RE = _fullmatch_re("env_key")
_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_TASK_ID_RE = _fullmatch_re("task_id")
_DIGEST_RE = _fullmatch_re("image_digest")
_SHA40_RE = _fullmatch_re("sha40")
_IMAGE_REF_RE = _fullmatch_re("image_ref")
_CTRL_CHAR_RE = re.compile(_PATTERNS["ctrl_char"])
_CMD_CTRL_CHAR_RE = re.compile(_PATTERNS["cmd_ctrl_char"])


class ValidationError(ValueError):
    """Raised when CLI submit parameters fail validation."""


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def validate_task_name(task_name: str, *, flag: str = "--task-name") -> str:
    if not isinstance(task_name, str) or _CTRL_CHAR_RE.search(task_name):
        raise ValidationError(
            f"{flag} 必须为非空字符串（UTF-8 <= {MAX_TASK_NAME_BYTES} 字节，且不含控制字符）"
        )
    cleaned = task_name.strip()
    if not cleaned or _utf8_len(cleaned) > MAX_TASK_NAME_BYTES:
        raise ValidationError(
            f"{flag} 必须为非空字符串（UTF-8 <= {MAX_TASK_NAME_BYTES} 字节，且不含控制字符）"
        )
    return cleaned


def validate_pool(pool: str, *, flag: str = "--pool") -> str:
    if not isinstance(pool, str) or not _POOL_RE.fullmatch(pool):
        raise ValidationError(
            f"{flag} 格式非法（需以小写字母开头，仅含小写字母/数字/_/-，<=64字符），收到 {pool!r}"
        )
    return pool


def validate_pool_filter(pool: str, *, flag: str = "--pool") -> str:
    if not isinstance(pool, str) or not _POOL_FILTER_RE.fullmatch(pool):
        raise ValidationError(
            f"{flag} 格式非法（仅允许字母/数字/_.-，1..64字符），收到 {pool!r}"
        )
    return pool


def validate_list_status(status: str, *, flag: str = "--status") -> str:
    if not isinstance(status, str) or status.strip().lower() not in LIST_STATUSES:
        raise ValidationError(
            f"{flag} 非法，可选值: {', '.join(sorted(LIST_STATUSES))}，收到 {status!r}"
        )
    return status.strip().lower()


def validate_list_limit(limit: int, *, flag: str = "--limit") -> int:
    if type(limit) is not int or not (1 <= limit <= MAX_LIST_LIMIT):
        raise ValidationError(
            f"{flag} 必须为 1..{MAX_LIST_LIMIT} 的整数，收到 {limit!r}"
        )
    return limit


def validate_task_id(task_id: str, *, flag: str = "task_id") -> str:
    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise ValidationError(
            f"{flag} 格式非法（仅允许字母/数字/_/-，1..128 字符），收到 {task_id!r}"
        )
    return task_id


def validate_command(cmd: str, *, flag: str = "--cmd") -> str:
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValidationError(f"{flag} 不能为空")
    if _utf8_len(cmd) > MAX_CMD_BYTES:
        raise ValidationError(
            f"{flag} 超过长度上限（UTF-8 <= {MAX_CMD_BYTES} 字节，当前 {_utf8_len(cmd)} 字节）"
        )
    if _CMD_CTRL_CHAR_RE.search(cmd):
        raise ValidationError(
            f"{flag} 包含非法控制字符（仅允许可见字符、换行符 \\n 与制表符 \\t）"
        )
    return cmd


def split_image_ref(image: str) -> Tuple[str, str]:
    if (
        not isinstance(image, str)
        or _utf8_len(image) > MAX_IMAGE_REF_BYTES
        or not _IMAGE_REF_RE.fullmatch(image)
    ):
        raise ValidationError(
            f"--image 必须是合法的 REF@sha256:<64hex>（<= {MAX_IMAGE_REF_BYTES} 字节，不含空白/..///），收到 {image!r}"
        )
    return image, image.rpartition("@")[2]


def _parse_rank(raw: str, nnodes: int, flag: str) -> int:
    if not _RANK_RE.fullmatch(raw):
        raise ValidationError(f"invalid rank {raw!r} in {flag}")
    rank = int(raw)
    if not (0 <= rank < nnodes):
        raise ValidationError(f"rank {rank} out of range in {flag} (0..{nnodes - 1})")
    return rank


def _parse_kv(item: str, flag: str) -> Tuple[str, str]:
    if "=" not in item:
        raise ValidationError(f"invalid {flag} {item!r}: expected KEY=VAL")
    key, _, val = item.partition("=")
    if (
        not _ENV_KEY_RE.fullmatch(key)
        or key.startswith(FORBIDDEN_ENV_KEY_PREFIXES)
        or key in FORBIDDEN_ENV_KEYS
    ):
        raise ValidationError(f"invalid env key {key!r} in {flag}")
    if _utf8_len(val) > MAX_ENV_VAL_BYTES:
        raise ValidationError(
            f"env value for {key!r} in {flag} exceeds {MAX_ENV_VAL_BYTES} UTF-8 bytes"
        )
    if _CTRL_CHAR_RE.search(val):
        raise ValidationError(
            f"env value for {key!r} in {flag} contains control characters"
        )
    if any(tok in val for tok in FORBIDDEN_ENV_VAL_SUBSTRINGS):
        raise ValidationError(
            f"env value for {key!r} in {flag} must not contain command substitution ($( or `)"
        )
    return key, val  # Preserve $VAR literally for execution-node expansion.


@dataclass(frozen=True)
class SubmitParams:
    task_name: str
    timeout_minute: int
    nnodes: int
    ngpus_per_node: int
    node_cmds: Dict[int, str]
    global_env: Dict[str, str] = field(default_factory=dict)
    per_node_env: Dict[int, Dict[str, str]] = field(default_factory=dict)
    pool: str = DEFAULT_POOL
    image: Optional[str] = None
    image_digest: Optional[str] = None

    def to_wire_env(self) -> Dict[str, object]:
        return {
            "global": dict(self.global_env),
            "nodes": {
                str(r): dict(self.per_node_env[r])
                for r in range(self.nnodes)
                if self.per_node_env.get(r)
            },
        }

    def to_canonical_dict(self) -> Dict[str, object]:
        return {
            "ngpus_per_node": self.ngpus_per_node,
            "nnodes": self.nnodes,
            "node_cmds": {str(r): self.node_cmds[r] for r in range(self.nnodes)},
            "node_envs": {
                str(r): dict(
                    sorted({**self.global_env, **self.per_node_env.get(r, {})}.items())
                )
                for r in range(self.nnodes)
            },
            "timeout_minute": self.timeout_minute,
        }


def canonicalize_submit_params(
    *,
    task_name: str,
    timeout_minute: Optional[int] = None,
    nnodes: int = DEFAULT_NNODES,
    ngpus_per_node: int = DEFAULT_NGPUS_PER_NODE,
    cmd: Optional[str] = None,
    node_cmds: Optional[Sequence[str]] = None,
    envs: Optional[Sequence[str]] = None,
    node_envs: Optional[Sequence[str]] = None,
    image: Optional[str] = None,
    pool: str = DEFAULT_POOL,
) -> SubmitParams:
    clean_task_name = validate_task_name(task_name)
    clean_pool = validate_pool(pool)
    if type(nnodes) is not int or not (1 <= nnodes <= MAX_NNODES):
        raise ValidationError(
            f"--nnodes 必须为 1..{MAX_NNODES} 的整数，收到 {nnodes!r}"
        )
    if type(ngpus_per_node) is not int or not (
        1 <= ngpus_per_node <= MAX_NGPUS_PER_NODE
    ):
        raise ValidationError(
            f"--ngpus-per-node 必须为 1..{MAX_NGPUS_PER_NODE} 的整数，收到 {ngpus_per_node!r}"
        )
    eff_timeout = DEFAULT_TIMEOUT_MINUTE if timeout_minute is None else timeout_minute
    if type(eff_timeout) is not int or not (1 <= eff_timeout <= MAX_TIMEOUT_MINUTE):
        raise ValidationError(
            f"--timeout-minute 必须为 1..{MAX_TIMEOUT_MINUTE} 的整数，收到 {eff_timeout!r}"
        )

    validated_image, validated_digest = (
        split_image_ref(image) if image is not None else (None, None)
    )

    raw_ncmds = list(node_cmds or [])
    if (cmd is not None) == bool(raw_ncmds):
        raise ValidationError(
            "--cmd and --node-cmd are mutually exclusive"
            if cmd is not None
            else "one of --cmd or --node-cmd is required"
        )
    resolved_cmds: Dict[int, str] = {}
    if cmd is not None:
        valid_cmd = validate_command(cmd, flag="--cmd")
        resolved_cmds = {r: valid_cmd for r in range(nnodes)}
    else:
        for item in raw_ncmds:
            if "=" not in item:
                raise ValidationError(f"invalid --node-cmd {item!r}: expected RANK=CMD")
            rank_str, _, rcmd = item.partition("=")
            rank = _parse_rank(rank_str, nnodes, "--node-cmd")
            valid_rcmd = validate_command(rcmd, flag=f"--node-cmd (rank {rank})")
            if rank in resolved_cmds:
                raise ValidationError(f"duplicate --node-cmd for rank {rank}")
            resolved_cmds[rank] = valid_rcmd
        missing = [str(r) for r in range(nnodes) if r not in resolved_cmds]
        if missing:
            raise ValidationError(f"--node-cmd missing rank(s): {', '.join(missing)}")

    raw_global_env = dict(_parse_kv(item, "--env") for item in (envs or []))
    global_env = dict(sorted(raw_global_env.items()))
    if len(global_env) > MAX_ENV_KEYS:
        raise ValidationError(
            f"--env 变量数量超过上限（最多 {MAX_ENV_KEYS} 项，当前 {len(global_env)} 项）"
        )
    per_node: Dict[int, Dict[str, str]] = {r: {} for r in range(nnodes)}
    for item in node_envs or []:
        if ":" not in item:
            raise ValidationError(f"invalid --node-env {item!r}: expected RANK:KEY=VAL")
        rank_str, _, rest = item.partition(":")
        rank = _parse_rank(rank_str, nnodes, "--node-env")
        k, v = _parse_kv(rest, "--node-env")
        per_node[rank][k] = v
    sorted_per_node: Dict[int, Dict[str, str]] = {}
    for rank in range(nnodes):
        values = per_node[rank]
        if len(values) > MAX_ENV_KEYS:
            raise ValidationError(
                f"--node-env (rank {rank}) 变量数量超过上限（最多 {MAX_ENV_KEYS} 项）"
            )
        sorted_per_node[rank] = dict(sorted(values.items()))

    params = SubmitParams(
        task_name=clean_task_name,
        timeout_minute=eff_timeout,
        nnodes=nnodes,
        ngpus_per_node=ngpus_per_node,
        node_cmds={r: resolved_cmds[r] for r in range(nnodes)},
        global_env=global_env,
        per_node_env=sorted_per_node,
        pool=clean_pool,
        image=validated_image,
        image_digest=validated_digest,
    )
    env_bytes = len(
        json.dumps(
            params.to_wire_env(), separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    )
    if env_bytes > MAX_ENV_JSON_BYTES:
        raise ValidationError(
            f"环境变量总大小超过上限（<= {MAX_ENV_JSON_BYTES} 字节，当前 {env_bytes} 字节）"
        )
    return params


def canonical_params_json(params: SubmitParams) -> str:
    return json.dumps(
        params.to_canonical_dict(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def compute_version_id(image_digest: str, git_commit: str, params: SubmitParams) -> str:
    if not _DIGEST_RE.match(image_digest):
        raise ValidationError(f"invalid image digest {image_digest!r}")
    if not _SHA40_RE.fullmatch(git_commit):
        raise ValidationError(f"invalid git_commit {git_commit!r}")
    pjson = canonical_params_json(params)
    return hashlib.sha256(
        f"{image_digest}\n{git_commit}\n{pjson}".encode("utf-8")
    ).hexdigest()[:12]


def generate_task_id(user: str, *, now: Optional[dt.datetime] = None) -> str:
    """Generate Beijing-time ``YYYYMMDD-HHMMSS-<user>-<4hex>`` to prevent same-second git ref collisions."""
    if not _USER_RE.match(user):
        raise ValidationError(f"invalid username {user!r} for task_id")
    current = (
        dt.datetime.now(_BJ_TZ)
        if now is None
        else (
            now.astimezone(_BJ_TZ)
            if now.tzinfo is not None
            else now.replace(tzinfo=_BJ_TZ)
        )
    )
    return f"{current.strftime('%Y%m%d-%H%M%S')}-{user}-{secrets.token_hex(2)}"
