"""Durable SQLite WAL run state shared by the poller and the dispatcher reporter."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path

from ci_core.permissions import DIAGNOSTIC_DIR_MODE, DIAGNOSTIC_FILE_MODE

_META = "__lite_actions_metadata__"
_TERMINAL_PHASES = {"PENDING_REPORT", "REPORTED"}
_WRITE_LOCKS_GUARD = threading.Lock()
_WRITE_LOCKS: dict[str, threading.RLock] = {}
_THREAD_CONNS = threading.local()

_RUN_SCALAR_KEYS = frozenset(
    {
        "id",
        "run_attempt",
        "head_sha",
        "head_branch",
        "path",
        "name",
        "display_title",
        "run_name",
        "run_number",
        "created_at",
        "run_started_at",
        "event",
        "status",
        "workflow_id",
    }
)

_IDENTITY_FIELDS = (
    "_ci_provider",
    "_ci_repo",
    "id",
    "run_attempt",
    "_ci_dispatch_id",
    "_ci_plan_stage",
)
_RUN_FIELDS = _IDENTITY_FIELDS + (
    "head_sha",
    "path",
    "_ci_pr_number",
    "_ci_source_repo",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS state_meta (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pool_snapshots (
    sha256     TEXT PRIMARY KEY,
    pools_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    task_key      TEXT PRIMARY KEY,
    phase         TEXT NOT NULL,
    quarantined   INTEGER NOT NULL DEFAULT 0,
    worker        TEXT NOT NULL DEFAULT '',
    provider      TEXT NOT NULL DEFAULT 'github',
    repo          TEXT NOT NULL DEFAULT '',
    run_id        TEXT NOT NULL DEFAULT '',
    run_attempt   INTEGER NOT NULL DEFAULT 1,
    dispatch_id   TEXT NOT NULL DEFAULT '',
    plan_stage    TEXT NOT NULL DEFAULT '',
    admission_seq INTEGER,
    queue_rank    INTEGER,
    reported_at   REAL,
    pool_snap_sha TEXT,
    record_json   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_active
    ON jobs(phase, admission_seq)
    WHERE phase != 'REPORTED';

CREATE INDEX IF NOT EXISTS idx_jobs_quarantined
    ON jobs(task_key)
    WHERE quarantined = 1;

CREATE INDEX IF NOT EXISTS idx_jobs_reported_at
    ON jobs(reported_at)
    WHERE phase = 'REPORTED' AND reported_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_jobs_run_identity
    ON jobs(provider, repo, run_id, run_attempt, dispatch_id, plan_stage);

CREATE INDEX IF NOT EXISTS idx_jobs_admission_seq
    ON jobs(admission_seq);
"""


def _write_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WRITE_LOCKS[key] = lock
        return lock


def _compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def compact_run(run: dict) -> dict:
    """Keep only fields consumed by Lite Actions; drop unused webhook payload bloat."""
    if not isinstance(run, dict):
        return run
    out = {}
    for k, v in run.items():
        if k in _RUN_SCALAR_KEYS or (k.startswith("_ci_") and k != "_ci_task"):
            out[k] = v
    for login_key in ("actor", "triggering_actor"):
        raw = run.get(login_key)
        if isinstance(raw, dict) and raw.get("login") is not None:
            out[login_key] = {"login": raw["login"]}
    head_repo = run.get("head_repository")
    if isinstance(head_repo, dict) and head_repo.get("full_name") is not None:
        out["head_repository"] = {"full_name": head_repo["full_name"]}
    if "_ci_repo" not in out:
        repo = run.get("repository")
        if isinstance(repo, dict) and repo.get("full_name") is not None:
            out["repository"] = {"full_name": repo["full_name"]}
    prs = run.get("pull_requests")
    if isinstance(prs, list) and prs:
        slim_prs = [
            {"number": p["number"]}
            for p in prs
            if isinstance(p, dict) and p.get("number") is not None
        ]
        if slim_prs:
            out["pull_requests"] = slim_prs
    return out


def _apply_fields(record, fields):
    fields = dict(fields)
    phase = fields.get("phase")
    finished_at = fields.pop("finished_at", None)
    if phase and phase != record.get("phase"):
        if phase == "REPORTED":
            record.setdefault("phase_timestamps", {}).setdefault(
                "FINISHED",
                int(finished_at if finished_at is not None else time.time()),
            )
        elif phase != "FINALIZING":
            stamp = "FINISHED" if phase == "PENDING_REPORT" else phase
            ts = (
                int(finished_at)
                if stamp == "FINISHED" and finished_at is not None
                else int(time.time())
            )
            record.setdefault("phase_timestamps", {})[stamp] = ts
    ready_at = fields.get("ready_at")
    if ready_at is not None and (phase or record.get("phase")) == "QUEUED":
        record.setdefault("phase_timestamps", {})["QUEUED"] = int(ready_at)
    record.update(fields)


def queue_identity(record):
    item = record.get("item", {})
    return item.get("target_pool"), item.get("kind")


