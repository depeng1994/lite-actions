"""Bounded remote log transfer; all content selection runs on dispatcher Python."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from ci_core.config import DEFAULT_STAGE_ROOT

ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
RUN_LOG = r"/[A-Za-z0-9_-]+/(?:node[0-9]+/)?run\.log"


def is_run_log(path: str, stage_root: str | None = None) -> bool:
    """The log of a case lies below its stage root; a reader that names none trusts the default."""
    return bool(
        re.fullmatch(re.escape(stage_root or DEFAULT_STAGE_ROOT) + RUN_LOG, path)
    )


METRIC = re.compile(r"tps\b|elapsed_time_per_step|\bstep:\s*[1-9]|\bloss:", re.I)
LOSS = re.compile(r"\bloss\s*[:=]", re.I)
ERROR = re.compile(
    r"Traceback|Error:|Exception:|RuntimeError|AssertionError|OutOfMemoryError|FAILED|fatal|CI_FAILURE",
    re.I,
)
EXCEPTION = re.compile(r"\b[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception):")
RANK0 = re.compile(r"rank0\b|rank[_= ]0\b|global_rank_0", re.I)
_CARET_LINE = re.compile(r"^(?:\[[^\]]+\]\s*)*[\s~^]+$")
_CASE_PREFIX = re.compile(r"^\[[A-Za-z0-9_.-]+:[0-9]+\]\s*")
_MODULE_WRAPPER_FRAME = re.compile(
    r"torch/nn/modules/module\.py|torchtitan/models/base/module\.py|spmd_types/runtime\.py|"
    r"return self\._call_impl\(|return forward_call\(|outputs = fn\(\*args, \*\*kwargs\)|return fn\(\*args, \*\*kwargs\)"
)
_STAGE_REPO_PREFIX = re.compile(
    r"/var/lib/lite-actions/runs/[A-Za-z0-9_.-]+/node[0-9]+/repo/"
)
_STAGE_RUN_PREFIX = re.compile(
    r"/var/lib/lite-actions/runs/[A-Za-z0-9_.-]+/node[0-9]+/"
)
_SHARE_USER_PATH = re.compile(
    r"(/mnt/share/(?:lite-actions/results|users)/)[A-Za-z0-9_.-]+(?=/)"
)
_INTERNAL_IPV4 = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|7\.\d{1,3}\.\d{1,3}\.\d{1,3}|123\.60\.\d{1,3}\.\d{1,3})(?::\d{1,5})?\b"
)
MAX_REMOTE_BYTES = 131072


def redact_public_line(line: str) -> str:
    """Strip host stage prefixes, user IDs in shared paths, and internal IPs."""
    line = _STAGE_REPO_PREFIX.sub("<repo>/", line)
    line = _STAGE_RUN_PREFIX.sub("<run>/", line)
    line = _SHARE_USER_PATH.sub(r"\1[REDACTED]", line)
    line = _INTERNAL_IPV4.sub("[REDACTED_IP]", line)
    return line


def remote_excerpt(
    host: str,
    path: str,
    *,
    approved_hosts: set[str],
    runner=subprocess.run,
    stage_root: str | None = None,
) -> str:
    """Retrieve only the last 128 KiB from approved execution hosts."""
    if host not in approved_hosts or not is_run_log(path, stage_root):
        raise ValueError("untrusted execution log locator")
    command = "tail -c 131072 -- " + shlex.quote(path)
    result = runner(
        __import__("ci_core.transport", fromlist=["command"]).command(host, command),
        capture_output=True,
        timeout=45,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"remote log unavailable ({host}, rc={result.returncode})")
    if len(result.stdout) > MAX_REMOTE_BYTES:
        raise ValueError("remote log exceeds bounded transfer")
    return result.stdout.decode("utf-8", errors="replace")


def clean(line: str) -> str:
    return "".join(
        ch if (ord(ch) >= 32 and ord(ch) != 127) else " " for ch in ESCAPE.sub("", line)
    )[:180]


def select_lines(data: str, exit_code: int, *, require_loss: bool = False) -> list[str]:
    """Uniform dispatcher-side selection, never executed on training machines."""
    lines = [
        redact_public_line(ESCAPE.sub("", line))
        for line in data.splitlines()
        if line.strip() and not _CARET_LINE.match(ESCAPE.sub("", line))
    ]

    def excerpt(line, pattern):
        match = pattern.search(line)
        if match and match.start() > 110:
            line = "... " + line[max(0, match.start() - 50) :]
        return clean(line)

    if exit_code == 0:
        losses = [line for line in lines if LOSS.search(line)]
        if losses:
            selected = [line for line in losses if RANK0.search(line)] or losses
            return [excerpt(line, LOSS) for line in selected[-20:]]
        if require_loss:
            raise ValueError(
                "training completed without LOSS evidence in the bounded log"
            )
        metric = [line for line in lines if METRIC.search(line) and RANK0.search(line)]
        if not metric:
            metric = [line for line in lines if METRIC.search(line)]
        return [clean(line) for line in (metric[-20:] or lines[-20:])] or [
            "Execution finished without log content"
        ]

    # Strip repetitive runner "[test_name:phase] " prefix on failure excerpts so
    # full exception messages and source paths fit cleanly within 180 chars/line.
    def clean_fail(s: str) -> str:
        return _CASE_PREFIX.sub("", s).strip()

    # Prefer torchrun's Root Cause block only when it actually embeds an
    # exception/traceback; non-@record entrypoints emit "error_file: <N/A>"
    # and print the real Python traceback earlier before torchrun's SIGTERM storm.
    focus = lines
    root_idx = [
        i
        for i, line in enumerate(lines)
        if "Root Cause (first observed failure):" in line
    ]
    if root_idx:
        start = root_idx[-1]
        end = len(lines)
        for j in range(start + 1, len(lines)):
            stripped = clean_fail(lines[j])
            if stripped.startswith("[1]:") or stripped.startswith("===="):
                end = j
                break
        candidate = lines[start:end]
        has_embedded_error = any(
            EXCEPTION.search(line)
            and "ChildFailedError" not in line
            and "ERR99999 UNKNOWN application exception" not in line
            for line in candidate
        )
        if has_embedded_error:
            focus = candidate

    matches = [i for i, line in enumerate(focus) if ERROR.search(line)]
    if not matches and focus is not lines:
        focus = lines
        matches = [i for i, line in enumerate(focus) if ERROR.search(line)]
    if matches:
        causes = []
        seen = set()
        for i, line in enumerate(focus):
            if (
                "ERR99999 UNKNOWN application exception" in line
                or "ChildFailedError" in line
                or "CI_FAILURE " in line
            ):
                continue
            exception = EXCEPTION.search(line)
            if exception:
                key = line[exception.start() :]
                if key not in seen:
                    seen.add(key)
                    causes.append(i)
        selected = []
        picked = (
            [causes[0], causes[-1]] if len(causes) > 2 else (causes or matches[-2:])
        )
        for i in picked:
            user_code_idx = next(
                (
                    k
                    for k in range(i + 1, min(len(focus), i + 6))
                    if "from user code:" in focus[k]
                ),
                None,
            )
            hi = user_code_idx if user_code_idx is not None else min(len(focus), i + 3)
            for item in focus[max(0, i - 2) : hi]:
                text = clean_fail(item)
                if EXCEPTION.search(text) and len(text) > 180:
                    selected.append(text[:180])
                    selected.append("  " + text[180:358])
                else:
                    selected.append(text)
            # Include torch.compile "from user code:" frames right after the exception.
            if user_code_idx is not None:
                selected.append(clean_fail(focus[user_code_idx]))
                user_frames = []
                for u in range(user_code_idx + 1, min(len(focus), user_code_idx + 50)):
                    ul = clean_fail(focus[u])
                    if "Set TORCHDYNAMO_VERBOSE" in ul or "====" in ul:
                        break
                    if _MODULE_WRAPPER_FRAME.search(ul):
                        continue
                    user_frames.append(ul)
                selected.extend(user_frames[-10:])
        ci_failures = [clean_fail(line) for line in lines if "CI_FAILURE " in line]
        selected.extend(ci_failures[-1:])
        if len(selected) < 12:
            selected.extend(clean_fail(line) for line in focus[-6:])
        selected = list(dict.fromkeys(x for x in selected if x))
        return [excerpt(line, ERROR) for line in selected[:20]]
    return [clean(clean_fail(line)) for line in focus[-20:]] or [
        f"Process exited with {exit_code}, no diagnostics"
    ]


def select_remote(
    host: str,
    path: str,
    exit_code: int,
    *,
    approved_hosts: set[str],
    runner=subprocess.run,
    require_loss: bool = False,
    stage_root: str | None = None,
) -> list[str]:
    return select_lines(
        remote_excerpt(
            host,
            path,
            approved_hosts=approved_hosts,
            runner=runner,
            stage_root=stage_root,
        ),
        exit_code,
        require_loss=require_loss,
    )


def metadata(log: Path) -> dict[str, str]:
    """Read trusted RESULT_HOST/RESULT_LOG emitted by pinned pipeline snapshot."""
    found = {}
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if line.startswith("RESULT_HOST: "):
                found["host"] = line.partition(": ")[2].strip()
            elif line.startswith("RESULT_LOG: "):
                found["path"] = line.partition(": ")[2].strip()
    if len(found) != 2:
        raise ValueError("missing remote log metadata")
    return found


_SENSITIVE = re.compile(
    r"(?i)(?:authorization\s*[:=]|\bbearer\s+|(?:password|passwd|token|secret|private[_-]?key|access[_-]?key|api[_-]?key)\s*[:=]|(?:gh[pousr]_|github_pat_|AKIA)[A-Za-z0-9_]+|-----BEGIN [A-Z ]*PRIVATE KEY-----|[?&](?:sig|signature|x-amz-signature)=)"
)


def sanitized_lines(lines):
    """Remove credential-bearing records, including multiline PEMs, before slicing."""
    in_key = False
    for raw in lines:
        if not isinstance(raw, str):
            raise ValueError("invalid diagnostic type")
        for text in raw.splitlines():
            text = "".join(c if c.isprintable() else " " for c in ESCAPE.sub("", text))
            if "-----BEGIN " in text and "PRIVATE KEY-----" in text:
                in_key = True
            if in_key:
                if "-----END " in text and "PRIVATE KEY-----" in text:
                    in_key = False
                yield "[REDACTED]"
            else:
                yield (
                    "[REDACTED]"
                    if _SENSITIVE.search(text)
                    else redact_public_line(text)
                )


def yellow_lines(lines):
    """Ten diagnostic lines and 2 KiB total, including separators."""
    out = []
    left = 2048
    for text in sanitized_lines(lines):
        if not text:
            continue
        remain = left - int(bool(out))
        text = (
            text[:180]
            .encode("utf-8", errors="replace")[: max(remain, 0)]
            .decode("utf-8", errors="ignore")
        )
        if not text:
            break
        out.append(text)
        left = remain - len(text.encode())
        if len(out) == 10 or left <= 1:
            break
    return out


BLUE_BYTES = 4 * 1024 * 1024


def blue_diagnostic(raw: bytes, *, limit=BLUE_BYTES):
    """Bound UTF-8 bytes, not logical lines. Never emit the interior of a PEM."""
    import io

    if not 0 < limit <= BLUE_BYTES:
        raise ValueError("invalid Blue log budget")
    text = raw[: limit + 1].decode("utf-8", "replace")
    sink = bytearray()
    in_key = False
    truncated = len(raw) > limit
    for record in io.StringIO(text, newline=None):
        eol = record.endswith("\n")
        line = ESCAPE.sub("", record.removesuffix("\n"))
        if "-----BEGIN " in line and "PRIVATE KEY-----" in line:
            in_key = True
        hide = in_key or _SENSITIVE.search(line)
        if "-----END " in line and "PRIVATE KEY-----" in line:
            in_key = False
        if hide:
            line = "[REDACTED]"
        elif not line.isprintable():
            line = "".join(ch if ch.isprintable() else " " for ch in line)
        chunk = (line + ("\n" if eol else "")).encode()
        room = limit - len(sink)
        if len(chunk) > room:
            sink.extend(chunk[:room].decode("utf-8", "ignore").encode())
            truncated = True
            break
        sink.extend(chunk)
    return bytes(sink), truncated


def blue_remote(
    host, path, approved, *, runner=subprocess.run, stage_root: str | None = None
):
    if host not in approved or not is_run_log(path, stage_root):
        raise ValueError("untrusted log location")
    from ci_core.transport import command

    r = runner(
        command(host, f"head -c {BLUE_BYTES + 1} -- " + shlex.quote(path)),
        capture_output=True,
        timeout=60,
        check=True,
    )
    if len(r.stdout) > BLUE_BYTES + 1:
        raise ValueError("oversized internal log sample")
    return blue_diagnostic(r.stdout)
