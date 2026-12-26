"""GitCode Actions transport for the existing pull scheduler."""

import datetime as dt
import io
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from ci_core.contract import (
    REPO,
    digest,
    normalize,
    parse_plan,
    plan_sha,
    trusted_gitcode_repositories,
)


class RunChanged(ValueError):
    """A run or its PR no longer points to the admitted source."""


def source_plan(rows, run, repo):
    """Normalize the fixed-SHA model's ordered smoke profile for both workers."""
    defaults = {"worker": "", "target_pool": "", "docker": ""}
    if not isinstance(rows, list) or not rows:
        raise ValueError("empty source smoke profile")
    cases = []
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") not in {
            "worker_probe",
            "npu_smoke",
        }:
            raise ValueError("invalid source smoke definition")
        if row["kind"] == "worker_probe" and (
            row.get("nnodes") != 0 or row.get("ngpu") != 0
        ):
            raise ValueError("worker probes must not request devices")
        cases.append(
            normalize(
                SimpleNamespace(
                    test_name=row["test_id"],
                    test_descr=row["label"],
                    ci_kind=row["kind"],
                    ci_overrides=row["ci_overrides"],
                    nnodes=row["nnodes"],
                    ngpu=row["ngpu"],
                    timeout=row["timeout"],
                ),
                defaults,
                len(cases),
            )
        )
    plan = dict(
        schema=3,
        repo=repo,
        workflow=run["path"].rsplit("/", 1)[-1],
        run_id=run["id"],
        attempt=run["run_attempt"],
        sha=plan_sha(run),
        defaults=defaults,
        cases=cases,
    )
    plan["plan_digest"] = digest(plan)
    parse_plan(plan, run, plan["workflow"], repo=repo)
    return plan


DISPATCH_JOB_NAMES = frozenset(
    {"Dispatcher Smoke", "Per-PR Alltest", "Nightly Alltest"}
)


def source_dispatch(details):
    stages = details.get("stages")
    if not isinstance(stages, list) or any(
        not isinstance(stage, dict)
        or not isinstance(stage.get("jobs"), list)
        or any(not isinstance(job, dict) for job in stage["jobs"])
        for stage in stages
    ):
        raise RunChanged("invalid smoke execution jobs")
    jobs = [
        job
        for stage in stages
        for job in stage.get("jobs", [])
        if job.get("name") in DISPATCH_JOB_NAMES
    ]
    if len(jobs) != 1 or jobs[0].get("status") != "RUNNING":
        raise RunChanged("smoke execution job unavailable or ambiguous")
    dispatch = jobs[0].get("last_dispatch_id")
    started = jobs[0].get("start_time")
    if not isinstance(dispatch, str) or type(started) is not int or started <= 0:
        raise RunChanged("missing smoke execution dispatch identity")
    identity = f"{dispatch}_{started}"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity):
        raise RunChanged("invalid smoke execution dispatch identity")
    return identity


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate catalog field")
        obj[key] = value
    return obj