def duration_sample_key(
    item: dict, run: dict | None = None, *, repo: str = ""
) -> tuple[str, str, str, int, int] | None:
    if not isinstance(item, dict) or item.get("kind") not in {"train", "npu_smoke"}:
        return None
    test_id = item.get("test_id")
    pool = item.get("target_pool") or item.get("pool")
    resources = item.get("resources") if isinstance(item.get("resources"), dict) else {}
    nodes, devices = resources.get("nodes"), resources.get("devices_per_node")
    if (
        not isinstance(test_id, str)
        or not test_id
        or not isinstance(pool, str)
        or not pool
        or type(nodes) is not int
        or nodes < 1
        or type(devices) is not int
        or devices < 1
    ):
        return None
    raw_repo = (
        repo
        or (run or {}).get("_ci_repo")
        or ((run or {}).get("repository") or {}).get("full_name")
        or ""
    )
    model = str(raw_repo).rsplit("/", 1)[-1].strip().lower()
    if not model:
        return None
    return (model, test_id, pool, nodes, devices)


def extract_pass_duration(
    record: dict,
) -> tuple[tuple[str, str, str, int, int], int] | None:
    if not isinstance(record, dict) or record.get("reconciled"):
        return None
    report = record.get("report")
    if not isinstance(report, dict) or report.get("status") != "PASS":
        return None
    item = record.get("item")
    if not isinstance(item, dict):
        return None
    worker = item.get("worker")
    if isinstance(worker, str):
        from ci_core.contract import parse_worker_identity

        try:
            if parse_worker_identity(worker)["is_test"]:
                return None
        except ValueError:
            pass
    key = duration_sample_key(
        item,
        record.get("run") if isinstance(record.get("run"), dict) else None,
        repo=str(record.get("repo") or ""),
    )
    if key is None:
        return None
    pts = record.get("phase_timestamps")
    if not isinstance(pts, dict):
        return None
    start = pts.get("RUNNING")
    if not isinstance(start, (int, float)):
        start = pts.get("RESERVED")
    end = pts.get("FINISHED")
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return None
    duration = int(end - start)
    return (key, duration) if duration > 0 else None


def workflow_identity(record):
    run = record.get("run", {})
    return ":".join(
        (
            str(run.get("_ci_provider", "github")),
            str(run.get("_ci_repo", "")),
            str(run.get("id", "")),
            str(run.get("run_attempt", 1)),
        )
    )


def workflow_order_key(identity):
    if isinstance(identity, str):
        return identity
    return ":".join(
        (
            str(identity.get("provider", "github")),
            str(identity.get("repo", "")),
            str(identity.get("run_id", "")),
            str(identity.get("attempt", 1)),
        )
    )


def _skip_workflow_priority(record):
    item = record.get("item", {})
    kind = item.get("kind")
    if kind in {"worker_probe", "test_worker_deploy", "test_worker_cleanup", "cli"}:
        return True
    worker = item.get("worker")
    if isinstance(worker, str):
        from ci_core.contract import parse_worker_identity

        try:
            if parse_worker_identity(worker)["is_test"]:
                return True
        except ValueError:
            pass
    return False


def _queue_sort_key(kv):
    record = kv[1]
    ready = record.get("ready_at")
    return (
        0 if ready is not None else 1,
        float(ready) if ready is not None else 0.0,
        "" if ready is not None else record["run"].get("created_at", ""),
        str(record["run"]["id"]),
        record["item"]["order"],
    )


def ordered_queued(records):
    queued = sorted(
        ((k, r) for k, r in records.items() if r.get("phase") == "QUEUED"),
        key=_queue_sort_key,
    )
    # Keep ready tasks ordered by ready_at ahead of unready tasks while
    # preserving Smoke's durable admission sequence within each readiness tier.
    smoke = iter(
        sorted(
            (pair for pair in queued if pair[1]["item"]["kind"] == "npu_smoke"),
            key=lambda pair: (
                0 if pair[1].get("ready_at") is not None else 1,
                pair[1].get("admission_seq", 0),
            ),
        )
    )
    schedule = [
        next(smoke) if r["item"]["kind"] == "npu_smoke" else (key, r)
        for key, r in queued
    ]

    by_queue = {}
    for index, (_, record) in enumerate(schedule):
        by_queue.setdefault(queue_identity(record), []).append(index)
    for positions in by_queue.values():
        members = [schedule[i] for i in positions]
        if not any("queue_rank" in record for _, record in members):
            continue
        ranked = sorted(
            members,
            key=lambda member: (
                0 if member[1].get("ready_at") is not None else 1,
                member[1].get("queue_rank", float("inf")),
            ),
        )
        for pos, member in zip(positions, ranked):
            schedule[pos] = member
    return schedule


def _run_values(source: dict, keys: tuple[str, ...]) -> tuple:
    return tuple(source.get(k) for k in keys)


def _plan_identity(record: dict) -> tuple:
    return _run_values(record.get("run", {}), _RUN_FIELDS), record.get("digest")


def _run_identity_cols(run: dict) -> tuple[str, str, str, int, str, str]:
    raw_attempt = run.get("run_attempt", 1)
    return (
        str(run.get("_ci_provider", "github")),
        str(run.get("_ci_repo", "")),
        "" if run.get("id") is None else str(run.get("id")),
        raw_attempt if type(raw_attempt) is int else 1,
        "" if run.get("_ci_dispatch_id") is None else str(run.get("_ci_dispatch_id")),
        "" if run.get("_ci_plan_stage") is None else str(run.get("_ci_plan_stage")),
    )


