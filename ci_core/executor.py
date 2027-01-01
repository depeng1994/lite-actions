"""Execute one pinned model case while Router holds its complete resource lease."""

from __future__ import annotations

import collections
import datetime as dt
import hashlib
import json
import logging
import os
import posixpath
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass
from pathlib import Path

from ci_core.broadcast import broadcast_job
from ci_core.config import DEFAULT_STAGE_RETENTION_DAYS, execution_pools
from ci_core.contract import (
    CLI_IMAGE_REF,
    CLI_MAX_TIMEOUT_MINUTES,
    CLI_PROVIDER,
    PRELAUNCH_BUSY_EXIT,
    RANK_DISPATCH_MARKER,
    TORCHTITAN_REPO,
    VLLM_REPO,
    is_valid_cli_repo,
    trusted_gitcode_repositories,
    trusted_repositories,
)
from ci_core.logs import metadata, select_remote
from ci_core.permissions import DIAGNOSTIC_DIR_MODE, DIAGNOSTIC_FILE_MODE
from ci_core.ssh_runner import StageDiskLow, stage_root_for
from ci_core.task_cgroup import reclaim_task_cgroup, task_cgroup

_CANCEL_RETRY_INTERVAL_SEC = 15.0
_CANCEL_ABORT_GRACE_SEC = 90.0

BASE = Path(__file__).resolve().parents[1]
CHIP_PROCESS = re.compile(r"^\|\s*(\d+)\s*([01])\s*\|\s*(\d+)\s*\|")
MARKER_START = "RESULT_LAST_20_LINES_BEGIN"
MARKER_END = "RESULT_LAST_20_LINES_END"


class ExternalNpuOccupancy(RuntimeError):
    """External activity detected before any CI process has started."""


@dataclass
class Execution:
    exit_code: int
    tail: list[str]
    log: Path
    release_verified: bool = True
    locator: dict | None = None
    diagnostic: tuple[bytes, bool] | None = None
    prelaunch_busy: bool = False
    cli_result: dict | None = None
    infra_error: bool = False
    npu_finished_at: int | None = None
    post_finalize: Callable[[], Execution] | None = None


def _local_run_time(run: dict) -> dt.datetime:
    """GitHub timestamps are UTC; paths use Beijing time (UTC+08:00)."""
    timestamp = dt.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("created_at must be timezone-aware")
    return timestamp.astimezone(dt.timezone(dt.timedelta(hours=8)))


def _case_instance_token(run: dict) -> str | None:
    """Bounded identity for one instance, retaining legacy paths when absent."""
    if "_ci_case_id" not in run:
        return None
    case_id = run["_ci_case_id"]
    test_id = run.get("_ci_test_id")
    if not isinstance(case_id, str) or not isinstance(test_id, str):
        raise ValueError("invalid CI case identity")
    match = re.fullmatch(r"case_([0-9]{3})_([a-z][a-z0-9_]{0,79})", case_id)
    if not match or int(match.group(1)) > 255 or match.group(2) != test_id:
        raise ValueError("invalid CI case identity")
    provider = run.get("_ci_provider", "github")
    repo = run.get("_ci_repo", TORCHTITAN_REPO)
    if provider == CLI_PROVIDER:
        if not is_valid_cli_repo(repo):
            raise ValueError("untrusted CI case source")
    elif provider not in {"github", "gitcode"} or repo not in (
        trusted_gitcode_repositories()
        if provider == "gitcode"
        else trusted_repositories()
    ):
        raise ValueError("untrusted CI case source")
    run_id = str(run["id"])
    attempt = run.get("run_attempt", 1)
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id)
        or type(attempt) is not int
        or attempt < 1
    ):
        raise ValueError("invalid CI run identity")
    identity = [provider, repo, run_id, attempt, case_id]
    dispatch = run.get("_ci_dispatch_id")
    if dispatch is not None:
        if not isinstance(dispatch, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", dispatch
        ):
            raise ValueError("invalid GitCode dispatch identity")
        identity.append(dispatch)
    payload = json.dumps(identity, separators=(",", ":")).encode()
    return f"{match.group(1)}_{hashlib.sha256(payload).hexdigest()}"


def task_dir(run: dict, root: Path) -> Path:
    """Keep globally unique run ID in dispatcher logs/state for correlation."""
    local = _local_run_time(run)
    suffix = ""
    if "_ci_test_id" in run:
        from ci_core.registry import SELECTOR

        test_id = run["_ci_test_id"]
        if not isinstance(test_id, str) or not SELECTOR.fullmatch(test_id):
            raise ValueError("invalid CI task Test ID")
        suffix = f"_test-{test_id}"
    source_repo = run.get("_ci_repo", TORCHTITAN_REPO)
    provider = run.get("_ci_provider", "github")
    if provider == CLI_PROVIDER:
        if not is_valid_cli_repo(source_repo):
            raise ValueError("untrusted CLI repo")
    elif source_repo not in (
        trusted_gitcode_repositories()
        if provider == "gitcode"
        else trusted_repositories()
    ):
        raise ValueError("untrusted model repo")
    logs = root / "logs/runs"
    if source_repo == VLLM_REPO:
        logs = logs / "vllm-ascend"
    if provider == "gitcode":
        logs = logs / "gitcode" / source_repo
    elif provider == CLI_PROVIDER:
        logs = logs / "cli" / source_repo
    run_id = str(run["id"])
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("invalid run ID")
    instance = _case_instance_token(run)
    if instance is not None:
        # SHA-256 includes the full run identity even when the display part is
        # truncated, so maximum-length IDs remain safe as filesystem names.
        return logs / f"{local:%Y-%m-%d_%H-%M-%S}_run-{run_id[:24]}_case-{instance}"
    return logs / (
        f"{local:%Y-%m-%d_%H-%M-%S}_run-{run_id}"
        f"_attempt-{int(run.get('run_attempt', 1))}{suffix}"
    )