def _attempt_number(raw):
    if type(raw) is str and raw.isascii() and raw.isdecimal():
        raw = int(raw)
    if type(raw) is not int or not 1 <= raw < 2**31:
        raise ValueError("invalid GitCode run attempt")
    return raw


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitCodeClient:
    def __init__(self, token, repo, *, policy=None):
        self.policy = policy
        if repo not in trusted_gitcode_repositories():
            raise ValueError("untrusted GitCode repository")
        if not token:
            raise ValueError("GitCode token required")
        self.repo, self.token = repo, token
        self.v8 = f"https://api.gitcode.com/api/v8/repos/{repo}"
        self.v5 = f"https://api.gitcode.com/api/v5/repos/{repo}"

    def request(self, method, path, data=None, *, api=5, egress_category=None):
        if (
            not path.startswith("/")
            or path.startswith("//")
            or "://" in path
            or "\\" in path
            or ".." in path.split("/")
        ):
            raise ValueError("relative GitCode API path required")
        payload = (
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            if data is not None
            else None
        )
        if payload is not None:
            ceiling = (
                65536
                if self.policy
                and getattr(self.policy, "zone", getattr(self.policy, "worker", None))
                == "yellow"
                else 7000
            )
            if len(payload) > ceiling:
                raise ValueError("request exceeds byte limit")
        headers = {
            "PRIVATE-TOKEN": self.token,
            "Accept": "application/json",
            "User-Agent": "lite-actions",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            (self.v8 if api == 8 else self.v5) + path,
            data=payload,
            headers=headers,
            method=method,
        )
        if self.policy:
            req = self.policy.before(
                req, repo=self.repo, provider="gitcode", category=egress_category
            )
        with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=30
        ) as response:
            raw = response.read(1024 * 1024)
        return json.loads(raw) if raw else None

    def workflow_status(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", run_id
        ):
            raise ValueError("invalid GitCode run ID")
        result = self.request(
            "GET", f"/actions/runs/{run_id}", api=8, egress_category="cancel_check_get"
        )
        return {
            "status": "completed"
            if str(result.get("status")).upper()
            in {"COMPLETED", "FAILED", "CANCELED", "CANCELLED", "IGNORED", "STOPPED"}
            else "in_progress",
            "run_attempt": _attempt_number(result.get("attempt", 1)),
        }

    def pr_source(self, details):
        event = details.get("event")
        number = str(details.get("pull_request_id") or "")
        if not re.fullmatch(r"[1-9][0-9]{0,9}", number):
            raise RunChanged("missing PR identity")
        pr = self.request("GET", f"/pulls/{number}")
        head, base = pr.get("head") or {}, pr.get("base") or {}
        source = (head.get("repo") or {}).get("full_name")
        if (
            pr.get("state") != "open"
            or str(pr.get("number")) != number
            or (base.get("repo") or {}).get("full_name") != self.repo
            or not isinstance(source, str)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",
                source,
            )
            or not isinstance(head.get("sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", head["sha"])
            or not isinstance(head.get("ref"), str)
            or not head["ref"]
            or head["ref"] != details.get("head_branch")
        ):
            raise RunChanged("PR source no longer matches run")
        run_sha = details.get("head_sha")
        if run_sha != head["sha"]:
            # A moving PR head alone cannot identify what an older run tested.
            # Resolve this target repository's specific PR merge ref for MR
            # events, or verify the PR's current base SHA for PR comment
            # (``Note``) events where GitCode reports base as ``head_sha``.
            base_sha = base.get("sha")
            if (
                event not in {"MR", "Note"}
                or not isinstance(run_sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", run_sha)
                or not isinstance(base_sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", base_sha)
                or (event == "Note" and run_sha != base_sha)
            ):
                raise RunChanged(f"unbound GitCode {event} revision")
            if event == "MR":
                ref = urllib.parse.quote(f"refs/merge-requests/{number}/merge", safe="")
                merge = self.request("GET", f"/commits/{ref}")
                parents = merge.get("parents") if isinstance(merge, dict) else None
                if (
                    not isinstance(parents, list)
                    or len(parents) != 2
                    or not all(isinstance(p, dict) for p in parents)
                    or merge.get("sha") != run_sha
                    or [p.get("sha") for p in parents] != [base_sha, head["sha"]]
                ):
                    raise RunChanged(
                        "run does not match the current PR merge ref and parents"
                    )
        details["_ci_pr_author"] = (pr.get("user") or {}).get("login")
        return int(number), source, head["sha"]

    def running_workflows(self):
        runs = []
        for page in range(1, 6):
            body = self.request(
                "GET",
                f"/actions/runs?status=RUNNING&per_page=100&page={page}",
                api=8,
            )
            rows = body.get("workflow_runs", [])
            for row in rows:
                if row.get("status") != "RUNNING" or not str(
                    row.get("workflow_name", "")
                ).startswith("lite-ci-"):
                    continue
                run_id = row.get("workflow_run_id")
                if not isinstance(run_id, str) or not re.fullmatch(
                    r"[A-Za-z0-9_-]{1,128}", run_id
                ):
                    continue
                try:
                    details = self.request("GET", f"/actions/runs/{run_id}", api=8)
                except (
                    urllib.error.URLError,
                    TimeoutError,
                    OSError,
                    ValueError,
                ) as exc:
                    # A transient failure for one run must not prevent another
                    # valid run in the same repository from being discovered.
                    logging.warning(
                        "GitCode run %s could not be read (%s); retrying next poll",
                        run_id,
                        type(exc).__name__,
                    )
                    continue
                if any(
                    details.get(k) != row.get(k)
                    for k in (
                        "workflow_run_id",
                        "event",
                        "status",
                        "head_sha",
                        "head_branch",
                        "file_path",
                        "workflow_name",
                    )
                ):
                    continue
                start = row.get("start_time")
                if not isinstance(start, (int, float)):
                    continue
                if start > 10**11:
                    start /= 1000
                dispatch_fields = {}
                jobs = [
                    job
                    for stage in (details.get("stages") or [])
                    if isinstance(stage, dict)
                    for job in (stage.get("jobs") or [])
                    if isinstance(job, dict)
                ]
                if any(job.get("name") in DISPATCH_JOB_NAMES for job in jobs):
                    try:
                        dispatch = source_dispatch(details)
                    except RunChanged:
                        continue
                    dispatch_fields = {"_ci_dispatch_id": dispatch}
                pr_fields = {}
                if details.get("event") in {"MR", "Note"} and not details.get(
                    "pull_request_id"
                ):
                    continue
                if details.get("pull_request_id"):
                    try:
                        number, source, execution_sha = self.pr_source(details)
                    except (
                        urllib.error.URLError,
                        TimeoutError,
                        OSError,
                        ValueError,
                    ) as exc:
                        logging.warning(
                            "GitCode PR source unavailable for %s (%s)",
                            run_id,
                            type(exc).__name__,
                        )
                        continue
                    pr_fields = {
                        "_ci_pr_number": number,
                        "_ci_pr_author": details.get("_ci_pr_author"),
                        "_ci_source_repo": source,
                        "_ci_execution_sha": execution_sha,
                    }
                try:
                    attempt = _attempt_number(details.get("attempt", 1))
                except ValueError:
                    continue
                runs.append(
                    {
                        "_ci_provider": "gitcode",
                        "_ci_repo": self.repo,
                        "id": run_id,
                        "run_attempt": attempt,
                        "head_sha": row.get("head_sha"),
                        "head_branch": row.get("head_branch"),
                        "actor": details.get("actor") or row.get("actor") or {},
                        "path": row.get("file_path"),
                        "name": row.get("workflow_name"),
                        "display_title": details.get("display_title")
                        or details.get("run_name")
                        or row.get("display_title")
                        or row.get("run_name"),
                        "run_number": row.get("run_number"),
                        "created_at": dt.datetime.fromtimestamp(
                            start, dt.timezone.utc
                        ).isoformat(),
                        "event": row.get("event"),
                        "status": "in_progress",
                        **pr_fields,
                        **dispatch_fields,
                    }
                )
            if len(rows) < 100:
                break
        return runs

    def validate_current(self, run):
        details = self.request("GET", f"/actions/runs/{run['id']}", api=8)
        details["attempt"] = _attempt_number(details.get("attempt", 1))
        expected = {
            "workflow_run_id": run["id"],
            "attempt": run["run_attempt"],
            "head_sha": run["head_sha"],
            "head_branch": run["head_branch"],
            "file_path": run["path"],
            "event": run["event"],
            "workflow_name": run["name"],
            "status": "RUNNING",
        }
        if any(
            details.get(k, 1 if k == "attempt" else None) != v
            for k, v in expected.items()
        ) or (
            "_ci_dispatch_id" in run
            and source_dispatch(details) != run["_ci_dispatch_id"]
        ):
            raise RunChanged("GitCode run changed or ended")
        if "_ci_pr_number" in run and self.pr_source(details) != (
            run.get("_ci_pr_number"),
            run.get("_ci_source_repo"),
            run.get("_ci_execution_sha"),
        ):
            raise RunChanged("GitCode PR source changed")

    def _download_artifact_zip(self, artifact_id, limit, *, category=None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(artifact_id)):
            raise ValueError("invalid artifact ID")
        request = urllib.request.Request(
            f"{self.v8}/actions/artifacts/{artifact_id}/zip",
            headers={"PRIVATE-TOKEN": self.token},
        )
        if self.policy:
            request = self.policy.before(
                request, repo=self.repo, provider="gitcode", category=category
            )
        try:
            urllib.request.build_opener(NoRedirect()).open(request, timeout=20)
            raise ValueError("artifact download did not redirect")
        except urllib.error.HTTPError as exc:
            if exc.code != 302:
                raise
            url = exc.headers.get("Location", "")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("invalid artifact redirect")
        download = urllib.request.Request(url)
        if self.policy:
            self.policy.before(
                download, repo=self.repo, provider="gitcode", storage=True
            )
        opener = (
            urllib.request.build_opener(NoRedirect()).open
            if self.policy
            else urllib.request.urlopen
        )
        with opener(download, timeout=60) as response:
            payload = response.read(limit + 1)
        if len(payload) > limit:
            raise ValueError("artifact exceeds limit")
        return payload

    def ci_request(self, run):
        self.validate_current(run)
        run_id, attempt = run["id"], run["run_attempt"]
        name = f"lite-ci-request-{attempt}"
        found = self.request(
            "GET", f"/actions/runs/{run_id}/artifacts?per_page=100", api=8
        )
        matches = [
            a
            for a in found.get("artifacts", [])
            if a.get("name") == name and a.get("workflow_run_id") == run_id
        ]
        if not matches:
            return None
        if len(matches) != 1 or (matches[0].get("size_bytes") or 0) > 262144:
            raise ValueError("ambiguous or oversized request artifact")
        payload = self._download_artifact_zip(
            matches[0]["id"], 262144, category="metadata_get"
        )
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = [n for n in archive.namelist() if not n.endswith("/")]
            if (
                len(names) != 1
                or names[0].split("/")[-1] != "ci-request.json"
                or ".." in names[0].split("/")
            ):
                raise ValueError("unexpected artifact contents")
            info = archive.getinfo(names[0])
            if info.file_size > 262144:
                raise ValueError("request exceeds limit")
            payload = archive.read(info)
        plan = json.loads(payload, object_pairs_hook=_unique_object)
        parse_plan(plan, run, run["path"].rsplit("/", 1)[-1], repo=self.repo)
        if os.environ.get("LITE_ACTIONS_GITCODE_PROBE_ONLY") == "1" and any(
            case["kind"] != "worker_probe" for case in plan["cases"]
        ):
            raise ValueError("only zero-device probes are enabled")
        return plan

    def commit_comments(self, sha, *, category="metadata_get"):
        comments = []
        for page in range(1, 21):
            rows = (
                self.request(
                    "GET",
                    f"/commits/{sha}/comments?per_page=100&page={page}",
                    egress_category=category,
                )
                or []
            )
            if not isinstance(rows, list):
                raise ValueError("invalid GitCode comments")
            comments.extend(rows)
            if len(rows) < 100:
                return comments
        raise RuntimeError("too many comments")

    def send_result(self, sha, body, *, category="terminal"):
        return self.request(
            "POST", f"/commits/{sha}/comments", {"body": body}, egress_category=category
        )

    def pr_comments(self, pr_number, *, category="metadata_get"):
        number = str(pr_number).strip()
        if not re.fullmatch(r"[1-9][0-9]{0,9}", number):
            raise ValueError("invalid GitCode PR number")
        if self.policy and getattr(self.policy, "zone", None) == "yellow":
            raise ValueError("yellow zone cannot read GitCode PR comments")
        comments = []
        for page in range(1, 11):
            rows = (
                self.request(
                    "GET",
                    f"/pulls/{number}/comments?per_page=100&page={page}",
                    egress_category=category,
                )
                or []
            )
            if not isinstance(rows, list):
                raise ValueError("invalid GitCode PR comments")
            comments.extend(rows)
            if len(rows) < 100:
                return comments
        return comments

    def post_pr_comment(self, pr_number, body, *, token=None):
        number = str(pr_number).strip()
        if not re.fullmatch(r"[1-9][0-9]{0,9}", number):
            raise ValueError("invalid GitCode PR number")
        if self.policy and getattr(self.policy, "zone", None) == "yellow":
            raise ValueError("yellow zone cannot post GitCode PR comments")
        auth = (self.token if token is None else str(token)).strip()
        if not auth:
            raise ValueError("GitCode PR comment token required")
        payload = json.dumps(
            {"body": body}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if len(payload) > 20000:
            raise ValueError("PR comment exceeds byte limit")
        req = urllib.request.Request(
            f"{self.v5}/pulls/{number}/comments",
            data=payload,
            headers={
                "PRIVATE-TOKEN": auth,
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "lite-actions",
            },
            method="POST",
        )
        if self.policy:
            req = self.policy.before(
                req, repo=self.repo, provider="gitcode", category="other_write"
            )
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=30) as resp:
            raw = resp.read(1024 * 1024)
        return json.loads(raw) if raw else None


class MultiPlatformClient:
    def __init__(self, github, gitcode=None, *, control_tasks=None):
        self.github = github
        self.gitcode = dict(gitcode or {})
        self.control_tasks = control_tasks

    def for_run(self, run):
        provider = run.get("_ci_provider", "github")
        if provider == "lite-cli":
            if self.control_tasks is None:
                raise ValueError("Control Center task polling disabled")
            return self.control_tasks
        if provider == "gitcode":
            return self.gitcode[run["_ci_repo"]]
        repo = run.get("_ci_repo", REPO)
        if self.github is None:
            raise ValueError("GitHub polling disabled")
        if not hasattr(self.github, "for_repo") and self.github.repo != repo:
            raise ValueError("run belongs to another GitHub repository")
        return (
            self.github.for_repo(repo)
            if hasattr(self.github, "for_repo")
            else self.github
        )

    def running_workflows(self):
        targets = []
        if self.github is not None:
            targets.append((getattr(self.github, "repo", "github"), self.github))
        targets.extend(
            (repo, client)
            for repo, client in self.gitcode.items()
            if client is not None
        )
        if self.control_tasks is not None:
            targets.append(("control-tasks", self.control_tasks))
        if not targets:
            return []

        def _poll_one(repo, client):
            try:
                return list(client.running_workflows())
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, int):
                    logging.warning(
                        "provider polling failed: %s (%s status=%d)",
                        repo,
                        type(exc).__name__,
                        code,
                    )
                else:
                    logging.warning(
                        "provider polling failed: %s (%s)",
                        repo,
                        type(exc).__name__,
                    )
                return []

        if len(targets) == 1:
            repo, client = targets[0]
            return _poll_one(repo, client)

        runs = []
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futures = [pool.submit(_poll_one, repo, client) for repo, client in targets]
            for future in futures:
                runs.extend(future.result())
        return runs