def _reported_timestamp(record: dict) -> float | None:
    if record.get("phase") != "REPORTED":
        return None
    pts = record.get("phase_timestamps") or {}
    cands = [
        float(v)
        for v in (record.get("published_at"), pts.get("FINISHED"))
        if isinstance(v, (int, float))
    ]
    return max(cands) if cands else None


def _upsert_job(conn: sqlite3.Connection, key: str, record: dict) -> dict:
    """Persist one job record, deduplicating pools_snapshot and stripping terminal runtime."""
    to_store = dict(record)
    if isinstance(to_store.get("run"), dict):
        to_store["run"] = compact_run(to_store["run"])
    snap_sha: str | None = None
    if to_store.get("phase") == "REPORTED" and not to_store.get("quarantined"):
        to_store.pop("runtime", None)
    elif (
        isinstance(to_store.get("runtime"), dict)
        and "pools_snapshot" in to_store["runtime"]
    ):
        rt = dict(to_store["runtime"])
        snap_json = _compact_json(rt.pop("pools_snapshot"))
        snap_sha = hashlib.sha256(snap_json.encode()).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO pool_snapshots(sha256, pools_json, created_at) "
            "VALUES (?, ?, ?)",
            (snap_sha, snap_json, time.time()),
        )
        to_store["runtime"] = rt
    run = to_store.get("run") if isinstance(to_store.get("run"), dict) else {}
    item = to_store.get("item") if isinstance(to_store.get("item"), dict) else {}
    provider, repo, run_id, run_attempt, dispatch_id, plan_stage = _run_identity_cols(
        run
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO jobs(
            task_key, phase, quarantined, worker, provider, repo, run_id,
            run_attempt, dispatch_id, plan_stage, admission_seq, queue_rank,
            reported_at, pool_snap_sha, record_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            key,
            str(to_store.get("phase") or ""),
            int(bool(to_store.get("quarantined"))),
            str(item.get("worker") or ""),
            provider,
            repo,
            run_id,
            run_attempt,
            dispatch_id,
            plan_stage,
            to_store.get("admission_seq"),
            to_store.get("queue_rank"),
            _reported_timestamp(to_store),
            snap_sha,
            _compact_json(to_store),
        ),
    )
    return to_store


def _hydrate_row(
    conn: sqlite3.Connection,
    record_json: str,
    pool_snap_sha: str | None,
    snap_cache: dict[str, dict],
) -> dict:
    rec = json.loads(record_json)
    if (
        pool_snap_sha
        and isinstance(rec.get("runtime"), dict)
        and "pools_snapshot" not in rec["runtime"]
    ):
        snap = snap_cache.get(pool_snap_sha)
        if snap is None:
            row = conn.execute(
                "SELECT pools_json FROM pool_snapshots WHERE sha256 = ?",
                (pool_snap_sha,),
            ).fetchone()
            if row is not None:
                snap = json.loads(row[0])
                snap_cache[pool_snap_sha] = snap
        if snap is not None:
            rec["runtime"]["pools_snapshot"] = snap
    return rec


def _get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute(
        "SELECT value_json FROM state_meta WHERE key = ?", (key,)
    ).fetchone()
    return json.loads(row[0]) if row is not None else default


def _set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO state_meta(key, value_json) VALUES (?, ?)",
        (key, _compact_json(value)),
    )


def _chmod_db_files(path: Path) -> None:
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            if candidate.exists():
                os.chmod(candidate, DIAGNOSTIC_FILE_MODE)
        except OSError:
            pass


def _parse_workflow_key(wf: str) -> tuple[str, str, str, int] | None:
    parts = wf.split(":")
    if len(parts) < 4:
        return None
    provider = parts[0]
    try:
        attempt = int(parts[-1])
    except ValueError:
        return None
    run_id = parts[-2]
    repo = ":".join(parts[1:-2])
    return provider, repo, run_id, attempt


def _prune_workflow_order_sql(
    conn: sqlite3.Connection,
    active_records: dict[str, dict],
    raw_order: list[str],
    *,
    keep=(),
) -> list[str]:
    keep_set = set(keep)
    has_active = {
        workflow_identity(r)
        for r in active_records.values()
        if r.get("phase") not in _TERMINAL_PHASES
    }
    pruned = []
    seen = set()
    for wf in raw_order:
        if wf in seen:
            continue
        if wf in keep_set or wf in has_active:
            pruned.append(wf)
            seen.add(wf)
            continue
        parsed = _parse_workflow_key(wf)
        if parsed is None:
            pruned.append(wf)
            seen.add(wf)
            continue
        exists = conn.execute(
            "SELECT 1 FROM jobs WHERE provider=? AND repo=? AND run_id=? AND run_attempt=? LIMIT 1",
            parsed,
        ).fetchone()
        if exists is None:
            pruned.append(wf)
            seen.add(wf)
    return pruned[-128:]