def _gitcode_path_component(value: object, *, name: str, limit: int = 64) -> str:
    """Bound a GitCode naming component to a safe, non-empty path fragment."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"invalid GitCode {name}")
    text = str(value)
    if len(text) > limit or not text.isascii() or not text.isdigit():
        raise ValueError(f"invalid GitCode {name}")
    return text


def _gitcode_hardware_tag(run: dict) -> str:
    """Server type prefix for a GitCode execution folder: ``a3``/``a5``/``a2``/``a6``.

    Taken from the target pool name (``a3_shared_yellow``) or the case device
    hint. Unknown pools omit the prefix instead of inventing one.
    """
    for value in (run.get("_ci_pool"), run.get("_ci_device"), run.get("_ci_hardware")):
        if isinstance(value, str):
            match = re.match(r"(a[2-6])(?![0-9])", value.strip().lower())
            if match:
                return match.group(1)
    return ""


def _gitcode_run_path_identity(run: dict) -> str | None:
    """Readable GitCode execution folder: ``a3_<repo>_<pr>_<run_number>``.

    The GitCode run id is a random UUID, so paths built from it are not
    human-readable. The workflow run_number (``#77``) plus the PR number
    identify one run within a repository; the PR number is only present for
    PR-triggered runs, so it is omitted otherwise. Append the rerun attempt
    and the test ID only when needed to keep paths distinct. Returns ``None``
    when the run cannot be described this way (no positive run_number) and the
    legacy UUID-based name must be kept instead.
    """
    provider = run.get("_ci_provider")
    if provider != "gitcode":
        return None
    number = run.get("run_number")
    if type(number) is not int or number < 1:
        return None
    repo = run.get("_ci_repo", "")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return None
    repo_name = repo.rsplit("/", 1)[-1]
    repo_slug = re.sub(r"[^A-Za-z0-9_]+", "_", repo_name)
    parts = []
    hardware = _gitcode_hardware_tag(run)
    if hardware:
        parts.append(hardware)
    parts.append(repo_slug)
    try:
        pr_number = run.get("_ci_pr_number")
        if pr_number is not None:
            parts.append(_gitcode_path_component(pr_number, name="PR number"))
        parts.append(_gitcode_path_component(number, name="run_number", limit=12))
        attempt = run.get("run_attempt", 1)
        attempt = _gitcode_path_component(attempt, name="run_attempt", limit=9)
    except ValueError:
        return None
    if attempt != "1":
        parts.append(f"attempt-{attempt}")
    test_id = run.get("_ci_test_id")
    if isinstance(test_id, str) and test_id:
        from ci_core.registry import SELECTOR

        if not SELECTOR.fullmatch(test_id):
            raise ValueError("invalid CI test ID")
        parts.append(f"test-{test_id}")
    name = "_".join(parts)
    if len(name) > 200:
        return None
    return name


def remote_task_name(run: dict) -> str:
    """Human-readable execution-node folder: time + workflow + run_number.

    GitHub's workflow run_number is the #6 shown in Actions, not the global
    run ID and not run_attempt. Append attempt only for reruns to avoid a
    collision with the original execution's immutable training logs.
    """
    name = run.get("name")
    instance = _case_instance_token(run)
    if run.get("_ci_provider") == "gitcode":
        readable = _gitcode_run_path_identity(run)
        if readable is not None:
            # GitCode runs are named by PR + workflow run_number, not the random UUID.
            return f"{readable}_case-{instance}" if instance is not None else readable
        # Legacy GitCode path for runs without a positive run_number.
        attempt = run.get("run_attempt", 1)
        if type(attempt) is not int or attempt < 1:
            raise ValueError("GitHub run_attempt must be a positive integer")
        repo = run.get("_ci_repo", "").replace("/", "_")
        run_id = str(run["id"])
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", repo
        ):
            raise ValueError("invalid GitCode remote identity")
        if instance is not None:
            return f"gitcode_{repo[:32]}_{run_id[:24]}_case-{instance}"
        suffix = f"_attempt-{attempt}"
        if "_ci_test_id" in run:
            from ci_core.registry import SELECTOR

            test_id = run["_ci_test_id"]
            if not isinstance(test_id, str) or not SELECTOR.fullmatch(test_id):
                raise ValueError("invalid CI test ID")
            suffix += f"_test-{test_id}"
        return f"gitcode_{repo}_{run_id}{suffix}"
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 256
        or any(ord(char) < 32 for char in name)
    ):
        raise ValueError("invalid GitHub workflow name for execution directory")
    safe_name = re.sub(r"[^A-Za-z0-9-]+", "-", name).strip("-") or "workflow"
    if safe_name != name or len(safe_name) > 64:
        safe_name = f"{safe_name[:48].rstrip('-')}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"
    name = safe_name
    number = run.get("run_number")
    attempt = run.get("run_attempt", 1)
    if type(number) is not int or number < 1:
        raise ValueError("GitHub run_number must be a positive integer")
    if type(attempt) is not int or attempt < 1:
        raise ValueError("GitHub run_attempt must be a positive integer")
    local = _local_run_time(run)
    suffix = f"_attempt-{attempt}" if attempt > 1 else ""
    if "_ci_test_id" in run:
        from ci_core.registry import SELECTOR

        test_id = run["_ci_test_id"]
        if not isinstance(test_id, str) or not SELECTOR.fullmatch(test_id):
            raise ValueError("invalid CI test ID")
        suffix += f"_test-{test_id}"
    prefix = "vllm_" if run.get("_ci_repo") == VLLM_REPO else ""
    if instance is not None:
        return f"{prefix}{local:%Y-%m-%d_%H-%M-%S}_run_{name[:32]}_{str(number)[:20]}_case-{instance}"
    if len(name) > 64:
        name = f"{name[:48]}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"
    return f"{prefix}{local:%Y-%m-%d_%H-%M-%S}_run_{name}_{number}{suffix}"


def _process_table_header(output, indexing, *, legacy_a3=False):
    """Find the process table by its required columns, not container PID."""
    required = [
        "NPU Chip" if indexing == "card-die" else "NPU ID",
        "Process id",
        "Process name",
        "Process memory(MB)",
    ]
    for i, line in enumerate(output.splitlines()):
        line = line.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [" ".join(cell.split()) for cell in line[1:-1].split("|")]
        if cells == required or cells == required + ["Process id in container"]:
            return i, len(cells)
        if (
            legacy_a3
            and indexing == "card-die"
            and cells
            == [
                "NPU ID",
                "Chip ID",
                "Process id in container",
            ]
        ):
            return i, len(cells)
    raise ValueError("npu-smi process table absent")


def _verified_inventory(output, indexing, expected_devices):
    lines = output.splitlines()
    header = None
    a5_inventory = False
    for i, line in enumerate(lines):
        if not line.startswith("|"):
            continue
        cells = (
            [cell.strip() for cell in line[1:-1].split("|")]
            if line.endswith("|")
            else []
        )
        if cells and " ".join(cells[0].split()) == "NPU Name":
            header = i
            break
        if len(cells) >= 2 and cells[0] == "NPU ID" and cells[1] == "Name":
            header = i
            a5_inventory = True
            break
    if header is None or header + 1 >= len(lines):
        raise ValueError("NPU hardware inventory header missing")
    end, _ = _process_table_header(output, indexing)
    if end <= header + 1:
        raise ValueError("NPU process table missing")
    data = [
        line.strip()
        for line in lines[header + 2 : end]
        if line.strip() and not re.fullmatch(r"[+=-]+", line.strip())
    ]
    if not data or len(data) % 2:
        raise ValueError("incomplete NPU hardware mapping")

    if a5_inventory:
        if indexing != "card":
            raise ValueError("Ascend950DT inventory requires card indexing")
        second_header = (
            [cell.strip() for cell in lines[header + 1][1:-1].split("|")]
            if lines[header + 1].strip().startswith("|")
            else []
        )
        if len(second_header) < 3 or second_header[2] != "Bus-Id":
            raise ValueError("NPU hardware mapping header missing")
        mapping = {}
        buses = set()
        for i in range(0, len(data), 2):
            first, second = data[i : i + 2]
            if not (
                first.startswith("|")
                and first.endswith("|")
                and second.startswith("|")
                and second.endswith("|")
            ):
                raise ValueError("unrecognized NPU hardware row")
            npu_cells = [cell.strip() for cell in first[1:-1].split("|")]
            status_cells = [cell.strip() for cell in second[1:-1].split("|")]
            if (
                len(npu_cells) < 3
                or len(status_cells) < 3
                or not re.fullmatch(r"[0-9]+", npu_cells[0])
                or not re.fullmatch(r"Ascend950[A-Za-z0-9_.-]*", npu_cells[1])
            ):
                raise ValueError("unrecognized NPU hardware mapping")
            card = int(npu_cells[0])
            bus = status_cells[2]
            if bus != "NA" and not re.fullmatch(
                r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", bus
            ):
                raise ValueError("unrecognized NPU hardware mapping")
            if card in mapping or (bus != "NA" and bus.lower() in buses):
                raise ValueError("duplicate NPU hardware mapping")
            mapping[card] = card
            if bus != "NA":
                buses.add(bus.lower())
        if not mapping or set(mapping) != set(expected_devices):
            raise ValueError("NPU hardware inventory differs from configured devices")
        return

    chip_header = lines[header + 1]
    if (
        not chip_header.startswith("|")
        or " ".join(chip_header.split("|")[1].split()) != "Chip Phy-ID"
    ):
        raise ValueError("NPU hardware mapping header missing")
    mapping, buses = {}, set()
    for i in range(0, len(data), 2):
        first, second = data[i : i + 2]
        if not (
            first.startswith("|")
            and first.endswith("|")
            and second.startswith("|")
            and second.endswith("|")
        ):
            raise ValueError("unrecognized NPU hardware row")
        npu_cells = [cell.strip() for cell in first[1:-1].split("|")]
        chip_cells = [cell.strip() for cell in second[1:-1].split("|")]
        npu = re.fullmatch(r"(\d+)\s+([A-Za-z][A-Za-z0-9_.-]*)", npu_cells[0])
        chip = re.fullmatch(r"(\d+)\s+(\d+)", chip_cells[0])
        if (
            len(npu_cells) < 2
            or len(chip_cells) < 2
            or not npu
            or not chip
            or not re.fullmatch(
                r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", chip_cells[1]
            )
        ):
            raise ValueError("unrecognized NPU hardware mapping")
        card, die, phy = int(npu[1]), int(chip[1]), int(chip[2])
        key = (card, die)
        if key in mapping or phy in mapping.values() or chip_cells[1].lower() in buses:
            raise ValueError("duplicate NPU hardware mapping")
        if (
            indexing == "card-die" and (die not in (0, 1) or phy != card * 2 + die)
        ) or (indexing == "card" and (die != 0 or phy != card)):
            raise ValueError("unverified NPU device mapping")
        mapping[key] = phy
        buses.add(chip_cells[1].lower())
    if not mapping or set(mapping.values()) != set(expected_devices):
        raise ValueError("NPU hardware inventory differs from configured devices")
    if indexing == "card-die" and any(
        (card, die) not in mapping for card, _ in mapping for die in (0, 1)
    ):
        raise ValueError("incomplete NPU chip mapping")


def _process_rows(
    output: str,
    devices: list[int],
    *,
    indexing: str,
    require_exclusive=True,
    host_pids=False,
    coverage_devices=None,
    require_end=False,
    require_coverage=True,
    retry_shared_occupancy=False,
) -> list[tuple[int, int, str]]:
    """Return (chip, PID visible in the kill namespace, container PID evidence).

    A5 "card" mode reports the *host* PID in column two, regardless of
    whether the process belongs to the bound CI container. The optional
    container PID is diagnostic only and never used for validation or signalling.
    Preserve the established A3 card-die PID and chip mapping.
    """
    if indexing not in ("card", "card-die"):
        raise ValueError("unknown NPU process index mapping")
    header_line, width = _process_table_header(
        output, indexing, legacy_a3=not host_pids
    )
    if host_pids:
        _verified_inventory(output, indexing, coverage_devices)

    selected = set(devices)
    rows: list[tuple[int, int, str]] = []
    has_process_data = False
    covered_cards = set()
    lines = output.splitlines()[header_line + 1 :]
    if require_end:
        nonempty = [line.strip() for line in lines if line.strip()]
        if not nonempty or not re.fullmatch(
            r"\+[=-]{3,}(?:\+[=-]{3,})*\+", nonempty[-1]
        ):
            if not require_exclusive:
                raise ExternalNpuOccupancy("NPU process table has no verified end")
            raise ValueError("NPU process table has no verified end")
    for line in lines:
        line = line.strip()
        if not line or re.fullmatch(r"[+=-]+", line):
            continue
        empty = re.fullmatch(
            r"\|\s*No running processes found in NPU (\d+)(?:\.\.(\d+))?\s*\|",
            line,
        )
        if empty:
            first = int(empty[1])
            last = int(empty[2]) if empty[2] is not None else first
            if last < first or last - first > 255:
                raise ValueError("invalid empty NPU range")
            has_process_data = True
            covered_cards.update(range(first, last + 1))
            continue
        if width == 3:
            # Legacy A3 container-side layout; preserve its PID mapping.
            match = CHIP_PROCESS.match(line)
            if not match:
                if not require_exclusive:
                    raise ExternalNpuOccupancy("NPU process row cannot be resolved")
                raise ValueError("unrecognized NPU process row")
            card, die, pid = map(int, match.groups())
            rows.append((card * 2 + die, pid, None))
            has_process_data = True
            covered_cards.add(card)
            continue

        if not (line.startswith("|") and line.endswith("|")):
            if indexing == "card-die" and not host_pids and not require_exclusive:
                raise ExternalNpuOccupancy("NPU process row cannot be resolved")
            raise ValueError("unrecognized NPU process row")
        cells = [part.strip() for part in line[1:-1].split("|")]
        chip = cells[0].split()
        valid_chip = (
            len(chip) == 2
            and re.fullmatch(r"[0-9]+", chip[0])
            and chip[1] in ("0", "1")
            if indexing == "card-die"
            else re.fullmatch(r"[0-9]+", cells[0])
        )
        if (
            not 4 <= len(cells) <= width
            or not valid_chip
            or not re.fullmatch(r"[0-9]+", cells[1])
            or int(cells[1]) <= 1
            or not re.fullmatch(r"[0-9]+", cells[3])
        ):
            if indexing == "card-die" and not host_pids and not require_exclusive:
                raise ExternalNpuOccupancy("NPU process row cannot be resolved")
            raise ValueError("unrecognized NPU process row")
        card = int(chip[0])
        index = card * 2 + int(chip[1]) if indexing == "card-die" else card
        # The optional container PID is diagnostic evidence only. Missing or
        # nonnumeric values must never invalidate the host-PID observation.
        container_pid = (
            cells[4] if len(cells) == 5 and re.fullmatch(r"[0-9]+", cells[4]) else "NA"
        )
        if indexing == "card-die" and not host_pids:
            container_pid = None
        rows.append((index, int(cells[1]), container_pid))
        has_process_data = True
        covered_cards.add(card)

    expected_cards = {
        device // 2 if indexing == "card-die" else device
        for device in (devices if coverage_devices is None else coverage_devices)
    }
    if require_coverage and (
        not has_process_data or not expected_cards.issubset(covered_cards)
    ):
        if not require_exclusive:
            raise ExternalNpuOccupancy("NPU process table is empty or truncated")
        raise ValueError("NPU process table is empty or truncated")

    # A shared process cannot be terminated if it also occupies a chip
    # outside this lease. In A5 mode this is always the *host* PID.
    targets = {pid for chip, pid, _ in rows if chip in selected}
    if require_exclusive and any(
        chip not in selected and pid in targets for chip, pid, _ in rows
    ):
        error = ExternalNpuOccupancy if retry_shared_occupancy else ValueError
        raise error("PID spans allocated and unallocated NPU devices")
    if any(pid <= 1 for chip, pid, _ in rows if chip in selected):
        raise ValueError("unsafe NPU process PID")
    return [
        (chip, pid, container_pid)
        for chip, pid, container_pid in rows
        if chip in selected
    ]


def process_evidence(
    output: str, devices: list[int], *, indexing: str
) -> list[tuple[int, int]]:
    """Selected (chip, kill PID): A5 host PID, A3 existing card-die PID."""
    return [
        (chip, pid)
        for chip, pid, _ in _process_rows(output, devices, indexing=indexing)
    ]


def selected_processes(
    output: str, devices: list[int], *, indexing: str = "card-die"
) -> list[str]:
    return [
        f"chip {chip}: pid {pid}"
        for chip, pid in process_evidence(output, devices, indexing=indexing)
    ]


def _bound_host_signal(pid, devices, fingerprint, indexing, coverage_devices):
    """Verify a host PID while holding a pidfd, then signal that process only."""
    status = _bound_host_batch_signal(
        [pid], devices, fingerprint, indexing, coverage_devices
    ).get(str(pid), "GONE")
    if status == "SIGNALED":
        return True
    if status == "GONE":
        return False
    return status


def _build_bound_host_command(
    pid_arg, devices, fingerprint, indexing, coverage_devices, *, batch: bool
):
    from inspect import getsource

    tail = (
        "\nresult = _bound_host_batch_signal(json.loads(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3], sys.argv[4], json.loads(sys.argv[5]))\n"
        "print(json.dumps(result, sort_keys=True))\n"
        if batch
        else "\n"
        + getsource(_bound_host_signal)
        + "\nresult = _bound_host_signal(int(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3], sys.argv[4], json.loads(sys.argv[5]))\n"
        "print(result if isinstance(result, str) else ('SIGNALED' if result else 'GONE'))\n"
    )
    program = (
        "from __future__ import annotations\n"
        "import json,re,sys,os,time\nfrom pathlib import Path\n"
        "class ExternalNpuOccupancy(RuntimeError): pass\n"
        + "CHIP_PROCESS = re.compile("
        + repr(CHIP_PROCESS.pattern)
        + ")\n"
        + "\n".join(
            getsource(fn)
            for fn in (
                _process_table_header,
                _verified_inventory,
                _process_rows,
                task_cgroup,
                reclaim_task_cgroup,
                _bound_host_batch_signal,
            )
        )
        + tail
    )
    return " ".join(
        [
            "python3 -c",
            shlex.quote(program),
            shlex.quote(json.dumps(list(pid_arg))) if batch else str(pid_arg),
            shlex.quote(json.dumps(devices)),
            shlex.quote(fingerprint),
            shlex.quote(indexing),
            shlex.quote(json.dumps(coverage_devices)),
        ]
    )


def _bound_host_command(pid, devices, fingerprint, indexing, coverage_devices):
    return _build_bound_host_command(
        pid, devices, fingerprint, indexing, coverage_devices, batch=False
    )


def _bound_host_batch_signal(pids, devices, fingerprint, indexing, coverage_devices):
    """Verify multiple host PIDs with one npu-smi snapshot while holding pidfds."""
    import errno as errno_mod
    import hashlib
    import os
    import select
    import signal
    import subprocess
    import time
    from pathlib import Path

    actual = hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()
    if actual != fingerprint:
        raise RuntimeError("host identity changed")

    native_open = getattr(os, "pidfd_open", None)
    native_signal = getattr(signal, "pidfd_send_signal", None)
    if not callable(native_open) or not callable(native_signal):
        import ctypes
        import platform
        import sys

        if sys.platform != "linux" or platform.machine() not in (
            "aarch64",
            "x86_64",
        ):
            raise RuntimeError("host pidfd signalling is unavailable")
        libc = ctypes.CDLL(None, use_errno=True)

        def pidfd_syscall(number, *args):
            result = libc.syscall(ctypes.c_long(number), *args)
            if result < 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
            return result

    def open_pidfd(target_pid):
        if callable(native_open):
            return native_open(target_pid, 0)
        return pidfd_syscall(434, ctypes.c_int(target_pid), ctypes.c_uint(0))

    def send_pidfd(fd):
        if callable(native_signal):
            native_signal(fd, signal.SIGKILL)
        else:
            pidfd_syscall(
                424,
                ctypes.c_int(fd),
                ctypes.c_int(signal.SIGKILL),
                ctypes.c_void_p(),
                ctypes.c_uint(0),
            )

    def try_open(pid):
        try:
            return open_pidfd(pid)
        except ProcessLookupError:
            return None
        except OSError as exc:
            if exc.errno != errno_mod.EINVAL:
                raise
            try:
                status_text = Path(f"/proc/{pid}/status").read_text()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                return None
            tgid = None
            for line in status_text.splitlines():
                if line.startswith("Tgid:"):
                    parts = line.split()
                    if len(parts) == 2 and parts[1].isdecimal():
                        tgid = int(parts[1])
                    break
            if tgid is None or tgid <= 1 or tgid == pid:
                return None
            try:
                return open_pidfd(tgid)
            except ProcessLookupError:
                return None
            except OSError as exc2:
                if exc2.errno == errno_mod.EINVAL:
                    return None
                raise

    statuses = {}
    opened = {}
    pollers = {}
    try:
        for pid in pids:
            fd = try_open(pid)
            if fd is None:
                statuses[str(pid)] = "GONE"
                continue
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            if poller.poll(0):
                os.close(fd)
                statuses[str(pid)] = "GONE"
                continue
            opened[pid] = fd
            pollers[pid] = poller

        if not opened:
            return statuses

        found = None
        for retry in range(3):
            probe = subprocess.run(
                ["npu-smi", "info"], capture_output=True, text=True, timeout=40
            )
            try:
                if probe.returncode:
                    raise RuntimeError("host NPU confirmation failed")
                found = _process_rows(
                    probe.stdout,
                    devices,
                    indexing=indexing,
                    host_pids=True,
                    coverage_devices=coverage_devices,
                    require_end=True,
                )
                break
            except (RuntimeError, ValueError, ExternalNpuOccupancy) as exc:
                if all(p.poll(0) for p in pollers.values()):
                    for pid in opened:
                        statuses[str(pid)] = "GONE"
                    return statuses
                msg = str(exc)
                if (
                    "spans allocated" in msg
                    or "unsafe NPU process PID" in msg
                    or retry == 2
                ):
                    raise
                time.sleep(1)

        active_pids = {current for _, current, _ in (found or ())}
        handled_scopes = {}
        selected = set(devices)

        for pid, pidfd in opened.items():
            poller = pollers[pid]
            if poller.poll(0) or pid not in active_pids:
                statuses[str(pid)] = "GONE"
                continue
            try:
                scope = task_cgroup(pid)
                if scope is not None:
                    if scope in handled_scopes:
                        statuses[str(pid)] = handled_scopes[scope]
                        continue

                    def check_task_devices(
                        members, _pid=pid, _poller=poller, _scope=scope
                    ):
                        if _poller.poll(0):
                            return False
                        snapshot = subprocess.run(
                            ["npu-smi", "info"],
                            capture_output=True,
                            text=True,
                            timeout=40,
                        )
                        if snapshot.returncode:
                            raise RuntimeError("task NPU confirmation failed")
                        rows = _process_rows(
                            snapshot.stdout,
                            coverage_devices,
                            indexing=indexing,
                            host_pids=True,
                            coverage_devices=coverage_devices,
                            require_end=True,
                        )
                        return (
                            not _poller.poll(0)
                            and any(
                                chip in selected and p == _pid for chip, p, _ in rows
                            )
                            and not any(
                                chip not in selected
                                and (p in members or task_cgroup(p) == _scope)
                                for chip, p, _ in rows
                            )
                        )

                    res = reclaim_task_cgroup(
                        pid, scope, check_task_devices, open_pidfd, send_pidfd
                    )
                    status = (
                        res if isinstance(res, str) else ("SIGNALED" if res else "GONE")
                    )
                    if status in ("TASK_SIGNALED", "TASK_DEFERRED"):
                        handled_scopes[scope] = status
                    statuses[str(pid)] = status
                else:
                    send_pidfd(pidfd)
                    statuses[str(pid)] = "SIGNALED"
            except (FileNotFoundError, ProcessLookupError):
                statuses[str(pid)] = "GONE"
        return statuses
    finally:
        for fd in opened.values():
            try:
                os.close(fd)
            except OSError:
                pass


def _bound_host_batch_command(pids, devices, fingerprint, indexing, coverage_devices):
    return _build_bound_host_command(
        pids, devices, fingerprint, indexing, coverage_devices, batch=True
    )


def _for_each_node(nodes, fn):
    if not nodes:
        return []
    if len(nodes) == 1:
        return [fn(nodes[0])]
    with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        return list(pool.map(fn, nodes))


def _container_event_sink(evidence):
    """Publish complete lines even when multi-node preparation runs concurrently."""
    if evidence is None:
        return None
    lock = threading.Lock()

    def record(message):
        with lock:
            evidence.write(message + "\n")
            evidence.flush()

    return record


class _ReclaimAborted(Exception):
    """Internal signal to stop sibling reclaim threads once another node fails."""


def remote_preflight(
    case: dict,
    pools: dict,
    *,
    ascend_env: str | None = None,
    evidence=None,
    cleanup: bool = False,
    cancel=None,
    start_containers: bool = False,
    verify_only: bool = False,
    prepare_nodes: bool = True,
    wait_only: bool = False,
) -> None:
    """Check all selected nodes before applying their occupancy policies."""
    if not case.get("allocation"):
        return
    from ci_core.config import execution_node, legacy_reclaim, node_preempts
    from ci_core.ssh_runner import TOOLKIT_SETUP_MISSING, toolkit_setup
    from ci_core.transport import run as transport_run

    pool = pools[case["pool"]]
    reclaim = pool.get("force_reclaim", False)
    if type(reclaim) is not bool:
        raise ValueError("invalid force_reclaim pool")
    by_host = {x["host_id"]: x for x in pool["nodes"]}
    indexing = pool.get("process_indexing")
    if indexing not in ("card", "card-die"):
        raise ValueError("NPU process index mode must be configured")

    on_container_event = _container_event_sink(evidence)
    abort = threading.Event()

    def write_evidence(line: str) -> None:
        if on_container_event is not None:
            on_container_event(line.rstrip("\n"))

    def check_cancel(*, signalling=False):
        if abort.is_set():
            raise _ReclaimAborted()
        if cancel is not None and cancel.is_set():
            if cleanup and signalling:
                raise ExternalNpuOccupancy("cancelled cleanup cannot preempt")
            if cleanup:
                return
            raise InterruptedError("cancelled during NPU preflight")

    command = "npu-smi info"
    if ascend_env:
        # The same prefix that launches a case: a missing setup is named, not silenced.
        command = toolkit_setup(ascend_env) + command

    def _build_target(request):
        check_cancel()
        node = by_host[request["host_id"]]
        legacy_a5 = legacy_reclaim(pool, node)
        node_reclaim = node_preempts(pool, node)
        if node_reclaim and legacy_a5 and pool.get("type") == "ascend-a5":
            devices = node.get("device_ids")
            if (
                isinstance(node.get("machine_fingerprint"), str)
                and re.fullmatch(r"[0-9a-f]{64}", node["machine_fingerprint"])
                and isinstance(devices, list)
                and devices
                and all(type(device) is int and device >= 0 for device in devices)
                and len(set(devices)) == len(devices)
            ):
                # A5 host-PID reclaim is safe when the node carries the same
                # verified identity required by the explicit preempt policy.
                legacy_a5 = False
        if cleanup and (not legacy_a5 or (cancel is not None and cancel.is_set())):
            node_reclaim = False
        host_pids = node_reclaim and not legacy_a5
        if host_pids and not set(request["devices"]).issubset(node["device_ids"]):
            raise ValueError("allocation outside verified node devices")
        probe_host = node.get("ssh")
        if not isinstance(probe_host, str) or not probe_host:
            raise ValueError("NPU preflight host SSH is not configured")
        kill_host = None
        if node_reclaim:
            kill_host = (
                node["ssh"] if host_pids else node.get("host_ssh") or node["ssh"]
            )
            if not isinstance(kill_host, str) or not kill_host or "/" in kill_host:
                raise ValueError("NPU reclaim requires a host-only SSH alias")
        stage_root = stage_root_for(pool, node)
        if case.get("docker"):
            probe_host = execution_node(
                node,
                case["docker"],
                start_if_stopped=prepare_nodes and start_containers and not cleanup,
                on_event=on_container_event,
                stage_root=stage_root,
            )["ssh"]
        if prepare_nodes and not cleanup and not verify_only:
            from ci_core.config import DEFAULT_STAGE_RETENTION_DAYS
            from ci_core.ssh_runner import check_stage_disk

            min_free_gb = pool.get("stage_min_free_gb", 0)
            if min_free_gb > 0:
                check_stage_disk(
                    probe_host,
                    stage_root,
                    min_free_gb,
                    pool.get("stage_retention_days", DEFAULT_STAGE_RETENTION_DAYS),
                )
        # Explicit preemption is bound to the execution host and its PID table.
        if host_pids:
            probe_host = kill_host
        write_evidence(
            f"OCCUPANCY_POLICY host={request['host_id']} "
            f"policy={'preempt' if node_reclaim else 'wait'} "
            f"phase={'cleanup' if cleanup else 'preflight'}\n"
        )
        return (request, probe_host, kill_host, node_reclaim, host_pids, legacy_a5)

    targets = _for_each_node(list(case["allocation"]), _build_target)
    targets.sort(key=lambda target: target[3])

    def inspect(target, round_number, stage):
        request, probe_host, _, node_reclaim, host_pids, legacy_a5 = target
        check_cancel()
        probe_command = "npu-smi info" if host_pids else command
        try:
            proc = transport_run(probe_host, probe_command, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            check_cancel()
            proc = transport_run(probe_host, probe_command, timeout=60, check=False)
        if proc.returncode == 255:
            check_cancel()
            proc = transport_run(probe_host, probe_command, timeout=60, check=False)
        if proc.returncode != 0:
            if ascend_env and TOOLKIT_SETUP_MISSING in str(proc.stdout or ""):
                raise RuntimeError(
                    f"ASCEND_SET_ENV_PATH_MISSING host={request['host_id']} path={ascend_env}"
                )
            raise RuntimeError(f"NPU occupancy query failed on {request['host_id']}")
        found = _process_rows(
            proc.stdout,
            request["devices"],
            indexing=indexing,
            require_exclusive=node_reclaim or legacy_a5,
            host_pids=host_pids,
            coverage_devices=by_host[request["host_id"]]["device_ids"]
            if host_pids
            else None,
            require_end=not legacy_a5,
            require_coverage=not legacy_a5,
            retry_shared_occupancy=True,
        )
        if evidence is not None:
            details = (
                [{"chip": chip, "observed_pid": pid} for chip, pid, _ in found]
                if indexing == "card-die" and not host_pids
                else [
                    {"chip": chip, "host_pid": pid, "container_pid": container_pid}
                    for chip, pid, container_pid in found
                ]
            )
            write_evidence(
                f"RECLAIM_EVIDENCE host={request['host_id']} "
                f"round={round_number} stage={stage} "
                f"allocated={request['devices']} "
                f"processes={json.dumps(details, sort_keys=True)}\n"
            )
        return found

    def wait_if_busy(target, found):
        request = target[0]
        if found:
            raise ExternalNpuOccupancy(
                f"External NPU activity on {request['host_id']}: "
                f"{[(chip, pid) for chip, pid, _ in found][:3]}"
            )

    def _inspect_and_check_busy(group, round_number, stage):
        for target, found in zip(
            group,
            _for_each_node(group, lambda target: inspect(target, round_number, stage)),
        ):
            wait_if_busy(target, found)

    # A blocked/invalid node must be discovered before any other node is killed.
    if verify_only:
        _inspect_and_check_busy(targets, 0, "prelaunch")
        return
    waiting_targets = [target for target in targets if not target[3]]
    if wait_only:
        if waiting_targets:
            _inspect_and_check_busy(waiting_targets, 0, "scan")
        return
    if waiting_targets:
        _inspect_and_check_busy(waiting_targets, 0, "scan")

    preempt_targets = [target for target in targets if target[3]]
    reclaim_pairs = list(
        zip(
            preempt_targets,
            _for_each_node(preempt_targets, lambda target: inspect(target, 0, "scan")),
        )
    )

    def _emit_reclaim_rows(host_id, kill_host, pids, stable, confirmed, rc, action_for):
        for pid in pids:
            action = action_for(pid)
            if action is None:
                continue
            chips = sorted(chip for chip, p in stable if p == pid)
            container_pids = sorted(
                {cp for chip, p, cp in confirmed if p == pid and chip in chips}
            )
            write_evidence(
                f"RECLAIM_{action} host={host_id} ssh={kill_host} chips={chips} "
                f"host_pid={pid} container_pids={container_pids} rc={rc}"
            )

    def _reclaim_one(pair):
        target, initial = pair
        request, _, kill_host, _, host_pids, _ = target
        try:
            for attempt in range(4):
                found = initial if attempt == 0 else inspect(target, attempt, "scan")
                if not found:
                    break
                if waiting_targets:
                    _inspect_and_check_busy(waiting_targets, attempt, "preempt_gate")
                confirmed = inspect(target, attempt, "confirm")
                stable = {(chip, pid) for chip, pid, _ in found} & {
                    (chip, pid) for chip, pid, _ in confirmed
                }
                pids = sorted({pid for _, pid in stable})
                if pids:
                    if host_pids:
                        batch_mode = len(pids) > 1
                        signal_command = (
                            _bound_host_batch_command(
                                pids,
                                request["devices"],
                                by_host[request["host_id"]]["machine_fingerprint"],
                                indexing,
                                by_host[request["host_id"]]["device_ids"],
                            )
                            if batch_mode
                            else _bound_host_command(
                                pids[0],
                                request["devices"],
                                by_host[request["host_id"]]["machine_fingerprint"],
                                indexing,
                                by_host[request["host_id"]]["device_ids"],
                            )
                        )
                        check_cancel(signalling=True)
                        result = transport_run(
                            kill_host, signal_command, timeout=60, check=False
                        )
                        if result.returncode == 255:
                            check_cancel(signalling=True)
                            result = transport_run(
                                kill_host, signal_command, timeout=60, check=False
                            )
                        valid_states = (
                            "SIGNALED",
                            "GONE",
                            "TASK_SIGNALED",
                            "TASK_DEFERRED",
                        )
                        statuses = None
                        if result.returncode == 0:
                            raw_out = (result.stdout or "").strip()
                            if batch_mode:
                                try:
                                    parsed = json.loads(raw_out)
                                    if isinstance(parsed, dict) and all(
                                        parsed.get(str(p)) in valid_states for p in pids
                                    ):
                                        statuses = {p: parsed[str(p)] for p in pids}
                                except ValueError:
                                    statuses = None
                            elif raw_out in valid_states:
                                statuses = {pids[0]: raw_out}
                        if statuses is None:
                            detail = (
                                (getattr(result, "stderr", "") or result.stdout or "")
                                .strip()
                                .replace("\n", " ")[:240]
                            )
                            write_evidence(
                                f"RECLAIM_UNVERIFIED host={request['host_id']} "
                                f"ssh={kill_host} chips={sorted({c for c, _ in stable})} "
                                f"host_pid={pids[0] if len(pids) == 1 else pids} "
                                f"rc={result.returncode} detail={detail}"
                            )
                            suffix = (
                                f" (rc={result.returncode}: {detail})"
                                if detail
                                else f" (rc={result.returncode})"
                            )
                            raise RuntimeError(
                                "PID-bound host reclaim could not be verified" + suffix
                            )
                        deferred_pid = next(
                            (p for p in pids if statuses[p] == "TASK_DEFERRED"), None
                        )
                        _emit_reclaim_rows(
                            request["host_id"],
                            kill_host,
                            pids,
                            stable,
                            confirmed,
                            result.returncode,
                            lambda p: (
                                None
                                if statuses[p] == "TASK_DEFERRED"
                                else "TASK_KILL"
                                if statuses[p] == "TASK_SIGNALED"
                                else "KILL"
                                if statuses[p] == "SIGNALED"
                                else "SKIP"
                            ),
                        )
                        if deferred_pid is not None:
                            detail = f"task cgroup reclaim deferred on {request['host_id']} pid={deferred_pid}"
                            write_evidence(f"RECLAIM_DEFER {detail}")
                            raise ExternalNpuOccupancy(detail)
                    else:
                        signal_command = "kill -9 -- " + " ".join(str(p) for p in pids)
                        check_cancel(signalling=True)
                        result = transport_run(
                            kill_host, signal_command, timeout=20, check=False
                        )
                        _emit_reclaim_rows(
                            request["host_id"],
                            kill_host,
                            pids,
                            stable,
                            confirmed,
                            result.returncode,
                            lambda _p: "KILL",
                        )
                        if result.returncode != 0:
                            remaining = inspect(target, attempt, "post_kill_nonzero")
                            surviving = [
                                p
                                for p in pids
                                if any(host_pid == p for _, host_pid, _ in remaining)
                            ]
                            if surviving:
                                raise RuntimeError(
                                    f"NPU reclaim kill failed on {request['host_id']} "
                                    f"host_pid={surviving[0]}"
                                )
                if attempt == 3:
                    remaining = inspect(target, attempt, "final")
                    if remaining:
                        detail = (
                            f"NPU reclaim not idle on {request['host_id']}: "
                            f"{[(chip, pid) for chip, pid, _ in remaining]}"
                        )
                        write_evidence(f"RECLAIM_DEFER {detail}")
                        raise ExternalNpuOccupancy(detail)
                    break
        except _ReclaimAborted:
            return
        except BaseException:
            abort.set()
            raise

    if reclaim_pairs:
        _for_each_node(reclaim_pairs, _reclaim_one)

    # A node can become busy while another node is being reclaimed.
    if len(targets) > 1 and reclaim_pairs:
        for group in (waiting_targets, preempt_targets):
            if group:
                _inspect_and_check_busy(group, 0, "recheck")


def check_a5_multinode_rootinfo(case: dict, pools: dict, *, evidence=None) -> None:
    """Fail before any NPU reclaim/launch if any multi-node A5 rootinfo is broken."""
    if len(case.get("allocation", [])) <= 1:
        return
    pool = pools[case["pool"]]
    if pool.get("type") != "ascend-a5":
        return
    from ci_core.config import execution_node
    from ci_core.transport import run as ssh_run

    nodes = {n["host_id"]: n for n in pool["nodes"]}
    checker = (
        "import json,sys; "
        "p='/etc/hccl_rootinfo.json'; "
        "d=json.load(open(p)); "
        "n=d.get('rank_count') if isinstance(d,dict) else None; "
        "assert type(n) in (int,str) and str(n)=='8', "
        "f'rank_count expected 8, got {n!r}'"
    )

    on_container_event = _container_event_sink(evidence)

    def _check_one(allocated: dict) -> str | None:
        host_id = allocated["host_id"]
        node = nodes[host_id]
        binding = node.get("environments", {}).get(case.get("docker"), {})
        container_id = binding.get("container_id", "UNBOUND")
        # Container preparation failures must not be misreported as bad rootinfo.
        bound = execution_node(
            node,
            case["docker"],
            start_if_stopped=True,
            on_event=on_container_event,
            stage_root=stage_root_for(pools[case["pool"]], node),
        )
        try:
            proc = ssh_run(
                bound["ssh"],
                "python3 -c " + shlex.quote(checker),
                timeout=30,
                check=False,
            )
            if proc.returncode:
                return (
                    f"{host_id} container={container_id[:16]}: "
                    f"invalid /etc/hccl_rootinfo.json ({proc.stderr.strip()[:120]})"
                )
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            return (
                f"{host_id} container={container_id[:16]}: "
                f"rootinfo validation failed: {type(exc).__name__}: {str(exc)[:100]}"
            )
        return None

    allocation = case["allocation"]
    with ThreadPoolExecutor(max_workers=len(allocation)) as pool:
        failures = [msg for msg in pool.map(_check_one, allocation) if msg is not None]
    if failures:
        raise ValueError(
            "A5_MULTI_NODE_ROOTINFO_INVALID: /etc/hccl_rootinfo.json must have "
            "valid JSON rank_count=8. FIX: restore inside listed A5 Docker "
            "containers, then rerun; " + "; ".join(failures)
        )


def summarize(log: Path, rc: int) -> list[str]:
    """Use selected remote diagnostics; fallback to local dispatcher tail."""
    if not log.exists():
        return [f"Execution returned {rc} without local log"]
    inside = False
    chosen = collections.deque(maxlen=20)
    tail = collections.deque(maxlen=20)
    with log.open(encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw.rstrip("\r\n"))[:180]
            tail.append(line)
            if line == MARKER_START:
                inside = True
                chosen.clear()
            elif line == MARKER_END and inside:
                return list(chosen) or ["No remote log lines returned"]
            elif inside:
                chosen.append(line)
    return list(tail) or [f"Execution returned {rc} without output"]


def _max_timing_ms(records: dict[str, dict], key: str) -> int | None:
    values = [
        int(raw)
        for entry in records.values()
        if isinstance(entry, dict)
        and isinstance(entry.get("data"), dict)
        and type(raw := entry["data"].get(key)) in (int, float)
        and raw >= 0
    ]
    return max(values) if values else None


_AGENT_TASK_ID_MAX = 48


def _init_pipeline_log(run: dict, root: Path) -> tuple[Path, Path, dict | None]:
    log_dir = run.get("_ci_pipeline_folder") or task_dir(run, root)
    log_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(log_dir, DIAGNOSTIC_DIR_MODE)
    logfile = log_dir / "pipeline.log"
    addr = run.get("_ci_worker_address")
    return log_dir, logfile, ({"host": addr, "path": str(logfile)} if addr else None)


def _collect_remote_case_logs(
    run,
    logfile: Path,
    host: str,
    rlog: str,
    rc: int,
    *,
    hosts,
    req_loss: bool,
    sroot,
    loc,
):
    kw = {"approved_hosts": hosts, "require_loss": req_loss, "stage_root": sroot}
    try:
        try:
            excerpt = select_remote(host, rlog, rc, **kw)
        except (RuntimeError, OSError, subprocess.SubprocessError):
            excerpt = select_remote(host, rlog, rc, **kw)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        loc, rc = None, rc or 125
        excerpt = [
            *summarize(logfile, rc)[-18:],
            f"Log collection failed: {type(exc).__name__}",
        ]
    diag = None
    if run.get("_ci_zone") == "blue" and loc:
        from ci_core.logs import blue_remote

        try:
            diag = blue_remote(host, rlog, hosts, stage_root=sroot)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    return rc, excerpt[:20], loc, diag


def _agent_task_id(raw: str) -> str:
    if len(raw) <= _AGENT_TASK_ID_MAX:
        return raw
    return f"{raw[: _AGENT_TASK_ID_MAX - 17]}-{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def _execute_via_agent(case: dict, run: dict, *, root: Path = BASE) -> Execution:
    """Unified host `lite-actions-agent` lifecycle for `cli` and agent-managed CI."""
    from ci_core import ssh_runner as sr
    from ci_core.scheduler import validate_allocation

    is_ci = case.get("kind") != "cli"
    label = "CI" if is_ci else "CLI"
    cancel = run.get("_ci_cancel_event")
    log_dir, logfile, default_locator = _init_pipeline_log(run, root)
    allocated_host_ids: list[str] | None = None
    prep_results: dict[str, dict] = {}
    run_results: dict[str, dict] = {}
    fin_results: dict[str, dict] = {}
    exit_codes: dict[str, int] = {}

    if is_ci:
        agent_user = str((case.get("agent_runtime") or {}).get("user") or "").strip()
        ref = str(case.get("resolved_image_ref") or "").strip()
        if not agent_user or not CLI_IMAGE_REF.fullmatch(ref):
            msg = (
                "ERROR: missing agent_runtime.user"
                if not agent_user
                else f"ERROR: invalid resolved @sha256 image_ref ({ref!r})"
            )
            logfile.write_text(msg + "\n", encoding="utf-8")
            os.chmod(logfile, DIAGNOSTIC_FILE_MODE)
            return Execution(
                125, [msg], logfile, True, locator=default_locator, infra_error=True
            )
        sha = run.get("_ci_execution_sha", run["head_sha"])
        test_case = run["_ci_test_id"]
        task_id, stage_log_tag = _agent_task_id(remote_task_name(run)), f"image={ref}"
        ci_meta: dict | None = {
            "user": agent_user,
            "version_id": sha[:12],
            "image_ref": ref,
            "git_commit": sha,
        }
    else:
        cli, ci_meta = case["cli"], None
        task_id, stage_log_tag = str(run["id"]), f"version={cli['version_id']}"

    def _done(
        rc_val: int,
        tail_lines: list[str],
        *,
        release_verified: bool = True,
        infra_error: bool = False,
        locator=default_locator,
        diagnostic=None,
        npu_finished_at: int | None = None,
        post_finalize: Callable[[], Execution] | None = None,
    ) -> Execution:
        cli_result = None
        if not is_ci:
            timings: dict[str, int] = (
                {"submit_ms": int(cli["submit_ms"])}
                if type(cli.get("submit_ms")) in (int, float)
                else {}
            )
            for k, src in (
                ("stage_a_ms", prep_results),
                ("stage_b_ms", run_results),
                ("stage_c_ms", fin_results),
            ):
                if (v := _max_timing_ms(src, k)) is not None:
                    timings[k] = v
            rdir = None
            for e in fin_results.values():
                if (
                    isinstance(raw := (e.get("data") or {}).get("result_dir"), str)
                    and raw.strip()
                ):
                    c = raw.strip().rstrip("/")
                    b = posixpath.basename(c)
                    rdir = (
                        posixpath.dirname(c)
                        if b.startswith("node") and b[4:].isdigit()
                        else c
                    ) or raw.strip()
                    break
            cli_result = {
                "exit_codes": exit_codes,
                "result_dir": rdir,
                "timings": timings,
            }
            if allocated_host_ids is not None:
                cli_result["allocated_nodes"] = allocated_host_ids
        return Execution(
            rc_val,
            tail_lines[:20],
            logfile,
            release_verified,
            locator=locator or default_locator,
            diagnostic=diagnostic,
            cli_result=cli_result,
            infra_error=infra_error,
            npu_finished_at=npu_finished_at,
            post_finalize=post_finalize,
        )

    if cancel is not None and cancel.is_set():
        logfile.write_text("Cancelled before launch\n", encoding="utf-8")
        os.chmod(logfile, DIAGNOSTIC_FILE_MODE)
        return _done(130, ["Cancelled before launch"])

    lease_obj = run.get("_ci_lease")
    prior_lease_id = case.get("lease_id")
    if lease_obj is not None and not prior_lease_id:
        case = {**case, "lease_id": lease_obj.lease_id}
    pfx = "ci" if is_ci else "cli"
    lease_id = (
        case.get("lease_id")
        or f"{pfx}-{hashlib.sha256(f'{task_id}:{log_dir.name}'.encode()).hexdigest()[:16]}"
    )
    if case.get("lease_id") != lease_id:
        case = {**case, "lease_id": lease_id}
    pools = execution_pools(root, case)
    validate_allocation(case, pools, case["allocation"], include_paused=True)
    pool, nodes = pools[case["pool"]], sr.allocations(case, pools)
    if lease_id != prior_lease_id:
        run.get("_ci_runtime_callback", lambda value: None)(case)
    callback = run.get("_ci_phase_callback", lambda phase: None)

    indexing = case.get("indexing", pool.get("process_indexing", "card"))
    remote_nodes_meta = [
        {
            "host_id": n["host_id"],
            "ssh": n["ssh"],
            "position": int(n["position"]),
            "devices": list(n.get("devices") or ()),
            "indexing": indexing,
        }
        for n in nodes
    ]
    expected_ssh = {n["ssh"] for n in nodes}
    allocated_host_ids = [n["host_id"] for n in nodes]
    all_revoked: set[str] = set()
    staged_dirs: dict[str, str] = {}
    stage, launched_agent, first_error = "prepare", False, None

    def _release(
        reason: str, *, targets=None, stream=None, tag: str = "CANCEL_ERROR"
    ) -> tuple[bool, dict[str, str]]:
        pending = (
            targets
            if targets is not None
            else [n for n in nodes if n["ssh"] not in all_revoked]
        )
        errors: dict[str, str] = {}
        if pending:
            revoked, errors = sr.agent_cancel_all(
                pending, task_id, lease_id, reason=reason
            )
            all_revoked.update(revoked)
            if stream is not None:
                for host_id, err in sorted(errors.items()):
                    stream.write(f"{tag} host={host_id} detail={err}\n")
                stream.flush()
        if lease_obj is not None:
            lease_obj.set_remote_revoked_hosts(all_revoked)
        return expected_ssh.issubset(all_revoked), errors

    def _fill_missing_codes(default_rc: int) -> None:
        for n in nodes:
            rk = str(n["position"])
            if rk not in exit_codes:
                prc = (
                    prep_results.get(n["host_id"], {}).get("rc")
                    if stage == "prepare"
                    else None
                )
                exit_codes[rk] = int(prc if prc else default_rc)

    def _dest_for(node: dict) -> str:
        rdir = (prep_results.get(node["host_id"], {}).get("data") or {}).get("run_dir")
        return rdir if isinstance(rdir, str) and rdir else staged_dirs[node["host_id"]]

    def _run_pl(n: dict) -> dict:
        if not is_ci:
            return sr.agent_run_payload(n, nodes, case, task_id, lease_id, pool=pool)
        d, st = _dest_for(n), log_dir.name
        return sr.agent_ci_run_payload(
            n, nodes, case, task_id, lease_id, d, test_case, st, ci_meta, pool
        )

    try:
        stream = logfile.open("w", encoding="utf-8")
        os.chmod(logfile, DIAGNOSTIC_FILE_MODE)
        with stream:
            if is_ci:
                stage = "stage"
                min_gb = pool.get("stage_min_free_gb", 0)
                ret_d = pool.get("stage_retention_days", DEFAULT_STAGE_RETENTION_DAYS)
                if min_gb > 0:
                    _for_each_node(
                        nodes,
                        lambda n: sr.check_stage_disk(
                            n["ssh"], stage_root_for(pool, n), min_gb, ret_d
                        ),
                    )
                stage_errors: dict[str, str] = {}
                with tempfile.TemporaryDirectory(prefix="lite-ci-agent-") as tmp:
                    arc = sr.resolve_run_archive(
                        run, Path(tmp), case=case, default_repo=TORCHTITAN_REPO
                    )

                    def _stg(n):
                        b = f"{stage_root_for(pool, n)}/{task_id}"
                        return sr.stage(
                            n,
                            b,
                            arc,
                            sha,
                            test_case,
                            require_harness=False,
                            check_unlaunched=False,
                        )

                    with ThreadPoolExecutor(max_workers=len(nodes)) as px:
                        futs = {px.submit(_stg, n): n["host_id"] for n in nodes}
                        for fut in as_completed(futs):
                            try:
                                staged_dirs[futs[fut]] = fut.result()
                            except Exception as exc:
                                stage_errors[futs[fut]] = f"{type(exc).__name__}: {exc}"
                if stage_errors:
                    lines = [
                        f"STAGING_ERROR host={h}: {e}"
                        for h, e in sorted(stage_errors.items())
                    ]
                    stream.writelines(line + "\n" for line in lines)
                    stream.flush()
                    return _done(125, lines, infra_error=True)
                if cancel is not None and cancel.is_set():
                    stream.write("Cancelled before launch\n")
                    stream.flush()
                    return _done(130, ["Cancelled before launch"])

            stage = "prepare"
            if lease_obj is not None:
                lease_obj.mark_launching(
                    remote_nodes=remote_nodes_meta, agent_task_id=task_id
                )
            callback("LAUNCHING")
            launched_agent = True

            prep_results, prep_errors = sr.agent_prepare_all(
                nodes,
                case,
                task_id,
                lease_id,
                pool=pool,
                timeout=600,
                source_mode="staged" if is_ci else "gitea",
                keep_image=is_ci,
                ci_meta=ci_meta,
            )
            for node in nodes:
                hid = node["host_id"]
                stream.write(
                    f"PREPARE_FAILED host={hid} detail={prep_errors[hid]}\n"
                    if hid in prep_errors
                    else f"STAGED host={hid} task={task_id} {stage_log_tag}\n"
                )
            stream.flush()

            if prep_errors or (cancel is not None and cancel.is_set()):
                reason = "prepare_rollback" if prep_errors else "cancelled"
                rv, _ = _release(
                    reason, targets=nodes, stream=stream, tag="ROLLBACK_CANCEL_ERROR"
                )
                _fill_missing_codes(125 if prep_errors else 130)
                if prep_errors:
                    tail = [
                        f"PREPARE_FAILED host={h}: {d}"
                        for h, d in sorted(prep_errors.items())
                    ]
                    if not rv:
                        tail.append("ROLLBACK_UNVERIFIED")
                    return _done(125, tail, release_verified=rv, infra_error=True)
                return _done(130, ["Cancelled during prepare"], release_verified=rv)

            stage = "run"
            if lease_obj is not None:
                lease_obj.mark_active()
            callback("RUNNING")

            exec_timeout = int(case["execution_timeout_seconds"])
            invoke_timeout = (
                exec_timeout
                if is_ci
                else max(exec_timeout, CLI_MAX_TIMEOUT_MINUTES * 60)
            ) + 60
            deadline_fn = None if is_ci else run.get("_ci_deadline_fn")
            cancel_reason: str | None = None
            cancelled_by_control = timed_out_by_control = forced_abort = False
            cancel_at = last_retry_at = 0.0
            release_attempts = 0
            timeout_info: tuple[int, str] | None = None
            run_exec = ThreadPoolExecutor(max_workers=len(nodes))
            try:
                pending = {
                    run_exec.submit(
                        sr.agent_invoke, n, "run", _run_pl(n), timeout=invoke_timeout
                    ): n
                    for n in nodes
                }
                while pending:
                    done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                    for future in done:
                        node = pending.pop(future)
                        hid, rk = node["host_id"], str(node["position"])
                        try:
                            nrc, data, out, err = future.result()
                        except Exception as exc:
                            nrc, data, out, err = (
                                125,
                                {},
                                "",
                                f"{type(exc).__name__}: {exc}",
                            )
                        run_results[hid] = {
                            "rc": nrc,
                            "data": data,
                            "stdout": out,
                            "stderr": err,
                        }
                        exit_codes[rk] = int(nrc)
                        stream.write(f"NODE_EXIT host={hid} rank={rk} rc={nrc}\n")
                        stream.flush()
                        if nrc != 0 and first_error is None:
                            first_error = (hid, int(nrc))
                    if not pending:
                        break
                    if cancel_reason is None:
                        if cancel is not None and cancel.is_set():
                            cancel_reason, cancelled_by_control = "cancelled", True
                        elif first_error is not None:
                            cancel_reason = "sibling_failed"
                        elif (
                            deadline_fn
                            and (dl := deadline_fn())
                            and time.time() >= dl[0]
                        ):
                            cancel_reason, timed_out_by_control, timeout_info = (
                                "timed_out",
                                True,
                                (dl[1], dl[2]),
                            )
                        if cancel_reason:
                            cancel_at = last_retry_at = time.monotonic()
                            release_attempts = 1
                            if timeout_info:
                                stream.write(
                                    f"RUNTIME_LIMIT_EXCEEDED limit={timeout_info[0]}m source={timeout_info[1]}\n"
                                )
                            stream.write(
                                f"PROPAGATE_CANCEL reason={cancel_reason} task={task_id}\n"
                            )
                            stream.flush()
                            _release(cancel_reason, targets=nodes, stream=stream)
                    else:
                        now_mono = time.monotonic()
                        if now_mono - cancel_at >= _CANCEL_ABORT_GRACE_SEC:
                            forced_abort = True
                            stream.write(
                                f"PROPAGATE_CANCEL_TIMEOUT reason={cancel_reason} task={task_id} pending={len(pending)}\n"
                            )
                            stream.flush()
                            break
                        if (
                            release_attempts < 3
                            and now_mono - last_retry_at >= _CANCEL_RETRY_INTERVAL_SEC
                        ):
                            targets = [
                                n
                                for n in pending.values()
                                if n["ssh"] not in all_revoked
                            ]
                            if targets:
                                release_attempts += 1
                                last_retry_at = now_mono
                                _release(cancel_reason, targets=targets, stream=stream)
            finally:
                run_exec.shutdown(wait=not forced_abort, cancel_futures=True)

            _fill_missing_codes(
                130 if cancelled_by_control else (124 if timed_out_by_control else 125)
            )
            for n in nodes:
                if (run_results.get(n["host_id"], {}).get("data") or {}).get(
                    "lease_released"
                ) is True:
                    all_revoked.add(n["ssh"])
            if lease_obj is not None and all_revoked:
                lease_obj.set_remote_revoked_hosts(all_revoked)

            if cancelled_by_control or (cancel is not None and cancel.is_set()):
                rc, status = 130, "CANCELLED"
            elif timed_out_by_control or any(
                code == 124 for code in exit_codes.values()
            ):
                rc, status = 124, "TIMED_OUT"
            elif all(code == 0 for code in exit_codes.values()):
                rc, status = 0, "PASS"
            else:
                rc, status = (first_error[1] if first_error is not None else 1), "FAIL"

            def _run_finalize(
                out_stream, *, notify_cleaning: bool, npu_done_at: int | None
            ) -> Execution:
                nonlocal fin_results, stage
                cur_rc, cur_status = rc, status
                final_tail = [
                    f"{label} task {task_id} finished status={cur_status} rc={cur_rc}"
                ]
                if timed_out_by_control and timeout_info is not None:
                    final_tail.append(
                        f"RUNTIME_LIMIT_EXCEEDED limit={timeout_info[0]}m source={timeout_info[1]}"
                    )
                final_locator, diagnostic = default_locator, None
                if is_ci:
                    eh = first_error[0] if first_error else None
                    tn = next((n for n in nodes if n["host_id"] == eh), nodes[0])
                    rlog = f"{_dest_for(tn)}/run.log"
                    out_stream.write(f"RESULT_HOST: {tn['ssh']}\nRESULT_LOG: {rlog}\n")
                    out_stream.flush()
                    if cur_status == "CANCELLED" or cur_rc == 130:
                        final_tail = summarize(logfile, cur_rc)[:20]
                    else:
                        loc = (
                            {"host": tn["host_id"], "path": rlog}
                            if "_ci_worker_address" in run
                            else None
                        )
                        sr_t = stage_root_for(pool, tn)
                        cur_rc, final_tail, final_locator, diagnostic = (
                            _collect_remote_case_logs(
                                run,
                                logfile,
                                tn["ssh"],
                                rlog,
                                cur_rc,
                                hosts=expected_ssh,
                                req_loss=case["kind"] == "train",
                                sroot=sr_t,
                                loc=loc,
                            )
                        )
                        if cur_rc != 0 and cur_status == "PASS":
                            cur_status = "FAIL"

                stage = "finalize"
                if notify_cleaning:
                    callback("CLEANING")
                fin_results, fin_revoked, fin_errors = sr.agent_finalize_all(
                    nodes,
                    case,
                    task_id,
                    lease_id,
                    exit_codes=exit_codes,
                    status=cur_status,
                    ci_meta=ci_meta,
                )
                all_revoked.update(fin_revoked)
                for hid, err in sorted(fin_errors.items()):
                    out_stream.write(f"FINALIZE_ERROR host={hid} detail={err}\n")
                release_verified, _ = _release(
                    "cleanup", stream=out_stream, tag="CLEANUP_CANCEL_ERROR"
                )
                if not release_verified:
                    out_stream.write("ERROR: remote resource release unverified\n")
                    cur_rc = cur_rc or 125
                if is_ci:
                    ok = cur_rc == 0 and release_verified and cur_status == "PASS"
                    out_stream.write(
                        f"CASE_RESULT {test_case} {'PASS 0' if ok else f'FAIL {cur_rc}'}\n"
                    )
                out_stream.flush()
                return _done(
                    cur_rc,
                    final_tail,
                    release_verified=release_verified,
                    infra_error=not release_verified and cur_status == "PASS",
                    locator=final_locator,
                    diagnostic=diagnostic,
                    npu_finished_at=npu_done_at,
                )

            if run.get("_ci_async_finalize") and expected_ssh.issubset(all_revoked):
                npu_done_at = int(time.time())

                def _post_finalize() -> Execution:
                    with logfile.open("a", encoding="utf-8") as post_stream:
                        return _run_finalize(
                            post_stream,
                            notify_cleaning=False,
                            npu_done_at=npu_done_at,
                        )

                return _done(
                    rc,
                    [f"{label} task {task_id} finished status={status} rc={rc}"],
                    release_verified=True,
                    npu_finished_at=npu_done_at,
                    post_finalize=_post_finalize,
                )

            return _run_finalize(stream, notify_cleaning=True, npu_done_at=None)
    except StageDiskLow:
        raise
    except Exception as exc:
        logging.exception(
            "unexpected %s execution failure task=%s stage=%s", label, task_id, stage
        )
        rv, cerr = (
            _release(
                "prepare_rollback" if stage == "prepare" else "error_rollback",
                targets=nodes,
            )
            if launched_agent
            else (True, {})
        )
        _fill_missing_codes(125)
        tail = [f"{label} {stage} error: {type(exc).__name__}: {str(exc)[:180]}"]
        tail.extend(
            f"ROLLBACK_CANCEL_ERROR host={h}: {e}" for h, e in sorted(cerr.items())
        )
        if not rv:
            tail.append("ROLLBACK_UNVERIFIED")
        try:
            with logfile.open("a", encoding="utf-8") as es:
                es.writelines(line + "\n" for line in tail)
            os.chmod(logfile, DIAGNOSTIC_FILE_MODE)
        except OSError:
            pass
        return _done(125, tail, release_verified=rv, infra_error=True)


def execute_cli(case: dict, run: dict, *, root: Path = BASE) -> Execution:
    """Execute a kind='cli' task concurrently via host lite-actions-agent over SSH."""
    return _execute_via_agent(case, run, root=root)


def execute(case: dict, run: dict, *, root: Path = BASE) -> Execution:
    if not case.get("enabled"):
        raise ValueError("disabled case")
    if case.get("kind") == "cli" or (
        case.get("agent_runtime") and case.get("docker") is None
    ):
        return _execute_via_agent(case, run, root=root)
    cancel = run.get("_ci_cancel_event")
    log_dir, logfile, _ = _init_pipeline_log(run, root)
    if cancel is not None and cancel.is_set():
        logfile.write_text("Cancelled before launch\n", encoding="utf-8")
        os.chmod(logfile, DIAGNOSTIC_FILE_MODE)
        return Execution(130, ["Cancelled before launch"], logfile, True)
    environment = case["verified_env"]
    setup = environment["ASCEND_SET_ENV_PATH"]
    case = {**case, "ascend_set_env_path": setup}
    lease_obj = run.get("_ci_lease")
    if lease_obj is not None and not case.get("lease_id"):
        case["lease_id"] = lease_obj.lease_id
    if run.get("_ci_remote_lease_dir") and not case.get("remote_lease_dir"):
        case["remote_lease_dir"] = run["_ci_remote_lease_dir"]
    if run.get("_ci_stage_archive") and not case.get("_ci_stage_archive"):
        case["_ci_stage_archive"] = run["_ci_stage_archive"]
    pools = execution_pools(root, case)
    from ci_core.scheduler import validate_allocation

    validate_allocation(case, pools, case["allocation"], include_paused=True)
    run.get("_ci_runtime_callback", lambda value: None)(case)
    busy_file = log_dir / "prelaunch-busy"
    busy_file.unlink(missing_ok=True)
    runtime_file = log_dir / "runtime-case.json"
    runtime_file.write_text(json.dumps(case) + "\n")
    os.chmod(runtime_file, DIAGNOSTIC_FILE_MODE)
    command = [
        sys.executable,
        "-u",
        "-m",
        "ci_core.ssh_runner",
        "--case-file",
        str(runtime_file),
        "--test-id",
        run["_ci_test_id"],
        "--sha",
        run.get("_ci_execution_sha", run["head_sha"]),
        "--stamp",
        log_dir.name,
        "--remote-dir",
        remote_task_name(run),
        "--prelaunch-busy-file",
        str(busy_file),
    ]
    if case.get("lease_id"):
        command.extend(["--lease-id", str(case["lease_id"])])
    if case.get("remote_lease_dir"):
        command.extend(["--lease-dir", str(case["remote_lease_dir"])])
    remote_nodes_meta = []
    callback = run.get("_ci_phase_callback", lambda phase: None)
    release_verified = False
    announced = False
    reclaim_started = False
    child_started = False
    ranks_dispatching = False
    prelaunch_busy = False
    stream = logfile.open("w", encoding="utf-8")
    os.chmod(logfile, DIAGNOSTIC_FILE_MODE)
    with stream:
        rc = 125
        try:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled before launch")
            check_a5_multinode_rootinfo(case, pools, evidence=stream)
            reclaim_started = True
            # Prepare containers, verify stage disk, and fail fast on busy wait-only
            # nodes; defer destructive reclaim on preemptible nodes until ssh_runner
            # completes source staging so external loops get no multi-minute respawn window.
            remote_preflight(
                case,
                pools,
                ascend_env=setup,
                evidence=stream,
                cancel=cancel,
                start_containers=True,
                wait_only=True,
            )
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled before launch")
            failures = broadcast_job(case, pools, run, "begin")
            if failures:
                raise RuntimeError("CI begin wall failed on " + ",".join(failures))
            announced = True
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled before launch")
            if lease_obj is not None:
                from ci_core.ssh_runner import allocations as allocated_nodes

                indexing = case.get(
                    "indexing", pools[case["pool"]].get("indexing", "card-die")
                )
                remote_nodes_meta = [
                    {
                        "host_id": n["host_id"],
                        "ssh": n["ssh"],
                        "devices": list(n.get("devices") or ()),
                        "indexing": indexing,
                    }
                    for n in allocated_nodes(case, pools)
                ]
            proc = subprocess.Popen(
                command,
                cwd=root,
                stdout=stream,
                stderr=subprocess.STDOUT,
                env={
                    **{
                        k: v
                        for k, v in os.environ.items()
                        if k != "LITE_ACTIONS_MODEL_REPOS"
                    },
                    "LITE_ACTIONS_MODEL_REPO": TORCHTITAN_REPO
                    if run.get("_ci_provider") == "gitcode"
                    else run.get("_ci_repo", TORCHTITAN_REPO),
                    "LITE_ACTIONS_SOURCE_PROVIDER": run.get("_ci_provider", "github"),
                    "LITE_ACTIONS_SOURCE_REPO": run.get("_ci_repo", TORCHTITAN_REPO),
                    "LITE_ACTIONS_SOURCE_FALLBACK_REPO": run.get("_ci_source_repo", ""),
                },
                start_new_session=True,
            )
            child_started = True
            try:
                deadline = time.monotonic() + 600
                while True:
                    if not ranks_dispatching:
                        stream.flush()
                        ranks_dispatching = (
                            RANK_DISPATCH_MARKER
                            in logfile.read_text(errors="replace").splitlines()
                        )
                        if ranks_dispatching:
                            if lease_obj is not None:
                                lease_obj.mark_launching(remote_nodes=remote_nodes_meta)
                                lease_obj.mark_active()
                            callback("LAUNCHING")
                            callback("RUNNING")
                            exec_budget = max(
                                case["execution_timeout_seconds"] + 90, 180
                            )
                            deadline = time.monotonic() + exec_budget
                    if proc.poll() is not None:
                        rc = proc.returncode
                        break
                    if cancel is not None and cancel.is_set():
                        raise InterruptedError("GitHub Run cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(
                            command,
                            max(case["execution_timeout_seconds"] + 90, 180)
                            if ranks_dispatching
                            else 600,
                        )
                    poll_wait = 0.5 if not ranks_dispatching else 5.0
                    try:
                        rc = proc.wait(timeout=min(poll_wait, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        pass
            except (subprocess.TimeoutExpired, InterruptedError) as exc:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                rc = 130 if isinstance(exc, InterruptedError) else 124
                stream.write(
                    f"ERROR: case interrupted rc={rc}; verifying remote cleanup\n"
                )
        except (ExternalNpuOccupancy, StageDiskLow) as exc:
            if not announced and not child_started:
                reclaim_started = False
                raise
            stream.write(f"ERROR: {type(exc).__name__}: {str(exc)[:240]}\n")
            rc = 125
        except InterruptedError as exc:
            stream.write(f"ERROR: {exc}\n")
            rc = 130
        except Exception as exc:
            if "A5_MULTI_NODE_ROOTINFO_INVALID" in str(exc):
                for line in str(exc).replace("; ", "\n").splitlines():
                    stream.write("ERROR: " + line[:175] + "\n")
            else:
                stream.write(f"ERROR: {type(exc).__name__}: {str(exc)[:240]}\n")
            logging.exception("case execution failed run=%s", run["id"])
            rc = 125
        finally:
            prelaunch_busy = rc == PRELAUNCH_BUSY_EXIT and busy_file.is_file()
            callback("CLEANING")
            defer_revoke = bool(run.get("_ci_defer_lease_revoke"))
            launched_lease = (
                not defer_revoke
                and not prelaunch_busy
                and bool(case.get("lease_id"))
                and (
                    child_started
                    or (
                        lease_obj is not None
                        and lease_obj.state in {"LAUNCHING", "ACTIVE"}
                    )
                )
            )
            if announced or reclaim_started or launched_lease:
                from ci_core.ssh_runner import (
                    allocations,
                    owned_processes_gone,
                    revoke_remote_lease,
                )
                from ci_core.ssh_runner import cancel as cancel_owned

                pool_cfg = pools[case["pool"]]
                alloc_nodes = (
                    allocations(case, pools)
                    if child_started and not prelaunch_busy
                    else []
                )
                task_dir_name = remote_task_name(run) if alloc_nodes else ""
                all_revoked_hosts: set[str] = set()
                for attempt in range(3):
                    try:
                        revoke_errors: dict[str, str] = {}
                        revoke_ok = True
                        if alloc_nodes:
                            _for_each_node(
                                alloc_nodes,
                                lambda node: cancel_owned(
                                    node,
                                    f"{stage_root_for(pool_cfg, node)}/{task_dir_name}/node{node['position']}",
                                    log_dir.name,
                                ),
                            )
                        if launched_lease:
                            nodes_for_revoke = remote_nodes_meta or [
                                {
                                    "host_id": n["host_id"],
                                    "ssh": n["ssh"],
                                    "devices": list(n.get("devices") or ()),
                                    "indexing": case.get(
                                        "indexing",
                                        pools[case["pool"]].get("indexing", "card-die"),
                                    ),
                                }
                                for n in allocations(case, pools)
                            ]
                            expected_hosts = {n["ssh"] for n in nodes_for_revoke}
                            pending_nodes = [
                                n
                                for n in nodes_for_revoke
                                if n["ssh"] not in all_revoked_hosts
                            ]
                            if pending_nodes:
                                newly_revoked = revoke_remote_lease(
                                    {
                                        "lease_id": case["lease_id"],
                                        "remote_nodes": pending_nodes,
                                        "remote_lease_dir": case.get(
                                            "remote_lease_dir"
                                        ),
                                    },
                                    check_npu=False,
                                    errors=revoke_errors,
                                )
                                all_revoked_hosts.update(newly_revoked)
                            if lease_obj is not None:
                                lease_obj.set_remote_revoked_hosts(all_revoked_hosts)
                            revoke_ok = expected_hosts.issubset(all_revoked_hosts)
                        if alloc_nodes and (ranks_dispatching or not launched_lease):
                            _for_each_node(
                                alloc_nodes,
                                lambda node: owned_processes_gone(
                                    node,
                                    f"{stage_root_for(pool_cfg, node)}/{task_dir_name}/node{node['position']}",
                                    log_dir.name,
                                ),
                            )
                        if launched_lease and not revoke_ok:
                            for host, detail in sorted(revoke_errors.items()):
                                stream.write(
                                    f"REVOKE_ERROR host={host} detail={detail[:220]}\n"
                                )
                            stream.flush()
                            raise RuntimeError("UNVERIFIED_REMOTE_LEASE_REVOKE")
                        release_verified = True
                        break
                    except (
                        RuntimeError,
                        subprocess.SubprocessError,
                        ValueError,
                    ) as exc:
                        stream.write(
                            f"CLEANUP_RETRY attempt={attempt} "
                            f"error={type(exc).__name__}: {str(exc)[:180]}\n"
                        )
                        stream.flush()
                        if attempt < 2:
                            time.sleep(5)
                try:
                    if announced:
                        broadcast_job(
                            case, pools, run, "end", released=release_verified
                        )
                except Exception:
                    logging.exception("CI exit notification failed")
                if not release_verified:
                    stream.write("ERROR: remote resource release unverified\n")
                    rc = rc or 125
            else:
                release_verified = True
            stream.flush()

    def _collect_legacy(
        npu_done_at: int | None = None, *, was_cancelled: bool = False
    ) -> Execution:
        cur_rc = rc
        try:
            from ci_core.config import execution_node

            case_pool = pools[case["pool"]]
            location = metadata(logfile)
            selected_hosts = {n["host_id"] for n in case["allocation"]}
            # The log of a case is read from the stage root of the node that wrote it.
            nodes_by_ssh = {
                execution_node(
                    n, case["docker"], stage_root=stage_root_for(case_pool, n)
                )["ssh"]: n
                for n in case_pool["nodes"]
                if n["host_id"] in selected_hosts
            }
            approved = set(nodes_by_ssh)
            writer = nodes_by_ssh.get(location["host"])
            node_stage_root = stage_root_for(case_pool, writer)
            managed = writer["host_id"] if writer else None
            locator = None
            if "_ci_worker_address" in run:
                rank = next(
                    (
                        i
                        for i, n in enumerate(case["allocation"])
                        if n["host_id"] == managed
                    ),
                    None,
                )
                path = f"{node_stage_root}/{remote_task_name(run)}/node{rank}/run.log"
                if rank is None or location["path"] != path:
                    raise ValueError("LOG_LOCATOR_MISMATCH")
                locator = {"host": managed, "path": path}
            cur_rc, excerpt, locator, diagnostic = _collect_remote_case_logs(
                run,
                logfile,
                location["host"],
                location["path"],
                cur_rc,
                hosts=approved,
                req_loss=case["kind"] == "train",
                sroot=node_stage_root,
                loc=locator,
            )
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            locator = None
            diagnostic = None
            excerpt = summarize(logfile, cur_rc)[-18:]
            excerpt.append(f"Log collection failed: {type(exc).__name__}")
            if cur_rc == 0:
                cur_rc = 125
        if was_cancelled and cur_rc == 0:
            cur_rc = 130
        if locator is None and "_ci_worker_address" in run:
            locator = {"host": run["_ci_worker_address"], "path": str(logfile)}
        return Execution(
            cur_rc,
            excerpt[:20],
            logfile,
            release_verified,
            locator,
            diagnostic,
            prelaunch_busy=prelaunch_busy,
            npu_finished_at=npu_done_at,
        )

    was_cancelled = cancel is not None and cancel.is_set()
    if release_verified and not prelaunch_busy and run.get("_ci_async_finalize"):
        npu_done_at = int(time.time())
        return Execution(
            rc,
            [],
            logfile,
            True,
            prelaunch_busy=False,
            npu_finished_at=npu_done_at,
            post_finalize=lambda: _collect_legacy(
                npu_done_at, was_cancelled=was_cancelled
            ),
        )
    return _collect_legacy(was_cancelled=was_cancelled)