def _apply_workflow_order_tx(conn: sqlite3.Connection) -> None:
    raw_order = _get_meta(conn, "workflow_order", [])
    if not raw_order:
        return
    snap_cache: dict[str, dict] = {}
    rows = conn.execute(
        "SELECT task_key, record_json, pool_snap_sha FROM jobs WHERE phase != 'REPORTED' "
        "UNION "
        "SELECT task_key, record_json, pool_snap_sha FROM jobs WHERE quarantined = 1"
    ).fetchall()
    active = {k: _hydrate_row(conn, rj, sha, snap_cache) for k, rj, sha in rows}
    pruned = _prune_workflow_order_sql(conn, active, raw_order)
    if pruned != raw_order:
        _set_meta(conn, "workflow_order", pruned)
    order = {key: index for index, key in enumerate(pruned)}
    if not order:
        return
    schedule = ordered_queued(active)
    queues: dict[tuple, list[tuple[str, dict]]] = {}
    for key, record in schedule:
        if _skip_workflow_priority(record):
            continue
        queues.setdefault(queue_identity(record), []).append((key, record))
    for members in queues.values():
        indexed = list(enumerate(members))
        indexed.sort(
            key=lambda entry: (
                order.get(workflow_identity(entry[1][1]), 10**9),
                entry[0],
            )
        )
        for rank, (_, (key, record)) in enumerate(indexed, 1):
            if record.get("queue_rank") != rank:
                record["queue_rank"] = rank
                _upsert_job(conn, key, record)


class JobState:
    def __init__(self, root: Path):
        configured = os.environ.get("LITE_ACTIONS_STATE_DIR")
        directory = Path(configured).expanduser() if configured else root / "state"
        if configured and not directory.is_absolute():
            raise ValueError("LITE_ACTIONS_STATE_DIR must be absolute")
        self.path = directory / "unified-jobs.sqlite"
        self.legacy_json_path = directory / "unified-jobs.json"
        self._resolved_key = str(self.path.resolve())
        self._lock = _write_lock_for(self.path)
        self._verified_legacy_sig: tuple[int, int, int] | None = None

    def _before_write_commit(self) -> None:
        """Test hook invoked inside an active write transaction before COMMIT."""

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _evict_conn(self) -> None:
        cache = getattr(_THREAD_CONNS, "by_path", None)
        if cache is None:
            return
        entry = cache.pop(self._resolved_key, None)
        if entry is not None:
            try:
                entry[1].close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """Close the current thread's cached SQLite connection for this state file."""
        self._evict_conn()

    @contextlib.contextmanager
    def _conn(self):
        """Reuse one thread-local SQLite connection per (resolved_path, pid, dev, ino)."""
        cache: dict[str, tuple[tuple[int, int, int], sqlite3.Connection]] = getattr(
            _THREAD_CONNS, "by_path", None
        )
        if cache is None:
            cache = {}
            _THREAD_CONNS.by_path = cache
        key = self._resolved_key
        try:
            st = self.path.stat()
            ident = (os.getpid(), st.st_dev, st.st_ino)
        except OSError:
            ident = None
        entry = cache.get(key)
        if entry is not None and ident is not None and entry[0] == ident:
            conn = entry[1]
        else:
            if entry is not None:
                try:
                    entry[1].close()
                except sqlite3.Error:
                    pass
                cache.pop(key, None)
            conn = self._open()
            try:
                st2 = self.path.stat()
                cache[key] = ((os.getpid(), st2.st_dev, st2.st_ino), conn)
            except OSError:
                with contextlib.closing(conn):
                    yield conn
                return
        yield conn

    def _legacy_is_newer(self) -> bool:
        """Detect rollback + legacy JSON writes so re-upgrade re-migrates cleanly."""
        try:
            jst = self.legacy_json_path.stat()
            dst = self.path.stat()
        except OSError:
            return False
        sig = (dst.st_ino, jst.st_mtime_ns, jst.st_size)
        if self._verified_legacy_sig == sig:
            return False
        try:
            with self._conn() as conn:
                mig = _get_meta(conn, "migrated_from_json", None)
        except sqlite3.Error:
            return False
        if (
            isinstance(mig, dict)
            and mig.get("mtime_ns") == jst.st_mtime_ns
            and mig.get("size") == jst.st_size
        ):
            self._verified_legacy_sig = sig
            return False
        db_mtime = dst.st_mtime_ns
        wal = Path(f"{self.path}-wal")
        try:
            if wal.exists():
                db_mtime = max(db_mtime, wal.stat().st_mtime_ns)
        except OSError:
            pass
        if jst.st_mtime_ns > db_mtime:
            return True
        self._verified_legacy_sig = sig
        return False

    def _ensure_ready(self, *, create: bool = False) -> bool:
        """Ensure SQLite DB exists and is up-to-date vs legacy JSON (atomic init)."""
        if self.path.exists() and not self._legacy_is_newer():
            return True
        if not create and not self.legacy_json_path.exists():
            return False
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            mlock = self.path.with_suffix(".migrate.lock")
            with mlock.open("a+b") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                if self.path.exists() and not self._legacy_is_newer():
                    return True
                self._atomic_init_db(
                    from_legacy=self.legacy_json_path.exists()
                    and (not self.path.exists() or self._legacy_is_newer())
                )
            return True

    def _atomic_init_db(self, *, from_legacy: bool) -> None:
        """Build complete DB in a temp file and atomically replace self.path."""
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.init.tmp")
        tmp.unlink(missing_ok=True)
        legacy_sig = None
        raw = None
        if from_legacy:
            jst = self.legacy_json_path.stat()
            legacy_sig = {"mtime_ns": jst.st_mtime_ns, "size": jst.st_size}
            raw = json.loads(self.legacy_json_path.read_text(encoding="utf-8"))
        try:
            with contextlib.closing(
                sqlite3.connect(str(tmp), timeout=30.0, isolation_level=None)
            ) as conn:
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = FULL")
                conn.executescript(_SCHEMA_SQL)
                if raw is not None:
                    conn.execute("BEGIN IMMEDIATE")
                    meta = raw.get(_META)
                    if isinstance(meta, dict):
                        for mk in ("next_sequence", "workflow_order"):
                            if mk in meta:
                                _set_meta(conn, mk, meta[mk])
                        applied = meta.get("applied_priority_ops")
                        if isinstance(applied, dict):
                            items = list(applied.items())[-512:]
                            _set_meta(conn, "applied_priority_ops", dict(items))
                    _set_meta(conn, "migrated_from_json", legacy_sig)
                    for key, record in raw.items():
                        if key == _META or not isinstance(record, dict):
                            continue
                        _upsert_job(conn, key, record)
                    conn.execute("COMMIT")
            os.chmod(tmp, DIAGNOSTIC_FILE_MODE)
            with tmp.open("rb") as fh:
                os.fsync(fh.fileno())
            self._evict_conn()
            # Clear stale WAL/SHM sidecars if replacing an older DB after rollback.
            for sidecar in (Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
                sidecar.unlink(missing_ok=True)
            os.replace(tmp, self.path)
            dfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
            with contextlib.closing(self._open()) as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA wal_autocheckpoint = 1000")
            _chmod_db_files(self.path)
            if legacy_sig is not None:
                dst = self.path.stat()
                self._verified_legacy_sig = (
                    dst.st_ino,
                    legacy_sig["mtime_ns"],
                    legacy_sig["size"],
                )
        finally:
            tmp.unlink(missing_ok=True)

    @contextlib.contextmanager
    def _write_tx(self):
        self._ensure_ready(create=True)
        with self._lock:
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    self._before_write_commit()
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        self._evict_conn()
                    raise
            _chmod_db_files(self.path)

    def get(self, key: str) -> dict | None:
        if key == _META or not self._ensure_ready(create=False):
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT record_json, pool_snap_sha FROM jobs WHERE task_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return _hydrate_row(conn, row[0], row[1], {})

    def has_all(self, keys: list[str] | tuple[str, ...] | set[str]) -> bool:
        unique = list(dict.fromkeys(k for k in keys if k != _META))
        if not unique:
            return True
        if not self._ensure_ready(create=False):
            return False
        with self._conn() as conn:
            found = 0
            for start in range(0, len(unique), 500):
                chunk = unique[start : start + 500]
                placeholders = ",".join("?" * len(chunk))
                row = conn.execute(
                    f"SELECT COUNT(*) FROM jobs WHERE task_key IN ({placeholders})",
                    chunk,
                ).fetchone()
                found += int(row[0]) if row else 0
            return found == len(unique)

    def read(self) -> dict:
        if not self._ensure_ready(create=False):
            return {}
        with self._conn() as conn:
            snap_cache: dict[str, dict] = {}
            rows = conn.execute(
                "SELECT task_key, record_json, pool_snap_sha FROM jobs"
            ).fetchall()
            return {
                key: _hydrate_row(conn, rj, sha, snap_cache) for key, rj, sha in rows
            }

    def read_active(
        self,
        *,
        phases: set[str] | tuple[str, ...] | None = None,
        include_quarantined: bool = True,
    ) -> dict:
        if not self._ensure_ready(create=False):
            return {}
        with self._conn() as conn:
            snap_cache: dict[str, dict] = {}
            if phases is None:
                sql = (
                    "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                    "WHERE phase != 'REPORTED'"
                )
                if include_quarantined:
                    sql += (
                        " UNION "
                        "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                        "WHERE quarantined = 1"
                    )
                rows = conn.execute(sql).fetchall()
            else:
                phase_list = list(phases)
                if not phase_list:
                    return {}
                # Explicit `phase != 'REPORTED'` allows SQLite to use idx_jobs_active.
                non_rep = [p for p in phase_list if p != "REPORTED"]
                parts = []
                params: list = []
                if non_rep:
                    ph = ",".join("?" * len(non_rep))
                    parts.append(
                        f"SELECT task_key, record_json, pool_snap_sha FROM jobs "
                        f"WHERE phase != 'REPORTED' AND phase IN ({ph})"
                    )
                    params.extend(non_rep)
                if "REPORTED" in phase_list:
                    parts.append(
                        "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                        "WHERE phase = 'REPORTED'"
                    )
                if include_quarantined:
                    parts.append(
                        "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                        "WHERE quarantined = 1"
                    )
                rows = conn.execute(" UNION ".join(parts), params).fetchall()
            return {
                key: _hydrate_row(conn, rj, sha, snap_cache) for key, rj, sha in rows
            }

    def read_for_control(self, *, recent_seconds: float = 3600.0) -> dict:
        if not self._ensure_ready(create=False):
            return {}
        cutoff = time.time() - recent_seconds
        with self._conn() as conn:
            snap_cache: dict[str, dict] = {}
            rows = conn.execute(
                "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                "WHERE phase != 'REPORTED' "
                "UNION "
                "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                "WHERE quarantined = 1 "
                "UNION "
                "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                "WHERE phase = 'REPORTED' AND reported_at >= ?",
                (cutoff,),
            ).fetchall()
            return {
                key: _hydrate_row(conn, rj, sha, snap_cache) for key, rj, sha in rows
            }

    def has_pending_reports(self, *, now: float | None = None) -> bool:
        if not self._ensure_ready(create=False):
            return False
        ts = time.time() if now is None else now
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT record_json FROM jobs "
                "WHERE phase != 'REPORTED' AND phase IN ('PENDING_REPORT', 'VERIFY_REPORT')"
            ).fetchall()
            for (rj,) in rows:
                rec = json.loads(rj)
                if (rec.get("next_retry_at") or 0) <= ts:
                    return True
            return False

    def has_queued(self) -> bool:
        if not self._ensure_ready(create=False):
            return False
        with self._conn() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM jobs WHERE phase != 'REPORTED' AND phase = 'QUEUED' LIMIT 1"
                ).fetchone()
                is not None
            )

    def read_meta(self) -> dict:
        if not self._ensure_ready(create=False):
            return {}
        with self._conn() as conn:
            return {
                k: json.loads(v)
                for k, v in conn.execute("SELECT key, value_json FROM state_meta")
            }

    def read_duration_samples(
        self, *, limit_per_key: int = 10
    ) -> dict[tuple[str, str, str, int, int], deque[int]]:
        if not self._ensure_ready(create=False):
            return {}
        samples: dict[tuple[str, str, str, int, int], deque[int]] = {}
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT record_json FROM jobs WHERE phase = 'REPORTED' "
                "ORDER BY reported_at ASC, rowid ASC"
            ).fetchall()
        for (record_json,) in rows:
            try:
                rec = json.loads(record_json)
            except ValueError:
                continue
            extracted = extract_pass_duration(rec)
            if extracted is None:
                continue
            key, duration = extracted
            bucket = samples.get(key)
            if bucket is None:
                bucket = deque(maxlen=limit_per_key)
                samples[key] = bucket
            bucket.append(duration)
        return samples

    def update(self, key: str, **fields) -> dict:
        if key == _META:
            raise ValueError("reserved state key")
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT record_json, pool_snap_sha FROM jobs WHERE task_key = ?",
                (key,),
            ).fetchone()
            item = _hydrate_row(conn, row[0], row[1], {}) if row is not None else {}
            _apply_fields(item, fields)
            stored = _upsert_job(conn, key, item)
            if fields.get("phase") == "QUEUED":
                _apply_workflow_order_tx(conn)
            # Preserve runtime on return if caller expects hydrated view.
            if "runtime" in item and "runtime" not in stored:
                return item
            return item

    def update_cli_priority(self, task_id: str, queue_rank: int) -> bool:
        if not self._ensure_ready(create=False):
            return False
        # Fast lock-free check using idx_jobs_active before opening a write tx.
        with self._conn() as conn:
            hit = conn.execute(
                "SELECT 1 FROM jobs WHERE phase != 'REPORTED' AND phase = 'QUEUED' "
                "AND provider = 'lite-cli' AND run_id = ? "
                "AND (queue_rank IS NULL OR queue_rank != ?) LIMIT 1",
                (task_id, queue_rank),
            ).fetchone()
            if hit is None:
                return False
        changed = False
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                "WHERE phase != 'REPORTED' AND phase = 'QUEUED' "
                "AND provider = 'lite-cli' AND run_id = ? "
                "AND (queue_rank IS NULL OR queue_rank != ?)",
                (task_id, queue_rank),
            ).fetchall()
            snap_cache: dict[str, dict] = {}
            for key, rj, sha in rows:
                rec = _hydrate_row(conn, rj, sha, snap_cache)
                rec["queue_rank"] = queue_rank
                _upsert_job(conn, key, rec)
                changed = True
        return changed

    def admit(self, entries: list[tuple[str, dict]]) -> list[str]:
        """Persist a whole worker-owned plan and its queue order atomically."""
        if not entries:
            return []
        if any(key == _META for key, _ in entries):
            raise ValueError("reserved state key")
        run = entries[0][1]["run"]
        identity = _run_values(run, _IDENTITY_FIELDS)
        plan = _plan_identity(entries[0][1])
        if len({key for key, _ in entries}) != len(entries) or any(
            _plan_identity(fields) != plan for _, fields in entries
        ):
            raise ValueError("inconsistent admission batch")

        with self._write_tx() as conn:
            bad_seq = conn.execute(
                "SELECT 1 FROM jobs WHERE admission_seq IS NOT NULL "
                "AND (typeof(admission_seq) != 'integer' OR admission_seq < 1) LIMIT 1"
            ).fetchone()
            if bad_seq is not None:
                raise ValueError("invalid persisted admission sequence")
            max_row = conn.execute(
                "SELECT MAX(admission_seq) FROM jobs WHERE admission_seq IS NOT NULL"
            ).fetchone()
            max_seq = int(max_row[0]) if max_row and max_row[0] is not None else 0

            raw_next = _get_meta(conn, "next_sequence", None)
            if raw_next is None:
                seq = max_seq + 1
            else:
                if type(raw_next) is not int or raw_next < 1:
                    raise ValueError("invalid persisted admission sequence")
                if max_seq and raw_next <= max_seq:
                    raise ValueError("inconsistent persisted admission sequence")
                seq = raw_next

            # Check conflicting previously admitted run via idx_jobs_run_identity.
            same_run_rows = conn.execute(
                "SELECT record_json FROM jobs "
                "WHERE provider=? AND repo=? AND run_id=? AND run_attempt=? "
                "AND dispatch_id=? AND plan_stage=?",
                _run_identity_cols(run),
            ).fetchall()
            for (rj,) in same_run_rows:
                previous = json.loads(rj)
                if (
                    _run_values(previous.get("run", {}), _IDENTITY_FIELDS) == identity
                    and _plan_identity(previous) != plan
                ):
                    raise ValueError("conflicting previously admitted run")

            # Backfill legacy QUEUED records without admission_seq (uses idx_jobs_active).
            snap_cache: dict[str, dict] = {}
            legacy_rows = conn.execute(
                "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                "WHERE phase != 'REPORTED' AND phase = 'QUEUED' AND admission_seq IS NULL"
            ).fetchall()
            legacy = sorted(
                (
                    (k, _hydrate_row(conn, rj, sha, snap_cache))
                    for k, rj, sha in legacy_rows
                ),
                key=lambda kv: (
                    kv[1]["run"].get("created_at", ""),
                    str(kv[1]["run"]["id"]),
                    kv[1]["item"]["order"],
                ),
            )
            for lkey, lrec in legacy:
                lrec["admission_seq"] = seq
                seq += 1
                _upsert_job(conn, lkey, lrec)

            # Collect active QUEUED queue_ranks (uses idx_jobs_active).
            ranks: dict[tuple, int] = {}
            ranked_rows = conn.execute(
                "SELECT record_json FROM jobs "
                "WHERE phase != 'REPORTED' AND phase = 'QUEUED' AND queue_rank IS NOT NULL"
            ).fetchall()
            for (rj,) in ranked_rows:
                rec = json.loads(rj)
                if "queue_rank" in rec:
                    queue = queue_identity(rec)
                    ranks[queue] = max(ranks.get(queue, 0), rec["queue_rank"])

            inserted: list[str] = []
            for key, fields in entries:
                existing_row = conn.execute(
                    "SELECT record_json FROM jobs WHERE task_key = ?", (key,)
                ).fetchone()
                if existing_row is not None:
                    existing = json.loads(existing_row[0])
                    if _plan_identity(existing) != _plan_identity(fields) or (
                        existing.get("item"),
                        existing.get("defaults"),
                    ) != (fields.get("item"), fields.get("defaults")):
                        raise ValueError("conflicting previously admitted case")
                    continue
                new_rec: dict = {"admission_seq": seq}
                _apply_fields(new_rec, fields)
                queue = queue_identity(fields)
                if (
                    queue in ranks
                    and fields.get("item", {}).get("kind") != "cli"
                    and "queue_rank" not in new_rec
                ):
                    ranks[queue] += 1
                    new_rec["queue_rank"] = ranks[queue]
                _upsert_job(conn, key, new_rec)
                inserted.append(key)
                seq += 1

            _set_meta(conn, "next_sequence", seq)
            _apply_workflow_order_tx(conn)
            return inserted

    def swap_workflow(self, payload: dict, command: str) -> dict:
        """Apply one durable Workflow-level exchange exactly once."""
        with self._write_tx() as conn:
            applied = _get_meta(conn, "applied_priority_ops", {})
            operation = str(payload.get("op_id") or command)
            if operation in applied:
                return applied[operation]
            target = workflow_order_key(payload.get("a", {}))
            predecessor = workflow_order_key(payload.get("b", {}))

            snap_cache: dict[str, dict] = {}
            active_rows = conn.execute(
                "SELECT task_key, record_json, pool_snap_sha FROM jobs WHERE phase != 'REPORTED' "
                "UNION "
                "SELECT task_key, record_json, pool_snap_sha FROM jobs WHERE quarantined = 1"
            ).fetchall()
            current = {
                k: _hydrate_row(conn, rj, sha, snap_cache) for k, rj, sha in active_rows
            }
            # Also include any REPORTED rows for target workflow to detect CONFLICT.
            parsed_target = _parse_workflow_key(target)
            if parsed_target is not None:
                for k, rj, sha in conn.execute(
                    "SELECT task_key, record_json, pool_snap_sha FROM jobs "
                    "WHERE provider=? AND repo=? AND run_id=? AND run_attempt=? "
                    "AND phase = 'REPORTED'",
                    parsed_target,
                ).fetchall():
                    if k not in current:
                        current[k] = _hydrate_row(conn, rj, sha, snap_cache)

            def _save_applied(res: dict) -> dict:
                applied[operation] = res
                applied[command] = res
                if len(applied) > 512:
                    trimmed = dict(list(applied.items())[-512:])
                    _set_meta(conn, "applied_priority_ops", trimmed)
                else:
                    _set_meta(conn, "applied_priority_ops", applied)
                return res

            target_queued = False
            target_non_queued_pools = []
            for record in current.values():
                if _skip_workflow_priority(record) or (
                    workflow_identity(record) != target
                ):
                    continue
                if record.get("phase") == "QUEUED":
                    target_queued = True
                else:
                    pool, kind = queue_identity(record)
                    if (pool, kind) not in target_non_queued_pools:
                        target_non_queued_pools.append((pool, kind))
            if not target_queued and target_non_queued_pools:
                return _save_applied(
                    {
                        "status": "CONFLICT",
                        "pools": [
                            {"p": pool, "k": kind, "st": "CONFLICT", "c": 0}
                            for pool, kind in target_non_queued_pools
                        ],
                    }
                )

            schedule = ordered_queued(current)
            queues: dict[tuple, list[tuple[str, dict]]] = {}
            for key, record in schedule:
                if _skip_workflow_priority(record):
                    continue
                queues.setdefault(queue_identity(record), []).append((key, record))

            order = _prune_workflow_order_sql(
                conn,
                current,
                _get_meta(conn, "workflow_order", []),
                keep=(target, predecessor),
            )
            in_flight = sorted(
                (
                    (k, r)
                    for k, r in current.items()
                    if r.get("phase") not in (_TERMINAL_PHASES | {"QUEUED"})
                    and r.get("item", {}).get("kind") != "worker_probe"
                ),
                key=lambda pair: (
                    pair[1].get("queue_rank", 10**9),
                    pair[1].get("admission_seq", 10**9),
                ),
            )
            for _, record in [*in_flight, *schedule]:
                if record.get("item", {}).get("kind") == "worker_probe":
                    continue
                wf = workflow_identity(record)
                if wf not in order:
                    order.append(wf)
            if predecessor in order:
                if target not in order or order.index(target) > order.index(
                    predecessor
                ):
                    if target in order:
                        order.remove(target)
                    order.insert(order.index(predecessor), target)
            elif target in order:
                order.insert(order.index(target) + 1, predecessor)
            else:
                order.extend([target, predecessor])
            _set_meta(conn, "workflow_order", order[-128:])

            receipts = []
            changed = False
            for (pool, kind), members in queues.items():
                target_indices = [
                    i
                    for i, (_, row) in enumerate(members)
                    if workflow_identity(row) == target
                ]
                pred_indices = [
                    i
                    for i, (_, row) in enumerate(members)
                    if workflow_identity(row) == predecessor
                ]
                if not target_indices or not pred_indices:
                    receipts.append({"p": pool, "k": kind, "st": "NOOP", "c": 0})
                    continue
                if max(target_indices) < min(pred_indices):
                    receipts.append({"p": pool, "k": kind, "st": "NOOP", "c": 0})
                    continue
                slots = sorted(target_indices + pred_indices)
                placed = [members[i] for i in target_indices] + [
                    members[i] for i in pred_indices
                ]
                for slot, pair in zip(slots, placed):
                    members[slot] = pair
                for rank, (mkey, row) in enumerate(members, 1):
                    row["queue_rank"] = rank
                    _upsert_job(conn, mkey, row)
                changed = True
                receipts.append(
                    {
                        "p": pool,
                        "k": kind,
                        "st": "APPLIED",
                        "c": len(placed),
                    }
                )
            return _save_applied(
                {"status": "APPLIED" if changed else "NOOP", "pools": receipts}
            )

    def update_many(self, keys: list[str], **fields) -> None:
        if not keys:
            return
        with self._write_tx() as conn:
            snap_cache: dict[str, dict] = {}
            for key in keys:
                row = conn.execute(
                    "SELECT record_json, pool_snap_sha FROM jobs WHERE task_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    raise ValueError("missing admitted case")
                rec = _hydrate_row(conn, row[0], row[1], snap_cache)
                _apply_fields(rec, fields)
                _upsert_job(conn, key, rec)

    def export_legacy_json(self, target: Path | None = None) -> Path:
        """Export a consistent SQLite snapshot to a rollback-compatible unified-jobs.json."""
        dest = Path(target) if target is not None else self.legacy_json_path
        doc: dict = {}
        if self._ensure_ready(create=False):
            with self._conn() as conn:
                conn.execute("BEGIN DEFERRED")
                try:
                    meta: dict = {"phase": "REPORTED"}
                    for mk in (
                        "next_sequence",
                        "workflow_order",
                        "applied_priority_ops",
                    ):
                        val = _get_meta(conn, mk, None)
                        if val is not None:
                            meta[mk] = val
                    if "next_sequence" not in meta:
                        row = conn.execute(
                            "SELECT MAX(admission_seq) FROM jobs"
                        ).fetchone()
                        meta["next_sequence"] = (
                            int(row[0]) + 1 if row and row[0] is not None else 1
                        )
                    doc[_META] = meta
                    snap_cache: dict[str, dict] = {}
                    for key, rj, sha in conn.execute(
                        "SELECT task_key, record_json, pool_snap_sha FROM jobs"
                    ).fetchall():
                        doc[key] = _hydrate_row(conn, rj, sha, snap_cache)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        dest.parent.mkdir(mode=DIAGNOSTIC_DIR_MODE, parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(_compact_json(doc) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, DIAGNOSTIC_FILE_MODE)
            tmp.replace(dest)
            dfd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            tmp.unlink(missing_ok=True)
        return dest


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lite Actions JobState utilities")
    sub = parser.add_subparsers(dest="cmd", required=True)
    exp = sub.add_parser("export-json", help="Export SQLite state to unified-jobs.json")
    exp.add_argument("--state-dir", required=True, type=Path)
    exp.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.cmd == "export-json":
        prev = os.environ.get("LITE_ACTIONS_STATE_DIR")
        os.environ["LITE_ACTIONS_STATE_DIR"] = str(args.state_dir.resolve())
        try:
            state = JobState(args.state_dir)
            out = state.export_legacy_json(args.output)
            print(f"exported {out}")
        finally:
            if prev is None:
                os.environ.pop("LITE_ACTIONS_STATE_DIR", None)
            else:
                os.environ["LITE_ACTIONS_STATE_DIR"] = prev
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
